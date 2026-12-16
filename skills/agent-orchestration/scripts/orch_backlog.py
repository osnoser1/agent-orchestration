"""Rank locally tracked issues using plan, retro and ledger evidence."""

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
AUTO_SIGNAL_THRESHOLD = 2
_SECONDS_PER_DAY = 86400
_CLOSED_STATES = ("closed", "merged")
_VERIFY_ISSUE_STATE = "add issue refs to a plan and run orch.py board --reconcile"
_LEVELS = {"low": 1, "medium": 2, "high": 3}
_ISSUE_FIELDS = re.compile(r"^[ \t]*(Priority|Reach|Recurs|Effort):[ \t]*([^\r\n]*)$", re.I | re.M)
_PRIORITY_DEFAULTS = {"enabled": True, "default_reach": "repo", "skill_reach": 2,
                      "thresholds": {"P0": 20, "P1": 10, "P2": 5}}

def issue_fields(body):
    """Keep only unambiguous supported values, never issue body text."""
    found = defaultdict(list)
    if isinstance(body, str):
        for match in _ISSUE_FIELDS.finditer(body):
            found[match[1].lower()].append(match[2].strip().lower())
    allowed = {"priority": {"p0", "p1", "p2", "p3"}, "reach": {"skill", "repo"},
               "recurs": {"by-design"}, "effort": {"s", "m", "l"}}
    return {key: values[0] for key, values in found.items() if len(values) == 1 and values[0] in allowed[key]}

def priority_valid(key, value):
    return ((key == "enabled" and type(value) is bool)
            or (key == "default_reach" and value in ("repo", "skill"))
            or (key == "skill_reach" and type(value) is int and 1 < value <= 1000)
            or (key == "thresholds" and isinstance(value, dict) and value.keys() <= {"P0", "P1", "P2"}
                and all(positive_number(v) and v <= 1e100 for v in value.values())))

def priority_config(core, assets, policy):
    cfg = dict(_PRIORITY_DEFAULTS)
    project = core._map(policy.get("Priority"))
    invalid = False
    local_values = {"enabled": core._preference(assets, "priority.enabled"),
                    "default_reach": core._preference(assets, "priority.default_reach"),
                    "skill_reach": core._preference(assets, "priority.skill_reach"),
                    "thresholds": core._preference(assets, "priority.thresholds")}
    for source in (local_values, project):
        for key in cfg:
            value = source.get(key)
            if value is not None and not priority_valid(key, value):
                invalid = True
            elif value is not None:
                cfg[key] = {**cfg[key], **value} if key == "thresholds" else value
    levels = cfg["thresholds"]
    if invalid or not levels["P0"] >= levels["P1"] >= levels["P2"]:
        cfg["enabled"] = False
    return cfg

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

def positive_int(value):
    return type(value) is int and value > 0

