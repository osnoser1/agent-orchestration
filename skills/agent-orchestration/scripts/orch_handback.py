"""Classify implementer reports and resolve the receipts needed to log them."""

import json
import re
from pathlib import Path

_STATUS = re.compile(r"STATUS: (DONE|BLOCKED|INCOMPLETE|ESCALATE)(?:\s+.*)?")
# Bound URL matching and stop the path at a colon so a repeated scheme cannot extend it.
_PR = (r"(?P<url>https?://(?P<repo>[^\s<>/?#]{1,255}/[^\s<>:?#]{1,1024}?)/(?:-/)?"
       r"(?:pull|pulls|merge_requests|pull-requests|pullrequest)/[1-9][0-9]{0,18}(?![\w-]))")
_HEAD = r"(?<![\w-])head(?:[ \t]+|:[ \t]*)"
_SHA = r"[0-9a-f]{7,40}(?![0-9a-f-])"
_DELIVERY = re.compile(rf"{_PR}(?:,[ \t]*{_HEAD}(?P<pr_head>{_SHA}))?|{_HEAD}(?P<head>{_SHA})", re.I)
_FINAL_PR = re.compile(rf"PR {_PR}, head {_SHA}(?:,.*)?", re.I)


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


def _report_texts(raw):
    """Extract text values from adapter JSON without treating metadata keys as report text."""
    raw = raw.removeprefix("\ufeff")
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return [raw]

    texts, pending = [], [payload]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, dict):
            pending.extend(reversed(list(value.values())))
        elif isinstance(value, list):
            pending.extend(reversed(value))
    return texts


def _delivery(texts, expected_repo):
    urls, shas, final = {}, {}, None
    for report in texts:
        for line in report.splitlines():
            if (match := _FINAL_PR.fullmatch(line.strip())) and _repo_matches(match["repo"], expected_repo):
                final = match[0]
            for match in _DELIVERY.finditer(line):
                if match["url"]:
                    if not _repo_matches(match["repo"], expected_repo):
                        continue
                    urls[match["url"]] = None
                if head := match["pr_head"] or match["head"]:
                    shas[head.lower()] = None
    return list(urls), list(shas), final


def classify(declared, detected, expect_pr):
    if declared == "escalate":
        return "unknown"
    if declared == "done" and expect_pr and not detected:
        return "incomplete"
    if declared:
        return declared
    if detected:
        return "delivery detected"
    return "incomplete" if expect_pr else "unknown"


def _expected_repo(core, a, root, repo):
    explicit = core._opt_str(a, "repo")
    if explicit and "/" in explicit:
        return explicit.removeprefix("https://").removeprefix("http://").rstrip("/").removesuffix(".git")
    if item := core._forge.ForgeItem.parse(a.ref):
        return item.repo
    if pr := core._forge._legacy_pr_url_key(a.ref):
        return pr[0]
    for remote in ("upstream", "origin"):
        rc, url = core._git(root, "remote", "get-url", "--", remote)
        if rc == 0 and (identity := core._forge._landing_remote_repo(url.strip())) and _repo_matches(identity, explicit):
            return identity
    return explicit or (repo if a.expect_pr else None)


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


def resolve(core, a, path, repo, aliases, root, *, now, hours, catalog=None):
    """Infer missing fields from one active receipt in the relevant repository."""
    raw_ref = core._opt_str(a, "ref")
    ref = core._review_checkout_ref(root, raw_ref) if raw_ref else None
    raw_run = core._opt_str(a, "run_id")
    run = _run_id(core, raw_run)
    raw_effective = core._opt_str(a, "effective")
    effective = raw_effective if core._parse_pme(raw_effective, allow_slash=True) else None
    active, matching_run = {}, {}
    recent, latest_dispatch, latest_selection = {}, {}, {}
    for _, row in core._ledger.backend(path).iter_entries():
        item = row.get("ref")
        if (not isinstance(item, str) or not item or (ref and item not in (ref, raw_ref.strip()))
                or not repo or core._alias_repo(row.get("repo"), aliases) != repo):
            continue
        row_run = _run_id(core, row.get("worker_run", row.get("run_id")))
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
                if row.get("outcome") in core.HANDBACK_OUTCOMES:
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


