"""Plan or perform the one-time npm package and trusted-publisher setup."""

import argparse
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
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / "engine/npm/packages.json"
NPM_OPTIONS = ["--logs-max=0", "--no-update-notifier"]
DEFAULT_NPM_COMMAND = ("npx", "-y", "npm@latest")
AUTH_URL = re.compile(rb"Authenticate your account at:\s*(https?://[^\s]+)[\r\n]")
OTP = b"Enter OTP:"


class Hold(Exception):
    def __init__(self, reason, command):
        self.reason = reason
        self.command = command


def load_npm_manifest(path):
    data = json.loads(path.read_text())
    wrapper, platforms = data["wrapper"], data["platforms"]
    packages = [wrapper, *platforms]
    name_pattern = r"@[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*"
    names = [package["name"] for package in packages]
    if len(names) != len(set(names)) or not all(re.fullmatch(name_pattern, name) for name in names):
        raise ValueError("package names")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", wrapper["bin"]):
        raise ValueError("wrapper bin")
    for package in platforms:
        if (package["os"] not in (["linux"], ["darwin"]) or
                package["cpu"] not in (["x64"], ["arm64"]) or
                (package.get("libc") not in (["glibc"], ["musl"]) if package["os"] == ["linux"]
                 else "libc" in package)):
            raise ValueError("platform selectors")
    trust = data["trusted_publisher"]
    for key, pattern in {
        "repository": r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+",
        "file": r"[a-zA-Z0-9_.-]+\.ya?ml",
        "environment": r"[^\x00-\x1f\x7f]+",
    }.items():
        if not re.fullmatch(pattern, trust[key]):
            raise ValueError(f"trusted publisher {key}")
    placeholder = data["placeholder"]
    if (placeholder["version"] != "0.0.0" or placeholder["tag"] == "latest" or
            not re.fullmatch(r"[a-z][a-z0-9-]*", placeholder["tag"])):
        raise ValueError("placeholder version or tag")
    return packages, trust, placeholder


