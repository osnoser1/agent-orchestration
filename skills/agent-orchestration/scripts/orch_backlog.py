"""Rank locally tracked issues using plan, retro and ledger evidence."""

import json
import math
import os
import re
import sys
from contextlib import suppress
from collections import defaultdict
from dataclasses import dataclass, field

WEIGHTS = {"recurrence": 3, "blocking": 4, "severity": 2, "reach": 1}
HALF_LIFE_DAYS = 7
BLOCKING_WINDOW_DAYS = 7
_SECONDS_PER_DAY = 86400
_ACTIVE_TAIL_BYTES = 256 * 1024
_VERIFY_ISSUE_STATE = "add issue refs to a plan and run orch.py board --reconcile"
_LEDGER_EVENTS = ("friction", "failure", "complete", "select", "filing", "retro-upstream", "review-round",
                  "escalate", "gate", "dispatch", "dispatch-exempt", "dispatch-hold")
_LEVELS = {"low": 1, "medium": 2, "high": 3}
_COST = re.compile(r"\b(effort|risk)\s*[:=]\s*(low|medium|high)\b", re.I)
_PRIORITY = re.compile(r"\bP[0-3]\b", re.I)
_NUMBER = r"[1-9][0-9]{0,9}"
_ISSUE = re.compile(rf"(?:(?P<repo>[\w.-]+/[\w.-]+)#|#)(?P<number>{_NUMBER})")
_LEGACY_ISSUE = re.compile(rf"https:-github\.com-(?P<repo>[\w.-]+)-issues-(?P<number>{_NUMBER})", re.I)
_LEGACY_QUALIFIED = re.compile(rf"(?P<repo>[\w.-]+)#(?P<number>{_NUMBER})")


def positive_number(value):
    return type(value) in (int, float) and 0 < value <= sys.float_info.max


def valid_weights(weights):
    return (isinstance(weights, dict) and weights.keys() <= WEIGHTS.keys()
            and all(type(v) in (int, float) and (v == 0 or positive_number(v)) for v in weights.values()))


def preference_errors(core, assets):
    fields = (
        ("half_life_days", core._preference(assets, "backlog.half_life_days"), positive_number, "positive finite number"),
        ("blocking_window_days", core._preference(assets, "backlog.blocking_window_days"), positive_number, "positive finite number"),
        ("weights", core._preference(assets, "backlog.weights"), valid_weights,
         "map of recurrence, blocking, severity and reach to non-negative finite numbers"),
    )
    return [f"assets preferences.backlog.{key}: expected {expected}"
            for key, value, valid, expected in fields if value is not None and not valid(value)]


def issue_ref(core, raw, *, legacy=False):
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if match := _ISSUE.fullmatch(raw):
        repo, number = match["repo"], match["number"]
        if repo and not core._forge_repo(repo):
            return None
    elif match := re.fullmatch(rf"https://(?:redirect\.)?github\.com/([^/]+/[^/]+)/issues/({_NUMBER})/?", raw, re.I):
        repo, number = match.groups()
        if not core._forge_repo(repo) or not re.fullmatch(_NUMBER, number):
            return None
    elif legacy and (match := _LEGACY_ISSUE.fullmatch(raw) or _LEGACY_QUALIFIED.fullmatch(raw)):
        repo, number = match["repo"], match["number"]
    else:
        return None
    return (repo.casefold() if repo else None, int(number)) if int(number) < 2**31 else None


def _stored_issue(raw):
    return "#" + raw if isinstance(raw, str) and re.fullmatch(_NUMBER, raw) else raw


def _failure(row):
    return row.get("event") == "failure" or (
        row.get("event") == "complete" and (row.get("outcome") in ("failed", "quota", "stall", "rework") or bool(row.get("failure_class"))))


def _group(row):
    category, component = row.get("category"), row.get("component") or "project"
    if isinstance(category, str) and category not in ("unknown", "other") and isinstance(component, str):
        return category, component


def _remember_first(mapping, key, value):
    if key not in mapping or value < mapping[key]:
        mapping[key] = value


