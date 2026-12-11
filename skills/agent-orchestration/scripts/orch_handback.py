"""Classify implementer reports and resolve the receipts needed to log them."""

import re
from pathlib import Path

_STATUS = re.compile(r"STATUS: (DONE|BLOCKED|INCOMPLETE|ESCALATE)(?:\s+.*)?")
_PR = re.compile(r"https?://(?P<repo>[^\s<>/]+/[^\s<>]+?)/(?:-\/)?"
                 r"(?:pull|pulls|merge_requests|pull-requests|pullrequest)/[1-9][0-9]*(?![\w-])", re.I)
_SHA = re.compile(r"\b(?:head|commit|pushed)\b(?:[ :\t=]+(?:commit[ :\t=]+)?)"
                  r"`?([0-9a-f]{7,40})(?![\w-]|[ \t]+(?:bytes?|[kmgt]i?b)\b)", re.I)
_RETRACTED = re.compile(r"\b(?:revert(?:ed|ing|s)?|rollback|rolled back|not|never|unpushed|failed)\b", re.I)


def _report_status(report):
    for number, line in enumerate(report.removeprefix("\ufeff").splitlines(), 1):
        if line.strip():
            match = _STATUS.fullmatch(line.strip())
            return (match[1].lower() if match else None), number
    return None, 1


def _repo_matches(url_repo, expected):
    if not expected:
        return True
    url_repo = url_repo.casefold()
    expected = expected.casefold()
    if "/" not in expected:
        return url_repo.rsplit("/", 1)[-1] == expected
    return url_repo == expected or url_repo.partition("/")[2] == expected


def _has_delivery(report, expected_repo):
    for line in report.splitlines():
        prs = list(_PR.finditer(line))
        if prs:
            if any(_repo_matches(pr["repo"], expected_repo) for pr in prs):
                return True
            # The head on a standard PR handback line belongs to the linked repository.
            continue
        if _SHA.search(line) and not _RETRACTED.search(line):
            return True
    return False


def classify(report, expect_pr, expected_repo=None):
    status, _ = _report_status(report)
    if status:
        return "unknown" if status == "escalate" else status
    if expect_pr and not _has_delivery(report, expected_repo):
        return "incomplete"
    return "unknown"


def _expected_repo(core, a, root, repo):
    explicit = core._opt_str(a, "repo")
    if explicit and "/" in explicit:
        return explicit.removeprefix("https://").removeprefix("http://").rstrip("/").removesuffix(".git")
    if item := core._forge.ForgeItem.parse(a.ref):
        return item.repo
    for remote in ("upstream", "origin"):
        rc, url = core._git(root, "remote", "get-url", "--", remote)
        if rc == 0 and (identity := core._forge._landing_remote_repo(url.strip())) and _repo_matches(identity, explicit):
            return identity
    return explicit or repo


def _window(core, assets):
    return core._process_option({}, "early_handback_window_hours", core._preference(assets, "select.early_handback_window_hours"),
                                core.EARLY_HANDBACK_WINDOW_HOURS)


def _run_id(core, value):
    return value if isinstance(value, str) and core.RUN_ID.fullmatch(value) else None


def _rung(core, row):
    effective = row.get("effective")
    if not effective and row.get("event") == "select":
        fields = [row.get(key) for key in ("provider", "model", "effort")]
        if all(isinstance(field, str) and field for field in fields):
            effective = "{}:{}@{}".format(*fields)
    return effective if core._parse_pme(effective, allow_slash=True) else None


def _attribution_candidate(core, row, now, hours):
    if row.get("event") not in ("select", "dispatch", "dispatch-check"):
        return True
    stamp = core._ts(row)
    return stamp is not None and 0 <= (now - stamp).total_seconds() <= hours * 3600


def resolve(core, a, path, repo, aliases, root, *, now, hours):
    """Infer missing fields from one active receipt in the relevant repository."""
    raw_ref = core._opt_str(a, "ref")
    ref = core._review_checkout_ref(root, raw_ref) if raw_ref else None
    raw_run = core._opt_str(a, "run_id")
    run = _run_id(core, raw_run)
    raw_effective = core._opt_str(a, "effective")
    effective = raw_effective if core._parse_pme(raw_effective, allow_slash=True) else None
    active, matching_run = {}, {}
    recent, latest_dispatch, latest_selection = {}, {}, {}
    catalog = None
    for _, row in core._ledger_entries(path):
        item = row.get("ref")
        if (not isinstance(item, str) or not item or (ref and item not in (ref, raw_ref.strip()))
                or not repo or core._alias_repo(row.get("repo"), aliases) != repo):
            continue
        row_run = _run_id(core, row.get("run_id"))
        event = row.get("event")
        if not _attribution_candidate(core, row, now, hours):
            continue
        if event == "dispatch-check" and row.get("result") == "ok":
            # A verified dispatch can bind an existing selection of the same rung to a turn.
            if not (row_run and _rung(core, row)):
                continue
            latest_dispatch[item] = (item, row_run)
            selection = active.get((item, row_run)) or active.get((item, None), {})
            if not selection:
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
            if event == "select":
                active[key] = row
            else:
                # A dispatch can supply the run ID for its active selection.
                selection = active.pop((item, None), {})
                active[key] = {**selection, "effective": _rung(core, selection), **active.get(key, {}), **row}
            if row_run:
                latest = latest_selection if event == "select" else latest_dispatch
                latest[item] = key
            if row_run and row_run == run:
                matching_run[key] = active[key]

    candidates = matching_run if run and matching_run else {
        key: row for key, row in active.items() if not run or key[1] is None
    }
    receipt = {}
    if len(candidates) == 1:
        (item, row_run), receipt = next(iter(candidates.items()))
        latest = latest_dispatch.get(item) or latest_selection.get(item)
        if raw_run is None and latest and latest not in active:
            receipt = {}
        else:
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


