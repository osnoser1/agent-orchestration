"""Review identity and reporting."""

import json
import shlex
import re

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

_spec = spec_from_file_location("orch_review_policy", Path(__file__).with_name("orch_review_policy.py"))
_policy = module_from_spec(_spec)
_spec.loader.exec_module(_policy)
_review_outcome = _policy._review_outcome
REVIEW_FINDING_CLASSES = _policy.REVIEW_FINDING_CLASSES


def _review_relation(author_family, reviewer_family):
    return "same-family" if author_family == reviewer_family else "cross-family"



def _review_model(core, catalog, flag, value, selection=None):
    model_name = selection[1] if selection else value
    if model_name and (model := core.resolve_implementer(catalog, model_name)):
        return model
    rejected = repr(value) if value is not None else "missing"
    suggestion = core._sibling_module("orch_assets").suggest_review_model(catalog, model_name or "")
    if suggestion:
        replacement = f"{selection[0]}:{suggestion}@{selection[2]}" if selection else suggestion
        raise ValueError(f"--{flag} {rejected}: unresolved model; replace with "
                         f"--{flag} {shlex.quote(replacement)} and rerun review-round")
    raise ValueError(f"--{flag} {rejected}: model required; copy the catalog model ID from the dispatch "
                     f"receipt into --{flag} and rerun review-round")

def _review_identity(core, a, assets_path):
    identity = (a.reviewer, a.implementer, a.report, a.head if a.base is None else None)
    if all(value is None for value in identity):
        return {}, None
    head = core._sibling_module("orch_review_inputs").review_head(core, a.head)
    selection = core._parse_pme(a.reviewer, allow_slash=True)
    if not selection:
        rejected = repr(a.reviewer) if a.reviewer is not None else "missing"
        raise ValueError(f"--reviewer {rejected}: pass --reviewer P:M@E from the dispatch receipt and rerun review-round")
    load_catalog = core._range_diff_catalog if a.rebase_from is not None else core.load_catalog_with_local
    catalog = load_catalog(core._opt_str(a, "catalog") or core.DEF_CATALOG, assets_path)
    reviewed = _review_model(core, catalog, "reviewer", a.reviewer, selection)
    implemented = _review_model(core, catalog, "implementer", a.implementer)
    for model in (implemented, reviewed):
        if not core.review_family(model):
            raise ValueError(f"set a non-empty family for {model['id']} in the catalog and rerun review-round")
    if not _policy.independent(implemented, reviewed):
        raise ValueError("run select --role reviewer with a different model and rerun review-round")
    if a.report and not _review_report(a.report):
        raise ValueError("pass the reviewer's report link with --report URL")
    if a.report:
        authority_and_path = a.report.split("://", 1)[1].split("#", 1)[0]
        authority = re.split(r"[/?]", authority_and_path, maxsplit=1)[0]
        if "@" in authority or "?" in authority_and_path:
            raise ValueError("remove credentials or query string from --report URL")
    return {"head": head, "provider": selection[0], "model": reviewed["id"], "effort": selection[2],
            "implementer": implemented["id"], "family": core.review_family(reviewed), "author_family": core.review_family(implemented),
            "relation": _review_relation(core.review_family(implemented), core.review_family(reviewed)),
            **({"report": a.report} if a.report else {})}, catalog

def _review_report(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-z][a-z0-9+.-]*://\S+", value))


def _print_review_range(recorded):
    if recorded.get("base"):
        delta = recorded.get("delta_from")
        dirty = ", candidate tree" if recorded.get("candidate_sha256") else ", dirty tree" if recorded.get("dirty") else ""
        if recorded.get("scope") in ("range-diff", "merge-resolution"):
            print(f"evidence: {recorded['old_base']}..{recorded['old_head']} -> "
                  f"{recorded['base']}..{recorded['head']} ({recorded['scope']})")
        else:
            print(f"evidence: {delta or recorded['base']}..{recorded['head']} ({'delta' if delta else 'full'}{dirty})")

LAST_FIX_ROUND = "last fix round before the cap: fix only the blocking findings and defer new design rows"


def _redesign_action(core, a, recorded, ref):
    args = ["--role", "reviewer", "--ref", ref, "--repo", recorded["repo"]]
    if a.repo_dir is not None:
        args.extend(("--repo-dir", a.repo_dir))
    select = core._orch_command(a, "select", *args, preserve=("assets", "catalog", "ledger"))
    return (
        "stop-and-redesign; start no fix round; run one final review of the full range, blocking only for "
        "regression vs base, security, data loss, false pass or hang, with "
        f'{select} --implementer "$IMPLEMENTER" --available "$AVAILABLE_MODELS" '
        '--complexity "$TASK_COMPLEXITY" --risk "$REVIEW_RISK"; '
        f"if it is clean, record it with review-round --resolves {recorded['run_id']} and run land-check; "
        "if it finds anything, close or park the PR, keep the base behavior, "
        "and file a redesign issue with the round evidence")


