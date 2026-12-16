"""Fake npm and gh. All effects stay in the test's temporary HOME."""

import json
import os
from pathlib import Path
import sys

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


def save():
    state_path.write_text(json.dumps(state))


def fail(code):
    print(json.dumps({"error": {"code": code}}))
    raise SystemExit(1)


if tool == "gh":
    if "--method" in args:
        if state.get("deny_environment"):
            print("gh: Forbidden (HTTP 403)", file=sys.stderr)
            raise SystemExit(1)
        state["environment"] = True
        save()
    elif not state.get("environment"):
        print("gh: Not Found (HTTP 404)", file=sys.stderr)
        raise SystemExit(1)
elif args[:1] == ["whoami"]:
    if state.get("logged_out"):
        fail("ENEEDAUTH")
elif args[:1] == ["view"]:
    if args[1] not in state["packages"]:
        fail("E404")
    if args[1] not in state.get("reservations", {}):
        print('"1.0.0"')
elif args[:2] == ["dist-tag", "ls"]:
    print("reserved: 0.0.0")
elif args[:2] == ["trust", "list"]:
    for entry in state["packages"][args[2]]:
        print(json.dumps(entry, indent=2))
elif args[:1] == ["publish"]:
    assert sys.stdin.isatty() and sys.stdout.isatty()
    assert {"--access", "public", "--ignore-scripts", "--tag", "reserved"} <= set(args)
    directory = Path.cwd()
    package = json.loads((directory / "package.json").read_text())
    name = package["name"]
    if name in state["packages"]:
        fail("EPUBLISHCONFLICT")
    if state.get("two_factor") and not state["packages"]:
        print("Authenticate your account at:", flush=True)
        print("https://www.npmjs.com/auth/otp/test-challenge", flush=True)
    assert "reserved" in (directory / "README.md").read_text()
    state["reservations"][name] = package
    state["packages"][name] = []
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
