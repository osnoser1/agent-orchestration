"""Cohort-scoped bulk identity corrections with set-digest drift protection."""

import json
import os
import re
import shlex
import subprocess
from collections import Counter
from hashlib import sha256
from urllib.parse import urlsplit


_SHA = re.compile(r"[0-9a-f]{40}", re.I)


def _sha(value):
    return value.lower() if isinstance(value, str) and _SHA.fullmatch(value) else None


def _safe_target_url(key, route, raw):
    _, repo, item = key
    scheme = "http" if repo.partition("/")[0].endswith(":443") else "https"
    parsed_path = ""
    if isinstance(raw, str) and "://" in raw:
        try:
            parsed_path = urlsplit(raw.strip()).path
        except ValueError:
            parsed_path = ""
    sep = "/-/" if route == "merge_requests" or f"/-/{route}/" in parsed_path.lower() else "/"
    return f"{scheme}://{repo}{sep}{route}/{item}"


def _bulk_target(core, corr, change, command):
    if not change.raw or not change.raw.strip():
        raise ValueError("pass a verified item URL with --ref for --bulk; inspect with " + command + " --dry-run")
    if corr._target_nonnumeric(core, change):
        raise ValueError("unsupported nonnumeric item ID; inspect with " + command + " --dry-run")
    key = corr.proven(core, change.fact)
    proof = change.fact.get("proof") if isinstance(change.fact, dict) else None
    route = proof.get("route") if isinstance(proof, dict) else None
    if not key or not isinstance(route, str) or not route:
        raise ValueError("choose a matching fetch-proven item URL with an explicit route; inspect with "
                         + command + " --dry-run")
    return key, route, proof, _safe_target_url(key, route, change.raw)


def compute_set_digest(project, aliases, key, route, proof, ordered_digests):
    payload = {
        "version": 1,
        "project": project,
        "aliases": sorted((str(k), str(v)) for k, v in (aliases or {}).items()),
        "kind": key[0],
        "repo": key[1],
        "item": key[2],
        "route": route,
        "proof": proof,
        "digests": list(ordered_digests),
    }
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _is_ancestor(root, ancestor, descendant, cache):
    if ancestor == descendant:
        return True
    pair = (ancestor, descendant)
    if pair not in cache:
        try:
            proc = subprocess.run(
                ["git", "--no-replace-objects", "merge-base", "--is-ancestor", ancestor, descendant],
                cwd=root, capture_output=True, text=True, check=False,
                env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            )
            cache[pair] = proc.returncode == 0
        except OSError:
            cache[pair] = False
    return cache[pair]


def _row_runs(core, row):
    runs = set()
    for field in ("run_id", "worker_run", "selection"):
        if isinstance(val := row.get(field), str) and (key := core._runs.key(val)):
            runs.add(key)
    resolves = row.get("resolves")
    if isinstance(resolves, list):
        for val in resolves:
            if isinstance(val, str) and (key := core._runs.key(val)):
                runs.add(key)
    return runs


def _rows_linked(core, root, left, right, cache):
    if _row_runs(core, left) & _row_runs(core, right):
        return True
    if isinstance(c := left.get("cycle"), str) and c and c == right.get("cycle"):
        return True
    lb, lh = _sha(left.get("base")), _sha(left.get("head"))
    rb, rh = _sha(right.get("base")), _sha(right.get("head"))
    if lb and lh and lb != lh and (lb, lh) == (rb, rh):
        return True
    if lb and (ld := _sha(left.get("delta_from"))) and (lb, ld) == (rb, rh):
        return True
    if rb and (rd := _sha(right.get("delta_from"))) and (rb, rd) == (lb, lh):
        return True
    if (lob := _sha(left.get("old_base"))) and (loh := _sha(left.get("old_head"))) and (lob, loh) == (rb, rh):
        return True
    if (rob := _sha(right.get("old_base"))) and (roh := _sha(right.get("old_head"))) and (rob, roh) == (lb, lh):
        return True
    if lb and lb == rb and lh and rh and lh != lb and rh != rb:
        if _is_ancestor(root, lb, lh, cache) and _is_ancestor(root, lh, rh, cache):
            return True
        if _is_ancestor(root, rb, rh, cache) and _is_ancestor(root, rh, lh, cache):
            return True
    return False


def _touches_unverified(core, corr, row, info, target_repo, target_item, fold):
    item_match = target_item in info["items"] or any(
        flat["truncated"] and flat["item_cut"] and flat["item"] and target_item.startswith(flat["item"])
        for _, flat in info["flats"]
    )
    if info["items"] and not item_match:
        return False, False
    expected_flat = target_repo.replace("/", "-")
    flat_match = False
    for raw_val, flat in info["flats"]:
        if flat["split_repo"] and fold(flat["split_repo"]) == fold(target_repo):
            flat_match = True
        elif flat["before"] and fold(flat["before"].removesuffix("--")) == fold(expected_flat):
            flat_match = True
        elif flat["mixed"]:
            prefix = corr._FLAT_URL.match(raw_val)
            body = raw_val[prefix.end():] if prefix else ""
            if fold(body).startswith(fold(expected_flat) + "-"):
                flat_match = True
    explicit_repo = (
        any(fold(r) == fold(target_repo) for r in info["exact_repos"])
        or flat_match
        or any(isinstance(c, str) and c and corr._same_repo(core, c, target_repo, row.get("repo"))
               for c in info["repo_claims"])
    )
    if info["exact_repos"] or info["flats"] or info["repo_claims"]:
        return explicit_repo, explicit_repo
    return item_match, False