def _report_review_round(core, a, self_limit, ref, n, recorded, options, gate, row, total, rung, threshold, retry, ci):
    if a.self_review:
        print(f"self-review: {n}/{self_limit} for {ref}")
        description = "cross-family review" if core._review_discovery(a) is None else "independent review"
        core._action(f"stop self-review; request the {description}" if n >= self_limit
                else f"continue self-review if needed or request the {description}")
        return 0
    print(f"round: {n}/{options['max_rounds']} for {ref}")
    if recorded.get("family") and recorded.get("base"):
        if core._review_discovery(a) is None:
            print(f"review families: {recorded['author_family']} -> {recorded['family']}; run {a.run_id}")
        else:
            relation = _review_relation(recorded["author_family"], recorded["family"])
            print(f"review relation: {relation}; run {a.run_id}")
    _print_review_range(recorded)
    if resolved := recorded.get("resolves"):
        print("resolved findings: " + ", ".join(resolved))
    forge_state = core._opt_str(a, "forge_state")
    ci_lines, failed_checks, ci_fixes = ci
    for line in ci_lines:
        print(line)
    ci_action = ci_retry = None
    warn_ci = (recorded.get("result") == "clean" and failed_checks
               and core._preference(gate.assets, "review.warn_red_ci_on_clean", True) is not False)
    if warn_ci:
        failures = ", ".join(failed_checks)
        print(f"advisory: clean review at {recorded['head']} has failed checks: {failures}")
        command = retry(recorded, (), fix=True) + " --forge-state " + shlex.quote(forge_state)
        ci_retry = f"rerun {failures} on {recorded['head']}"
        ci_action = (f"{ci_retry}, or fix the failures, review the delta, "
                     f"refresh the forge state for the fixed head, and record the new review with {command}")
    outcome = _review_outcome(core, recorded, n, options)

    def escalation(action):
        if outcome != "clean" and (outcome == "redesign" or total >= threshold):
            quoted_rung = shlex.quote(rung) if not rung.startswith("<") else rung
            cause = f"findings --findings {total}" if total >= threshold else "rework"
            action += (f"; run orch.py escalate --role implementer --ref {shlex.quote(ref)} "
                       f"--current {quoted_rung} --cause {cause} "
                       "--available <provider:model,...> --complexity <complexity> --risk <risk>")
        return action

    def with_ci_fixes(action):
        steps = (action, *ci_fixes) if outcome == "redesign" else (*ci_fixes, action)
        return "; ".join(steps)

    gate.inputs = {"review": row, "options": options, "round": n}
    if recorded.get("candidate_sha256") and outcome == "clean":
        candidate = core._sibling_module("orch_review_candidate")
        gate.hold("dirty-range", candidate.commit_action(core, a, a.repo_dir or ".", recorded))
        return 0
    if n >= options["max_rounds"] and (ci_action or recorded.get("dirty") or outcome not in ("clean", "nonblocking")):
        cap = core._sibling_module("orch_review_cap")
        gate.hold("ci-failed" if ci_action else ("dirty-range" if recorded.get("dirty") else outcome))
        action = cap.cap_action(core, a, ref, recorded["repo"], options, a.repo_dir)
        core._action(f"{ci_retry}; if they still fail, {action}" if ci_retry else action)
        return 0
    if recorded.get("dirty") and outcome in ("clean", "nonblocking"):
        action = "review the committed range from a clean tree before landing"
        action = f"{action}; {ci_action}" if ci_action else escalation(action)
        gate.hold("dirty-range", with_ci_fixes(action))
        return 0
    if outcome == "nonblocking":
        gate.passed(manual="override" if recorded["finding_classes"].get("accepted-risk")
                    and "accepted-risk" in options["after_cap_nonblocking"] else None)
        counts = recorded["finding_classes"]
        accepted = counts.get("accepted-risk", 0) if "accepted-risk" in options["after_cap_nonblocking"] else 0
        issues = sum(counts.values()) - accepted
        args = ["--ref", ref, "--repo-name", recorded["repo"]]
        if a.repo_dir is not None:
            args.extend(("--repo", a.repo_dir))
        if recorded.get("base"):
            args.extend(("--base", recorded["base"], "--head", recorded["head"]))
        command = core._orch_command(a, "land-check", *args, preserve=("assets", "catalog", "ledger"))
        action = (_policy.followup_disposition(issues, accepted, options) + " "
                  f'in the PR body for {ref}, then run {command} --risk "$REVIEW_RISK"')
        core._action(with_ci_fixes(action))
        return 0
    actions = {
        "clean": "review complete",
        "classify": "classify remaining findings and rerun review-round with --finding-class and the same --run-id",
        "continue": "fix the findings and re-review the delta" + (
            f"; {LAST_FIX_ROUND}" if n == options["max_rounds"] - 1 else ""),
    }
    if outcome == "redesign":
        actions[outcome] = _redesign_action(core, a, recorded, ref)
    if outcome == "clean":
        gate.passed()
    else:
        gate.hold(outcome)
    core._action(with_ci_fixes(ci_action or escalation(actions[outcome])))
    return 0