def preference_errors(core, assets):
    fields = (
        ("signal_dedup_hours", core._preference(assets, "backlog.signal_dedup_hours"), positive_number, "positive finite number"),
        ("auto_signal_threshold", core._preference(assets, "backlog.auto_signal_threshold"), positive_int, "positive integer"),
        ("half_life_days", core._preference(assets, "backlog.half_life_days"), positive_number, "positive finite number"),
        ("blocking_window_days", core._preference(assets, "backlog.blocking_window_days"), positive_number, "positive finite number"),
        ("weights", core._preference(assets, "backlog.weights"), valid_weights,
         "map of recurrence, blocking, severity and reach to non-negative finite numbers"),
    )
    errors = [f"assets preferences.backlog.{key}: expected {expected}"
              for key, value, valid, expected in fields if value is not None and not valid(value)]
    values = {"enabled": core._preference(assets, "priority.enabled"),
              "default_reach": core._preference(assets, "priority.default_reach"),
              "skill_reach": core._preference(assets, "priority.skill_reach"),
              "thresholds": core._preference(assets, "priority.thresholds")}
    for key, value in values.items():
        if value is not None and not priority_valid(key, value):
            errors.append(f"assets preferences.priority.{key}: invalid value; fix the setting and rerun orch.py check")
    return errors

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
    stale_state: str = ""
    escalation: int = 0
    occurrences: int = 0
    recurrence: float = 0
    priority: int = 0
    effort: int = 0
    risk: int = 0
    score: float = 0
    level_score: float = 0
    neutral_effort: bool = False
    priority_config: dict = field(default_factory=dict)
    reasons: tuple = ()
    opened: object = None
    qualified: str = ""
    signatures: set = field(default_factory=set)
    window_count: int = 0
    last_seen: object = None
    closed_ref: str = ""
    filed_priority: str = ""
    issue_reach: str = ""
    by_design: bool = False
    structural_added: bool = False
    skill_reach: int = 0

    def can_dispatch(self):
        return (not (self.stale_state or self.dispatched or self.owner_held)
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
        reach = max(len(self.repos), self.skill_reach) + len(self.threads)
        effort = self.effort or (2 if self.neutral_effort else 1)
        self.score = math.fsum(value * weights[key] for key, value in (
            ("recurrence", self.recurrence), ("blocking", blocking), ("severity", self.priority), ("reach", reach)
        )) / (effort * (self.risk or 1))
        self.level_score = self.score * effort / 2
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
    def __init__(self, core, assets, ap, now, *, repo, policy=None):
        self.core, self.now = core, now
        self.aliases = core._repo_aliases(assets)
        self.options = core._board_options(assets, {})
        self.target = self.repo(repo)
        self.priority_config = priority_config(core, assets, policy or {})
        self.global_priority_config = priority_config(core, assets, {})
        self.policy_repo = self.repo((policy or {}).get("_priority_repo"))
        self.policy_forge = (policy or {}).get("_priority_forge")
        upstream = core._sibling_module("orch_retro_upstream")
        self.routes = upstream.component_routes(core, upstream.configured_repos(core, assets), self.aliases)
        self.forge_target = core._forge_repo(repo)
        self.signals, self.closed_signatures = {}, {}
        self.signatures = {}
        self.opened = {}
        self.issue_metadata = {}
        self.missing = {}
        self.states = self._cached_states(ap)
        self.state_repos = defaultdict(list)
        for qualified, number in self.states:
            self.state_repos[self.repo(qualified), number].append(qualified)
        self.items = {}
        self.closed = set()
        self.groups = defaultdict(set)
        self.linked_at = {}
        self.excluded = {}
        self.filing_refs = {}
        self.filing_lines = defaultdict(set)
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
        dedup = core._preference(assets, "backlog.signal_dedup_hours")
        self.signal_dedup_hours = dedup if positive_number(dedup) else 24
        threshold = core._preference(assets, "backlog.auto_signal_threshold")
        self.threshold = threshold if positive_int(threshold) else AUTO_SIGNAL_THRESHOLD

    def repo(self, raw):
        if isinstance(raw, str) and raw:
            return self.core._alias_repo(self.core._repo_key(raw), self.aliases).casefold()

    def _cached_states(self, ap):
        forge = self.core._sibling_module("orch_item_refs")
        cache = forge._read_forge_cache(self.core, forge._forge_cache_path(ap))
        observations = {}
        signal = self.core._sibling_module("orch_friction_signal")
        for repo, entries in sorted(cache.items()):
            if not (qualified := self.core._forge_repo(repo)):
                continue
            for number, entry in self.core._map(entries).items():
                entry = self.core._map(entry)
                state = entry.get("state")
                if state not in ("open", *_CLOSED_STATES) or not isinstance(number, str) or not re.fullmatch(_NUMBER, number):
                    continue
                stamp = self.core._ts(entry, require_offset=True)
                age = (self.now - stamp).total_seconds() if stamp else None
                if state == "open" and (age is None or age < 0):
                    continue
                fresh = age is not None and 0 <= age < self.options["forge_cache_ttl_seconds"]
                identity = qualified, int(number)
                observations[identity] = state, fresh
                created = self.core._ts({"ts": entry.get("created_at")}, require_offset=True)
                if state == "open":
                    self.opened[identity] = created if created and created <= self.now else None
                self.issue_metadata[identity] = self.core._map(entry.get("priority_fields"))
                signal.index_cached_signatures(self, entry, identity)
        return observations

    def key(self, raw, repo, *, legacy=False):
        parsed = issue_ref(self.core, raw, legacy=legacy)
        if parsed:
            qualified, number = parsed
            if self.forge_target and qualified and qualified != self.forge_target and self.repo(qualified) == self.target:
                return qualified, number
            resolved = self._issue_repo(qualified, repo)
            if not self.forge_target and self.core._forge_repo(qualified) and len(self.state_repos[resolved, number]) > 1:
                return qualified, number
            return resolved, number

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
            return self.states.get((ref.casefold(), number), (None, False))
        matches = self.state_repos.get((repo, number), ())
        return self.states[matches[0], number] if len(matches) == 1 else (None, False)

    def _closed_in_forge(self, ref, number, repo, *, fresh_only=False):
        state, fresh = self._forge_observation(ref, number, repo)
        return state in _CLOSED_STATES and (fresh or not fresh_only)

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
                    None if qualified == "local/unknown" else qualified, number, repo, fresh_only=True)
                    for qualified, number in all_refs):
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
        if not key[0] or row.get("backlog_done"):
            return
        state, fresh = self._forge_observation(qualified, key[1], key[0])
        if state in _CLOSED_STATES and fresh:
            return
        item = self.items.setdefault(key, Item(key))
        if state in _CLOSED_STATES:
            item.stale_state = state
        self._observe_item(item, qualified, state)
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

    def _observe_item(self, item, qualified, state):
        if not qualified:
            matches = self.state_repos.get(item.ref, ())
            qualified = matches[0] if len(matches) == 1 else None
        if qualified:
            item.qualified = qualified
            item.opened = self.opened.get((qualified, item.ref[1]))
            item.priority_config = self.core._sibling_module("orch_backlog_board").item_config(self, item)
            if item.priority_config["enabled"]:
                raw = self.issue_metadata.get((qualified, item.ref[1]), {})
                fields = issue_fields("\n".join(f"{key}: {value}" for key, value in raw.items()
                                                 if isinstance(key, str) and isinstance(value, str)))
                filed = fields.get("priority", "").upper()
                if filed in ("P0", "P1", "P2", "P3"):
                    item.filed_priority = filed
                    item.metadata({"severity": filed})
                item.issue_reach = fields.get("reach") or item.priority_config["default_reach"]
                item.skill_reach = item.priority_config["skill_reach"] if item.issue_reach == "skill" else 0
                item.by_design = fields.get("recurs") == "by-design"
                effort = {"s": "low", "m": "medium", "l": "high"}.get(fields.get("effort"))
                if effort:
                    item.metadata({"effort": effort})
        if state is None:
            self.missing[item.ref] = qualified
        else:
            self.missing.pop(item.ref, None)

    def _index_signatures(self, dated):
        signal = self.core._sibling_module("orch_friction_signal")
        active = {}
        for signature, (repo, number) in self.signatures.items():
            key = self.key(f"{repo}#{number}", self.target)
            if key in self.closed:
                continue
            self._ledger_item(key, {"issue": f"{repo}#{number}"})
            if item := self.items.get(key):
                item.signatures.add(signature)
                active[signature] = key
        self.signatures = active
        for _, row, stamp in dated:
            signature = row.get("signature")
            if row["event"] != "friction" or not signal.valid_signature(signature) or row.get("issue") or row.get("unlinked"):
                continue
            if signature not in active:
                if (closed_ref := signal.closed_reference(self.closed_signatures.get(signature), stamp)) is None:
                    continue
                item = self.signals.setdefault(signature, Item(("", 0)))
                item.closed_ref = closed_ref
                self._recurrence(item, stamp)

    def _recurrence(self, item, stamp):
        age = (self.now - stamp).total_seconds() / _SECONDS_PER_DAY
        item.occurrences += 1
        item.recurrence += 2 ** (-age / self.half_life)
        if age <= self.blocking_window:
            item.window_count += 1
        item.last_seen = max(item.last_seen or stamp, stamp)

    def quiet(self, item):
        return bool(item.opened and not item.window_count
                    and (self.now - item.opened).total_seconds() / _SECONDS_PER_DAY >= self.blocking_window)

    def add_ledger(self, entries, *, closed=()):
        events = self.core._sibling_module("orch_selection_history").BACKLOG_EVENTS
        dated = [(pos + 1, row, stamp) for pos, row in entries if row.get("event") in events
                 and (stamp := self.core._ts(row)) and stamp <= self.now]
        friction = self.core._sibling_module("orch_friction_signal")
        dated = friction.distinct_occurrences(self.core, dated, self.repo, self.signal_dedup_hours)
        explicitly_closed = {self.key(_stored_issue(ref), self.target, legacy=True) for ref in closed}
        self.closed.update(explicitly_closed)
        for key in explicitly_closed:
            self.items.pop(key, None)
        self._index_links(dated)
        self._index_signatures(dated)
        if self.items:
            self._index_groups(dated)
            self._score_ledger(dated)

    def _index_links(self, dated):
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
            if isinstance(lines, list):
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
        if state is None:
            self.missing[key] = forge
        closed = state in _CLOSED_STATES
        if closed and fresh:
            self.items.pop(key, None)
            self.closed.add(key)
        item = self.items.get(key)
        if item is None:
            if not key[0]:
                return
            if key in self.closed or state != "open":
                self.excluded[key] = "closed" if key in self.closed or closed else "unknown"
                return
            item = self.items[key] = Item(key, stale_state="" if fresh else state)
        elif closed:
            item.stale_state = state
        elif fresh and item.stale_state == "open":
            item.stale_state = ""
        self.excluded.pop(key, None)
        self._observe_item(item, forge, state)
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

    def match(self, row, line, *, inferred=True, stamp=None):
        repo = self.repo(row.get("repo"))
        if isinstance(source_signature := row.get("friction_signature"), str) and source_signature in self.signatures:
            return None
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
        if isinstance(signature := row.get("signature"), str):
            return self.signatures.get(signature)
        key = self.key(ref, repo, legacy=True)
        if key in self.items:
            return key
        if inferred and (stamp := stamp or self.core._ts(row)):
            at = (stamp, line)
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
            self._recurrence(item, stamp)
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

    def state_note(self, ranked, *, plan=None):
        reasons = [reason for key, reason in self.excluded.items() if not plan and key[0] == self.target]
        counts = []
        for reason, description in (("closed", "closed"), ("unknown", "without a forge observation")):
            if count := reasons.count(reason):
                counts.append(f"{count} {description}")
        sections = ["backlog: skipped " + ", ".join(counts)] if counts else []
        if stale_closures := sum(item.stale_state in _CLOSED_STATES and bool(item.scope) for item in ranked):
            sections.append(f"{stale_closures} plan issue(s) with a stale forge closure")
        if "unknown" in reasons or any(item.stale_state for item in ranked):
            sections.append(_VERIFY_ISSUE_STATE)
        return "; ".join(sections)

    def ranked(self, plan=None):
        items = [item for key, item in self.items.items() if (not self.target or key[0] == self.target)
                 and (not plan or plan in item.scope)]
        for item in items:
            item.neutral_effort = item.priority_config.get("enabled", self.global_priority_config["enabled"])
            if item.by_design and not item.structural_added:
                item.recurrence += self.threshold
                item.occurrences += self.threshold
                item.structural_added = True
            item.finish(self.weights)
        if any(item.priority_config.get("enabled", self.global_priority_config["enabled"]) for item in items):
            level = self.core._sibling_module("orch_backlog_board").effective_priority
            return sorted(items, key=lambda item: (level(item, item.priority_config or self.global_priority_config) or "P3", -item.score, item.ref[1], item.ref[0]))
        return sorted(items, key=lambda item: (-item.score, item.ref[1], item.ref[0]))