def _describe(core, corr, row):
    fields = [corr._printable(row.get(f)) for f in ("event", "ts", "run_id")]
    return " ".join([*fields, "repo=" + corr._printable(row.get("repo")), "ref=" + corr._printable(corr.shown_ref(core, row))])


def _classify_uncertain(core, corr, pos, row, key, scope, fold, prior, counts, state):
    target_kind, target_repo, target_item = key
    info = corr._inspect_row(core, row)
    d = corr.digest(row)
    if info["proven_repo"]:
        _, row_repo, row_item = info["proven_repo"]
        if fold(row_repo) != fold(target_repo) or row_item != target_item:
            return
        ok, reason = corr._validate_target(core, row, key, scope)
        if not ok:
            label = "conflicting opposing route in cohort" if reason == "route" else "contradictory or ambiguous cohort row"
            state["contradictions"].append(f"{label} ({corr.shown_ref(core, row)})")
        elif counts[d] > 1:
            state["contradictions"].append(f"ambiguous duplicate source digest {d[:12]} in cohort")
        elif d in prior and prior[d] != key:
            state["contradictions"].append(f"prior conflicting correction for digest {d[:12]}")
        else:
            state["candidates"].append(dict(
                pos=pos, digest=d, row=row, info=info,
                already_bound=prior.get(d) == key,
                has_route=bool(info["explicit_route"] and info["kinds"] == {target_kind}),
            ))
        return
    touches, explicit_repo = _touches_unverified(core, corr, row, info, target_repo, target_item, fold)
    if not touches:
        return
    ok, _ = corr._validate_target(core, row, key, scope)
    if explicit_repo and not ok:
        state["contradictions"].append(f"contradictory or opposing row in cohort ({corr.shown_ref(core, row)})")
    elif explicit_repo and d in prior and prior[d] != key:
        state["contradictions"].append(f"prior conflicting correction for digest {d[:12]}")
    elif ok:
        state["skipped"].append((row, corr._missing_fact(core, row)))


def _expand_traced(core, root, candidates, proven_anchors):
    included_set, queue, cache = set(), [], {}
    for item in candidates:
        if item["has_route"] or item["already_bound"]:
            included_set.add(item["digest"])
            queue.append(item["row"])
    queue.extend(proven_anchors)
    pending = [item for item in candidates if item["digest"] not in included_set]
    while queue and pending:
        anchor = queue.pop(0)
        next_pending = []
        for item in pending:
            if _rows_linked(core, root, anchor, item["row"], cache):
                included_set.add(item["digest"])
                queue.append(item["row"])
            else:
                next_pending.append(item)
        pending = next_pending
    return included_set, pending


def analyze_cohort(core, corr, entries, change, key, route, proof, safe_ref, scope, command):
    target_kind, target_repo, target_item = key
    project, aliases = scope
    fold = str.lower if target_repo.startswith("github.com/") else str
    prior = corr.bindings(core, entries, aliases=aliases)
    counts = Counter(corr.digest(row) for _, row in entries if corr.uncertain(core, row))
    state = dict(contradictions=[], proven_anchors=[], candidates=[], skipped=[])
    for pos, row in entries:
        if not row.get("ref") or row.get("event") in (corr.EVENT, "gate", *corr._TELEMETRY):
            continue
        if row.get("component") == core._ledger.SKILL_COMPONENT or core._alias_repo(row.get("repo"), aliases) != project:
            continue
        if corr.uncertain(core, row):
            _classify_uncertain(core, corr, pos, row, key, scope, fold, prior, counts, state)
            continue
        stored = core._refs._decode(core, row)
        if stored and stored[0] in ("pr", "issue", "github") and fold(stored[1]) == fold(target_repo) and stored[2] == target_item:
            row_kind = "pr" if stored[0] == "github" else stored[0]
            if row_kind != target_kind:
                state["contradictions"].append(f"conflicting opposing {row_kind} row in cohort for {target_repo}#{target_item}")
            else:
                state["proven_anchors"].append(row)
    if state["contradictions"]:
        raise ValueError(f"{state['contradictions'][0]}; inspect with {command} --dry-run")
    included_set, pending = _expand_traced(core, change.root, state["candidates"], state["proven_anchors"])
    for item in pending:
        state["skipped"].append((item["row"], f"shorthand row lacks independent common change evidence; inspect with --digest {item['digest']}"))
    included = [item for item in state["candidates"] if item["digest"] in included_set]
    if not included:
        if pending:
            raise ValueError(f"shorthand-only cohort lacks independent common change evidence ({len(pending)} skipped); "
                             f"review individual digests with {command} --dry-run")
        if state["skipped"]:
            raise ValueError(f"no bulk-eligible rows ({len(state['skipped'])} missing original repository proof); "
                             f"inspect with {command} --dry-run")
        raise ValueError(f"no uncertain rows match {safe_ref}; inspect with {command} --dry-run")
    missing = [item for item in included if not item["already_bound"]]
    already_bound = [item for item in included if item["already_bound"]]
    set_digest = compute_set_digest(project, aliases, key, route, proof, [item["digest"] for item in included])
    return dict(set_digest=set_digest, included=included, missing=missing, already_bound=already_bound,
                skipped=state["skipped"], safe_ref=safe_ref, route=route, project=project)


