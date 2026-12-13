"""Owner decision records, routing and reporting."""

import hashlib
import json
import os
import shlex
from contextlib import suppress
from datetime import timezone


REPORT_KINDS = ("update", "ack", "resource-release", "no-reply")


def _owner_language(core, assets, policy, conversation):
    pref = core._preference(assets, "owner_language")
    observed = conversation if core._LANGUAGE(conversation) else "the owner's message language"
    return pref if core._LANGUAGE(pref) else policy.get("Owner-language", observed)


def report_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    assets = core._assets_at(ap)
    repo_dir = os.path.expanduser(a.repo) if a.repo is not None else core._default_repo_dir()
    if not os.path.isdir(repo_dir):
        core._action("pass an existing reporting checkout with --repo")
        return 1
    policy = core._project_options(repo_dir)
    if a.conversation_language is not None and not core._LANGUAGE(a.conversation_language):
        core._action("pass a language tag with --conversation-language")
        return 1
    language = _owner_language(core, assets, policy, a.conversation_language)
    opt = core._preference(assets, "report_acks", False)
    acks = policy.get("Report-acks", opt if core._BOOL(opt) else False)
    silent = a.kind == "no-reply" or (a.kind in ("ack", "resource-release") and not acks)
    repo = core._log_repo(None, core._repo_aliases(assets), root=repo_dir)
    if not repo or not core.RUN_ID.fullmatch(a.event):
        core._action("pass a valid --event ID and a checkout with a canonical repo name")
        return 1
    now = core.get_now(core._opt_str(a, "now"))
    try:
        item_hint, refresh_key = core._report_item_hint(a, ap, assets, policy, now)
    except (OSError, UnicodeError):
        core._action("restore access to the reporting plan")
        return 1
    except ValueError as exc:
        core._action(str(exc))
        return 1
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    entry = {"event": "report", "ts": now.isoformat(timespec="seconds"),
             "repo": repo, "ref": a.event, "kind": a.kind, "silent": silent}
    try:
        seen, item_hint = core._ledger_writes().record_report(
            path, entry, item_hint, refresh_key, core._ledger_writes().may_write(a),
            lock=core._file_lock, entries=core._ledger.backend(path).iter_entries, append=core._append_ledger,
        )
    except (OSError, UnicodeError):
        core._action("restore ledger access to record this reporting event")
        return 1
    report = None if seen or silent else f"report once in {language}"
    board_hint = None
    if report and a.kind == "update":
        board_hint = "run " + core._orch_command(a, "board", "--mine", "<your-thread-id>",
                                            preserve=("available", "assets", "repo"))
    core._action("; then ".join(filter(None, (item_hint, report, board_hint))) or "none")
    return 0


def _item_decisions(row):
    raw = row.get("decisions")
    if not raw:
        return []
    try:
        entries = json.loads(raw)
    except ValueError:
        entries = None
    if not isinstance(entries, list) or any(
            not isinstance(entry, dict) or any(not isinstance(entry.get(k), str) or not entry[k].isprintable()
                                               for k in ("at", "text"))
            or ("question" in entry and (not isinstance(entry["question"], str) or not entry["question"].isprintable()))
            or (entry.get("source") is not None and
                (not isinstance(entry["source"], str) or not entry["source"].isprintable()))
            for entry in entries):
        raise ValueError("repair the item's Decisions cell")
    return entries


def _decision_keys(core, raw, repo, options):
    raw = raw.strip()
    if not raw:
        return ()
    if any(core._forge_matches(raw)):
        refs, _ = core._forge_refs(raw, repo, options["forge_batch_size"])
        return tuple(sorted(refs))
    return (raw,)


def _decision_rows(core, pdir, options, *extra_plans):
    paths = {os.path.realpath(plan["path"]): plan for plan in extra_plans}
    with suppress(OSError):
        for _, path, _ in core._board_paths(pdir, os.listdir(pdir)):
            if path and os.path.realpath(path) not in paths:
                with suppress(OSError):
                    paths[os.path.realpath(path)] = core._read_plan(path)
    index = {}
    for plan in paths.values():
        rows = core._item_rows(plan)
        if not rows:
            continue
        repo = core._plan_repo(plan, options)
        ids = core._item_index(rows)
        for row in rows:
            if not row["wide"] or len(ids[row["id"]]) != 1:
                continue
            for key in _decision_keys(core, row.get("ref", ""), repo, options):
                index.setdefault(key, {})[plan["path"], row["line"]] = (plan, row)
    return index


def _decision_matches(core, index, plan, row, options):
    matches = {}
    here = os.path.realpath(plan["path"]), row["id"]
    for key in _decision_keys(core, row["ref"], core._plan_repo(plan, options), options):
        for location, (other, candidate) in index.get(key, {}).items():
            if (os.path.realpath(other["path"]), candidate["id"]) != here:
                matches[location] = (other, candidate)
    return list(matches.values())