@dataclass
class Item:
    ref: tuple
    scope: set = field(default_factory=set)
    plan_ready: list = field(default_factory=list)
    blocked: set = field(default_factory=set)
    owners: set = field(default_factory=set)
    repos: set = field(default_factory=set)
    threads: set = field(default_factory=set)
    reviews: dict = field(default_factory=lambda: defaultdict(dict))
    dispatched: bool = False
    owner_held: bool = False
    unverified: bool = False
    escalation: int = 0
    occurrences: int = 0
    recurrence: float = 0
    priority: int = 0
    effort: int = 0
    risk: int = 0
    score: float = 0
    reasons: tuple = ()

    def can_dispatch(self):
        return (not (self.unverified or self.dispatched or self.owner_held)
                and (not self.plan_ready or any(self.plan_ready)))

    def metadata(self, row):
        priority = row.get("severity")
        if priority in ("P0", "P1", "P2", "P3"):
            self.priority = max(self.priority, 4 - int(priority[1]))
        for key in ("effort", "risk"):
            value = row.get(key)
            if isinstance(value, str) and value in _LEVELS:
                setattr(self, key, max(getattr(self, key), _LEVELS[value]))

    def _extra_reviews(self):
        full = delta = 0
        for runs in self.reviews.values():
            baseline = min(review[0] for review in runs.values())
            for at, recent, is_full in runs.values():
                if recent and at != baseline:
                    full += is_full
                    delta += not is_full
        return full, delta

    def finish(self, weights):
        full, delta = self._extra_reviews()
        blocking = len(self.blocked) + full + delta + self.escalation + len(self.owners)
        reach = len(self.repos) + len(self.threads)
        self.score = math.fsum(value * weights[key] for key, value in (
            ("recurrence", self.recurrence), ("blocking", blocking), ("severity", self.priority), ("reach", reach)
        )) / ((self.effort or 1) * (self.risk or 1))
        reasons = (
            (weights["blocking"] * len(self.blocked), f"blocks {len(self.blocked)} item(s)/PR(s)"),
            (weights["blocking"] * full, f"{full} extra full review(s)"),
            (weights["blocking"] * delta, f"{delta} extra delta review(s)"),
            (weights["blocking"] * self.escalation, f"{self.escalation} escalation(s)"),
            (weights["blocking"] * len(self.owners), f"{len(self.owners)} owner interruption(s)"),
            (weights["recurrence"] * self.recurrence, f"{self.occurrences} occurrence(s), decay {self.recurrence:.2f}"),
            (weights["severity"] * self.priority, f"P{4 - self.priority}"),
            (weights["reach"] * reach, f"{len(self.repos)} repo(s), {len(self.threads)} thread(s)"),
        )
        self.reasons = tuple(reason for points, reason in sorted(reasons, key=lambda pair: -pair[0]) if points > 0)[:3]


