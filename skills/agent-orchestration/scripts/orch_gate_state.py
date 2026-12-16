"""Gate records, pending state and telemetry."""

import hashlib
import json
import os
import re
from collections import Counter
from contextlib import contextmanager, suppress


_GATE_RESOLUTIONS = {
    "resolved-changed": "auto",
    "resolved-followups-done": "manual",
    "resolved-exception": "manual",
    "resolved-association": "manual",
    "resolved-override": "manual",
    "resolved-unchanged": "manual",
    "resolved-unclassified": "unclassified",
}


def _gate_label(core, value):
    """Retain structured issue/PR refs and hash other labels."""
    value = (value or "").strip()
    qualified = core._LANDING_ITEM.fullmatch(value) or core._LEGACY_QUALIFIED_REF.fullmatch(value)
    safe = (re.fullmatch(r"[1-9][0-9]*", qualified["item"]) if qualified
            else re.fullmatch(r"(?:PR-|#)[1-9][0-9]*", value, re.I))
    if len(value) <= 160 and safe and not core._SECRETISH.search(value):
        return value
    return "item-" + core._landing_fingerprint(value)[:24] if value else "unreferenced"


def _gate_repo_label(core, value):
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value) and not core._SECRETISH.search(value):
        return value
    return _gate_label(core, value)


def _gate_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _gate_followup(entry):
    # Observation/archive timestamps are bookkeeping and may be added by --done.
    return _gate_digest({k: entry.get(k) for k in ("ref", "kind", "needs", "after", "on_recovery", "fail_on_low")})


_GATE_RECORD_WARNING = "note: gate telemetry could not be recorded; restore the local ledger and gate index"


def _valid_gate_entry(core, key, entry):
    if not isinstance(entry, dict):
        return False
    gate, ref, reason, inputs, grants, followups = (entry.get(k) for k in
        ("gate", "ref", "reason", "inputs", "grants", "followups"))
    if not all(isinstance(value, str) for value in (gate, ref, reason)):
        return False
    repo, _, item = ref.partition("/")
    return (key == f"{gate}:{ref}" and bool(re.fullmatch(r"[a-z][a-z0-9_-]*", gate))
            and _gate_repo_label(core, repo) == repo
            and (item == "unreferenced" or bool(re.fullmatch(r"item-[0-9a-f]{24}", item)) or _gate_label(core, item) == item)
            and bool(re.fullmatch(r"[a-z][a-z0-9_-]*", reason))
            and (inputs is None or isinstance(inputs, str)) and isinstance(grants, dict)
            and isinstance(followups, list)
            and all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in followups))


@contextmanager
def _gate_state(core, path, *, create=False):
    index = os.path.realpath(path) + ".gates.json"
    if create:
        os.makedirs(os.path.dirname(index), exist_ok=True)
    elif not os.path.exists(index):
        yield None
        return
    with core._file_lock(index + ".lock"):
        try:
            with open(index, encoding="utf-8") as fh:
                loaded = json.load(fh)
        except FileNotFoundError:
            loaded = {}
        except (ValueError, RecursionError):
            loaded = None
        state = ({key: entry for key, entry in loaded.items() if _valid_gate_entry(core, key, entry)}
                 if isinstance(loaded, dict) else {})
        if state != loaded:
            print("note: invalid gate index entries ignored")
        yield state
        if not state:
            with suppress(FileNotFoundError):
                os.unlink(index)
        elif state != loaded:
            core._atomic_text(index, json.dumps(state, separators=(",", ":")) + "\n", mode=0o600, transient=True)


def _append_gate(core, path, gate, ref, reason, now, *, hold=False, detail=None):
    stamp = now.isoformat(timespec="seconds")
    row = {"event": "gate", "gate": gate, "ref": ref, "reason": reason,
           "ts": stamp, "component": core._ledger.SKILL_COMPONENT}
    companion = None
    tracked_hold = hold and (gate == "review-round" or gate == "land-check" or gate.startswith("land-check-"))
    friction = core._sibling_module("orch_friction_signal") if tracked_hold else None
    if friction and (kind := friction.gate_kind(gate, reason)):
        repo, _, item = ref.partition("/")
        companion = friction.signal(core, gate, (kind, gate, reason), stamp, repo=repo, ref=item)
        if detail:
            companion["note"], _ = core._ledger._clean_note(f"{companion['signature']}: {detail}")
    if companion:
        core._append_ledger(path, row, companion=companion)
    else:
        core._append_ledger(path, row)