def _decision_id(candidate, decision):
    payload = json.dumps([candidate["id"], decision], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _rejected_decisions(row):
    entries = json.loads(row.get("rejected_decisions") or "[]")
    if not isinstance(entries, list) or any(not isinstance(entry, str) for entry in entries):
        raise ValueError("repair the item's Rejected decisions cell")
    return set(entries)


def _decision_candidates(core, plan, row, matches):
    rejected = _rejected_decisions(row)
    candidates = []
    for source, candidate in [(plan, row), *matches]:
        with suppress(ValueError):
            for decision in _item_decisions(candidate):
                key = _decision_id(candidate, decision)
                if key not in rejected and (stamp := core._ts({"ts": decision["at"]})):
                    candidates.append((stamp, key, decision, source, candidate))
    return candidates


def _known_answer(core, plan, row, matches):
    asked_at = core._ts({"ts": row.get("asked_at")})
    fresh, earlier = [], []
    try:
        candidates = _decision_candidates(core, plan, row, matches)
    except ValueError:
        return None, None
    for entry in candidates:
        stamp, _, decision, _, candidate = entry
        same_question = row.get("decision") and decision.get("question") == row["decision"]
        if candidate["id"] == row["id"] and same_question and (asked_at is None or stamp >= asked_at):
            fresh.append(entry)
        else:
            earlier.append(stamp)
    if fresh:
        newest = max(entry[0] for entry in fresh)
        latest = [entry for entry in fresh if entry[0] == newest]
        if len({entry[2]["text"] for entry in latest}) == 1:
            _, key, decision, source, candidate = latest[0]
            return (decision["text"], source, candidate, key), None
    return None, max(earlier, default=None)


def _earlier_decision_note(day):
    return f"note: earlier decision {day.isoformat()} may apply"


def _selection_owner_answer(core, a, plan):
    ref = core._opt_str(a, "ref")
    if not ref:
        return False
    ap = core._opt_str(a, "assets") or core.def_assets()
    pdir = core._plans_dir(a, ap)
    if not plan and not os.path.isdir(pdir):
        return False
    options = core._board_options(core._assets_at(ap), core._project_options(None))
    if plan:
        row = core._item_target(plan, ref)
        if not core._needs_decision(row, options):
            return False
        index = (_decision_rows(core, pdir, options, plan)
                 if _decision_keys(core, row["ref"], core._plan_repo(plan, options), options) else {})
    else:
        index = _decision_rows(core, pdir, options)
        keys = _decision_keys(core, ref, options["default_repo"], options)
        candidates = {location: (source, item) for key in keys for location, (source, item) in index.get(key, {}).items()
                      if not source["closed"] and core._needs_decision(item, options)}
        if len(candidates) != 1:
            return False
        plan, row = next(iter(candidates.values()))
    answer, earlier = _known_answer(core, plan, row, _decision_matches(core, index, plan, row, options))
    if not answer:
        if earlier:
            print(_earlier_decision_note(earlier.date()))
        return False
    text, source, candidate, key = answer
    print(f"owner answer: {core._shown(text, 135)} ({core._shown(os.path.basename(source['path']), 60)}/{core._shown(candidate['id'], 40)})")
    print(_decision_command_line(core, "apply: ", _decide_action(core, a, plan, row, text, reuse=key)))
    core._action("reuse decision above, then rerun select")
    return True


def _decision_command_line(core, prefix, command):
    if not core._FULL and len(prefix + command) > core.PLAN_LINE_MAX:
        return prefix + "rerun with --full for the decide command"
    return prefix + command


def _decision_owner(core, plan, options):
    return core._plan_owner(plan, options["thread_id_max_chars"])


def _decide_action(core, a, plan, row, text, *, reuse=None):
    flags = ("--source", source) if (source := core._opt_str(a, "mine") or core._opt_str(a, "source")) else ()
    if reuse:
        flags += ("--reuse", reuse)
    target = (os.path.abspath(plan["path"]), row["id"], text)
    preserve = ("assets", "plans_dir", "repo")
    if text.startswith("-"):
        return core._orch_command(a, "decide", *flags, preserve=preserve) + " " + shlex.join(("--", *target))
    return core._orch_command(a, "decide", *target, *flags, preserve=preserve)


def _reject_advice(core, a, ap, plan, row, options):
    if not core._needs_decision(row, options):
        raise ValueError("reject advice on an item with an open owner question")
    index = _decision_rows(core, core._plans_dir(a, ap), options, plan)
    matches = _decision_matches(core, index, plan, row, options)
    keys = {entry[1] for entry in _decision_candidates(core, plan, row, matches)}
    if keys:
        keys.update(_rejected_decisions(row))
        row["changes"] = {"rejected_decisions": json.dumps(sorted(keys))}
        core._write_items(plan, core._item_rows(plan), core.get_now(a.now))
    core._action("continue with the open owner question")
    return 0


def decide_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    assets = core._assets_at(ap)
    options = core._board_options(assets, core._project_options(a.repo))
    limit = options["thread_id_max_chars"]
    path = core._item_path(a, a.plan, ap)
    text, source = (a.decision or "").strip(), a.source
    if not core._ITEM_ID.fullmatch(a.item):
        core._action("pass an existing item ID")
        return 1
    if a.reject and (a.decision is not None or source is not None or a.reuse):
        core._action("pass only a plan and item with decide --reject")
        return 1
    if not a.reject and (not text or not text.isprintable() or (source is not None and not core._thread_id(source, limit))):
        core._action("pass a nonempty single-line decision and a valid source thread ID")
        return 1

    def target(plan):
        row = core._item_target(plan, a.item)
        if row is None or row["id"] != a.item or row["needs"] is None:
            raise ValueError("use the ID of an existing item with a valid Needs owner cell")
        return row

    owner, problem, owner_action = None, None, "none"
    gate = core._plan_gate(a, "decide", path, a.item, assets=assets)
    try:
        os.stat(path)
        with core._file_lock(path + ".items.lock"):
            plan = core._read_plan(path, strict=True)
            if not plan["span"]:
                name = core._shown(os.path.basename(path))
                print(f"error: plan {name} has no Current state section")
                core._action(f"add a ## Current state section with the Items table to {name} and rerun decide")
                return 1
            owner = core._plan_owner(plan, limit)
            gate.repo = core._plan_repo(plan, options)
            if plan["closed"]:
                raise ValueError("use an open plan to record the decision")
            row = target(plan)
            if a.reject:
                return _reject_advice(core, a, ap, plan, row, options)
            if a.reuse:
                index = _decision_rows(core, core._plans_dir(a, ap), options, plan)
                answer, _ = _known_answer(core, plan, row, _decision_matches(core, index, plan, row, options))
                if not answer or answer[0] != text or answer[3] != a.reuse:
                    core._action("review the current owner question; the suggested answer is no longer current")
                    return 1
            decisions = _item_decisions(row)
            latest = decisions[-1] if decisions else {}
            if row["needs"] or (latest.get("text"), latest.get("source")) != (text, source):
                now = core.get_now(a.now)
                decisions.append({"at": now.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                                  "text": text, "source": source,
                                  **({"question": row["decision"]} if row["decision"] else {})})
                row["changes"] = {"owner": "no", "decisions": json.dumps(decisions, ensure_ascii=False)}
                if core._state_kind(row["state"], options) == "needs-owner":
                    row["changes"]["state"] = options["state_prefixes"]["blocked"][0]
                core._write_items(plan, core._item_rows(plan), now, options=options)
                owner_action = core._item_owner_action(None, plan, options, owner=owner)
    except (OSError, UnicodeError):
        problem = "the decision could not be saved to the plan"
        try:
            owner = core._plan_owner(core._read_plan(path, strict=True), limit)
        except FileNotFoundError:
            problem = "plan not found"
        except (OSError, UnicodeError):
            pass
    except ValueError as exc:
        problem = str(exc)
    if a.reject:
        core._action(problem or "check the plan and its item")
        return 1
    gate.inputs = {"owner": owner, "saved": problem is None}
    if problem is not None or owner is None:
        gate.hold("decision-save" if problem is not None else "decision-owner")
    else:
        gate.passed()
    return _route_decision(core, path, a.item, text, source, owner, problem, owner_action)


def _route_decision(core, path, item, text, source, owner, problem, owner_action="none"):
    recorded = problem is None
    origin = f" (received in {source})" if source else ""
    message = f"Owner decision for {os.path.basename(path)}/{item}{origin}: {text}"
    if not recorded:
        message += " Record this decision on the item with orch.py decide."
        print("note: " + problem.rstrip(".") + ".")
    message = "message: " + message
    if core._FULL or len(message) <= core.PLAN_LINE_MAX:
        print(message)
        detail = "send the message above to"
    elif not recorded:
        print(message[:core.PLAN_LINE_MAX])
        width = core.PLAN_LINE_MAX - 2
        for offset in range(core.PLAN_LINE_MAX, len(message), width):
            print("  " + message[offset:offset + width])
        detail = "send the message above to"
    else:
        detail = "rerun with --full to get the message, then send it to"
    if owner:
        follow = f"{detail} {shlex.quote(owner)}" if source != owner or not recorded else "continue from the recorded decision"
        core._action(follow if owner_action == "none" else f"{owner_action}; then {follow}")
    elif recorded:
        core._action("add Owner thread: <id> to the plan and rerun decide to route the recorded decision")
    else:
        core._action("find the owning thread and send the decision so it can record it")
    return 0 if recorded else 1