class Backlog:
    def __init__(self, core, assets, ap, now, *, repo=None, states=None, options=None):
        self.core, self.now = core, now
        self.aliases = core._repo_aliases(assets)
        self.options = options if options is not None else core._board_options(assets, {})
        self.target = self.repo(repo)
        upstream = core._sibling_module("orch_retro_upstream")
        self.routes = upstream.component_routes(core, upstream.configured_repos(core, assets), self.aliases)
        self.forge_target = core._forge_repo(repo)
        self.states = self._cached_states(ap)
        self.states.update({key: (state, True) for key, state in (states or {}).items()})
        self.states_by_repo = defaultdict(list)
        for (qualified, number), observation in self.states.items():
            self.states_by_repo[self.repo(qualified), number].append(observation)
        self.items = {}
        self.closed = set()
        self.groups = defaultdict(set)
        self.linked_at = {}
        self.excluded = {}
        self.filing_refs = {}
        self.filing_lines = defaultdict(set)
        self.plan_keys = {}
        self.issue_repos = defaultdict(set)
        self.plan_blocks = defaultdict(set)
        self.plan_owner_blocks = defaultdict(set)
        self.weights = WEIGHTS.copy()
        configured = core._preference(assets, "backlog.weights")
        if valid_weights(configured):
            self.weights.update(configured)
        # Rescale very large configured weights together to keep arithmetic finite.
        scale = max(1, max(self.weights.values()) / 1e100)
        self.weights = {key: value / scale for key, value in self.weights.items()}
        half_life = core._preference(assets, "backlog.half_life_days")
        self.half_life = half_life if positive_number(half_life) else HALF_LIFE_DAYS
        window = core._preference(assets, "backlog.blocking_window_days")
        self.blocking_window = window if positive_number(window) else BLOCKING_WINDOW_DAYS

    def repo(self, raw):
        if isinstance(raw, str) and raw:
            return self.core._alias_repo(self.core._repo_key(raw), self.aliases).casefold()

    def _cached_states(self, ap):
        forge = self.core._sibling_module("orch_item_refs")
        cache = forge._read_forge_cache(self.core, forge._forge_cache_path(ap))
        observations = {}
        for repo, entries in cache.items():
            if not (qualified := self.core._forge_repo(repo)):
                continue
            for number, entry in self.core._map(entries).items():
                entry = self.core._map(entry)
                state = entry.get("state")
                if not isinstance(number, str) or not re.fullmatch(_NUMBER, number):
                    continue
                if state == "open":
                    stamp = self.core._ts(entry, require_offset=True)
                    if stamp and stamp <= self.now:
                        fresh = (self.now - stamp).total_seconds() < self.options["forge_cache_ttl_seconds"]
                        observations[qualified, int(number)] = state, fresh
                elif state in ("closed", "merged"):
                    observations[qualified, int(number)] = state, False
        return observations

    def key(self, raw, repo, *, legacy=False):
        parsed = issue_ref(self.core, raw, legacy=legacy)
        if parsed:
            qualified, number = parsed
            if self.forge_target and qualified and qualified != self.forge_target and self.repo(qualified) == self.target:
                return qualified, number
            return self._issue_repo(qualified, repo), number

    def _issue_repo(self, qualified, repo):
        if not qualified:
            return repo
        if "/" not in qualified and repo and qualified.endswith("-" + repo):
            return repo
        if self.forge_target and qualified == self.forge_target.replace("/", "-"):
            return self.target
        return self.repo(qualified)

    def _forge_observation(self, ref, number, repo):
        if ref:
            return self.states.get((ref, number), (None, False))
        matches = self.states_by_repo.get((repo, number), ())
        return matches[0] if len(matches) == 1 else (None, False)

    def _closed_in_forge(self, ref, number, repo):
        state, _ = self._forge_observation(ref, number, repo)
        return state in ("closed", "merged")

    def _row_refs(self, text, default):
        for match in self.core._forge_matches(text):
            if match["url"] and "/pull/" in match[0].casefold():
                continue
            repo = match["url"] or match["repo"] or default
            if self.forge_target and repo and repo.casefold() != self.forge_target and self.repo(repo) == self.target:
                continue
            refs, _ = self.core._forge_refs(match[0], repo or "local/unknown",
                                           self.options["forge_batch_size"])
            yield from ((repo, number) for _, number in sorted(refs))

    def add_plan(self, plan, snapshot, name, *, implicit_repo=None):
        if not plan["span"]:
            return
        default = self.core._plan_repo(plan, self.options)
        repo = self.repo(default or snapshot.get("repo")) or implicit_repo
        rows = [dict(row) for row in self.core._item_rows(plan) if row["wide"]]
        self.core._project_items(rows, self.options)
        dependencies = defaultdict(set)
        identities = {}
        holds = plan.get("pause_records", (None, {}))[1]
        for row in rows:
            parsed = list(self._row_refs(row["ref"], default))
            identities[row["line"]] = parsed
            if plan["closed"] or row["group"] == "done":
                row["backlog_done"] = True
                self.closed.update((self.repo(qualified) or repo, number) for qualified, number in parsed)
                continue
            all_refs, complete = self.core._forge_refs(row["ref"], default or "local/unknown",
                                                       self.options["forge_batch_size"])
            if complete and all_refs and all(self._closed_in_forge(
                    None if qualified == "local/unknown" else qualified, number, repo) for qualified, number in all_refs):
                row["backlog_done"] = True
                continue
            target = (name, row["id"])
            for dep in row["after"]:
                dependencies[dep].add(target)
            pause = self.core._sibling_module("orch_pause")
            if scope := pause.pause_scope(self.core, plan, ref=row["id"]):
                cited = (holds[scope],)
            else:
                cited = ()
            if row["readiness"] == "blocked":
                cited += (row["state"], row["note"], row["decision"] or "")
            for qualified, number in (ref for source in cited for ref in self._row_refs(source, default)):
                key = self.repo(qualified) or repo, number
                if (qualified, number) not in parsed:
                    self.plan_blocks[key].add(target)
                    if row["needs"] or row["group"] == "needs-owner":
                        self.plan_owner_blocks[key].add(target)
        for row in rows:
            for qualified, number in identities[row["line"]]:
                self._plan_item(plan, name, row, (self.repo(qualified) or repo, number),
                                qualified, dependencies, repo)

    def _plan_item(self, plan, name, row, key, qualified, dependencies, repo):
        if not key[0] or row.get("backlog_done") or self._closed_in_forge(qualified, key[1], key[0]):
            return
        item = self.items.setdefault(key, Item(key))
        self.plan_keys.setdefault((name, row["id"]), set()).add(key)
        if qualified:
            self.issue_repos[key].add(qualified)
        item.scope.add(name)
        item.repos.add(repo or key[0])
        item.threads.update(row["threads"])
        item.plan_ready.append(row["readiness"] == "ready" and not self.core.plan_hold(plan, ref=row["id"]))
        item.blocked.update(dependencies[row["id"]])
        item.blocked.discard((name, row["id"]))
        if row["needs"] or row["group"] == "needs-owner":
            item.owners.add((name, row["id"]))
        note = row["note"]
        priority = _PRIORITY.search(note)
        item.metadata({"severity": priority[0].upper() if priority else None,
                       **{key.lower(): value.lower() for key, value in _COST.findall(note)}})

    def add_ledger(self, entries, *, closed=(), numbered=True, score=True):
        dated = [(pos + 1, row, stamp) for pos, row in entries if row.get("event") in _LEDGER_EVENTS
                 and (stamp := self.core._ts(row)) and stamp <= self.now]
        explicitly_closed = {self.key(_stored_issue(ref), self.target, legacy=True) for ref in closed}
        self.closed.update(explicitly_closed)
        for key in explicitly_closed:
            self.items.pop(key, None)
        self._index_links(dated, numbered)
        if self.items:
            self._index_groups(dated)
            if score:
                self._score_ledger(dated)

    def _index_links(self, dated, numbered):
        retro = self.core._sibling_module("orch_retro")
        latest = {id(row) for row in retro._retro_filings(row for _, row, _ in dated).values()}
        for line, row, stamp in dated:
            event = row["event"]
            if event == "filing":
                if id(row) not in latest or row.get("released"):
                    continue
            elif event not in ("friction", "retro-upstream") and not _failure(row):
                continue
            repo = self.repo(row.get("repo"))
            if not (key := self.key(_stored_issue(row.get("issue")), repo, legacy=True)):
                continue
            self._ledger_item(key, row)
            _remember_first(self.linked_at, key, (stamp, line))
            if event != "filing":
                continue
            self.filing_refs[repo, row["ref"]] = key
            lines = row.get("rows")
            if numbered and isinstance(lines, list):
                for index in lines:
                    if type(index) is int:
                        self.filing_lines[index].add(key)

    def _index_groups(self, dated):
        for line, row, stamp in dated:
            if row["event"] != "friction" and not _failure(row):
                continue
            if not (key := self.match(row, line, inferred=False)):
                continue
            direct = self.key(_stored_issue(row.get("issue")) or row.get("ref"), self.repo(row.get("repo")), legacy=True)
            if direct == key:
                _remember_first(self.linked_at, key, (stamp, line))
            if group := _group(row):
                self.groups[self._group_scope(row), group].add(key)

    def _score_ledger(self, dated):
        attributed = defaultdict(dict)
        matched = {}
        for line, row, stamp in dated:
            if row["event"] != "friction" and not _failure(row):
                continue
            if key := self.match(row, line, stamp=stamp):
                matched[line] = key
                if context := self._context(row):
                    _remember_first(attributed[context], key, (stamp, line))
        pending_gates, owner_holds = {}, {}
        for line, row, stamp in dated:
            self._score_row(row, (stamp, line), matched.get(line), attributed, pending_gates, owner_holds)
        for (_, context), key in pending_gates.items():
            if context and not self._closed_context(context):
                self.items[key].blocked.add(context)
        for key, item in self.items.items():
            item.blocked.update(self.plan_blocks[key])
            item.owners.update(self.plan_owner_blocks[key])
            if key in owner_holds:
                item.owner_held = True
                item.owners.add(owner_holds[key])

    def _ledger_item(self, key, row):
        qualified = issue_ref(self.core, _stored_issue(row.get("issue")), legacy=True)[0]
        forge = self.core._forge_repo(qualified) or (self.forge_target if key[0] == self.target else None)
        state, fresh = self._forge_observation(forge, key[1], key[0])
        if state in ("closed", "merged"):
            self.items.pop(key, None)
            self.closed.add(key)
        item = self.items.get(key)
        if item is None:
            if not key[0]:
                return
            if key in self.closed or state != "open":
                self.excluded[key] = "closed" if key in self.closed else "unknown"
                return
            item = self.items[key] = Item(key, unverified=not fresh)
        elif fresh:
            item.unverified = False
        self.excluded.pop(key, None)
        if qualified:
            self.issue_repos[key].add(qualified)
        item.metadata(row)

    def _closed_context(self, context):
        repo, ref = context
        parsed = issue_ref(self.core, ref)
        if parsed:
            _, number = parsed
            return (repo, number) in self.closed or self._closed_in_forge(None, number, repo)
        return False

    def _context(self, row):
        ref = row.get("ref")
        if not isinstance(ref, str) or not ref:
            return None
        repo = self.repo(row.get("repo"))
        if row.get("event") == "gate":
            raw_repo, _, ref = ref.partition("/")
            repo = self.repo(raw_repo)
        if qualified := self.core._LANDING_ITEM.fullmatch(ref):
            repo, ref = self.repo(qualified["repo"]), "#" + qualified["item"]
        elif number := re.fullmatch(r"(?:PR[- #]|#)([0-9]+)", ref, re.I):
            ref = "#" + number[1]
        elif pr := re.fullmatch(r"https:-github\.com-([\w.-]+)-pull-([0-9]+)", ref, re.I):
            repo, ref = self._issue_repo(pr[1].casefold(), repo), "#" + pr[2]
        return (repo, cleaned.casefold()) if (cleaned := self.core._ledger_ref_key(ref)) else None

    def _group_scope(self, row):
        component = row.get("component")
        route = self.routes.get(component) if isinstance(component, str) else None
        return self.repo(route or row.get("repo"))

    def match(self, row, line=None, *, inferred=True, stamp=None):
        repo = self.repo(row.get("repo"))
        if row.get("issue"):
            key = self.key(_stored_issue(row.get("issue")), repo, legacy=True)
            return key if key in self.items else None
        raw = row.get("ref")
        ref = raw if isinstance(raw, str) else ""
        scoped = self.filing_lines.get(line, ())
        if len(scoped) > 1:
            return None
        if linked := (next(iter(scoped)) if scoped else self.filing_refs.get((repo, ref))):
            return linked if linked in self.items else None
        if row.get("unlinked"):
            return None
        key = self.key(ref, repo, legacy=True)
        if key in self.items:
            return key
        if inferred and (stamp := stamp or self.core._ts(row)):
            at = (stamp, math.inf if line is None else line)
            keys = [key for key in self.groups.get((self._group_scope(row), _group(row)), ())
                    if key in self.linked_at and self.linked_at[key] < at]
            if len(keys) == 1:
                return keys[0]

    def _score_row(self, row, at, key, attributed, pending, owner_holds):
        event = row["event"]
        stamp, line = at
        recurrence = event == "friction" or _failure(row)
        if not recurrence:
            key = self.match(row, line, inferred=False)
        context = self._context(row)
        gate = row.get("gate")
        is_landing = event == "gate" and isinstance(gate, str) and (gate == "land-check" or gate.startswith("land-check-"))
        if is_landing and str(row.get("reason", "")).startswith("resolved-"):
            pending.pop((gate, context), None)
            return
        causes = attributed.get(context, {})
        if not key and (is_landing or event in ("review-round", "escalate")) and len(causes) == 1 and not row.get("issue"):
            key = next(iter(causes))
        if key is None:
            return
        item = self.items[key]
        if recurrence or event == "select":
            item.metadata(row if event == "friction" else {k: v for k, v in row.items() if k != "effort"})
        if repo := context[0] if context else self.repo(row.get("repo")):
            item.repos.add(repo)
        if isinstance(thread := row.get("thread"), str) and thread:
            item.threads.add(thread)
        age = (self.now - stamp).total_seconds() / _SECONDS_PER_DAY
        if recurrence:
            item.occurrences += 1
            item.recurrence += 2 ** (-age / self.half_life)
        first = causes.get(key)
        recent_cost = age <= self.blocking_window and first is not None and at > first
        if event == "review-round" and context:
            run = row.get("run_id")
            identity = run if isinstance(run, str) and run else line
            _remember_first(item.reviews[context], identity, (at, recent_cost, not row.get("delta_from")))
        if event == "escalate" and age <= self.blocking_window and (first is None or at > first):
            item.escalation += 1
        if event in ("dispatch", "dispatch-exempt", "dispatch-hold"):
            self._dispatch_cost(item, row, age, context, owner_holds)
        if is_landing:
            pending[gate, context] = key

    def _dispatch_cost(self, item, row, age, context, owner_holds):
        event = row["event"]
        if event == "dispatch-hold":
            retro = self.core._sibling_module("orch_retro")
            window = 1 + retro._hold_dedupe_window(self.core, row).total_seconds() / _SECONDS_PER_DAY
            if row.get("needs_owner") and age < window:
                owner_holds[item.ref] = context
        elif row.get("needs_owner"):
            owner_holds[item.ref] = context
        else:
            owner_holds.pop(item.ref, None)
            item.dispatched |= age < 1

    def state_note(self):
        reasons = [reason for key, reason in self.excluded.items() if key[0] == self.target]
        counts = []
        for reason, description in (("closed", "closed"), ("unknown", "without a forge observation")):
            if count := reasons.count(reason):
                counts.append(f"{count} {description}")
        sections = ["backlog: skipped " + ", ".join(counts)] if counts else []
        if "unknown" in reasons or any(item.unverified and key[0] == self.target for key, item in self.items.items()):
            sections.append(_VERIFY_ISSUE_STATE)
        return "; ".join(sections)

    def ranked(self, plan=None):
        items = [item for key, item in self.items.items() if (not self.target or key[0] == self.target)
                 and (not plan or plan in item.scope)]
        for item in items:
            item.finish(self.weights)
        return sorted(items, key=lambda item: (-item.score, item.ref[1], item.ref[0]))


