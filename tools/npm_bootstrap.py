"""Plan or perform the one-time npm package and trusted-publisher setup."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import errno
import json
import os
from pathlib import Path
import pty
import re
import shlex
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / "engine/npm/packages.json"
NPM_OPTIONS = ["--logs-max=0", "--no-update-notifier", "--no-progress", "--loglevel=notice"]
DEFAULT_NPM_COMMAND = ("npx", "-y", "npm@latest")
AUTH_PROMPT = b"Authenticate your account at:"
AUTH_URL = re.compile(rb"(?:Authenticate your account at:\s*(https?://[^\s]+)|"
                      rb"^[ \t]*(https?://[^\s/]+/auth/cli/[A-Za-z0-9_-]+))[\r\n]", re.MULTILINE)
TERMINAL_PREFIX = re.compile(r"(?m)^(?:[\u2800-\u28ff]|\x1b\[(?:1G|0K)|\r)+")
ANSI_ESCAPE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b[\]PX^_]|\x90|\x98|\x9d|\x9e|\x9f)[^\r\n]*?(?:\x07|\x1b\\|\x9c|(?=\r?$))"
    r"|\x1b[ -/]*[@-Z\\-_]",
    re.MULTILINE,
)
OTP = b"Enter OTP:"
DEFAULT_REGISTRY = "https://registry.npmjs.org/"
PLACEHOLDER = "0.0.0"
DEPRECATION = "reserved; not yet released"
OIDC_MARKER = "0.0.1-reserved.0"


class Hold(Exception):
    def __init__(self, reason, command, *, transient=False):
        self.transient = transient
        self.reason = reason
        self.command = command


BIN_NAME = r"[a-zA-Z0-9][a-zA-Z0-9._-]*"
DEFAULT_SWITCH = "AO_NPM_PUBLISH"
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def manifest_arguments(parser, default=DEFAULT_MANIFEST):
    parser.add_argument("--manifest", "--manifest-path", type=Path, default=default)
    parser.add_argument("--tag-prefix")
    parser.add_argument("--entrypoint")
    parser.add_argument("--enable-switch")


def validate_wrapper(wrapper):
    primary = wrapper.get("bin")
    if "bin" in wrapper and not re.fullmatch(BIN_NAME, primary):
        raise ValueError("wrapper bin")
    if "bins" in wrapper:
        bins = wrapper["bins"]
        if (not isinstance(bins, dict) or not bins
                or any(not re.fullmatch(BIN_NAME, alias) or not re.fullmatch("bin/" + BIN_NAME, path)
                       for alias, path in bins.items())
                or len(set(bins.values())) != 1
                or (primary and bins.get(primary) != "bin/" + primary)):
            raise ValueError("wrapper bins")
    elif not primary:
        raise ValueError("missing wrapper bin")
    if type(wrapper.get("includeDist", False)) is not bool:
        raise ValueError("wrapper includeDist")


def load_npm_manifest(path, args=None):
    data = json.loads(path.read_text())
    wrapper, platforms = data["wrapper"], data["platforms"]
    packages = [wrapper, *platforms]
    name_pattern = r"@[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*"
    names = [package["name"] for package in packages]
    if len(names) != len(set(names)) or not all(re.fullmatch(name_pattern, name) for name in names):
        raise ValueError("package names")
    validate_wrapper(wrapper)
    for package in platforms:
        if (package["os"] not in (["linux"], ["darwin"]) or
                package["cpu"] not in (["x64"], ["arm64"]) or
                (package.get("libc") not in (["glibc"], ["musl"]) if package["os"] == ["linux"]
                 else "libc" in package)):
            raise ValueError("platform selectors")
    publisher = data["trusted_publisher"]
    if "tag_prefix" in data and "tag_pattern" in publisher and data["tag_prefix"] != publisher["tag_pattern"]:
        raise ValueError("trusted publisher tag_pattern")
    trust = {"branch": "main", "tag_pattern": "v*", **publisher}
    for key, default in (("tag_prefix", trust["tag_pattern"]), ("entrypoint", "dist/cli.js"),
                         ("enable_switch", DEFAULT_SWITCH)):
        override = getattr(args, key, None)
        trust["tag_pattern" if key == "tag_prefix" else key] = (
            data.get(key, default) if override is None else override)
    for key, pattern in {
        "entrypoint": rf"dist/(?:{BIN_NAME}/)*{BIN_NAME}",
        "enable_switch": r"[A-Za-z_][A-Za-z0-9_]*",
        "branch": r"[A-Za-z0-9_][A-Za-z0-9_./-]*",
        "tag_pattern": r"[A-Za-z0-9_][A-Za-z0-9_.-]*\*",
        "repository": r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+",
        "file": r"[a-zA-Z0-9_.-]+\.ya?ml",
        "environment": r"[^\x00-\x1f\x7f]+",
    }.items():
        if not re.fullmatch(pattern, trust[key]):
            raise ValueError(f"trusted publisher {key}")
    placeholder = data["placeholder"]
    registry = urlsplit(data.get("registry", DEFAULT_REGISTRY))
    if (registry.scheme not in ("https", "http") or not registry.hostname or
            registry.username or registry.password or registry.query or registry.fragment):
        raise ValueError("registry URL")
    timeout = data.get("propagation_timeout_seconds", 600)
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("propagation_timeout_seconds")
    trust["propagation_timeout_seconds"] = timeout
    max_age = data.get("reservation_max_age_hours", 36)
    if (placeholder["version"] != PLACEHOLDER or placeholder["tag"] != "latest" or
            type(max_age) is not int or max_age <= 0):
        raise ValueError("placeholder settings")
    if "bootstrap_command" in data:
        command = data["bootstrap_command"]
        if (type(command) is not list or not command
                or any(type(part) is not str or not part or CONTROL.search(part) for part in command)):
            raise ValueError("bootstrap_command")
        trust["bootstrap_command"] = command
    return packages, trust, registry.geturl().rstrip("/") + "/", timedelta(hours=max_age)


class NpmCommand:
    def __init__(self, prefix, registry, packages):
        executable = prefix[0]
        self.prefix = [os.path.abspath(executable) if "/" in executable else executable, *prefix[1:]]
        self.registry = registry
        scopes = sorted({package["name"].split("/", 1)[0] for package in packages})
        self.scope_flags = [f"--{scope}:registry={registry}" for scope in scopes]
        self.env = {**os.environ, "npm_config_update_notifier": "false",
                    "npm_config_registry": registry, "NPM_CONFIG_REGISTRY": registry,
                    **{f"npm_config_{scope}:registry": registry for scope in scopes}}
        if "PATH" in self.env:
            self.env["PATH"] = os.pathsep.join(os.path.abspath(path) for path in self.env["PATH"].split(os.pathsep))

    def command(self, *args):
        """Trust subcommands reject scope flags and use the unscoped registry."""
        scope_flags = () if args[0] == "trust" else self.scope_flags
        return [*self.prefix, *args, f"--registry={self.registry}", *scope_flags]

    def read(self, command, *, timeout=None):
        with npm_cwd() as cwd:
            return read(command, self.env, NPM_OPTIONS, cwd=cwd, timeout=timeout)


@contextmanager
def npm_cwd():
    with TemporaryDirectory(prefix="orch-npm-") as directory:
        # npm stops looking for a local prefix here even if TMPDIR is inside a project.
        (Path(directory) / "node_modules").mkdir()
        yield directory


def read(command, env=None, options=(), *, cwd=None, timeout=None):
    try:
        return subprocess.run([*command, *options], stdin=subprocess.DEVNULL, env=env, cwd=cwd,
                              capture_output=True, text=True, errors="replace", timeout=timeout)
    except OSError:
        raise Hold(f"{command[0]} could not start", command) from None


NPM_CODE = r"E[A-Z0-9_]{1,48}"


def valid_npm_code(code):
    return (isinstance(code, str) and re.fullmatch(NPM_CODE, code)
            and not re.search(r"NPM_|BEARER|OTP_?[0-9]{6}", code))


def npm_codes(result):
    """Reconstruct only code fields. npm can append credentials or challenge URLs."""
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    output = ANSI_ESCAPE.sub("", output)
    codes = re.findall(rf"(?m)^npm error code ({NPM_CODE})(?=\s|$)", output)
    return [code for code in codes if valid_npm_code(code)]


def error_code(result):
    try:
        code = json.loads(result.stdout)["error"]["code"]
    except (ValueError, KeyError, TypeError):
        code = None
    if not valid_npm_code(code):
        codes = npm_codes(result)
        code = codes[-1] if codes else None
    if code == "E404" and any("Authenticate your account at:" in stream or "-/v1/done" in stream
                               for stream in (result.stdout or "", result.stderr or "")):
        return "EOTP"
    return code


def npm_failure(result, reason, retry, *, message=""):
    code = error_code(result)
    if message:
        details = [f"npm error code {code}"] if code else []
        details.append(message)
    else:
        if code == "EOTP":
            reason = "2FA approval expired; rerun the same command to resume"
        details = [f"npm error code {code}" for code in npm_codes(result)[-3:]]
    transient = code in ("E408", "E429", "ECONNRESET", "ECONNREFUSED", "ETIMEDOUT", "EAI_AGAIN", "ENOTFOUND")
    return Hold(" | ".join([reason, *details]), retry,
                transient=transient or bool(re.fullmatch(r"E5[0-9]{2}", str(code))))


def view(npm, package, *fields, timeout=None):
    command = npm.command("view", package, *fields, "--json", "--prefer-online", "--no-offline")
    result = npm.read(command) if timeout is None else npm.read(command, timeout=timeout)
    if result.returncode:
        if error_code(result) == "E404":
            return None
        raise npm_failure(result, f"could not read package metadata for {package}", command)
    try:
        return json.loads(result.stdout) if result.stdout.strip() else {}
    except ValueError:
        raise Hold(f"could not interpret package metadata for {package}", command) from None


def view_records(data):
    return data if isinstance(data, list) else [data]


def has_provenance(data, *, release=False):
    for entry in view_records(data):
        version = entry.get("version") if isinstance(entry, dict) else None
        if not isinstance(version, str) or version in ("", PLACEHOLDER):
            continue
        if not release and version != OIDC_MARKER:
            continue
        dist = entry.get("dist")
        attestations = dist.get("attestations") if isinstance(dist, dict) else entry.get("dist.attestations")
        provenance = attestations.get("provenance") if isinstance(attestations, dict) else None
        predicate = provenance.get("predicateType") if isinstance(provenance, dict) else None
        if isinstance(predicate, str) and predicate.startswith("https://slsa.dev/provenance/"):
            return True
    return False


def reservation_state(npm, name, max_age):
    """Use an explicit release range and full dist. npm resolves @* to latest
    and can drop sparse fields such as dist.attestations across versions.
    """
    metadata = view(npm, f"{name}@{PLACEHOLDER}", "time", "deprecated")
    marker = view(npm, f"{name}@reserved", "version", "dist.attestations")
    validated = has_provenance(marker) or has_provenance(
        view(npm, f"{name}@>=0.0.0", "version", "dist"), release=True)
    if metadata is None:
        return False, False, validated
    for entry in view_records(metadata):
        if not isinstance(entry, dict):
            continue
        timestamps = entry.get("time", entry)
        try:
            published = datetime.fromisoformat(timestamps[PLACEHOLDER].replace("Z", "+00:00"))
            expired = datetime.now(timezone.utc) - published > max_age
        except (KeyError, AttributeError, ValueError, TypeError):
            continue
        return entry.get("deprecated") != DEPRECATION, expired and not validated, validated
    raise Hold(f"could not determine placeholder publication time for {name}",
               npm.command("view", f"{name}@{PLACEHOLDER}", "time", "--json"))


def trust_text(output, name):
    """Keep npm's field formatting intact: a newline inside a value continues
    in green, while an actual field starts with a separately formatted key.
    """
    start = re.search(r"(?m)^(?:type: |(?:\x1b\[34m)?No trust configurations found for package )", output)
    if not start:
        raise ValueError("missing trust output")
    output = output[start.start():].rstrip("\n")
    if re.sub(r"\x1b\[(?:0|34|39)m", "", output) == f"No trust configurations found for package ({name})":
        return []

    entries = []
    keys = ("type", "id", "file", "repository", "environment", "permissions")
    for block in output.split("\n\n"):
        lines = block.split("\n")
        if len(lines) != len(keys):
            raise ValueError("unexpected trust field count")
        entry = {}
        for line, key in zip(lines, keys):
            label = key if key in ("type", "id") else f"\x1b[0m{key}\x1b[0m"
            prefix = f"{label}: \x1b[32m"
            if not line.startswith(prefix) or not line.endswith("\x1b[39m"):
                raise ValueError("unexpected trust field")
            entry[key] = line[len(prefix):-len("\x1b[39m")]
        labels = {"publish": "createPackage", "stage publish": "createStagedPackage"}
        entry["permissions"] = [labels.get(label) for label in entry["permissions"].split(", ")]
        entries.append(entry)
    return entries


def trust_entries(output, name):
    """Decode consecutive npm JSON objects or fixed-order text records."""
    output = TERMINAL_PREFIX.sub("", output).strip("\n")
    if not output:
        return []
    if not output.startswith(("{", "[")):
        return trust_text(output, name)
    decoder = json.JSONDecoder()
    entries = []
    while output:
        value, end = decoder.raw_decode(output)
        entries.extend(view_records(value))
        output = output[end:].lstrip()
    return entries


def publishers(npm, name, target, retry):
    """Probe without a TTY because JSON mode buffers web-auth URLs until npm exits."""
    command = npm.command("trust", "list", name, "--json")
    result = npm.read(command)
    output = result.stdout
    if result.returncode:
        if error_code(result) not in ("EOTP", "E401"):
            raise npm_failure(result, f"could not list trusted publishers for {name}", command)
        output = run_pty(npm, npm.command("trust", "list", name), retry, capture=True)
    try:
        entries = trust_entries(output, name)
    except ValueError:
        return "mismatch", []
    matches = []
    for entry in entries:
        identifier = entry.get("id") if isinstance(entry, dict) else None
        permissions = entry.get("permissions") if isinstance(entry, dict) else None
        if (permissions not in (["createPackage"], ["createPackage", "createStagedPackage"],
                                ["createStagedPackage", "createPackage"])
                or entry != {"type": "github", "id": identifier, "permissions": permissions,
                             **{key: target[key] for key in ("repository", "file", "environment")}}
                or not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier)):
            return "mismatch", []
        matches.append(identifier)
    if not matches:
        return "absent", []
    return ("present", matches) if len(set(matches)) == len(matches) else ("mismatch", [])


def forward_auth(pending, interactive, retry):
    """Keep the unfinished line or auth prompt until the complete URL arrives."""
    while match := AUTH_URL.search(pending):
        url = (match[1] or match[2]).decode("ascii", errors="replace")
        try:
            address = urlsplit(url)
        except ValueError:
            raise Hold("npm printed an invalid authentication URL", retry) from None
        if (address.hostname and not address.username and not address.password
                and url.isascii() and url.isprintable()):
            print(f"need: npm-2fa {url}", flush=True)
        pending = pending[match.end():]
    while OTP in pending:
        print("need: npm-2fa otp", flush=True)
        if not interactive:
            raise Hold("npm requires an authenticator code in an interactive terminal", retry)
        pending = pending.split(OTP, 1)[1]
    prompt = pending.rfind(AUTH_PROMPT)
    if prompt >= 0 and re.fullmatch(rb"\s*\S*", pending[prompt + len(AUTH_PROMPT):]):
        return pending[prompt:]
    return pending.rsplit(b"\n", 1)[-1]


def run_pty(npm, command, retry, capture=False):
    """Give npm the terminals it needs for EOTP and suppress all non-prompt output."""
    master, slave = pty.openpty()
    interactive = sys.stdin.isatty()
    try:
        with npm_cwd() as cwd, subprocess.Popen(
            [*command, *NPM_OPTIONS, "--no-browser", "--no-json", "--color=always" if capture else "--no-color"],
            cwd=cwd, env=npm.env, stdin=None if interactive else slave,
            stdout=slave, stderr=slave, start_new_session=True,
        ) as process:
            os.close(slave)
            slave = None
            pending = b""
            output = bytearray()
            try:
                while True:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                    pending = forward_auth(pending + chunk, interactive, retry)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                raise
            text = output.decode("utf-8", errors="replace").replace("\r\n", "\n")
            if process.wait():
                result = subprocess.CompletedProcess(command, process.returncode, text, "")
                raise npm_failure(result, "npm command failed; rerun to inspect current state", retry)
            return text if capture else ""
    except OSError:
        raise Hold("could not run npm command", command) from None
    finally:
        os.close(master)
        if slave is not None:
            os.close(slave)


def deprecate_placeholder(npm, name, retry):
    spec = f"{name}@{PLACEHOLDER}"
    run_pty(npm, npm.command("deprecate", spec, DEPRECATION, "--no-dry-run"), retry)


def publish_placeholder(npm, package, target, retry):
    with TemporaryDirectory(prefix="orch-npm-reservation-") as directory:
        metadata = {key: package[key] for key in ("name", "os", "cpu", "libc") if key in package}
        metadata["version"] = PLACEHOLDER
        path = Path(directory).resolve()
        (path / "package.json").write_text(json.dumps(metadata), encoding="utf-8")
        repo = target["repository"]
        (path / "README.md").write_text(
            f"This package name is reserved. Releases: https://github.com/{repo}/releases\n",
            encoding="utf-8")
        command = npm.command("publish", str(path), "--access", "public", "--ignore-scripts", "--tag=latest",
                              "--no-dry-run", "--no-provenance")
        try:
            run_pty(npm, command, retry)
        except Hold as error:
            raise Hold(f"wait about 4 minutes for registry propagation before rerunning | {error.reason}",
                       retry) from None


def report_latest(npm, name):
    command = npm.command("dist-tag", "ls", name)
    result = npm.read(command)
    if result.returncode:
        raise npm_failure(result, f"could not read reservation dist-tags for {name}", command)
    tags = dict(line.split(": ", 1) for line in result.stdout.splitlines() if ": " in line)
    print(f"latest: {name} {tags.get('latest', 'unset')}")


def environment(target, apply):
    endpoint = f"repos/{target['repository']}/environments/{quote(target['environment'], safe='')}"
    check = ["gh", "api", endpoint]
    create = [*check, "--method", "PUT", "-F", "deployment_branch_policy[protected_branches]=false",
              "-F", "deployment_branch_policy[custom_branch_policies]=true"]
    rules = f"{endpoint}/deployment-branch-policies"
    list_rules = ["gh", "api", rules, "--paginate", "--slurp"]
    result = read(check)
    if result.returncode and "(HTTP 404)" not in result.stderr:
        raise Hold("could not check GitHub environment", check)
    print(f"environment: {target['environment']} {'absent' if result.returncode else 'present'}")
    if not apply:
        return None
    tag_ruleset(target)
    try:
        policy = None if result.returncode else json.loads(result.stdout).get("deployment_branch_policy")
    except (AttributeError, ValueError):
        raise Hold("could not interpret GitHub environment", check) from None
    if not policy or not policy.get("custom_branch_policies") or policy.get("protected_branches"):
        result = read(create)
        if result.returncode:
            return environment_failure(create, result)
    result = read(list_rules)
    if result.returncode:
        return environment_failure(list_rules, result)
    try:
        policies = [{key: rule.get(key) for key in ("name", "type")}
                    for page in view_records(json.loads(result.stdout)) for rule in page["branch_policies"]]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Hold("could not interpret GitHub deployment policies", list_rules) from None
    branch, tags = target["branch"], target["tag_pattern"]
    expected = ({"name": tags, "type": "tag"}, {"name": branch, "type": "branch"})
    extras = [rule for rule in policies if rule not in expected]
    if any(rule["type"] != "tag" or not isinstance(rule["name"], str) for rule in extras):
        raise Hold(f"GitHub environment must allow only branch {branch}; remove other branch policies",
                   list_rules)
    for rule in expected:
        if rule in policies:
            continue
        add = ["gh", "api", rules, "--method", "POST", "-f", "name=" + rule["name"], "-f", "type=" + rule["type"]]
        result = read(add)
        if result.returncode:
            return environment_failure(add, result)
    print(f"environment: {target['environment']} restricted to {branch} and tags {tags}")
    if extras:
        names = ", ".join(dict.fromkeys(rule["name"] for rule in extras))
        print(f"environment: {target['environment']} also allows tags {names} (kept)")
    return None


GLOB = re.compile(r"[*?\[\]{}\\]")


def ref_glob(value):
    """Split refs/tags/<literal>* into (literal, True), a literal ref into (ref, False).
    Return None for any other pattern so callers fail closed."""
    if value.endswith("*") and value.startswith("refs/tags/") and not GLOB.search(value[10:-1]):
        return value[10:-1], True
    return None if GLOB.search(value) else (value, False)


def ref_name_covers(include, exclude, pattern):
    """True when include matches every tag the manifest pattern <prefix>* allows and exclude none."""
    prefix = pattern[:-1]
    covered = False
    for value in include:
        glob = None if value == "~ALL" else ref_glob(value)
        covered = covered or value == "~ALL" or (glob is not None and glob[1] and prefix.startswith(glob[0]))
    for value in exclude:
        glob = None if value == "~ALL" else ref_glob(value)
        if glob is None:
            return False
        literal, wildcard = glob
        if wildcard and (literal.startswith(prefix) or prefix.startswith(literal)):
            return False
        if not wildcard and literal.startswith("refs/tags/" + prefix):
            return False
    return covered


def protects_tags(ruleset, pattern):
    try:
        ref_name = ruleset["conditions"]["ref_name"]
        include, exclude = ref_name.get("include") or [], ref_name.get("exclude") or []
        rules = [rule.get("type") for rule in ruleset.get("rules") or []]
        if (type(include) is not list or type(exclude) is not list
                or not all(isinstance(value, str) for value in (*include, *exclude))):
            return False
    except (AttributeError, KeyError, TypeError):
        return False
    return (ruleset.get("target") == "tag" and ruleset.get("enforcement") == "active"
            and "creation" in rules and ref_name_covers(include, exclude, pattern))


def tag_ruleset(target):
    """Hold unless an active tag ruleset restricts creation of every release tag."""
    repo, pattern = target["repository"], target["tag_pattern"]
    listing = ["gh", "api", f"repos/{repo}/rulesets?targets=tag&includes_parents=true", "--paginate", "--slurp"]

    def fetch(command):
        result = read(command)
        if result.returncode:
            if any(f"(HTTP {code})" in result.stderr for code in (401, 403, 404)):
                raise Hold(f"an administrator must check tag rulesets for {repo}", command)
            raise Hold("could not check tag rulesets", command)
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise Hold("could not interpret tag rulesets", command) from None

    try:
        candidates = [entry["id"] for page in view_records(fetch(listing)) for entry in page
                      if entry.get("target") == "tag" and entry.get("enforcement") == "active"]
    except (AttributeError, KeyError, TypeError):
        raise Hold("could not interpret tag rulesets", listing) from None
    for identifier in candidates:
        if protects_tags(fetch(["gh", "api", f"repos/{repo}/rulesets/{quote(str(identifier), safe='')}"]),
                         pattern):
            return
    raise Hold(f"no active tag ruleset restricts creation of tags {pattern}; an administrator must add "
               f"one at https://github.com/{repo}/settings/rules", listing)


def environment_failure(command, result):
    if any(f"(HTTP {code})" in result.stderr for code in (401, 403, 404)):
        print(f"environment: administrator must run {shlex.join(command)}", flush=True)
        return command
    raise Hold("could not configure GitHub environment", command)


def npm_authenticated(npm):
    whoami = npm.command("whoami", "--json")
    identity = npm.read(whoami)
    if identity.returncode:
        if error_code(identity) in ("ENEEDAUTH", "E401"):
            print(f"need: {shlex.join(npm.command('login', '--auth-type=web'))}")
            return False
        raise npm_failure(identity, "npm could not check authentication", whoami)
    return True


def wait_for_placeholders(npm, names, timeout, retry):
    def visible(name, remaining):
        data = view(npm, f"{name}@{PLACEHOLDER}", "version", timeout=remaining)
        return view_records(data) == [PLACEHOLDER]

    wait_for_registry(names, timeout, retry, visible)


def wait_for_registry(names, timeout, retry, visible, *, absent=None, publish_error="",
                      timeout_reason="registry propagation timed out for"):
    pending = list(names)
    missing = set()
    deadline = monotonic() + timeout
    try:
        while pending:
            next_poll = min(deadline, monotonic() + 12)
            for name in pending.copy():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    if name in missing and visible(name, min(timeout, 12)):
                        pending.remove(name)
                        continue
                    if absent and name in missing:
                        raise Hold(f"{name} still absent after {timeout} seconds", absent)
                    raise TimeoutError
                if visible(name, remaining):
                    pending.remove(name)
                else:
                    missing.add(name)
            if pending:
                sleep(max(0, next_poll - monotonic()))
    except (TimeoutError, subprocess.TimeoutExpired):
        reason = f"{timeout_reason} {name}; rerun the same command to resume"
        if publish_error:
            reason += f" | last publish error: {publish_error}"
        raise Hold(reason, retry) from None
    except Hold as error:
        if not error.transient:
            raise
        raise Hold(f"{error.reason}; rerun the same command to resume", retry, transient=True) from None


def report_approvals(plan):
    writes = reads = 0
    for _, exists, deprecate, status, ids in plan:
        configure = status == "absent" or bool(ids)
        writes += (2 if not exists else int(deprecate)) + len(ids) + configure
        reads += int(exists and status != "unchecked") + configure
    print(f"2FA: {writes} writes + {reads} trust reads. Up to {writes + reads} approvals without reuse.", flush=True)


def apply_plan(npm, plan, target, retry, manual):
    missing = [pkg for pkg, exists, *_ in plan if not exists]
    pending = [pkg["name"] for pkg, exists, deprecate, _, _ in plan if not exists or deprecate]
    configure = [(pkg["name"], ids) for pkg, _, _, status, ids in plan
                 if not manual and (status == "absent" or ids)]
    timeout = target["propagation_timeout_seconds"]

    for package in missing:
        publish_placeholder(npm, package, target, retry)
    if missing:
        print(f"wait: checking {len(missing)} new placeholders for up to {timeout} seconds", flush=True)
        wait_for_placeholders(npm, [pkg["name"] for pkg in missing], timeout, retry)

    for name in pending:
        deprecate_placeholder(npm, name, retry)
    for name, ids in configure:
        for identifier in ids:
            command = npm.command("trust", "revoke", name, "--id", identifier, "--no-dry-run")
            run_pty(npm, command, retry)
        command = npm.command("trust", "github", name, "--file", target["file"], "--repo",
                              target["repository"], "--env", target["environment"],
                              "--allow-publish", "--no-allow-stage-publish", "--yes", "--no-dry-run")
        run_pty(npm, command, retry)

    for package in missing:
        report_latest(npm, package["name"])
    def deprecation_visible(spec, remaining):
        return view_records(view(npm, spec, "deprecated", timeout=remaining)) == [DEPRECATION]

    wait_for_registry((f"{name}@{PLACEHOLDER}" for name in pending), timeout, retry, deprecation_visible,
                      timeout_reason="could not verify deprecation for")
    for name, _ in configure:
        if publishers(npm, name, target, retry)[0] != "present":
            raise Hold(f"could not verify publish trust for {name}",
                       npm.command("trust", "list", name, "--json"))


def bootstrap(args, retry):
    try:
        prefix = shlex.split(os.environ.get("AO_NPM_COMMAND", "")) or DEFAULT_NPM_COMMAND
    except ValueError:
        raise Hold("invalid AO_NPM_COMMAND quoting",
                   ["env", "AO_NPM_COMMAND=", *retry]) from None
    try:
        packages, target, registry, max_age = load_npm_manifest(args.manifest, args)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        raise Hold("invalid package manifest; correct its path or contents", retry) from None
    if "bootstrap_command" in target:
        retry[:2] = target["bootstrap_command"]

    npm = NpmCommand(prefix, registry, packages)
    if not npm_authenticated(npm):
        return 1

    print(f"tag pattern: {target['tag_pattern']}")
    print("Phase A: publish missing placeholders. Wait for registry propagation. "
          "Phase B: deprecate, then configure or renew trust. Phase C: verify, with trust reads last.")
    print("2FA: observed for seven packages: about 12 approvals with 2 expiries (fresh second consumer), "
          "5 approvals plus about 5 expired links (before batching), "
          "2 approvals on a batched resume.", flush=True)
    plan = []
    due = []
    mismatch = []
    for package in packages:
        name = package["name"]
        version = view(npm, name, "version", "--tag=latest")
        exists = version is not None
        deprecate, expired, validated = reservation_state(npm, name, max_age) if exists else (False, False, False)
        status, ids = ("unchecked", []) if args.skip_trust else (
            publishers(npm, name, target, retry) if exists else ("absent", []))
        if expired:
            due.append(name)
        if status == "mismatch":
            mismatch.append(name)
        renew = args.renew_trust and status == "present" and not validated
        action = "hold" if status == "mismatch" else (
            "renew-trust" if expired or renew else ("configure-trust" if status == "absent" else "skip"))
        if not exists:
            action = "publish-placeholder" if args.skip_trust else "publish-placeholder-and-configure-trust"
        elif deprecate and action != "hold":
            action = "deprecate-placeholder" + ("" if action == "skip" else "-and-" + action)
        plan.append((package, exists, deprecate, status, ids if renew else []))
        print(json.dumps({"name": name, "registry": registry, "exists_on_npm": exists,
                          "latest_is_placeholder": PLACEHOLDER in view_records(version),
                          "trusted_publisher": status, "action": action,
                          **{key: package[key] for key in ("bins", "includeDist") if key in package}}))

    if mismatch:
        raise Hold(f"review the trusted publisher for {mismatch[0]} before retrying",
                   npm.command("trust", "list", mismatch[0], "--json"))
    report_approvals(plan)
    if due and not (args.apply and args.renew_trust):
        print(f"action: renew trust (--renew-trust) | packages: {', '.join(due)}", flush=True)
        return 1

    manual = environment(target, args.apply)
    if not args.apply:
        return 0
    apply_plan(npm, plan, target, retry, manual)

    print(f"checklist: Run the first OIDC publish within {max_age // timedelta(hours=1)} hours of reservation.")
    print("checklist: Use --apply --renew-trust only when prompted to renew trust.")
    print("checklist: After the first trusted publish, enable "
          "'Require two-factor authentication and disallow tokens' on each package.")
    if manual:
        print(f"need: {shlex.join(manual)}")
        return 1
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="perform the planned setup")
    manifest_arguments(parser, os.environ.get("AO_NPM_PACKAGES_MANIFEST", DEFAULT_MANIFEST))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--skip-trust", action="store_true", help="claim package names without configuring trust")
    modes.add_argument("--renew-trust", action="store_true", help="replace matching trust by ID")
    args = parser.parse_args(argv)
    retry = ["python3", str(Path(__file__).resolve()), *argv]
    try:
        return bootstrap(args, retry)
    except Hold as error:
        print(f"hold: {error.reason} | next: {shlex.join(error.command)}", flush=True)
        return 1
    except (KeyboardInterrupt, OSError):
        print(f"hold: bootstrap interrupted or local I/O failed | next: {shlex.join(retry)}",
              flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