def load(core, a, assets, ap, now, *, repo, closed=(), extra_plan=None, entries=None, plans=None, policy=None):
    if policy is None:
        policy_root = core._opt_str(a, "repo_dir")
        if getattr(a, "cmd", "") == "board":
            policy_root = policy_root or core._opt_str(a, "repo")
        _, source = core._policy_module._selected_repo_policy(core, policy_root or core._default_repo_dir(), check_fs=False)
        if source.get("read_error"):
            raise core._policy_module.PolicyReadError(policy_root)
        policy = {key: value for key, value in source["parsed"].items() if value is not None}
        policy["_priority_repo"] = core._log_repo(None, core._repo_aliases(assets), policy_root)
        rc, url = core._git(policy_root or core._default_repo_dir(), "remote", "get-url", "origin")
        remote = core._landing_remote_repo(url.strip()) if not rc else None
        policy["_priority_forge"] = core._forge_repo(remote.removeprefix("github.com/")) if remote and remote.startswith("github.com/") else None
        if "Priority" in source.get("invalid_fields", ()):
            policy["Priority"] = {"enabled": False}
    backlog = Backlog(core, assets, ap, now, repo=repo, policy=policy)
    if plans is None:
        plans = core._sibling_module("orch_backlog_board").load_plans(core, a, ap)
    if extra_plan:
        name, (plan, _) = extra_plan
        if name not in plans or os.path.realpath(plans[name][0]["path"]) != plan["path"]:
            plans[name] = extra_plan[1]
    for name, (plan, snapshot) in plans.items():
        implicit_repo = backlog.target if extra_plan and extra_plan[0] == name else None
        backlog.add_plan(plan, snapshot, name, implicit_repo=implicit_repo)
    if entries is None:
        ledger = core._opt_str(a, "ledger") or core.def_ledger(ap)
        entries = core._sibling_module("orch_selection_history").ranking_rows(
            core, ledger, backlog=True, cache_writes=getattr(a, "_read_only_query", False) is not True)
    backlog.add_ledger(entries, closed=closed)
    return backlog