def _active_tail_entries(core, path):
    with core._ledger._ledger_snapshot(path, binary=True) as (archives, source):
        if source is None:
            return [], False
        end = source.seek(0, os.SEEK_END)
        start = max(0, end - _ACTIVE_TAIL_BYTES)
        # Include the preceding byte to distinguish a row boundary from a partial row.
        source.seek(max(0, start - 1))
        lines = source.read(end - source.tell()).splitlines()
    if start:
        lines = lines[1:]
    entries = []
    for pos, line in enumerate(lines):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict) and row.get("event") in _LEDGER_EVENTS:
            entries.append((pos, row))
    # Absolute filing positions need the entire ledger, including any archives.
    return entries, not (start or archives)


def load(core, a, assets, ap, now, *, repo, plans=None, states=None, closed=(), extra_plan=None,
         options=None, entries=None, active_tail=False, score=True):
    backlog = Backlog(core, assets, ap, now, repo=repo, states=states, options=options)
    path = core._plans_dir(a, ap)
    if plans is None:
        try:
            names = os.listdir(path)
        except FileNotFoundError:
            names = []
        plans = {}
        for name, plan_file, snapshot_file in core._board_paths(path, names):
            if plan_file:
                try:
                    plan = core.read_pause_plan(plan_file)
                    snapshot = core._read_snapshot(snapshot_file) if snapshot_file else {}
                except FileNotFoundError:
                    continue
                plans[name] = plan, snapshot
    if extra_plan:
        name, (plan, _) = extra_plan
        if name not in plans or os.path.realpath(plans[name][0]["path"]) != plan["path"]:
            plans = {**plans, name: extra_plan[1]}
    for name, (plan, snapshot) in plans.items():
        implicit_repo = backlog.target if extra_plan and extra_plan[0] == name else None
        backlog.add_plan(plan, snapshot, name, implicit_repo=implicit_repo)
    numbered = True
    if entries is None:
        ledger = core._opt_str(a, "ledger") or core.def_ledger(ap)
        if active_tail:
            entries, numbered = _active_tail_entries(core, ledger)
        else:
            entries = core._ledger_entries(ledger, strict=True)
    backlog.add_ledger(entries, closed=closed, numbered=numbered, score=score)
    return backlog