def read(command, options=()):
    try:
        return subprocess.run([*command, *options], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace")
    except OSError:
        raise Hold(f"{command[0]} could not start", command) from None


def error_code(result):
    try:
        return json.loads(result.stdout)["error"]["code"]
    except (ValueError, KeyError, TypeError):
        match = re.search(r"(?m)^npm error code (E[A-Z0-9]+)$", result.stderr)
        return match[1] if match else None


def package_exists(npm, name, placeholder):
    """Read the packument even when npm view has no latest version to print."""
    command = [*npm, "view", name, "version", "--tag=latest", "--json"]
    result = read(command, NPM_OPTIONS)
    if result.returncode == 0:
        if result.stdout.strip() == json.dumps(placeholder["version"]):
            raise Hold(f"{name} has the placeholder tagged latest",
                       [*npm, "dist-tag", "rm", name, "latest"])
        return True
    if error_code(result) == "E404":
        return False
    raise Hold(f"could not check package {name}", command)


def publisher_status(npm, name, target):
    """Read npm trust list's stream of zero or more JSON objects."""
    command = [*npm, "trust", "list", name, "--json"]
    result = read(command, NPM_OPTIONS)
    if result.returncode:
        raise Hold(f"could not list trusted publishers for {name}", command)
    remaining = result.stdout.strip()
    entries = []
    try:
        decoder = json.JSONDecoder()
        while remaining:
            entry, end = decoder.raw_decode(remaining)
            if not isinstance(entry, dict):
                raise ValueError("expected a trust object")
            entries.append(entry)
            remaining = remaining[end:].lstrip()
    except ValueError:
        raise Hold(f"could not interpret trusted publishers for {name}", command) from None
    if not entries:
        return "absent"
    return "present" if all(
        entry.get("type") == "github"
        and all(entry.get(key) == target[key] for key in ("repository", "file", "environment"))
        and isinstance(entry.get("permissions"), list) and "createPackage" in entry["permissions"]
        for entry in entries
    ) else "mismatch"


def forward_auth(pending, interactive, retry):
    while match := AUTH_URL.search(pending):
        url = match[1].decode("ascii", errors="replace")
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
    return pending[-4096:]


def write_npm(npm, command, cwd, retry):
    """Give npm the terminals it needs for EOTP and suppress all non-prompt output."""
    master, slave = pty.openpty()
    interactive = sys.stdin.isatty()
    try:
        with subprocess.Popen([*npm, *command, *NPM_OPTIONS,
                               "--no-browser", "--no-json", "--no-color"],
                              cwd=cwd, stdin=None if interactive else slave,
                              stdout=slave, stderr=slave, start_new_session=True) as process:
            os.close(slave)
            slave = None
            pending = b""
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
                    pending = forward_auth(pending + chunk, interactive, retry)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                raise
            if process.wait():
                raise Hold(f"npm {command[0]} failed; rerun to inspect current state", retry)
    except OSError:
        raise Hold(f"could not run npm {command[0]}", retry) from None
    finally:
        os.close(master)
        if slave is not None:
            os.close(slave)


def publish_placeholder(npm, package, placeholder, target, retry):
    with TemporaryDirectory(prefix="orch-npm-reservation-") as directory:
        metadata = {key: package[key] for key in ("name", "os", "cpu", "libc") if key in package}
        metadata["version"] = placeholder["version"]
        path = Path(directory)
        (path / "package.json").write_text(json.dumps(metadata), encoding="utf-8")
        repo = target["repository"]
        (path / "README.md").write_text(
            f"This package name is reserved for https://github.com/{repo}.\n", encoding="utf-8")
        command = ["publish", "--access", "public", "--ignore-scripts", "--tag",
                   placeholder["tag"], "--no-dry-run"]
        write_npm(npm, command, directory, retry)

    name = package["name"]
    command = [*npm, "dist-tag", "ls", name]
    result = read(command, NPM_OPTIONS)
    tags = dict(line.split(": ", 1) for line in result.stdout.splitlines() if ": " in line)
    if tags.get("latest") == placeholder["version"]:
        raise Hold(f"{name} has the placeholder tagged latest",
                   [*npm, "dist-tag", "rm", name, "latest"])
    if result.returncode or tags.get(placeholder["tag"]) != placeholder["version"]:
        raise Hold(f"could not verify reservation dist-tag for {name}", command)


def environment(target, apply):
    endpoint = f"repos/{target['repository']}/environments/{quote(target['environment'], safe='')}"
    check = ["gh", "api", endpoint]
    result = read(check)
    if result.returncode == 0:
        print(f"environment: {target['environment']} present")
        return None
    if "(HTTP 404)" not in result.stderr:
        raise Hold("could not check GitHub environment", check)
    print(f"environment: {target['environment']} absent")
    if not apply:
        return None
    create = [*check, "--method", "PUT"]
    result = read(create)
    if result.returncode == 0:
        print(f"environment: {target['environment']} created")
        return None
    if any(f"(HTTP {code})" in result.stderr for code in (401, 403, 404)):
        print(f"environment: administrator must run {shlex.join(create)}", flush=True)
        return create
    raise Hold("could not create GitHub environment", create)


def bootstrap(args, retry):
    try:
        npm = shlex.split(os.environ.get("AO_NPM_COMMAND", "")) or DEFAULT_NPM_COMMAND
    except ValueError:
        raise Hold("invalid AO_NPM_COMMAND quoting",
                   ["env", "AO_NPM_COMMAND=", *retry]) from None
    try:
        packages, target, placeholder = load_npm_manifest(args.manifest)
    except (OSError, ValueError, KeyError, TypeError):
        raise Hold("invalid package manifest; correct its path or contents", retry) from None

    whoami = [*npm, "whoami", "--json"]
    identity = read(whoami, NPM_OPTIONS)
    if identity.returncode:
        if error_code(identity) in ("ENEEDAUTH", "E401"):
            print(f"need: {shlex.join([*npm, 'login', '--auth-type=web'])}")
            return 1
        raise Hold("npm could not check authentication", whoami)
    plan = []
    for package in packages:
        name = package["name"]
        exists = package_exists(npm, name, placeholder)
        status = publisher_status(npm, name, target) if exists else "absent"
        action = {
            "present": "skip", "mismatch": "hold", "absent": "configure-trust",
        }[status] if exists else "publish-placeholder-and-configure-trust"
        plan.append((package, exists, status))
        print(json.dumps({"name": name, "exists_on_npm": exists,
                          "trusted_publisher": status, "action": action}))

    mismatch = next((p["name"] for p, _, status in plan if status == "mismatch"), None)
    if mismatch:
        environment(target, apply=False)
        raise Hold(f"review the trusted publisher for {mismatch} before retrying",
                   [*npm, "trust", "list", mismatch, "--json"])

    manual = environment(target, args.apply)
    if not args.apply:
        return 0
    for package, exists, status in plan:
        name = package["name"]
        if not exists:
            publish_placeholder(npm, package, placeholder, target, retry)
        if status == "absent":
            command = ["trust", "github", name, "--file", target["file"], "--repo",
                       target["repository"], "--env", target["environment"],
                       "--allow-publish", "--yes", "--no-dry-run"]
            write_npm(npm, command, ROOT, retry)
            if publisher_status(npm, name, target) != "present":
                raise Hold(f"could not verify publish trust for {name}",
                           [*npm, "trust", "list", name, "--json"])

    print("checklist: Complete a trusted publish within two days of creating trust.")
    print(f"checklist: If npm shows expired trust, run {shlex.join(npm)} trust list <package> "
          f"--json, then {shlex.join(npm)} trust revoke <package> --id <expired-id> "
          "and rerun this command.")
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
    parser.add_argument("--manifest", type=Path,
                        default=os.environ.get("AO_NPM_PACKAGES_MANIFEST", DEFAULT_MANIFEST),
                        help="override the engine npm package manifest")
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
