"""Transport-independent JSON-RPC command execution and CLI result handling."""

import contextlib
import io
import os
import sys
import tempfile
import threading
import time


# Existing operations can touch local state through caches, receipts or telemetry.
# Only commands with an explicitly read-only path belong in this allowlist.
_REVIEW_SUMMARY = "_review_summary"
_READ_ONLY = frozenset(("severity", "classify", "surface", "history", "plan-check", "backlog", "_review_summary"))
TS_QUERIES = frozenset({_REVIEW_SUMMARY})
if not TS_QUERIES <= _READ_ONLY:
    raise ValueError("TypeScript routes must be read-only")
_EXECUTION_LOCK = threading.RLock()


def _is_query(args):
    if args.cmd == "board":
        return args.json and not (args.nudge or args.publish or args.ack_version or args.reconcile or args.forge_repo)
    if args.cmd == "scope":
        return all(getattr(args, option) is None for option in ("ref", "author", "author_role"))
    return args.cmd in _READ_ONLY


def _error(request_id, code, message, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _keyed(params):
    argv = params.get("argv") if isinstance(params, dict) else None
    return isinstance(argv, list) and any(isinstance(arg, str) and arg.partition("=")[0] == "--idempotency-key" for arg in argv)


def _next_step(code, failure):
    """Name the next step for a failed keyed mutation. Receipt and command errors already start with it."""
    if isinstance(failure, ValueError):
        return str(failure)
    if isinstance(failure, OSError):
        return "restore access to local state, then check whether the mutation ran before retrying"
    return "correct the command and its arguments, then retry" if code == -32602 else "check whether the mutation ran before retrying"


def _replace_environment(old, env, tempdir=None):
    for key in old.keys() - env.keys():
        del os.environ[key]
    for key, value in env.items():
        if old.get(key) != value:
            os.environ[key] = value
    tempfile.tempdir = tempdir
    time.tzset()


def _keep_locale_coercion(startup, env):
    return {**env, "LC_CTYPE": startup["LC_CTYPE"]} if "LC_CTYPE" in startup else env


class CommandDispatcher:
    actions = False

    def __init__(self, core, parse, run, commands):
        self.core = core
        self.parse = parse
        self.run = run
        self.commands = commands

    @contextlib.contextmanager
    def caller(self, context):
        with _EXECUTION_LOCK:
            if context is None:
                yield
                return
            previous, tempdir = dict(os.environ), tempfile.tempdir
            mask = os.umask(context["umask"])
            try:
                _replace_environment(previous, _keep_locale_coercion(previous, context["env"]))
                yield
            finally:
                os.umask(mask)
                _replace_environment(dict(os.environ), previous, tempdir)

    def _shadow(self, argv, assets, policy, *, legacy=False, native_entry=None):
        """Private diagnostics have no parser registration or RPC method."""
        if len(argv) != 1 or argv[0] not in TS_QUERIES:
            return None
        adapter = self.core._sibling_module("orch_review_shadow")
        return adapter.summary(self.core, assets, policy, legacy, native_entry)

    def _capture(self, args):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = self.run(args) or 0
        stdout = output.getvalue()
        if status and getattr(args, "idempotency_key", None) is not None and not vars(args).get("_identity_stop"):
            head, _, last = stdout.rstrip("\n").rpartition("\n")
            hint = "use a new --idempotency-key after addressing this result"
            if last.startswith("action: ") or "; action: " in last:
                stdout = (head + "\n" if head else "") + last + "; " + hint + "\n"
            else:
                stdout += "action: " + hint + "\n"
        if getattr(args, "json", False):
            stdout = self.core._sibling_module("orch_json").command_output(args, status, stdout)
        return {"status": status, "stdout": stdout, "stderr": errors.getvalue()}

    def _execute(self, args):
        with _EXECUTION_LOCK:
            if getattr(args, "idempotency_key", None) is not None:
                receipts = self.core._sibling_module("orch_idempotency")
                return receipts.execute(self.core, args, self._capture)
            return self._capture(args)

    def cli(self, args):
        if not getattr(args, "json", False) and getattr(args, "idempotency_key", None) is None:
            return self.run(args)
        try:
            result = self._execute(args)
        except (ValueError, OSError) as exc:
            line = f"action: {exc}" if isinstance(exc, ValueError) else (
                "action: restore access to the idempotency receipts directory and check the mutation state before retrying")
            result = {"status": 1, "stdout": line + "\n", "stderr": ""}
            if getattr(args, "json", False):
                result["stdout"] = self.core._sibling_module("orch_json").command_output(args, 1, result["stdout"])
        sys.stdout.write(result["stdout"])
        sys.stderr.write(result["stderr"])
        return result["status"]

    def dispatch(self, request):
        """Accept a decoded JSON-RPC request and return a response or None for notifications."""
        if isinstance(request, list) and request:
            responses = [response for item in request if (response := self._single(item)) is not None]
            return responses or None
        return self._single(request)

    def _single(self, request):
        if not isinstance(request, dict):
            return _error(None, -32600, "Invalid Request")
        request_id, method = request.get("id"), request.get("method")
        if (request.get("jsonrpc") != "2.0" or not isinstance(method, str)
                or type(request_id) not in (str, int, float, type(None))):
            return _error(None, -32600, "Invalid Request")
        self.failure = None
        response = self._dispatch_request(method, request.get("params", {}), request_id)
        if ("error" in response and method == "mutate" and (self.actions or getattr(self.failure, "durable", False))
                and _keyed(request.get("params"))):
            response["error"]["message"] += "; action: " + _next_step(response["error"]["code"], self.failure)
        return response if "id" in request else None

    def _dispatch_request(self, method, params, request_id):
        if method not in ("query", "mutate"):
            return _error(request_id, -32601, "Method not found")
        if not isinstance(params, dict) or params.keys() - {"command", "argv", "harness"}:
            return _error(request_id, -32602, "Invalid params")
        command, argv, harness = params.get("command"), params.get("argv", []), params.get("harness")
        if (not isinstance(command, str) or command not in self.commands
                or not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv)
                or (harness is not None and not isinstance(harness, str))):
            return _error(request_id, -32602, "Invalid params")
        with _EXECUTION_LOCK:
            parsed = self._parse_request(command, argv, harness, request_id)
            if isinstance(parsed, dict):
                return parsed
            if method == "query" and (not _is_query(parsed) or getattr(parsed, "idempotency_key", None) is not None):
                return _error(request_id, -32602, "Use mutate for commands that can write state")
            parsed._read_only_query = method == "query"
            try:
                stdin = sys.stdin
                try:
                    sys.stdin = io.StringIO()
                    result = self._execute(parsed)
                finally:
                    sys.stdin = stdin
            except (ValueError, OSError) as exc:
                self.failure = exc
                return _error(request_id, -32000, "Command could not complete; check inputs and local state")
            except Exception:
                return _error(request_id, -32603, "Internal error")
        if getattr(parsed, "json", False):
            result["output"] = self.core.json.loads(result.pop("stdout"))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _parse_request(self, command, argv, harness, request_id):
        prefix = ["--harness", harness] if harness is not None else []
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                return self.parse([*prefix, command, *argv], prog="orch.py")
            except SystemExit as exc:
                if exc.code == 0:
                    return {"jsonrpc": "2.0", "id": request_id,
                            "result": {"status": 0, "stdout": stdout.getvalue(), "stderr": stderr.getvalue()}}
                message = stderr.getvalue()
            except self.core._EmptyPathOption as exc:
                message = f"{exc.args[1]} requires a non-empty path"
        return _error(request_id, -32602, "Invalid params", message)