def report_invalid_values(core, a):
    invalid = False
    for flag, raw, valid, expected in (
        ("--run-id", core._opt_str(a, "run_id"), _run_id(core, core._opt_str(a, "run_id")),
         f"a turn ID matching {core.RUN_ID.pattern}"),
        ("--effective", core._opt_str(a, "effective"),
         core._parse_pme(core._opt_str(a, "effective"), allow_slash=True),
         "provider:model@effort with a recognized effort"),
    ):
        if raw is not None and not valid:
            print(f"error: invalid {flag} {raw!r}; expected {expected}")
            invalid = True
    return invalid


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
        report = Path(a.report).expanduser().read_text(encoding="utf-8", errors="replace")
    except OSError:
        core._action(f"make {a.report!r} a readable report and rerun {rerun}")
        return 1

    ap = a.assets or core.def_assets()
    path = a.ledger or core.def_ledger(ap)
    if a.repo_dir and not Path(a.repo_dir).expanduser().is_dir():
        core._action(f"set --repo-dir to the existing checkout in {rerun}")
        return 1
    root = core._default_repo_dir(a.repo_dir)
    assets = core._assets_at(ap)
    aliases = core._repo_aliases(assets)
    repo = core._log_repo(a, aliases, root)
    declared, line = _report_status(report)
    expected_repo = _expected_repo(core, a, root, repo) if a.expect_pr and not declared else None
    status = classify(report, a.expect_pr, expected_repo)
    print(f"handback: {status}")
    invalid = report_invalid_values(core, a)
    if status in ("done", "unknown") and invalid:
        core._action(f"replace the invalid values and rerun {rerun}")
        return 1
    if status == "done":
        core._action(f"review the delivery evidence for {a.ref}")
        return 0
    if status == "unknown":
        if declared == "escalate":
            core._action(f"use the implementer's escalation assessment at {a.report!r}:{line} (references/escalation.md)")
        else:
            core._action(f"ask the implementer for a leading DONE, BLOCKED or INCOMPLETE status for {a.ref}, then rerun {rerun}")
        return 0

    now = core.get_now(a.now)
    hours = _window(core, assets)
    ref, run, effective, receipt = resolve(core, a, path, repo, aliases, root, now=now, hours=hours)
    command = log_command(core, a, repo, ref, run, effective)
    auto = core._process_option({}, "auto_classify", core._preference(assets, "handback.auto_classify"), True, core._BOOL)
    if not (repo and ref and run and effective and auto):
        print(f"advisory: {a.ref}: " + ("complete the missing or ambiguous receipt fields" if auto
              else "preferences.handback.auto_classify is false; record this handback manually"))
        if status == "blocked":
            print(f"advisory: blocker at {a.report!r}:{line}")
        core._action(command)
        return int(invalid)

    log_args = core.argparse.Namespace(**(vars(a) | {
        "repo": repo, "ref": ref, "run_id": run, "effective": effective, "role": "implementer",
        "event": "complete", "outcome": "incomplete", "ui": False,
        "complexity": receipt.get("complexity"), "risk": receipt.get("risk"),
    }))
    if core._sibling_module("orch_ledger_log").log_cmd(core, log_args, handback_report=True):
        return 1

    escalate = _escalation_command(core, a, repo, ref, effective, receipt)
    if status == "blocked":
        print(f"advisory: run {escalate} if escalation is needed")
        core._action(f"read the blocker in {a.report!r}:{line}; then decide and continue, or run the escalation command above")
        return 0

    catalog = core.load_catalog_with_local(a.catalog or core.DEF_CATALOG, ap)
    resolver = core._catalog_model_resolver(catalog)
    limit = core._process_option({}, "early_handback_limit", core._preference(assets, "select.early_handback_limit"),
                                 core._sibling_module("orch_dispatch_select").EARLY_HANDBACK_LIMIT, core._NONNEGATIVE_INT)
    counts = core._early_handbacks(path, resolver, now, hours, repo=repo, ref=core._ledger_ref_key(ref))
    if not limit or counts.get(core._handback_rung(resolver, effective), 0) < limit:
        core._action(f"continue once on {effective} for {ref}; submit the next report with its distinct --run-id")
    else:
        core._action(escalate)
    return 0
