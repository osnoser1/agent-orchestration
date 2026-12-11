"""Preserve the assets document while editing providers and approvals."""

import json, os, re
from contextlib import contextmanager


@contextmanager
def _assets_edit(core, path, now):
    """Serialize read-modify-write operations on the user assets file."""
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with core._file_lock(path + ".lock"):
        try:
            with open(path, encoding="utf-8") as fh:
                contents = fh.read()
        except FileNotFoundError:
            contents = ""
        bom = "\ufeff" if contents.startswith("\ufeff") else ""
        original = contents.removeprefix(bom).splitlines()
        core._assets._parse_assets("\n".join(original), path)
        lines = original.copy()
        if not lines:
            lines.extend(["version: 1", f"updated: {now.isoformat(timespec='seconds')}"])
        if not any(line.startswith("providers:") for line in lines):
            lines.append("providers:")
        yield lines
        if lines != original:
            core._atomic_text(path, bom + "\n".join(lines).rstrip("\n") + "\n")


def ensure_assets(core, path, now):
    with _assets_edit(core, path, now):
        pass


def _update_top_updated(core, lines, now_iso):
    for i, l in enumerate(lines):
        if re.match(r"^updated:\s*", l):
            suffix = l[len(core._strip(l)):]
            lines[i] = f"updated: {now_iso}" + suffix
            return
    for i, l in enumerate(lines):
        if re.match(r"^version:\s*", l):
            lines.insert(i + 1, f"updated: {now_iso}")
            return
    lines.insert(0, f"updated: {now_iso}")


def _providers_span(lines):
    pstart = next((i for i, l in enumerate(lines) if re.match(r"^providers:\s*(?:#.*)?$", l)), None)
    if pstart is None:
        return None, None
    pend = pstart + 1
    while pend < len(lines):
        l = lines[pend]
        if l.strip() and not l.startswith(" ") and not l.startswith("#"):
            break
        pend += 1
    return pstart, pend


def _yaml_scalar(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if s == "" or s in ("true", "false", "null", "~") or not re.fullmatch(r"[A-Za-z0-9._:+/-]+", s):
        return '"' + s.replace('"', "'") + '"'
    return s


def _format_yaml_field(ind, k, v):
    pad = " " * ind
    if isinstance(v, list):
        if not v:
            return [f"{pad}{k}: []"]
        if all(isinstance(item, dict) for item in v):
            out = [f"{pad}{k}:"]
            for item in v:
                first = True
                for ik, iv in item.items():
                    if iv is None:
                        continue
                    prefix = f"{pad}  - " if first else f"{pad}    "
                    if isinstance(iv, list) and iv and all(isinstance(x, dict) for x in iv):
                        out.append(f"{prefix}{ik}:")
                        out.extend(_format_yaml_field(ind + 4, ik, iv)[1:])
                        first = False
                        continue
                    if isinstance(iv, list):
                        rendered = "[" + ", ".join(_yaml_scalar(x) for x in iv) + "]"
                    elif isinstance(iv, dict):
                        rendered = "{" + ", ".join(f'"{str(dk).replace(chr(34), chr(39))}": {_yaml_scalar(dv)}' for dk, dv in iv.items()) + "}"
                    else:
                        rendered = _yaml_scalar(iv)
                    out.append(f"{prefix}{ik}: {rendered}")
                    first = False
            return out
        return [f"{pad}{k}: [" + ", ".join(_yaml_scalar(x) for x in v) + "]"]
    return [f"{pad}{k}: {v}"]


def edit_provider(core, path, pid, fields, now=None, clear_keys=()):
    now = now or core.get_now()
    with _assets_edit(core, path, now) as lines:
        raw = core.load_yaml("\n".join(lines))
        pid = core._pool_id(core._asset_view(raw), pid)
        _update_top_updated(core, lines, now.isoformat(timespec="seconds"))

        pstart, pend = _providers_span(lines)
        if pstart is None:
            empty = next((i for i, line in enumerate(lines) if re.fullmatch(r"providers:\s*\[\s*\]\s*(?:#.*)?", line)), None)
            if empty is None:
                raise core._AssetsProviderLayoutError
            lines[empty] = re.sub(r"\[\s*\]", "", lines[empty], count=1)
            pstart, pend = _providers_span(lines)
        start = next(
            (
                i
                for i in range(pstart + 1, pend)
                if re.match(rf"^\s*-\s+id:\s*{re.escape(pid)}\s*(?:#.*)?$", lines[i])
            ),
            None,
        )
        if start is None:
            if core._provider_config(raw, pid):
                raise core._AssetsProviderLayoutError
            insert_at = pend
            while insert_at > pstart + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, f"  - id: {pid}")
            start = insert_at
            pend += 1

        ind = len(lines[start]) - len(lines[start].lstrip()) + 2
        end = start + 1
        while end < pend:
            l = lines[end]
            if not l.strip():
                end += 1
                continue
            cur_ind = len(l) - len(l.lstrip())
            if cur_ind < ind or (cur_ind == ind - 2 and l.lstrip().startswith("- ")):
                break
            end += 1

        drop = set(fields.keys()) | set(clear_keys)
        drop_pat = re.compile(rf"^{' ' * ind}({'|'.join(re.escape(k) for k in drop)}):") if drop else None
        keep = []
        i = start + 1
        while i < end:
            l = lines[i]
            if drop_pat and drop_pat.match(l):
                i += 1
                while i < end and lines[i].strip() and (len(lines[i]) - len(lines[i].lstrip())) > ind:
                    i += 1
                continue
            keep.append(l)
            i += 1

        new = []
        for k, v in fields.items():
            if v is not None:
                new.extend(_format_yaml_field(ind, k, v))
        lines[start + 1 : end] = new + keep


