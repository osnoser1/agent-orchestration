"""Wire the TypeScript receipt engine into handback and digest."""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


REPORT_LIMIT = 16 * 1024 * 1024
_SUCCESSFUL_CHECKS = {"checkout", "forge", "no-head"}
_REJECTED_CHECKS = {
    "invalid": "ask the child to correct its orch-receipt fields and rerun handback",
    "wrong-pr": "ask for a receipt for the pull request bound to --ref, then rerun handback",
    "closed-pr": "provide an open pull request for delivery, then rerun handback",
    "wrong-repo": "correct the receipt PR or set --repo to its qualified repository and rerun handback",
    "head-mismatch": "ask the child for a receipt matching the current PR or checkout head, then rerun handback",
    "unavailable": "restore forge access or select the worker checkout with --repo-dir, then rerun handback",
}


def read_report(path):
    if path == "-":
        return sys.stdin.buffer.read(REPORT_LIMIT + 1)
    with Path(path).expanduser().open("rb") as stream:
        return stream.read(REPORT_LIMIT + 1)


def sidecar_path(core, a, root):
    if a.receipt:
        return a.receipt
    dot_git = Path(root) / ".git"
    if not any(key in os.environ for key in ("GIT_DIR", "GIT_COMMON_DIR")):
        if dot_git.is_dir():
            sidecar = dot_git / "orch-receipt.json"
            return sidecar if sidecar.is_file() else None
        if not dot_git.is_file():
            return None
    rc, name = core._git(root, "rev-parse", "--git-path", "orch-receipt.json")
    if rc == 0:
        sidecar = Path(root) / name.strip()
        if sidecar.is_file():
            return sidecar
    return None


def missing_receipt():
    print("receipt action: ask the child for its orch-receipt block and rerun handback with the report")


def _invoke(core, request):
    root = Path(__file__).resolve().parents[3] / "engine"
    if core._check_module.source_available() and (root / "src/receipt.ts").is_file():
        entry = [root / "node_modules/.bin/node", root / "src/cli.ts"]
    elif native := core._sibling_module("orch_native_entry").trusted_native_entry():
        entry = [native]
    else:
        possible_entries = (root / "node_modules/.bin/node", Path(__file__).with_name("orch-native"))
        return {"failure": True} if any(os.path.lexists(path) for path in possible_entries) else None
    env = {**os.environ, "AO_INTERNAL_STREAM": "receipt"}
    env.pop("NODE_OPTIONS", None)
    try:
        with tempfile.TemporaryFile() as stream:
            stream.write(json.dumps(request).encode("ascii"))
            stream.seek(0)
            child = subprocess.run(entry, env=env, stdin=stream, encoding="utf-8",
                                   capture_output=True, timeout=15)
        result = json.loads(child.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"failure": True}
    return result if child.returncode == 0 and isinstance(result, dict) else {"failure": True}


def _base_request(core, path, assets):
    return {
        "directory": str(Path(path).expanduser().absolute()) + ".receipts",
        "budget": core._preference(assets, "handback.summary_bytes"),
    }


def _emit(core, result, action):
    sys.stdout.buffer.write(result["summary"].encode("utf-8") + b"\n")
    sys.stdout.flush()
    core._action(action)


def _pr_target(core, label, expected):
    forge = core._forge
    if key := forge._legacy_pr_url_key(label):
        return key
    if item := forge.ForgeItem.parse(label):
        host, _, slug = item.repo.partition("/")
        if "." in host or ":" in host or "/" in slug:
            if item.item_id.isascii() and item.item_id.isdecimal():
                return item.policy_key
    if expected and "/" in expected and (match := re.fullmatch(r"PR[- #]+([1-9][0-9]*)", label, re.I)):
        host = expected.split("/", 1)[0]
        repo = f"github.com/{expected}" if expected.count("/") == 1 and "." not in host and ":" not in host else expected
        return repo, match[1]
    if match := forge._LEGACY_QUALIFIED_REF.fullmatch(label):
        host = expected.split("/", 1)[0] if expected and expected.count("/") >= 2 else "github.com"
        if match["item"].isascii() and match["item"].isdecimal():
            return forge._policy_forge_repo(f"{host}/{match['path']}"), match["item"]
    return None


def _expected_pr(core, a, expected, repo, ref, path):
    if target := _pr_target(core, a.ref, expected):
        return target
    target = run_target = None
    for _, row in core._ledger.backend(path).query_ref(core._ledger_ref_key(ref)):
        if row.get("repo") != repo:
            continue
        if row.get("event") == "handback-receipt" and row.get("check") != "forge":
            continue
        recorded = row.get("pr") or row.get("pr_url")
        if isinstance(recorded, str) and (key := _pr_target(core, recorded, expected)):
            target = key
            if a.run_id and row.get("run_id") == a.run_id:
                run_target = key
    return run_target or target