def _review_pointer(value):
    return isinstance(value, str) and bool(re.fullmatch(
        r"(?:[A-Za-z0-9][A-Za-z0-9._:-]*|https?://[^\s/@?#]+(?:/[^\s?#]*)?)", value))

def _receipt_family(core, catalog, row):
    name = row.get("model")
    model = core.resolve_implementer(catalog, name) if isinstance(name, str) else None
    if (model and core.review_family(model) == row.get("family") and isinstance(row.get("provider"), str)
            and core.POOL_ID.fullmatch(row["provider"]) and isinstance(row.get("effort"), str)
            and core._parse_pme(f"{row['provider']}:{name}@{row['effort']}")):
        return core.review_family(model)
    return None

def _review_finding_counts(values):
    counts = {}
    message = "pass --finding-class CLASS or CLASS=COUNT (" + ", ".join(REVIEW_FINDING_CLASSES) + ")"
    for value in values:
        kind, sep, count = value.partition("=")
        try:
            n = int(count) if sep else 1
        except ValueError:
            raise ValueError(message) from None
        if kind not in REVIEW_FINDING_CLASSES or n < 1:
            raise ValueError(message)
        counts[kind] = counts.get(kind, 0) + n
    return counts

def _passed_github_checks(core, item, head):
    checks, unavailable = core._sibling_module("orch_landing").github_check_evidence(item, head)
    return [check["name"] for check in checks if check["status"] == "passed"], unavailable

def _review_brief(core, a, assets, policy, head, diff):
    if diff:
        head = a.head.lower()
    if not head:
        retry = core._orch_command(a, "review-round", "--brief", "--ref", a.ref,
                                   preserve=("repo", "repo_dir", "assets"))
        raise ValueError(f"review head {a.head or 'HEAD'!r} is unavailable; run {retry}" + ' --head "$REVIEW_HEAD"')
    project = core._map(policy.get("Review-options"))
    rerun = core._process_option(project, "reviewer_runs_ci_suites",
                                 core._preference(assets, "review.reviewer_runs_ci_suites"), False, core._BOOL)
    print(f"review head: {head}")
    print(f"reviewer_runs_ci_suites: {str(rerun).lower()}")
    print("report format: VERDICT: clean|findings|regression|design-gap; "
          "FINDINGS: CLASS=COUNT ... (required for findings; clean permits follow-up and accepted-risk)")
    if diff:
        print(f"candidate review: {diff}")
        core._action("include the full candidate diff and run the suites in VERIFICATION before committing")
        return 0
    item = core.ForgeItem.parse(a.ref)
    checks, unavailable = (_passed_github_checks(core, item, head)
                          if item and item.repo.startswith("github.com/") and item.item_id.isdecimal()
                          else ([], f"non-GitHub PR ref {core._shown(a.ref, 120)}"))
    if unavailable:
        print(f"advisory: CI read unavailable ({unavailable})")
        core._action("have the reviewer run the suites in VERIFICATION; include the reviewed head in the brief")
    else:
        print("passed CI checks: " + json.dumps(checks))
        core._action("include the reviewed head, passed CI checks, and the suite setting in the reviewer brief")
    return 0

def _pr_text_review(core, incompatible):
    if any(incompatible):
        core._action("use --text-only by itself or record a review run with its result and evidence")
        return 1
    core._action("diff-check the text and record the result in the PR")
    return 0

def _review_effective(core, attempt, catalog):
    select, complete = attempt.get("select"), attempt.get("complete") or {}
    if not select:
        return None
    value = core._parse_pme(complete.get("effective") or select.get("effective"), allow_slash=True)
    if value and (model := core.resolve_implementer(catalog, value[1])):
        return value[0], model
    return None