def _top_section_span(lines, key):
    pat = re.compile(rf"^{re.escape(key)}:\s*(?:#.*)?$|^{re.escape(key)}:\s*\[\s*\]\s*(?:#.*)?$")
    start = next((i for i, l in enumerate(lines) if pat.match(l)), None)
    if start is None:
        return None, None
    end = start + 1
    while end < len(lines):
        l = lines[end]
        if l.strip() and not l.startswith(" ") and not l.startswith("#"):
            break
        end += 1
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
        end -= 1
    return start, end


def _write_approval_lists(core, lines, updates):
    """Replace the changed preference values and keep sibling fields in their original format."""
    start = next(i for i, line in enumerate(lines)
                 if line and not line[0].isspace() and core._unquote_key(core._split_kv(core._strip(line))[0]) == "preferences")
    _, inline = core._split_kv(core._strip(lines[start]))
    if inline.strip():
        fields = []
        for part in core._split(inline.strip()[1:-1]):
            key, _ = core._split_kv(part)
            name = core._unquote_key(key)
            fields.append(f"{key}: {json.dumps(updates[name], ensure_ascii=False)}" if name in updates else part)
        comment = lines[start][len(core._strip(lines[start])):]
        lines[start] = "preferences: {" + ",".join(fields) + "}" + comment
        return
    child = next(i for i in range(start + 1, len(lines)) if core._strip(lines[i]).strip())
    indent = len(lines[child]) - len(lines[child].lstrip())
    for key, values in updates.items():
        field = next(
            i for i in range(child, len(lines))
            if core._unquote_key(core._split_kv(core._strip(lines[i]))[0]) == key
            and len(lines[i]) - len(lines[i].lstrip()) == indent
        )
        end = field + 1
        for i in range(field + 1, len(lines)):
            line = core._strip(lines[i])
            if not line:
                continue
            if len(line) - len(line.lstrip()) <= indent and not line.startswith(" " * indent + "- "):
                break
            end = i + 1
        label = " " * indent + key
        comment = lines[field][len(core._strip(lines[field])):]
        replacement = [f"{label}:{comment}", *(
            f"{' ' * (indent + 2)}- {json.dumps(value, ensure_ascii=False)}" for value in values
        )] if values else [f"{label}: []{comment}"]
        lines[field:end] = replacement


def _refresh_approvals(core, path, catalog, now, bind_resets=False, *, preserve_fast=(), observed=None):
    """Prune expired deadlines and bind new reset grants after probe refreshes observations."""
    with _assets_edit(core, path, now) as lines:
        assets = core.load_yaml("\n".join(lines))
        view = core._asset_view(assets) if preserve_fast else assets
        updates, expired = {}, []
        for key, before in core._approval_lists(assets).items():
            if not isinstance(before, list):
                continue
            after = []
            for entry, target, until, model in core._approval_entries(catalog, key, before):
                if isinstance(until, core.datetime) and until <= now:
                    if key == "approved_fast" and core._pool_id(view, target) in preserve_fast:
                        after.append(entry)
                        continue
                    expired.append(f"expired approval: {key} {target} (until {until.isoformat()})")
                    continue
                if until == "next-reset":
                    entry, note = core._refresh_next_reset(assets, entry, target, model, now, bind_resets, observed)
                    if note:
                        expired.append(note)
                        continue
                elif bind_resets and isinstance(until, str):
                    window = until.partition(":")[2]
                    deadline = core._approval_reset(assets, target, model, window, now)
                    if deadline is not None:
                        entry = {**entry, "until": deadline.isoformat()}
                after.append(entry)
            if after != before:
                updates[key] = after
        if updates:
            _write_approval_lists(core, lines, updates)
            _update_top_updated(core, lines, now.isoformat(timespec="seconds"))
    return expired


def status_cmd(core, a):
    core._begin(a)
    now = core.get_now(a.now)
    ap = a.assets or core.def_assets()
    clear = ("exhausted_until", "status_note", "unparsed") if a.state == "ok" else ()
    edit_provider(core, ap, a.provider, {"status": a.state}, now=now, clear_keys=clear)
    print(f"ok: {a.provider}: {a.state}")
    return 0
