"""Repository policy discovery and parsing."""

import json, os, re, subprocess
import stat


_RETRO_DECLARATION = re.compile(r"^\s*[*_`]*Retro lanes[*_`]*\s*:", re.I)
_RETRO_SETTINGS_DECLARATION = re.compile(r"^\s*\ufeff?\s*(?:[-*+|]\s*)?[*_`]*Retro[*_`]*\s*[:|]", re.I)
_RETRO_CAP_MENTION = re.compile(r"\bcap_exempt_severity\b", re.I)
_MALFORMED_RETRO_DECLARATION = re.compile(
    r"^\s*\ufeff?\s*(?:(?:[-*+|>•]|\d+[.)])\s*)?[*_`]*Retros?[*_`]*\s*(?:[:={|]|$)", re.I,
)
_HIGH_RISK_DECLARATION = re.compile(r"^\s*[*_`]*High risk[*_`]*\s*:", re.I)


def _default_repo_dir(core, directory=None):
    cwd = os.path.abspath(os.path.expanduser(directory)) if directory is not None else os.getcwd()
    rc, out = core._git(cwd, "rev-parse", "--show-toplevel")
    top = out.strip() if rc == 0 else ""
    return top if top and os.path.isdir(top) else cwd


def _read_policy_file(path, decode_errors):
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError as exc:
        return None, str(exc) if os.path.lexists(path) else None
    except OSError as exc:
        return None, str(exc)
    if not stat.S_ISREG(mode):
        return None, "expected a regular file"
    if not mode & 0o444:
        return None, "file has no read permission bits"
    try:
        with open(path, encoding="utf-8-sig", errors=decode_errors) as fh:
            return fh.read().splitlines(), None
    except (OSError, UnicodeError) as exc:
        return None, str(exc)


def _base_policy_reader(repo_dir, tip):
    """Read policy bytes from the verified tip without consulting the index or worktree."""
    def object_read(*args):
        try:
            return subprocess.check_output(
                ["git", "--no-replace-objects", *args], cwd=repo_dir, stderr=subprocess.DEVNULL,
                env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            )
        except (OSError, subprocess.CalledProcessError):
            raise ValueError("fetch the exact live base commit and its tree from the trusted remote") from None

    def entries(revision, *paths):
        rows = object_read("ls-tree", "-z", revision, "--", *paths)
        result = {}
        for row in rows.split(b"\0")[:-1]:
            meta, _, name = row.partition(b"\t")
            mode, _, sha = meta.split()
            result[name.decode("ascii")] = (mode, sha.decode("ascii"))
        return result

    if object_read("cat-file", "-t", tip) != b"commit\n":
        raise ValueError("fetch the exact live base commit from the trusted remote")
    root = entries(tip, ".agents", "AGENTS.md")

    def read(rel):
        if rel.startswith(".agents/"):
            parent = root.get(".agents")
            if parent is None:
                return None, None
            if parent[0] != b"040000":
                return None, "expected a committed .agents directory"
            filename = "orchestration.md"
            entry = entries(parent[1], filename).get(filename)
        else:
            entry = root.get(rel)
        if entry is None:
            return None, None
        if entry[0] not in (b"100644", b"100755"):
            return None, "expected a regular committed policy file"
        try:
            return object_read("cat-file", "blob", entry[1]).decode("utf-8-sig").splitlines(), None
        except UnicodeError:
            return None, "expected UTF-8 policy text"

    return read


