"""Classify implementer reports and resolve the receipts needed to log them."""

import re
from pathlib import Path

_STATUS = re.compile(r"STATUS: (DONE|BLOCKED|INCOMPLETE)(?:\s+(.+))?")
_DELIVERY = re.compile(
    r"https?://[^\s<>]+/(?:pull|pulls|merge_requests|pull-requests|pullrequest)/[0-9]+\b"
    r"|\b(?:commit|sha)[:\s]+`?[0-9a-f]{7,64}\b"
    r"|\b(?:[0-9a-f]{40}|[0-9a-f]{64}|(?=[0-9a-f]*[0-9])[0-9a-f]{7,39})\b",
    re.IGNORECASE,
)


def classify(report, expect_pr):
    lines = report.splitlines()
    if lines and (status := _STATUS.fullmatch(lines[0].strip())):
        return status[1].lower()
    if lines and re.match(r"STATUS: ESCALATE(?:\s|$)", lines[0].strip()):
        return "unknown"
    if expect_pr and not _DELIVERY.search(report):
        return "incomplete"
    return "unknown"


def _run_id(core, value):
    return value if isinstance(value, str) and core.RUN_ID.fullmatch(value) else None


def _rung(core, row):
    effective = row.get("effective")
    if not effective and row.get("event") == "select":
        fields = [row.get(key) for key in ("provider", "model", "effort")]
        if all(isinstance(field, str) and field for field in fields):
            effective = "{}:{}@{}".format(*fields)
    return effective if core._parse_pme(effective, allow_slash=True) else None


def resolve(core, a, path, repo, aliases, root):
    """Infer missing fields from one active receipt in the relevant repository."""
    raw_ref = core._opt_str(a, "ref")
    ref = core._review_checkout_ref(root, raw_ref) if raw_ref else None
    raw_run = core._opt_str(a, "run_id")
    run = _run_id(core, raw_run)
    raw_effective = core._opt_str(a, "effective")
    effective = raw_effective if core._parse_pme(raw_effective, allow_slash=True) else None
    active, matching_run = {}, {}
    recent = {}
    catalog = None
    for _, row in core._ledger_entries(path):
        item = row.get("ref")
        if (not isinstance(item, str) or not item or (ref and item not in (ref, raw_ref.strip()))
                or not repo or core._alias_repo(row.get("repo"), aliases) != repo):
            continue
        row_run = _run_id(core, row.get("run_id"))
        event = row.get("event")
        if event == "dispatch-check" and row.get("result") == "ok":
            # A verified dispatch can bind an existing selection of the same rung to a turn.
            selection = active.get((item, None), {})
            if not (row_run and selection and _rung(core, row)):
                continue
            if catalog is None:
                catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG,
                                                       core._opt_str(a, "assets") or core.def_assets())
            selected = core._canon_pme(_rung(core, selection), catalog)
            observed = core._canon_pme(_rung(core, row), catalog)
            if selected != observed:
                continue
        elif core._entry_role(row) != "implementer":
            continue

        if event == "complete":
            if row_run:
                active.pop((item, row_run), None)
                if row.get("outcome") == "incomplete":
                    recent[(item, _rung(core, row))] = row
                    if row_run == run:
                        matching_run[(item, row_run)] = {**matching_run.get((item, row_run), {}), **row}
                else:
                    matching_run.pop((item, row_run), None)
            else:
                active = {key: value for key, value in active.items() if key[0] != item}
                matching_run = {key: value for key, value in matching_run.items() if key[0] != item}
        elif event == "select" or (event in ("dispatch", "dispatch-check") and row_run):
            key = item, row_run
            if event != "select":
                # A dispatch can supply the run ID for its active selection.
                selection = active.pop((item, None), {})
            else:
                selection = {}
            active[key] = {**selection, **active.get(key, {}), **row}
            if selection and not row.get("effective"):
                active[key]["effective"] = _rung(core, selection)
            if row_run and row_run == run:
                matching_run[key] = active[key]

    candidates = matching_run if run and matching_run else {
        key: row for key, row in active.items() if not run or key[1] is None
    }
    receipt = {}
    if len(candidates) == 1:
        (item, row_run), receipt = next(iter(candidates.items()))
        ref = ref or item
        run = run if raw_run is not None else row_run
        effective = effective if raw_effective is not None else _rung(core, receipt)
    return ref or None, run, effective, receipt or recent.get((ref, effective), {})