def _line(item):
    label = f"#{item.ref[1]}: " + ("unverified, " if item.unverified else "")
    return label + (", ".join(item.reasons) if item.reasons else "no ranking signals")


def backlog_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    now = core.get_now(a.now)
    name = extra_plan = None
    try:
        if a.plan:
            path = core._item_path(a, a.plan, ap)
            plan = core.read_pause_plan(path)
            name = os.path.basename(path).removesuffix(".md")
            extra_plan = name, (plan, {})
        backlog = load(core, a, core._assets_at(ap), ap, now, repo=a.repo,
                       extra_plan=extra_plan)
    except (OSError, ValueError, core.PauseStateError):
        print("note: unable to read backlog evidence; check access to the assets, plans and ledger")
        core._action("none")
        return 1
    ranked = backlog.ranked(name)
    note = None if name else backlog.state_note()
    if note:
        print("note: " + note)
    for line in core._capped(map(_line, ranked), limit=core.CAP - bool(note)):
        print(line)
    number = next((item.ref[1] for item in ranked if item.can_dispatch()), None)
    core._action(f"dispatch #{number} next" if number is not None else "none")
    return 0


def friction_advice(core, a, assets, now, entry):
    if not issue_ref(core, entry["ref"], legacy=True) and not _group(entry):
        return None
    ap = core._opt_str(a, "assets") or core.def_assets()
    with suppress(OSError, ValueError, core.PauseStateError):
        backlog = load(core, a, assets, ap, now, repo=entry["repo"], active_tail=True, score=False)
        if (key := backlog.match(entry)) and not backlog.items[key].unverified:
            repo, number = key
            target = f"#{number}"
            if repo != backlog.target:
                raw = next((repo for repo in sorted(backlog.issue_repos[key]) if core._forge_repo(repo)), None)
                if not raw:
                    return None
                target = raw + target
            command = core._orch_command(a, "log", "--event", "friction", "--issue", target, "--repo", entry["repo"],
                                         "--ref", entry["ref"], "--note", entry["note"],
                                         preserve=("category", "severity", "component", "run_id", "repo_dir",
                                                   "assets", "ledger", "now"))
            return f"attach this occurrence to the open issue: {command}"


def retro_advice(core, a, assets, ap, now, repo, entries, rows):
    with suppress(OSError, ValueError, core.PauseStateError):
        backlog = load(core, a, assets, ap, now, repo=repo, entries=entries, closed=core._closed_issues(a))
        ranked = backlog.ranked()
        note = backlog.state_note()
        if ranked:
            matches = {key for row in rows if not row.get("issue") and (key := backlog.match(row, row["line"]))}
            top = ranked[0]
            label = f"#{top.ref[1]}" + (" (unverified)" if top.unverified else "")
            reference = "backlog: " + (_line(top) if core._FULL else label)
            if top.unverified and not core._FULL:
                return f"{reference}; {_VERIFY_ISSUE_STATE}"
            if match := next((item for item in ranked if not item.unverified and item.ref in matches), None):
                reference += f"; use log --event friction --issue '#{match.ref[1]}' for matching new occurrences"
            return reference + (f" | {note}" if core._FULL and note else "")
        return note or ""
    return ""