def _preview_lines(core, corr, plan):
    yield f"set-digest: {plan['set_digest']}"
    yield f"target: {plan['safe_ref']} (route={plan['route']}, project={corr._printable(plan['project'])})"
    yield (f"summary: included={len(plan['included'])} (missing={len(plan['missing'])}, "
           f"already_bound={len(plan['already_bound'])}), skipped={len(plan['skipped'])}")
    details = [
        f"included: {item['digest']} {_describe(core, corr, item['row'])} "
        f"[{'already-bound' if item['already_bound'] else 'pending'}]"
        for item in plan["included"]
    ]
    details.extend(f"skipped: {_describe(core, corr, row)} | {reason}" for row, reason in plan["skipped"])
    yield from core._capped(details)


def _commit_bulk(core, corr, path, a, change, key, route, proof, safe_ref, command, expected):
    store = core._ledger.backend(path)
    stamp = core.get_now(core._opt_str(a, "now")).isoformat(timespec="seconds")

    def prepare():
        cur_scope = corr._scope(core, a, change.root)
        if not cur_scope[0]:
            raise ValueError("set Repo-name in the checkout policy, then run " + command + " --dry-run")
        entries = list(store.iter_decisions())
        plan = analyze_cohort(core, corr, entries, change, key, route, proof, safe_ref, cur_scope, command)
        if plan["set_digest"] != expected:
            raise ValueError(f"bulk set drift (expected {corr._printable(expected, 64)}, got {plan['set_digest']}); "
                             f"re-preview with {command} --ref {shlex.quote(safe_ref)} --bulk --dry-run")
        for item in plan["included"]:
            _, kind_only, _ = corr._validate(core, entries, item["digest"], key, cur_scope, command, change=change)
            if not kind_only:
                raise ValueError(f"missing original repository proof for {item['digest']}; inspect with {command} --dry-run")
        rows = [
            dict(event=corr.EVENT, repo=cur_scope[0], row_digest=item["digest"], identity=change.fact, ts=stamp)
            for item in plan["missing"]
        ]
        return rows, (plan, cur_scope)

    return store.commit(False, prepare, scan=True, decisions_only=True, invalidates=None)


def run_bulk(core, corr, a, change, path, command, scope):
    key, route, proof, safe_ref = _bulk_target(core, corr, change, command)
    dry_run = bool(getattr(a, "dry_run", False))
    raw_expect = getattr(a, "expect", None)
    if not dry_run:
        if not isinstance(raw_expect, str) or not raw_expect.strip():
            raise ValueError(f"pass --expect from preview for a bulk write; preview with "
                             f"{command} --ref {shlex.quote(safe_ref)} --bulk --dry-run")
        expected = raw_expect.strip()
    else:
        expected = raw_expect.strip() if isinstance(raw_expect, str) and raw_expect.strip() else None
    entries = list(core._ledger.backend(path).iter_decisions())
    plan = analyze_cohort(core, corr, entries, change, key, route, proof, safe_ref, scope, command)
    if expected is not None and expected != plan["set_digest"]:
        raise ValueError(f"bulk set drift (expected {corr._printable(expected, 64)}, got {plan['set_digest']}); "
                         f"re-preview with {command} --ref {shlex.quote(safe_ref)} --bulk --dry-run")
    second = f"{command} --ref {shlex.quote(safe_ref)} --bulk --expect {plan['set_digest']}"
    if not core._ledger_writes().may_write(a):
        for line in _preview_lines(core, corr, plan):
            print(line)
        status = "bulk binding already recorded" if not plan["missing"] else "bulk binding valid"
        core._action(f"{status} ({len(plan['included'])} included, {len(plan['missing'])} pending, "
                     f"{len(plan['already_bound'])} already bound, {len(plan['skipped'])} skipped); {second}")
        return 0
    committed, cur_scope = _commit_bulk(core, corr, path, a, change, key, route, proof, safe_ref, command, expected)
    resolved = corr.load_bindings(core, path, aliases=cur_scope[1])
    if any(resolved.get(item["digest"]) != key for item in committed["included"]):
        raise ValueError(f"unresolved bulk correction; inspect the bindings with "
                         f"{command} --ref {shlex.quote(safe_ref)} --bulk --dry-run")
    written, bound = len(committed["missing"]), len(committed["already_bound"])
    verb = "bulk binding recorded" if written else "bulk binding already recorded"
    core._action(f"{verb} ({written} written, {bound} already bound)")
    return 0
