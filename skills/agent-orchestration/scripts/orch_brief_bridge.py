"""Adapt launch inputs for the TypeScript brief compiler."""

import argparse
import hashlib
import json
from pathlib import Path
import shlex
import subprocess
import sys


def brief_engine(core):
    root = Path(__file__).resolve().parents[3] / "engine"
    if core._check_module.source_available() and (root / "src/brief.ts").is_file():
        return [root / "node_modules/.bin/node", root / "src/cli.ts"]
    if native := core._sibling_module("orch_native_entry").trusted_native_entry():
        return [native]
    raise ValueError("use a hand-written brief (set brief in SPEC) with references/brief-template.md, "
                     "or use a prepared checkout or install the matching orch-native beside orch.py")


def _engine(entry, request):
    fix = "restore the matching brief engine and rerun launch"
    try:
        child = subprocess.run(entry, env={"AO_INTERNAL_STREAM": "brief"}, input=json.dumps({key: value for key, value in request.items() if value is not None}),
                               encoding="utf-8", capture_output=True, timeout=15)
        result = json.loads(child.stdout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(fix) from exc
    except ValueError:
        result = None
    if child.stderr:
        print(child.stderr.rstrip(), file=sys.stderr)
    if child.returncode or not isinstance(result, dict):
        raise ValueError(fix)
    if isinstance(error := result.get("error"), str) and error:
        raise ValueError(error)
    if request["mode"] == "check":
        missing = result.get("missing")
        valid = isinstance(missing, list) and all(isinstance(field, str) for field in missing)
    else:
        brief, digest = result.get("brief"), result.get("brief_sha")
        valid = isinstance(brief, str) and bool(brief.strip()) and digest == hashlib.sha256(brief.encode()).hexdigest()
    if not valid:
        raise ValueError(fix)
    return result


def check_brief_file(core, a):
    path = Path(a.check_brief).expanduser()
    try:
        if a.spec or a.print_brief:
            raise ValueError("run launch --check-brief FILE [--brief-role ROLE] by itself")
        result = _engine(brief_engine(core), {"mode": "check", "text": path.read_text(encoding="utf-8"), "role": a.brief_role})
    except (OSError, UnicodeError, ValueError) as exc:
        core._action("restore read access to the brief and rerun launch --check-brief" if isinstance(exc, OSError) else str(exc))
        return 1
    for field in result["missing"]:
        print(f"error: missing or empty {field}")
    if result["missing"]:
        command = shlex.join(["orch.py", "launch", "--check-brief", str(path),
                              *(("--brief-role", a.brief_role) if a.brief_role else ())])
        core._action(f"add these non-empty FIELD: blocks and run {command}")
        return 1
    print("ok: brief fields present")
    return 0


def _review(core, a, gate, root, repo, ref, policy):
    rounds = core._sibling_module("orch_review_rounds")
    head = rounds._review_commit(core, root, a.head or "HEAD")
    if not head:
        raise ValueError("pass --head with a full review commit SHA available in the target checkout")
    entries = rounds._review_rows(core, gate.path, repo, core._review_checkout_ref(root, ref),
                                  aliases=core._repo_aliases(gate.assets), strict=True, validate=True)
    options = rounds._review_options(core, gate.assets, policy)
    scope = core._map(policy.get("Review-options"))
    rerun = core._process_option(scope, "reviewer_runs_ci_suites",
                                 core._preference(gate.assets, "review.reviewer_runs_ci_suites"), False, core._BOOL)
    command = shlex.join(["orch.py", "review-round", "--brief", "--ref", ref, "--repo-dir", ".", "--head", head])
    item = core.ForgeItem.parse(ref)
    checks, unavailable = rounds._passed_github_checks(core, item, head) if (
        item and item.repo.startswith("github.com/") and item.item_id.isdecimal()
        and core._checkout_has_forge_repo(root, item.repo)
    ) else ([], None)
    if unavailable and unavailable.startswith("stale head "):
        print(f"warning: reviewed head differs from the forge PR head ({unavailable}); fetch the intended head and rerun launch with --head SHA")
    return {"head": head, "checks": checks, "rerun": rerun, "command": command,
            "blocking": options["after_cap_blocking"], "rounds": [
                {"base": row["base"], "head": row["head"],
                 "result": row.get("result") if row.get("result") in rounds.REVIEW_RESULTS else None,
                 "finding_classes": row["finding_classes"] if rounds._valid_finding_classes(core, row.get("finding_classes")) else {}}
                for row in entries if row.get("base")
            ]}


def brief_paths(core, paths):
    paths = [path.replace("\\", "/").removeprefix("./") for path in paths]
    for path in paths:
        reason = core._policy_parser_module._path_glob_error(path)
        if reason or not path.isprintable() or path.startswith(("/", "~")) or ".." in path.split("/") or ":" in path:
            raise ValueError(f"replace the --paths entry {path!r} with a normalized repo-relative glob"
                             + (f" ({reason})" if reason else ""))
    return paths


def compile_payload(core, a, gate, policy, parsed, root, ref, selection, header):
    if not ref.strip() or not ref.isprintable():
        raise ValueError("pass a non-empty single-line item label with --ref")
    aliases = core._repo_aliases(gate.assets)
    repo = core._log_repo(None, aliases, root)
    if not repo:
        raise ValueError("set Repo-name in repository policy before compiling a dispatch brief")
    role = parsed["role"]
    _, loaded = core._policy_module._selected_repo_policy(core, root, check_fs=False)
    if {"Publish-mode", "Review-options"}.intersection(loaded["invalid_fields"]):
        raise ValueError("repair publication or review settings with orch.py policy --check")
    acks = core._preference(gate.assets, "report_acks", False)
    skill = Path(__file__).resolve().parents[1]
    wait_table = skill / "references/harnesses.md"
    review = _review(core, a, gate, root, repo, ref, policy) if role == "reviewer" else None
    data = _engine(a.brief_engine, {
        "mode": "compile", "text": parsed["brief_text"], "role": role, "header": header,
        "harness": a.harness, "textPayload": a.harness not in ("t3", "codex"), "parent": a.parent,
        "waitTable": wait_table.read_text(encoding="utf-8"), "selection": selection,
        "acks": policy.get("Report-acks", acks is True), "ref": shlex.quote(ref), "paths": core._opt_list(a, "paths"),
        "docs": a.doc_review, "phase": a.phase, "reviewRequired": a.review_required != "no",
        "selfReview": core._worker_self_review(core._map(gate.assets), policy),
        "policy": {key: policy[key] for key in ("Implement", "Review", "PR", "Land", "Evidence", "Checkpoints", "Verification") if key in policy},
        "publishMode": policy.get("Publish-mode"), "review": review,
    })
    return data, repo


def record_brief_selection(core, a, gate, meta, repo, ref, role, complexity, risk, rubric, offer):
    receipts = core._sibling_module("orch_selection_receipts")
    run_id, _ = receipts.selection_inputs(core, argparse.Namespace(run_id=a.run_id or "auto"), gate.path)
    scope = argparse.Namespace(ref=ref, role=role, complexity=complexity, risk=risk)
    result = {"candidate": offer.candidate, "provisional": bool(offer.reviewer_pick and offer.reviewer_pick[2])}
    row = receipts.receipt_row(core, scope, gate.assets, gate.now, repo, result, run_id, rubric)
    row.update(brief_sha=meta["brief_sha"], paths=core._opt_list(a, "paths"))
    receipts.append(core, gate.path, row)
    return run_id