def backlog_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    now = core.get_now(a.now)
    name = extra_plan = None
    try:
        if a.plan:
            path = core._item_path(a, a.plan, ap)
            try:
                plan = core.read_pause_plan(path)
            except (OSError, UnicodeError) as exc:
                raise core._sibling_module("orch_backlog_board").PlanReadError(path) from exc
            name = os.path.basename(path).removesuffix(".md")
            extra_plan = name, (plan, {})
        backlog = load(core, a, core._assets_at(ap), ap, now, repo=a.repo,
                       extra_plan=extra_plan)
    except core._sibling_module("orch_backlog_board").PlanReadError as exc:
        try:
            probe = load(core, a, core._assets_at(ap), ap, now, repo=a.repo, plans={}, entries=[])
            disabled = not core._sibling_module("orch_backlog_board").target_config(probe)["enabled"]
        except (OSError, ValueError, core.PauseStateError, core._policy_module.PolicyReadError):
            disabled = False
        if disabled:
            print("note: unable to read backlog evidence; check access to the assets, plans and ledger")
            core._action("none")
            return 1
        command = core._orch_command(a, "backlog", "--repo", a.repo, preserve=("repo_dir", "plan", "assets", "ledger", "plans_dir", "now"))
        core._action(f"restore access to plan {core.shlex.quote(str(exc))}; rerun {command}")
        return 1
    except (OSError, ValueError, core.PauseStateError, core._policy_module.PolicyReadError):
        print("note: unable to read backlog evidence; check access to the assets, plans and ledger")
        core._action("none")
        return 1
    ranked = backlog.ranked(name)
    note = backlog.state_note(ranked, plan=name)
    diagnostics = list(core._capped(core._sibling_module("orch_backlog_board").missing_notes(core, a, backlog, ranked, plan=name), limit=3))
    notes = ([note] if note else []) + diagnostics
    for line in notes:
        if not core._sibling_module("orch_backlog_board").target_config(backlog)["enabled"] and not core._FULL and len(line) > core.PLAN_LINE_MAX - len("note: "):
            line = "rerun backlog with --full to show all missing forge refs and reconciliation commands"
        print("note: " + line)
    for line in core._capped((core._sibling_module("orch_backlog_board")._line(item, quiet=backlog.quiet(item)) for item in ranked), limit=core.CAP - len(notes)):
        print(line)
    number = next((item.ref[1] for item in ranked if item.can_dispatch()), None)
    core._action(f"dispatch #{number} next" if number is not None else "none")
    return 0

def retro_advice(core, a, assets, ap, now, repo, entries, rows):
    with suppress(OSError, ValueError, core.PauseStateError, core._policy_module.PolicyReadError):
        backlog = load(core, a, assets, ap, now, repo=repo, entries=entries, closed=core._closed_issues(a))
        ranked = backlog.ranked()
        note = backlog.state_note(ranked)
        if ranked:
            matches = {key for row in rows if not row.get("issue") and (key := backlog.match(row, row["line"]))}
            top = ranked[0]
            label = f"#{top.ref[1]}" + (" (unverified)" if top.stale_state else "")
            reference = "backlog: " + (core._sibling_module("orch_backlog_board")._line(top) if core._FULL else label)
            if top.stale_state and not core._FULL:
                return f"{reference}; {_VERIFY_ISSUE_STATE}"
            if match := next((item for item in ranked if not item.stale_state and item.ref in matches), None):
                reference += f"; use log --event friction --issue '#{match.ref[1]}' for matching new occurrences"
            return reference + (f" | {note}" if core._FULL and note else "")
        return note or ""
    return ""
