"""Fake npm and gh. All effects stay in the test's temporary HOME."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from time import sleep

state_path = Path(os.environ["HOME"]) / "registry.json"
state = json.loads(state_path.read_text())
tool = Path(sys.argv[0]).name
prefix = [tool]
args = sys.argv[1:]
if tool == "npx":
    assert args[:2] == ["-y", "npm@latest"]
    prefix.extend(args[:2])
    args = args[2:]
    tool = "npm"
if tool == "npm":
    assert not args[0].startswith("-"), "npm trust requires the command before global flags"
args = [arg for arg in args if arg not in ("--logs-max=0", "--no-update-notifier")]
with state_path.with_name("calls.jsonl").open("a") as log:
    log.write(json.dumps([*prefix, *args]) + "\n")


registry = {arg.split("=", 1)[0]: arg.split("=", 1)[1] for arg in args
            if arg.startswith(("--registry=", "--@"))}
args = [arg for arg in args if not arg.startswith(("--registry=", "--@"))]
if tool == "npm" and state.get("enforced_registry"):
    local_config = dict(line.split("=", 1)
                        for line in state_path.with_name(".npmrc").read_text().splitlines())
    expected = state["enforced_registry"]
    for key in ["registry", *(f"@{scope}:registry" for scope in state["scopes"])]:
        default = os.environ.get(f"npm_config_{key}", local_config[key]) if args[0] == "trust" else local_config[key]
        assert registry.get("--" + key, default) == expected


def save():
    state_path.write_text(json.dumps(state))


def fail(code):
    print(json.dumps({"error": {"code": code}}))
    raise SystemExit(1)


def challenge():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        fail("EOTP")
    print("Authenticate your account at:", flush=True)
    print("https://www.npmjs.com/auth/otp/test-challenge", flush=True)


TAG_RULESET = {"id": 1, "target": "tag", "source_type": "Repository", "enforcement": "active",
               "conditions": {"ref_name": {"include": ["~ALL"], "exclude": []}},
               "rules": [{"type": "creation"}]}


if tool == "gh":
    if "/rulesets" in args[1]:
        assert "--method" not in args
        if state.get("deny_rulesets"):
            print("gh: Forbidden (HTTP 403)", file=sys.stderr)
            raise SystemExit(1)
        rulesets = state.get("rulesets", [TAG_RULESET])
        if "?" in args[1]:
            assert args[1].endswith("/rulesets?targets=tag&includes_parents=true")
            summary = ("id", "target", "source_type", "enforcement")
            print(json.dumps([[{key: rule[key] for key in summary if key in rule} for rule in rulesets]]))
        else:
            print(json.dumps(next(rule for rule in rulesets if str(rule["id"]) == args[1].rsplit("/", 1)[1])))
    elif args[1].endswith("/deployment-branch-policies"):
        if "--method" in args:
            if state.get("deny_policy"):
                print("gh: Forbidden (HTTP 403)", file=sys.stderr)
                raise SystemExit(1)
            assert args[args.index("--method") + 1] == "POST"
            rule = dict(arg.split("=", 1) for arg in args if "=" in arg)
            state.setdefault("policies", []).append(rule)
            save()
        else:
            print(json.dumps({"branch_policies": state.get("policies", [{"name": "v*", "type": "tag"}, {"name": "main", "type": "branch"}])}))
    elif "--method" in args:
        if state.get("deny_environment"):
            print("gh: Forbidden (HTTP 403)", file=sys.stderr)
            raise SystemExit(1)
        assert {"deployment_branch_policy[protected_branches]=false",
                "deployment_branch_policy[custom_branch_policies]=true"} <= set(args)
        state["environment"] = True
        state["policies"] = []
        save()
    elif not state.get("environment"):
        print("gh: Not Found (HTTP 404)", file=sys.stderr)
        raise SystemExit(1)
    else:
        print(json.dumps({"deployment_branch_policy": {"custom_branch_policies": True,
                                                       "protected_branches": False}}))
elif args[:1] == ["whoami"]:
    if state.get("logged_out"):
        fail("ENEEDAUTH")
elif args[:1] == ["view"]:
    name, _, selector = args[1][1:].partition("@")
    name = "@" + name
    if name not in state["packages"]:
        fail("E404")
    if selector == "reserved":
        marker = state.get("oidc", {}).get(name)
        if not marker:
            fail("E404")
        print(json.dumps(marker))
    elif selector == ">=0.0.0":
        assert args[2:4] == ["version", "dist"]
        print(json.dumps(state.get("versions", {}).get(name, ["0.0.0"])))
    elif "time" in args:
        when = state.get("published", {}).get(name)
        if selector == "0.0.0" and not when:
            fail("E404")
        time = {"0.0.0": when} if when else {}
        deprecated = state.get("deprecated", {}).get(name)
        if deprecated is None:
            print(json.dumps([time] if state.get("collapse_metadata") else time))
        else:
            print(json.dumps({"time": time, **({"deprecated": deprecated} if deprecated else {})}))
    elif "deprecated" in args:
        message = state.get("deprecated", {}).get(name)
        print(json.dumps([message] if state.get("collapse_metadata") else message))
    else:
        version = state.get("latest", {}).get(name, "1.0.0")
        print(json.dumps(version))
elif args[:2] == ["dist-tag", "ls"]:
    name = args[2]
    tag = state.get("published_tags", {}).get(name, "latest")
    print(f"{tag}: 0.0.0")
elif args[:2] == ["trust", "list"]:
    if state.get("trust_notices") and "--no-json" in args:
        print('npm warn Unknown user config "always-auth".', file=sys.stderr, flush=True)
        print("npm notice New major version available", flush=True)
    if state.get("trust_2fa"):
        challenge()
        if state.get("trust_timeout"):
            print("\x1b[1mnpm\x1b[22m \x1b[31merror\x1b[39m code E404 -/v1/done/private")
            print("\x1b[1mnpm\x1b[22m \x1b[31merror\x1b[39m code EOTP npm_private otp 123456")
            raise SystemExit(1)
    entries = state["packages"][args[2]]
    if state.get("trust_spinner"):
        sleep(0.1)
        if "--no-progress" not in args:
            print("⠙\x1b[1G\x1b[0K", file=sys.stderr, end="", flush=True)
    if state.get("trust_controls"):
        print("\x1b[1G\r⠙\x1b[1G\x1b[0K", file=sys.stderr, end="", flush=True)
    if "--no-json" in args or state.get("text_only"):
        if not entries:
            print(f"No trust configurations found for package ({args[2]})")
        for entry in entries:
            keys = ("type", "id", "file", "repository", "environment", "permissions")
            if state.get("trust_reordered"):
                keys = ("type", "id", "repository", "file", "environment", "permissions")
            for key in keys:
                if key not in entry:
                    continue
                value = entry[key]
                if key == "permissions":
                    value = ", ".join({"createPackage": "publish",
                                       "createStagedPackage": "stage publish"}.get(p, p) for p in value)
                if "--color=always" in args:
                    if key not in ("type", "id"):
                        key = f"\x1b[0m{key}\x1b[0m"
                    value = "\n".join(f"\x1b[32m{part}\x1b[39m" for part in value.split("\n"))
                print(f"{key}: {value}")
            print()
    else:
        for entry in entries:
            print(json.dumps(entry, indent=2))
elif args[:1] == ["publish"]:
    assert sys.stdin.isatty() and sys.stdout.isatty()
    assert {"--access", "public", "--ignore-scripts", "--tag=latest"} <= set(args)
    directory = Path(args[1])
    assert directory.is_absolute() and directory != Path.cwd()
    package = json.loads((directory / "package.json").read_text())
    name = package["name"]
    if name in state["packages"]:
        fail("EPUBLISHCONFLICT")
    if state.get("approval_timeout"):
        print("npm error code EOTP123456", file=sys.stderr)
        print("npm error code E404 https://registry.example/-/v1/done/private", file=sys.stderr)
        print("npm error code EOTP npm_private Bearer hidden otp 12345678", file=sys.stderr)
        print("npm error http://example.test/login", file=sys.stderr)
        raise SystemExit(1)
    if state.get("two_factor") and not state["packages"]:
        challenge()
    if state.get("otp"):
        print("Enter OTP:", flush=True)
        sys.stdin.read(1)
        raise AssertionError("non-interactive OTP must stop")
    assert set(p.name for p in directory.iterdir()) == {"package.json", "README.md"}
    readme = (directory / "README.md").read_text()
    assert "reserved" in readme
    assert "https://github.com/swarm-ax/agent-orchestration/releases" in readme
    state.setdefault("published", {})[name] = datetime.now(timezone.utc).isoformat()
    state.setdefault("published_tags", {})[name] = "latest"
    if state["published_tags"][name] == "latest":
        state.setdefault("latest", {})[name] = "0.0.0"
    state["reservations"][name] = package
    state["packages"][name] = []
    save()
elif args[:1] == ["deprecate"]:
    name, version = args[1].rsplit("@", 1)
    assert version == "0.0.0" and args[2] == "reserved; not yet released"
    assert name in state["published"] and name not in state.get("deprecated", {})
    if state.get("silent_failure") or "--no-dry-run" not in args:
        raise SystemExit(0)
    if state.pop("deprecate_fail_once", False):
        save()
        fail("E503")
    state.setdefault("deprecated", {})[name] = args[2]
    save()
elif args[:2] == ["trust", "revoke"]:
    identifier = args[args.index("--id") + 1]
    entries = state["packages"][args[2]]
    assert any(entry.get("id") == identifier for entry in entries)
    state["packages"][args[2]] = [entry for entry in entries if entry.get("id") != identifier]
    save()
elif args[:2] == ["trust", "github"]:
    assert "--allow-publish" in args and "--yes" in args
    state["packages"][args[2]].append({
        "type": "github", "id": "test-id", "permissions": ["createPackage"],
        "repository": args[args.index("--repo") + 1],
        "file": args[args.index("--file") + 1],
        "environment": args[args.index("--env") + 1],
    })
    save()
else:
    raise AssertionError(args)