def log_command(core, a, repo, ref, run, effective, outcome):
    return core._orch_command(
        a, "log", "--event", "complete", "--role", "implementer", "--outcome", outcome,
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


def _handback_catalogs(core, status, path, assets_path):
    if status != "blocked":
        return None, None
    try:
        catalog = core.load_catalog_with_local(path, assets_path)
    except (OSError, ValueError) as exc:
        print(f"advisory: rung threshold unavailable ({path!r}: {type(exc).__name__})")
        return None, {"models": []}
    return catalog, catalog


def _print_delivery(status, declared, urls, shas, final):
    print(f"handback: {status} | declared status: {declared or 'missing'} | "
          f"pull requests: {json.dumps(urls)} | head SHAs: {json.dumps(shas)} | "
          f"final PR line: {json.dumps(final)} | delivery verified: no")


def _delivery_action(a, status, declared, line, pr_count, detected, rerun):
    if status == "delivery detected":
        evidence = "the detected head evidence"
        if pr_count:
            plural = "" if pr_count == 1 else "s"
            evidence = f"the {pr_count} detected pull request{plural}"
        return f"verify delivery for {a.ref} using {evidence}"
    if declared == "done" and status == "incomplete":
        return f"ask the child for its delivery for {a.ref}"
    if status == "done":
        subject = "delivery evidence" if detected else "result"
        return f"review the {subject} for {a.ref}"
    if status == "unknown":
        if declared == "escalate":
            return f"use the implementer's escalation assessment at {a.report!r}:{line} (references/escalation.md)"
        return f"ask the implementer for a leading DONE, BLOCKED or INCOMPLETE status for {a.ref}, then rerun {rerun()}"
    return None


def handback_cmd(core, a):
    core._begin(a)

    def rerun(*flags):
        # Invalid input can contain line breaks. Keep the corrective command on one action line.
        safe = core.argparse.Namespace(**{
            key: f"<{key.replace('_', '-')}>" if isinstance(value, str) and value and not value.isprintable() else value
            for key, value in vars(a).items()
        })
        return core._orch_command(
            safe, "handback", "--report", safe.report, "--ref", safe.ref,
            *(["--expect-pr"] if a.expect_pr else []), *flags,
            preserve=("repo", "repo_dir", "run_id", "effective", "candidates", "assets", "catalog", "ledger", "now", "receipt"),
        )

    design_flags = ("--design-block",) if a.design_block else ()
    if not a.ref.strip() or not a.ref.isprintable():
        core._action(f"replace --ref {a.ref!r} with the single-line selection ref in {rerun(*design_flags)}")
        return 1
    if ((not a.query and not a.report) or (a.query and (a.report or a.receipt or a.expect_pr or a.design_block))):
        core._action("run handback --ref ITEM with --report FILE or --query errors|summary")
        return 1

    ap = a.assets or core.def_assets()
    path = a.ledger or core.def_ledger(ap)
    if a.repo_dir and not Path(a.repo_dir).expanduser().is_dir():
        print(f"error: invalid --repo-dir {a.repo_dir!r}; expected an existing checkout")
        core._action(f"set --repo-dir to the existing checkout in {rerun(*design_flags)}")
        return 1
    root = core._default_repo_dir(a.repo_dir)
    assets = core._assets_at(ap)
    aliases = core._repo_aliases(assets)
    repo = core._log_repo(a, aliases, root)
    bridge = core._sibling_module("orch_receipt_bridge")
    receipt_ref = core._review_checkout_ref(root, a.ref)
    if a.query:
        return bridge.query(core, a, path, assets, repo, receipt_ref)
    try:
        raw = bridge.read_report(a.report)
    except (OSError, ValueError):
        core._action(f"make {a.report!r} a readable report and rerun {rerun(*design_flags)}")
        return 1
    if len(raw) > bridge.REPORT_LIMIT:
        core._action("pass a report no larger than 16 MiB with --report and rerun handback")
        return 1
    texts = _report_texts(raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n"))
    statuses = map(_report_status, texts)
    declared, line = next((entry for entry in statuses if entry[0]), (None, 1))
    expected_repo = _expected_repo(core, a, root, repo)
    code, receipt_status = _receipt_intake(core, a, bridge, raw, texts, declared, root, expected_repo, repo,
                                           receipt_ref, path, assets)
    if code is not None:
        return code
    return _route_report(core, a, path, assets, repo, aliases, root, ap, rerun, design_flags,
                         declared, line, texts, expected_repo, receipt_status)


def _receipt_intake(core, a, bridge, raw, texts, declared, root, expected, repo, ref, path, assets):
    sidecar = bridge.sidecar_path(core, a, root)
    if sidecar is None and not any("orch-receipt" in text for text in texts):
        bridge.missing_receipt()
        return None, None
    return bridge.intake(core, a, raw, declared, root, expected, repo, ref, path, assets, sidecar=sidecar,
                         validate=lambda: not report_invalid_values(core, a))


def _route_report(core, a, path, assets, repo, aliases, root, ap, rerun, design_flags,
                  declared, line, texts, expected_repo, receipt_status):
    if receipt_status:
        declared, texts = receipt_status, []
    urls, shas, final = _delivery(texts, expected_repo)
    detected = bool(urls or shas)
    status = classify(declared, detected, a.expect_pr)
    if not receipt_status:
        _print_delivery(status, declared, urls, shas, final)
    if a.design_block and status != "blocked":
        core._action(f"remove --design-block for the {status} report and run {rerun()}")
        return 1
    outcome = "blocked-design" if a.design_block else "incomplete"
    invalid = report_invalid_values(core, a)
    if action := _delivery_action(a, status, declared, line, len(urls), detected, rerun):
        if receipt_status and declared == "escalate":
            action = "route the escalation using the receipt summary (references/escalation.md)"
        core._action(f"replace the invalid values and rerun {rerun()}" if invalid else action)
        return int(invalid)

    now = core.get_now(a.now)
    handbacks = core._sibling_module("orch_ranking")
    limit, hours = handbacks.early_handback_settings(core, assets)
    catalog_path = a.catalog or core.DEF_CATALOG
    catalog, receipt_catalog = _handback_catalogs(core, status, catalog_path, ap)
    ref, run, effective, receipt = resolve(core, a, path, repo, aliases, root, now=now, hours=hours,
                                          catalog=receipt_catalog)
    if a.design_block:
        missing = [flag for flag, value in (("--repo", repo), ("--ref", ref), ("--run-id", run),
                                            ("--effective", effective)) if not value]
        if missing:
            core._action(f"supply {', '.join(missing)} and run {rerun(*design_flags)}")
            return 1
    command = log_command(core, a, repo, ref, run, effective, outcome)
    auto = core._process_option({}, "auto_classify", core._preference(assets, "handback.auto_classify"), True, core._BOOL)
    recorded = bool(repo and ref and run and effective and auto)
    if recorded:
        log_args = core.argparse.Namespace(**(vars(a) | {
            "repo": repo, "ref": ref, "run_id": run, "effective": effective, "role": "implementer",
            "event": "complete", "outcome": outcome, "ui": False,
            "complexity": receipt.get("complexity"), "risk": receipt.get("risk"),
        }))
        if core._sibling_module("orch_ledger_log").log_cmd(core, log_args, handback_report=True,
                                                          catalog=receipt_catalog):
            return 1

    count = 0
    if limit and effective and status != "blocked":
        catalog = core.load_catalog_with_local(catalog_path, ap)
    if limit and effective and catalog is not None:
        resolver = core._catalog_model_resolver(catalog)
        count = handbacks.scoped_handback_count(core, path, resolver, now, hours, assets=assets, limit=limit,
                                               effective=effective, repo=repo, ref=core._ledger_ref_key(ref))

    if not recorded:
        print(f"advisory: {a.ref}: " + ("complete the missing or ambiguous receipt fields" if auto
              else "preferences.handback.auto_classify is false; record this handback manually"))
        if status == "blocked":
            print(f"advisory: blocker at {a.report!r}:{line}")
        core._action(command)
        return int(invalid)

    escalate = _escalation_command(core, a, repo, ref, effective, receipt)
    if status == "blocked":
        print(f"advisory: run {escalate} if escalation is needed")
        blocker = "the blocker in the receipt summary" if receipt_status else f"the blocker in {a.report!r}:{line}"
        core._action(f"read {blocker}; then decide and continue, or run the escalation command above")
        return 0

    if handbacks.handback_limit_reached(count, limit):
        core._action(escalate)
        return 0
    continuation = handbacks.handback_continuation(count, limit)
    core._action(f"{continuation} on {effective} for {ref}; submit the next report with its distinct --run-id")
    return 0