def _read_sidecar(core, sidecar):
    try:
        raw = read_report(Path(sidecar))
    except OSError:
        core._action("supply a readable JSON file with --receipt and rerun handback")
        return None
    if len(raw) > REPORT_LIMIT:
        core._action("supply a JSON sidecar no larger than 16 MiB with --receipt and rerun handback")
        return None
    return base64.b64encode(raw).decode("ascii")


def _valid_intake(result, check):
    if check == "missing":
        return True
    if not (isinstance(check, str) and isinstance(result.get("summary"), str)
            and isinstance(result.get("pointer"), dict)):
        return False
    status = result.get("status")
    return (check in _REJECTED_CHECKS or
            (check in _SUCCESSFUL_CHECKS and status in ("DONE", "BLOCKED", "ESCALATE", "INCOMPLETE")))


def intake(core, a, raw, declared, root, expected, repo, ref, path, assets, *, sidecar, validate):
    request = _base_request(core, path, assets)
    request.update(mode="intake", raw=base64.b64encode(raw).decode("ascii"), declared=declared,
                   checkout=str(root), expectedRepo=expected, expectPr=a.expect_pr, designBlock=a.design_block)
    if target := _expected_pr(core, a, expected, repo, ref, path):
        request["expectedRepo"], request["expectedPr"] = target
    if sidecar is not None:
        request["sidecar"] = _read_sidecar(core, sidecar)
        if request["sidecar"] is None:
            return 1, None
    result = _invoke(core, request)
    if result is None:
        print("note: receipt engine unavailable; use a prepared checkout or matching orch-native to verify the receipt")
        return None, None
    check = result.get("check")
    if not _valid_intake(result, check):
        core._action("restore the receipt engine and write access to the private receipt directory, then rerun handback")
        return 1, None
    if check == "missing":
        missing_receipt()
        return None, None

    if not validate():
        core._action("correct the handback flags and rerun handback")
        return 1, None
    entry = {key: result[key] for key in ("pointer", "sidecar", "check", "status", "pr", "head", "observed") if key in result}
    entry.setdefault("sidecar", None)
    entry.update(event="handback-receipt", ts=core.get_now(a.now).isoformat(), repo=repo,
                 ref=ref, run_id=a.run_id)
    try:
        core._ledger._append_ledger(path, entry, ("event", "repo", "ref", "run_id", "pointer", "sidecar", "check"))
    except OSError:
        core._action("restore write access to --ledger and rerun handback")
        return 1, None
    if check in _REJECTED_CHECKS:
        action = _REJECTED_CHECKS[check]
        if check == "head-mismatch" and result.get("pr") is None and not a.repo_dir:
            action = "pass the worker checkout with --repo-dir and rerun handback"
        _emit(core, result, action)
        return 1, None
    status = result["status"].lower()
    verification = ("head matches " + check if check != "no-head" else "receipt declares no commit to verify")
    if status == "done":
        _emit(core, result, "review the result (" + verification + ") and verify self-reported CHECKS before completion")
        return 0, status
    sys.stdout.buffer.write(result["summary"].encode("utf-8") + b"\n")
    sys.stdout.flush()
    return None, status


def query(core, a, path, assets, repo, ref):
    request = _base_request(core, path, assets)
    selected = None
    for _, row in core._ledger.backend(path).query_ref(core._ledger_ref_key(ref)):
        if (row.get("event") == "handback-receipt" and row.get("ref") == ref and row.get("repo") == repo
                and (a.run_id is None or row.get("run_id") == a.run_id)):
            selected = row
    if selected is None:
        core._action("submit a receipt with handback --ref ITEM --report FILE before querying it")
        return 1
    request.update({key: selected[key] for key in ("pointer", "sidecar", "check", "observed") if selected.get(key) is not None})
    result = _invoke(core, {**request, "mode": a.query})
    if result is None or "summary" not in result:
        core._action("restore the matching receipt engine and original private report bytes, then rerun handback --query")
        return 1
    sys.stdout.buffer.write(result["summary"].encode("utf-8") + b"\n")
    return 0


def digest_cmd(core, a):
    if (a.source == "codex" and (not a.input or a.run_id or a.state_db)
            or a.source == "t3" and (not a.run_id or a.input)):
        core._action("run digest --from codex --input FILE or digest --from t3 --run-id ID [--state-db FILE]")
        return 1
    path = a.input if a.source == "codex" else a.state_db or "~/.t3/userdata/statev2.sqlite"
    result = _invoke(core, {"mode": "digest", "source": a.source, "path": str(Path(path).expanduser().absolute()),
                            "run": a.run_id})
    if result is None or "receipt" not in result:
        core._action("use a prepared checkout and a readable terminal report source, or ask the child for its orch-receipt block")
        return 1
    print(json.dumps(result["receipt"], ensure_ascii=True))
    return 0