class _Gate:
    """Record decisions outside the gate itself. Only the pending index holds input digests."""

    def __init__(self, core, a, gate, ref=None, *, assets=None, repo=None, root=None, now=None):
        self.core = core
        ap = self.core._opt_str(a, "assets") or self.core.def_assets()
        self.path = os.path.expanduser(self.core._opt_str(a, "ledger") or self.core.def_ledger(ap))
        self.ap, self.a, self.gate = ap, a, gate
        self.label = self.core._opt_str(a, "ref") if ref is None else ref
        self.assets, self.repo, self.root, self.now = assets, repo, root, now
        self.inputs = None
        self.retry_after = None
        self.grants = {}

    def _key(self):
        assets = self.assets
        if self.repo is None and assets is None:
            with suppress(self.core._AssetsReadError, OSError, ValueError):
                assets = self.core._assets_at(self.ap)
        aliases = self.core._repo_aliases(assets)
        repo = self.core._alias_repo(self.core._repo_key(self.repo), aliases) if self.repo else self.core._log_repo(None, aliases, self.root)
        if not repo:
            checkout = self.core._repo_key(os.path.abspath(self.root or os.getcwd()))
            repo = self.core._alias_repo(checkout, aliases)
        return self.gate, f"{_gate_repo_label(self.core, repo)}/{_gate_label(self.core, self.label)}"

    def _record(self, reason, followups=(), manual=None, detail=None):
        try:
            with _gate_state(self.core, self.path, create=reason is not None) as state:
                if reason is None and not state:
                    return
                gate, ref = self._key()
                key = f"{gate}:{ref}"
                previous = state.get(key)
                if reason is None and previous is None:
                    return
                now = self.now or self.core.get_now(self.core._opt_str(self.a, "now"))
                inputs = self.inputs() if callable(self.inputs) else self.inputs
                fingerprint = _gate_digest(inputs) if inputs is not None else None
                if reason is not None:
                    state[key] = {
                        "gate": gate, "ref": ref, "reason": reason, "inputs": fingerprint, "grants": self.grants,
                        "retry_after": self.retry_after,
                        "followups": sorted(_gate_followup(entry) for entry in followups),
                    }
                    if previous is None or (previous["reason"], previous["inputs"]) != (reason, fingerprint):
                        _append_gate(self.core, self.path, gate, ref, reason, now, hold=True, detail=detail)
                    return
                _append_gate(self.core, self.path, gate, ref, self._resolution(previous, fingerprint, now, manual), now)
                del state[key]
        except Exception:
            print(_GATE_RECORD_WARNING)

    def _resolution(self, previous, fingerprint, now, manual):
        if manual:
            return f"resolved-{manual}"
        for kind in ("exception", "association", "override"):
            value = self.grants.get(kind)
            if value is not None and previous["grants"].get(kind) != value:
                return f"resolved-{kind}"
        if (deadline := self.core._ts({"ts": previous.get("retry_after")})) and now >= deadline:
            return "resolved-changed"
        if fingerprint is None or previous["inputs"] is None:
            return "resolved-unclassified"
        return "resolved-unchanged" if fingerprint == previous["inputs"] else "resolved-changed"

    def hold(self, reason, action=None, *, followups=()):
        detail = (action.removeprefix("hold landing; ").split("; rerun with ", 1)[0]
                  if action and self.gate.startswith("land-check") and reason in ("preflight", "receipt-or-forge") else None)
        self._record(reason, followups, detail=detail)
        if action is not None:
            self.core._action(action)
        return 3

    def passed(self, *, manual=None):
        self._record(None, manual=manual)


def _gate_followups_cleared(core, a, entries, now, *, reason="resolved-followups-done"):
    """Record removals after commit. Use resolved-association when rekeying a blocker."""
    if not entries:
        return
    try:
        if reason not in ("resolved-followups-done", "resolved-association"):
            raise ValueError("invalid follow-up resolution reason")
        path = os.path.expanduser(core._opt_str(a, "ledger") or core.def_ledger(core._opt_str(a, "assets")))
        cleared = Counter(_gate_followup(entry) for entry in entries)
        with _gate_state(core, path) as state:
            for key, previous in list((state or {}).items()):
                held = Counter(previous["followups"])
                remaining = held - cleared
                if remaining == held:
                    continue
                if remaining:
                    state[key] = {**previous, "followups": sorted(remaining.elements())}
                else:
                    _append_gate(core, path, previous["gate"], previous["ref"], reason, now)
                    del state[key]
    except Exception:
        print(_GATE_RECORD_WARNING)


def _gate_matches_retro(row, repo, prefix, routes):
    component = row.get("component")
    target = routes.get(component) if isinstance(component, str) else None
    return target.casefold() == repo.casefold() if target else row["ref"].startswith(prefix)


def _gate_stats(core, path, *, since=None, repo=None, ref=None, retro_routes=None, entries=None):
    stats, pending = {}, {}
    prefix = _gate_repo_label(core, repo) + "/" if repo else None
    item_filter = _gate_label(core, ref) if ref else None
    for _, row in (core._ledger.backend(path).iter_entries(strict=True) if entries is None else entries):
        if row.get("event") != "gate":
            continue
        gate, item, reason = (row.get(key) for key in ("gate", "ref", "reason"))
        stamp = core._ts(row, require_offset=True)
        if not stamp or not all(isinstance(value, str) for value in (gate, item, reason)):
            continue
        if (not retro_routes and prefix and not item.startswith(prefix)) or (item_filter and item.partition("/")[2] != item_filter):
            continue
        key = gate, item
        if outcome := _GATE_RESOLUTIONS.get(reason):
            held = pending.pop(key, None)
            if held is not None and (since is None or held >= since):
                metrics = stats[gate]
                metrics[outcome] += 1
                if reason == "resolved-unchanged":
                    metrics["unchanged"] += 1
                metrics["waits"].append(max(0, (stamp - held).total_seconds()))
        elif key not in pending:
            if retro_routes and not _gate_matches_retro(row, repo, prefix, retro_routes):
                continue
            pending[key] = stamp
            if since is None or stamp >= since:
                metrics = stats.setdefault(gate, {"holds": 0, "auto": 0, "manual": 0, "unchanged": 0,
                                                  "unclassified": 0, "waits": []})
                metrics["holds"] += 1
    return stats


def _report_gate_friction(core, path, repo, since, cfg, *, routes=None, entries=None):
    flagged = False
    threshold = cfg["gate_manual_clear_ratio"]
    for gate, metrics in sorted(_gate_stats(core, path, repo=repo, since=since, retro_routes=routes, entries=entries).items()):
        manual = metrics["manual"]
        resolved = manual + metrics["auto"]
        if resolved >= cfg["gate_min_resolved"] and manual / resolved > threshold:
            print(f"gate friction: {gate} manual clears {manual}/{resolved} ({100 * manual / resolved:g}% > {100 * threshold:g}%)")
            flagged = True
    return flagged