def _extract_agents_orchestration(core, agents_path, all_lines, err):
    """Return `(found, sec_lines, read_err)` for `AGENTS.md` `## Orchestration`."""
    if err is not None:
        return True, [], f"cannot read {agents_path}: {err}"
    if all_lines is None:
        return False, [], None
    fence = None
    in_sec = False
    sec_lines = []
    for line in all_lines:
        if fence:
            m = re.match(r"^\s{0,3}(`{3,}|~{3,})\s*$", line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            if in_sec:
                sec_lines.append(line)
            continue
        fm = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if fm:
            fence = fm.group(1)
            if in_sec:
                sec_lines.append(line)
            continue
        if in_sec and re.match(r"^#{1,2}\s+", line):
            break
        if not in_sec and re.match(r"^##\s+Orchestration(?:\s+#*)?\s*$", line, core._I):
            in_sec = True
            continue
        if in_sec:
            sec_lines.append(line)
    return in_sec, sec_lines, None


def _has_policy_bullets(lines):
    return any(re.match(r"^[-*]\s+[^:\n]+?:", l) for l in lines)


def _locate_repo_policy(core, repo_dir, decode_errors="replace", *, read_file=None):
    """Return `(rel_label, file_path, lines, warnings, read_err)` or None."""
    dot_path = os.path.join(repo_dir, ".agents", "orchestration.md")
    agents_path = os.path.join(repo_dir, "AGENTS.md")
    if read_file is None:
        def read_file(rel):
            return _read_policy_file(os.path.join(repo_dir, rel), decode_errors)

    lines, err = read_file(".agents/orchestration.md")
    if err is not None:
        return ".agents/orchestration.md", dot_path, [], [], f"cannot read .agents/orchestration.md: {err}"
    if lines is not None:
        warnings = []
        ag_found, ag_lines, _ = _extract_agents_orchestration(core, agents_path, *read_file("AGENTS.md"))
        if ag_found and _has_policy_bullets(ag_lines):
            warnings.append("both .agents/orchestration.md and AGENTS.md ## Orchestration exist; ignoring AGENTS.md section")
        return ".agents/orchestration.md", dot_path, lines, warnings, None
    ag_found, ag_lines, ag_err = _extract_agents_orchestration(core, agents_path, *read_file("AGENTS.md"))
    if ag_err is not None:
        return "AGENTS.md", agents_path, [], [], ag_err
    return ("AGENTS.md", agents_path, ag_lines, [], None) if ag_found else None


def _strip_key_markup(raw_key):
    k = raw_key.strip()
    for wrap in ("**", "__", "`"):
        if len(k) > 2 * len(wrap) and k.startswith(wrap) and k.endswith(wrap):
            k = k[len(wrap):-len(wrap)].strip()
    return k


def _policy_text_lines(lines):
    fence = None
    for line in lines:
        if fence:
            closing = re.match(r"^\s{0,3}(`{3,}|~{3,})\s*$", line)
            if closing and closing[1][0] == fence[0] and len(closing[1]) >= len(fence):
                fence = None
            continue
        opening = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if opening:
            fence = opening[1]
            yield ""
        else:
            yield line


def _retro_declaration(line):
    return _RETRO_DECLARATION.match(line) or _RETRO_SETTINGS_DECLARATION.match(line)


def _policy_preamble_ends(core, line):
    return (core._POLICY_GATE_DECLARATION.match(line) or _retro_declaration(line)
            or (_MALFORMED_RETRO_DECLARATION.match(line) and _RETRO_CAP_MENTION.search(line)))


def _rejected_policy_key(core, line):
    if _RETRO_SETTINGS_DECLARATION.match(line):
        return "Retro"
    candidate = re.sub(r"^\s*(?:[-*+|]\s*)?", "", line).partition(":")[0]
    return core.POLICY_KEY_MAP.get(_strip_key_markup(candidate).lower())


def _rejected_gate_keys(core, line, key):
    invalid = {core.POLICY_KEY_MAP[f"review-{match[1].lower()}"] for match in core._POLICY_GATE_MENTION.finditer(line)}
    if key in (*core.RETRO_POLICY_FIELDS, "Retro"):
        invalid.add(key)
    if _RETRO_CAP_MENTION.search(line):
        invalid.add("Retro")
    return invalid


def _parse_policy_bullets(core, lines):
    """Extract fields, diagnostics, and recognized gate keys affected by structural errors."""
    fields = {}
    warnings = []
    errors = []
    invalid_fields = set()
    last_key = None
    seen_bullet = False
    risk_diagnostics = []

    def reject(line, message):
        errors.append(message)
        key = _rejected_policy_key(core, line)
        if key == "High risk":
            risk_diagnostics.append(None)
        invalid_fields.update(_rejected_gate_keys(core, line, key))

    legacy_keys = [key for key in core.POLICY_KEYS if key != "Retro lanes"]
    for line in _policy_text_lines(lines):
        if not line.strip():
            last_key = None
            continue
        if re.match(r"^#{1,6}\s+", line):
            last_key = None
            continue
        if re.match(r"^[ \t]+[-*+]\s+", line):
            last_key = None
            reject(line, f"nested bullets are not supported in policy: {line.strip()}")
            continue
        if re.match(r"^\+\s+", line):
            last_key = None
            reject(line, f"unsupported '+' bullet (use '- Key: value'): {line.strip()}")
            continue
        if re.match(r"^[ \t]+\S", line):
            if last_key is None or core._POLICY_GATE_DECLARATION.match(line) or _retro_declaration(line):
                reject(line, f"unexpected indented line in policy: {line.strip()}")
                last_key = None
            else:
                if _HIGH_RISK_DECLARATION.match(line):
                    risk_diagnostics.append(f"unexpected indented line in policy: {line.strip()}")
                fields[last_key] = fields[last_key] + " " + line.strip()
            continue
        if re.match(r"^[-*]\s+", line):
            seen_bullet = True
            last_key = None
            m = re.match(r"^[-*]\s+([^:\n]+?):\s*(.*)$", line)
            if not m:
                reject(line, f"malformed policy line (expected '- Key: value'): {line.strip()}")
                continue
            raw_key = _strip_key_markup(m.group(1))
            val = m.group(2).strip()
            key = core.POLICY_KEY_MAP.get(raw_key.lower())
            if not key:
                reject(line, f"unknown policy key {raw_key!r} (expected one of: {', '.join(core._capped(legacy_keys))})")
                continue
            if key in fields:
                errors.append(f"duplicate policy key {key!r}")
                invalid_fields.add(key)
                continue
            if not val:
                errors.append(f"{key}: empty value")
                invalid_fields.add(key)
                continue
            fields[key] = val
            last_key = key
            continue
        last_key = None
        message = f"non-bullet line in policy section (expected '- Key: value'): {line.strip()}"
        if not seen_bullet and not _policy_preamble_ends(core, line):
            if _HIGH_RISK_DECLARATION.match(line):
                risk_diagnostics.append(message)
            continue
        reject(line, message)
    if risk_diagnostics and ("Retro lanes" in fields or "Retro lanes" in invalid_fields):
        invalid_fields.add("High risk")
        errors.extend(message for message in risk_diagnostics if message is not None)
    return fields, warnings, errors, invalid_fields


def _split_policy_items(text, regex_mode=False):
    """Split `;`-separated items outside `(...)`, `[...]`, backticks, and (when `regex_mode`) `/.../`."""
    items, buf = [], []
    paren, bracket, in_tick, in_rx = 0, 0, False, False
    i, n = 0, len(text)
    at_start = True
    while i < n:
        c = text[i]
        if in_rx:
            buf.append(c)
            if c == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if c == "/":
                in_rx = False
            i += 1
            continue
        if in_tick:
            buf.append(c)
            if c == "`":
                in_tick = False
            i += 1
            continue
        if regex_mode and at_start and c == "/":
            in_rx = True
            at_start = False
            buf.append(c)
            i += 1
            continue
        if c == "`":
            in_tick = True
        elif c == "(":
            paren += 1
        elif c == ")" and paren > 0:
            paren -= 1
        elif c == "[":
            bracket += 1
        elif c == "]" and bracket > 0:
            bracket -= 1
        elif c == ";" and paren == 0 and bracket == 0:
            item = "".join(buf).strip()
            if item:
                items.append(item)
            buf = []
            at_start = True
            i += 1
            continue
        if not c.isspace():
            at_start = False
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _balanced_parens(text):
    depth = 0
    for c in text:
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _parse_models_field(val, known_families):
    items = _split_policy_items(val)
    parsed, warnings, errors = [], [], []
    free_text = False
    for item in items:
        m = re.match(r"^(.*?)\s*(?:→|->)\s*(.+)$", item)
        if not m:
            free_text = True
            continue
        task, rhs = m.group(1).strip(), m.group(2).strip()
        if not task:
            errors.append(f"Models: missing task type before '→' in {item!r} (example: Models: ui → family:anthropic)")
            continue
        fm = re.match(r"^family:([A-Za-z0-9_-]+)(?:\s*(.*))?$", rhs)
        if not fm:
            if rhs.lower().startswith("family:"):
                errors.append(f"Models: invalid family spec in {item!r} (example: Models: ui → family:anthropic)")
            else:
                free_text = True
            continue
        fam = fm.group(1).lower()
        if known_families and fam not in known_families:
            errors.append(
                f"Models: unknown family {fam!r} (known: {', '.join(sorted(known_families))}; "
                "example: Models: ui → family:anthropic)"
            )
            continue
        rest = (fm.group(2) or "").strip()
        note = None
        if rest:
            if rest.startswith("(") and rest.endswith(")") and _balanced_parens(rest[1:-1]):
                note = rest[1:-1].strip()
            else:
                errors.append(
                    f"Models: unexpected trailing text {rest!r} in {item!r} "
                    "(wrap notes in parentheses; example: Models: ui → family:anthropic (note))"
                )
                continue
        parsed.append({"task": task, "family": fam, "note": note})

    if free_text:
        errors.append("Models: free-text format is not supported (example: Models: ui → family:anthropic)")
        return [], warnings, errors
    return parsed, warnings, errors


def _negated_glob_class(glob):
    i = 0
    while i < len(glob):
        if glob[i] == "[":
            end = glob.find("]", i + 1)
            if end > i + 1:
                if glob[i + 1] in "!^":
                    return glob[i:end + 1]
                if "/" not in glob[i + 1:end]:
                    i = end
        i += 1
    return None


def _path_glob_error(glob):
    if _negated_glob_class(glob):
        return "negated character class; list the allowed characters instead"
    normalized = glob.removeprefix("./")
    parts = normalized.split("/")
    if not normalized or glob.startswith("!") or "//" in glob or "." in parts:
        return "glob cannot match normalized paths; write a normalized repo-relative glob without a leading !"
    return None


def _parse_high_risk_field(core, val, repo_dir, check_fs=True):
    items = _split_policy_items(val)
    parsed, warnings, errors = [], [], []
    free_text = False
    real_repo = os.path.realpath(repo_dir) if repo_dir else None
    ex = "example: High risk: db/migrations/**; source:<path>; class:<phrase>"
    for item in items:
        if item.startswith("source:"):
            path = item[len("source:"):].strip()
            if not path or core.POLICY_LINK_RE.search(path):
                errors.append(f"High risk: source: takes a plain repo-relative path: {item!r} ({ex})")
            elif path.startswith(("/", "~")) or "\\" in path or any(c.isspace() for c in path) or "*" in path or "?" in path or ".." in path.split("/"):
                errors.append(f"High risk: invalid repo-relative path {path!r} in source: ({ex})")
            elif check_fs and real_repo:
                target = os.path.join(repo_dir, path)
                real_target = os.path.realpath(target)
                if os.path.relpath(real_target, real_repo).startswith(".."):
                    errors.append(f"High risk: source path resolves outside repo: {path} ({ex})")
                elif not os.path.isfile(real_target):
                    errors.append(f"High risk: source file does not exist: {path} ({ex})")
                else:
                    parsed.append({"kind": "source", "value": path})
            else:
                parsed.append({"kind": "source", "value": path})
        elif item.startswith("class:"):
            phrase = item[len("class:"):].strip()
            if not phrase:
                errors.append(f"High risk: empty phrase after 'class:' ({ex})")
            else:
                parsed.append({"kind": "class", "value": phrase})
        elif "{" in item or "}" in item:
            errors.append(f"High risk: brace expansion unsupported in {item!r}; list each glob with ';' ({ex})")
        elif core.POLICY_LINK_RE.search(item) or "," in re.sub(r"\{[^}]*\}", "", item) or any(c.isspace() for c in item):
            free_text = True
        else:
            if item.startswith(("/", "~")):
                errors.append(f"High risk: glob must be repo-relative: {item!r} ({ex})")
            elif ".." in item.split("/"):
                errors.append(f"High risk: glob must not contain '..': {item!r} ({ex})")
            elif "***" in item:
                errors.append(f"High risk: invalid glob '***' in {item!r} ({ex})")
            elif ":" in item:
                errors.append(f"High risk: unknown prefix in {item!r} ({ex})")
            elif item.count("[") != item.count("]") or "[]" in item:
                errors.append(f"High risk: invalid character class in glob {item!r} ({ex})")
            else:
                parsed.append({"kind": "glob", "value": item})

    if free_text:
        errors.append(f"High risk: free-text format is not supported ({ex})")
        return [], warnings, errors
    return parsed, warnings, errors


def _split_known_failure_entry(item):
    """If `item` starts with `/`, scan past the closing unescaped `/` and parse `flags` + `=> action`."""
    s = item.strip()
    if not s.startswith("/"):
        if "=>" not in s:
            return None, None, None, True
        lhs, _, rhs = s.partition("=>")
        return lhs.strip(), "", rhs.strip(), False
    i, n = 1, len(s)
    escaped = False
    close = -1
    while i < n:
        c = s[i]
        if escaped:
            escaped = False
        elif c == "\\":
            escaped = True
        elif c == "/":
            close = i
            break
        i += 1
    if close < 0:
        if "=>" not in s:
            return None, None, None, True
        lhs, _, rhs = s.partition("=>")
        return lhs.strip(), "", rhs.strip(), False
    rest = s[close + 1:].strip()
    if "=>" not in rest:
        return None, None, None, True
    flags, _, rhs = rest.partition("=>")
    return s[: close + 1], flags.strip(), rhs.strip(), False


def _parse_known_failures_field(core, val):
    items = _split_policy_items(val, regex_mode=True)
    parsed, warnings, errors = [], [], []
    free_text = False
    ex = "example: Known failures: /ETIMEDOUT/ => rerun"
    for item in items:
        lhs, flags, rhs, is_free_text = _split_known_failure_entry(item)
        if is_free_text:
            free_text = True
            continue
        if flags:
            errors.append(f"Known failures: regex flags unsupported; matching is case-insensitive ({ex})")
            continue
        if not (lhs.startswith("/") and lhs.endswith("/") and len(lhs) >= 3):
            errors.append(f"Known failures: pattern {lhs!r} must be wrapped in /.../ ({ex})")
            continue
        display_rx = lhs[1:-1]
        raw_rx = display_rx.replace("\\/", "/")
        if not raw_rx:
            errors.append(f"Known failures: empty regex in {item!r} ({ex})")
            continue
        try:
            compiled = re.compile(raw_rx, core._I)
        except re.error as exc:
            errors.append(f"Known failures: invalid regex {lhs!r}: {exc} ({ex})")
            continue
        if rhs == "rerun":
            parsed.append({
                "regex": raw_rx,
                "display_regex": display_rx,
                "compiled": compiled,
                "action_kind": "rerun",
                "action": core.RERUN_ACTION_TEXT,
            })
        elif rhs.startswith("`") and rhs.endswith("`") and len(rhs) >= 2 and "`" not in rhs[1:-1]:
            cmd = rhs[1:-1].strip()
            if not cmd:
                errors.append(f"Known failures: empty command in {item!r} ({ex})")
                continue
            parsed.append({
                "regex": raw_rx,
                "display_regex": display_rx,
                "compiled": compiled,
                "action_kind": "command",
                "action": cmd,
            })
        else:
            errors.append(f"Known failures: action {rhs!r} must be 'rerun' or a backticked command ({ex})")

    if free_text:
        errors.append(f"Known failures: free-text format is not supported ({ex})")
        return [], warnings, errors
    return parsed, warnings, errors


def _check_policy_links(core, key, text, policy_path, repo_dir):
    from urllib.parse import unquote

    errs = []
    stripped = re.sub(r"`[^`\n]*`", "", text)
    base_file = os.path.dirname(os.path.abspath(policy_path))
    real_repo = os.path.realpath(repo_dir)
    for target in core.POLICY_LINK_RE.findall(stripped):
        if core.POLICY_SCHEME_RE.match(target) or target.startswith("//"):
            continue
        path, _, _ = target.partition("#")
        if not path:
            continue
        rel_p = unquote(path)
        if rel_p.startswith("/"):
            cands = [os.path.normpath(os.path.join(real_repo, rel_p.lstrip("/")))]
        else:
            cands = [
                os.path.normpath(os.path.join(base_file, rel_p)),
                os.path.normpath(os.path.join(real_repo, rel_p)),
            ]
        inside = [c for c in cands if not os.path.relpath(os.path.realpath(c), real_repo).startswith("..")]
        if not any(os.path.exists(c) for c in inside):
            errs.append(f"{key}: broken link {target!r} (not found in repo)")
            continue
        if os.path.basename(rel_p) == "SKILL.md" and not any(os.path.isfile(c) for c in inside):
            errs.append(f"{key}: linked SKILL.md does not exist: {target!r}")
    return errs


def _unique_retro_options(pairs):
    options = dict(pairs)
    if len(options) != len(pairs):
        raise ValueError("duplicate Retro setting")
    return options


def _typed_process_field(core, key, raw, *, invalid_options=None):
    if key in ("Merged-result check", "Merged-result env"):
        try:
            value = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            return None
        if key == "Merged-result env":
            return value if all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in value) else None
        return value if value and all(x and "\x00" not in x for x in value) else None
    if key == "Prod-remote":
        return raw if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", raw) and ".." not in raw and not raw.endswith(".") else None
    if key == "Repo-name":
        return raw if re.fullmatch(r"[\w.-]+", raw) and raw not in (".", "..") else None
    if key == "Review-signal":
        return core._review_signal(raw)
    if key in core._PROCESS_CHOICES:
        return raw if raw in core._PROCESS_CHOICES[key] else None
    if key == "Prod":
        patterns = _split_policy_items(raw)
        return patterns if patterns and all(re.fullmatch(r"\S+", p) for p in patterns) else None
    if key == "Owner-language":
        return raw if core._LANGUAGE(raw) else None
    if key == "Report-acks":
        return {"true": True, "false": False}.get(raw)
    if key == "Review-skip":
        entries = [tuple(v.strip() for v in item.split("->", 1)) for item in _split_policy_items(raw)]
        for entry in entries:
            if len(entry) != 2 or not core.RUN_ID.fullmatch(entry[0]) or not entry[1] or "\\" in entry[1]:
                return None
            globs, _, errors = _parse_high_risk_field(core, entry[1], None, check_fs=False)
            if errors or len(globs) != 1 or globs[0]["kind"] != "glob":
                return None
        return entries or None
    try:
        values = json.loads(raw, object_pairs_hook=_unique_retro_options if key == "Retro" else None)
    except ValueError:
        return None
    if not isinstance(values, dict):
        return None
    spec = core._PROCESS_MAPS[key]
    invalid = {k for k, v in values.items() if k not in spec or not spec[k](v)}
    if invalid_options is not None:
        invalid_options.update(invalid)
    return None if invalid else values
