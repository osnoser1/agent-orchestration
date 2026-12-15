"""Wire the TypeScript receipt engine into handback and digest."""

import base64
import json
import os
import subprocess
import sys
from pathlib import Path


def _invoke(core, request):
    root = Path(__file__).resolve().parents[3] / "engine"
    if core._check_module.source_available() and (root / "src/receipt.ts").is_file():
        entry = [root / "node_modules/.bin/node", root / "src/cli.ts"]
    elif native := core._sibling_module("orch_native_entry").trusted_native_entry():
        entry = [native]
    else:
        return None
    env = {**os.environ, "AO_INTERNAL_STREAM": "receipt"}
    env.pop("NODE_OPTIONS", None)
    try:
        child = subprocess.run(entry, env=env, input=json.dumps(request), encoding="utf-8",
                               capture_output=True, timeout=15)
        result = json.loads(child.stdout)
    except (OSError, subprocess.TimeoutExpired):
        return {"failure": True}
    except ValueError:
        return None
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


def intake(core, a, raw, declared, root, expected, repo, ref, path, assets, *, validate):
    request = _base_request(core, path, assets)
    request.update(mode="intake", raw=base64.b64encode(raw).decode("ascii"), declared=declared,
                   checkout=str(root), expectedRepo=expected, expectPr=a.expect_pr, designBlock=a.design_block)
    if a.receipt:
        try:
            request["sidecar"] = base64.b64encode(Path(a.receipt).expanduser().read_bytes()).decode("ascii")
        except OSError:
            core._action("supply a readable JSON file with --receipt and rerun handback")
            return 1, None
    result = _invoke(core, request)
    if result is None:
        print("note: receipt engine unavailable; use a prepared checkout or matching orch-native to verify the receipt")
        return None, None
    if "check" not in result:
        core._action("restore the receipt engine and write access to the private receipt directory, then rerun handback")
        return 1, None
    check = result["check"]
    if check == "missing":
        print("receipt action: ask the child for its orch-receipt block and rerun handback with the report")
        return None, None

    if not validate():
        core._action("correct the handback flags and rerun handback")
        return 1, None
    entry = {key: result[key] for key in ("pointer", "sidecar", "check", "status", "pr", "head") if key in result}
    entry.setdefault("sidecar", None)
    entry.update(event="handback-receipt", ts=core.get_now(a.now).isoformat(), repo=repo,
                 ref=ref, run_id=a.run_id)
    try:
        core._ledger._append_ledger(path, entry, ("event", "repo", "ref", "run_id", "pointer", "sidecar", "check"))
    except OSError:
        core._action("restore write access to --ledger and rerun handback")
        return 1, None
    actions = {
        "invalid": "ask the child to correct its orch-receipt fields and rerun handback",
        "wrong-repo": "correct the receipt PR or set --repo to its qualified repository and rerun handback",
        "head-mismatch": "ask the child for a receipt matching the current PR or checkout head, then rerun handback",
        "unavailable": "restore forge access or select the worker checkout with --repo-dir, then rerun handback",
    }
    if check in actions:
        _emit(core, result, actions[check])
        return 1, None
    status = result["status"].lower()
    verification = ("head matches " + check if check != "no-head" else "receipt declares no commit to verify")
    if status == "done":
        _emit(core, result, "review the result (" + verification + ")")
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
    request.update({key: selected[key] for key in ("pointer", "sidecar", "check") if selected.get(key) is not None})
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