def log_command(core, a, repo, ref, run, effective):
    return core._orch_command(
        a, "log", "--event", "complete", "--role", "implementer", "--outcome", "incomplete",
        "--ref", ref or "<item-ref>", "--run-id", run or "<run-id>", "--effective", effective or "<provider:model@effort>",
        "--repo", repo or "<repo>", preserve=("assets", "catalog", "ledger", "repo_dir", "now"),
    )


def _escalation_command(core, a, repo, ref, effective, receipt):
    return core._orch_command(
        a, "escalate", "--role", "implementer", "--ref", ref, "--current", effective, "--cause", "status",
        "--repo-name", repo, "--complexity", receipt.get("complexity") or "<complexity>",
        "--risk", receipt.get("risk") or "<risk>", "--available", a.candidates or "<provider:model,...>",
        preserve=("assets", "catalog", "ledger", "now"),
    )


def _question(report):
    for line in report.splitlines():
        candidate = re.sub(r"^STATUS: BLOCKED\s*", "", line.strip())
        if candidate.endswith("?") or re.match(r"^(?:design question|question|decision needed):\s*\S", candidate, re.I):
            summary = "".join(ch for ch in candidate if ch.isprintable())
            return summary[:180]
    return None


def handback_cmd(core, a):
    core._begin(a)
    rerun = core._orch_command(
        a, "handback", "--report", a.report, "--ref", a.ref, *(["--expect-pr"] if a.expect_pr else []),
        preserve=("repo", "repo_dir", "run_id", "effective", "candidates", "assets", "catalog", "ledger", "now"),
    )
    if not a.ref.strip() or not a.ref.isprintable():
        core._action(f"replace --ref {a.ref!r} with the single-line selection ref in {rerun}")
        return 1
    try:
        report = Path(a.report).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        core._action(f"make {a.report!r} a readable UTF-8 report and rerun {rerun}")
        return 1

    status = classify(report, a.expect_pr)
    print(f"handback: {status}")
    if status == "done":
        core._action(f"review the delivery evidence for {a.ref}")
        return 0
    if status == "unknown":
        if report.lstrip().startswith("STATUS: ESCALATE"):
            core._action(f"use the implementer's escalation assessment for {a.ref} (references/escalation.md)")
        else:
            core._action(f"ask the implementer for a leading DONE, BLOCKED or INCOMPLETE status for {a.ref}, then rerun {rerun}")
        return 0

    ap = a.assets or core.def_assets()
    path = a.ledger or core.def_ledger(ap)
    if a.repo_dir and not Path(a.repo_dir).expanduser().is_dir():
        core._action(f"set --repo-dir to the existing checkout in {rerun}")
        return 1
    root = core._default_repo_dir(a.repo_dir)
    assets = core._assets_at(ap)
    aliases = core._repo_aliases(assets)
    repo = core._log_repo(a, aliases, root)
    ref, run, effective, receipt = resolve(core, a, path, repo, aliases, root)
    command = log_command(core, a, repo, ref, run, effective)
    question = _question(report) if status == "blocked" else None
    auto = core._process_option({}, "auto_classify", core._preference(assets, "handback.auto_classify"), True, core._BOOL)
    if not (repo and ref and run and effective and auto):
        print(f"advisory: {a.ref}: " + ("complete the missing or ambiguous receipt fields" if auto
              else "preferences.handback.auto_classify is false; record this handback manually"))
        if question:
            print(f"advisory: design decision pending for {a.ref}: {question}")
        core._action(command)
        return 0

    log_args = core.argparse.Namespace(**(vars(a) | {
        "repo": repo, "ref": ref, "run_id": run, "effective": effective, "role": "implementer",
        "event": "complete", "outcome": "incomplete", "ui": False,
        "complexity": receipt.get("complexity"), "risk": receipt.get("risk"),
    }))
    if core._sibling_module("orch_ledger_log").log_cmd(core, log_args, handback_report=True):
        return 1

    if question:
        core._action(f"decide {question}; then continue or escalate")
        return 0

    catalog = core.load_catalog_with_local(a.catalog or core.DEF_CATALOG, ap)
    resolver = core._catalog_model_resolver(catalog)
    hours = core._process_option({}, "early_handback_window_hours", core._preference(assets, "select.early_handback_window_hours"),
                                 core.EARLY_HANDBACK_WINDOW_HOURS)
    counts = core._early_handbacks(path, resolver, core.get_now(a.now), hours, repo=repo, ref=core._ledger_ref_key(ref))
    if counts.get(core._handback_rung(resolver, effective), 0) < 2:
        core._action(f"continue once on {effective} for {ref}; submit the next report with its distinct --run-id")
    else:
        core._action(_escalation_command(core, a, repo, ref, effective, receipt))
    return 0
