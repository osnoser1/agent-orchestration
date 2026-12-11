"""Parse the supported YAML subset with optional structural diagnostics."""

import re


def _strip(line):
    out, q = [], None
    for i, c in enumerate(line):
        if q:
            if c == q:
                q = None
        elif c in "\"'" and (i == 0 or line[i - 1] in " [{,:"):
            q = c
        elif c == "#" and (i == 0 or line[i - 1] == " "):
            break
        out.append(c)
    return "".join(out).rstrip()


def _scalar(s):
    s = s.strip()
    if s == "" or s in ("null", "~"):
        return None
    if s[0] in "\"'" and s[-1] == s[0] and len(s) > 1:
        return s[1:-1]
    if s in ("true", "false"):
        return s == "true"
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return s


def _split(s):
    parts, depth, cur, q = [], 0, "", None
    for c in s:
        if q:
            cur += c
            if c == q:
                q = None
        elif c in "\"'":
            q = c
            cur += c
        elif c in "[{":
            depth += 1
            cur += c
        elif c in "]}":
            depth -= 1
            cur += c
        elif c == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += c
    if cur.strip():
        parts.append(cur)
    return parts


def _split_kv(p):
    q = None
    for i, c in enumerate(p):
        if q:
            if c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c == ":":
            return p[:i], p[i + 1 :]
    return p, ""


def _unquote_key(k):
    k = k.strip()
    return k[1:-1] if len(k) > 1 and k[0] in "\"'" and k[-1] == k[0] else k


def _yaml_duplicate(mapping, key, path, diagnostics):
    if diagnostics is not None and key in mapping:
        diagnostics.append(("duplicate key", path))


def _value(s, path=(), diagnostics=None):
    s = s.strip()
    if s.startswith("{") and s.endswith("}"):
        d = {}
        for p in _split(s[1:-1]):
            k, v = _split_kv(p)
            key = _unquote_key(k)
            child = (*path, key)
            _yaml_duplicate(d, key, child, diagnostics)
            d[key] = _value(v, child, diagnostics)
        return d
    if s.startswith("[") and s.endswith("]"):
        return [_value(p, (*path, index), diagnostics) for index, p in enumerate(_split(s[1:-1]))]
    return _scalar(s)


def _yaml_ignored_lines(lines, start, parent_indent, path, ignored):
    parents = [(parent_indent, path)]
    for index in range(start, len(lines)):
        indent, content = lines[index]
        if indent <= parent_indent:
            break
        while parents[-1][0] >= indent:
            parents.pop()
        key = _unquote_key(_split_kv(content)[0])
        child = (*parents[-1][1], key)
        ignored.setdefault(index, child)
        parents.append((indent, child))


def _nested_paths(value, path):
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = (*path, key)
            yield child_path
            yield from _nested_paths(child, child_path)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _nested_paths(child, (*path, index))


def _ignored_diagnostics(content, path):
    yield "invalid indentation", path
    yield "discarded line", (*path[:-1], content)
    if re.match(r"^[\w.-]+\s*:", content):
        _, value = _split_kv(content)
        yield from (("invalid indentation", child) for child in _nested_paths(_value(value), path))


def _flow_continuation(lines, start, indent):
    depth, quote, parts, last = 0, None, [], ""
    first = re.sub(r"^(?:(?:&\S+|!\S*)\s+)+", "", lines[start][1])
    value = first if first.startswith("[") else _split_kv(first)[1].strip()
    value = re.sub(r"^(?:(?:&\S+|!\S*)\s+)*", "", value)
    if not value.startswith(("[", "{")):
        return None
    for index in range(start, len(lines)):
        line_indent, content = lines[index]
        if index > start and line_indent < indent:
            break
        parts.append(content)
        text = value if index == start else content
        pos = 0
        while pos < len(text):
            char = text[pos]
            pos += 1
            if quote == '"':
                if char == "\\":
                    pos += 1
                elif char == quote:
                    quote, last = None, char
                continue
            if quote:
                if char == quote and text[pos:pos + 1] == quote:
                    pos += 1
                elif char == quote:
                    quote, last = None, char
                continue
            if char in "\"'" and last in ("", "[", "{", ",", ":"):
                quote = char
            elif char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
            if not char.isspace():
                last = char
        if depth <= 0:
            break
    return " ".join(parts) if len(parts) > 1 else None


def _diagnose_flow(lines, index, indent, path, diagnostics, *, standalone=False):
    if (diagnostics is not None and (not standalone or re.sub(r"^(?:(?:&\S+|!\S*)\s+)+", "", lines[index][1]).startswith("["))
            and (flow := _flow_continuation(lines, index, indent))):
        diagnostics.append(("flow continuation", (*path, flow)))


def _diagnose_split_key(lines, index, indent, path, diagnostics):
    if (diagnostics is not None and index + 1 < len(lines)
            and lines[index + 1][0] >= indent and lines[index + 1][1].startswith(":")
            and ":" not in lines[index][1]):
        content = lines[index][1] + " " + lines[index + 1][1]
        diagnostics.append(("flow continuation", (*path, content)))


def parse_assets_yaml(text, *, diagnostics=None):
    lines = []
    tabbed, ignored, line_numbers = set(), {}, []
    for line_number, raw in enumerate(text.removeprefix("\ufeff").splitlines(), 1):
        line = _strip(raw)
        content = line.strip()
        if content and not content.startswith(("#", "%YAML ")) and content not in ("---", "..."):
            if diagnostics is not None and "\t" in line[:len(line) - len(line.lstrip())]:
                tabbed.add(len(lines))
            lines.append((len(line) - len(line.lstrip(" ")), content))
            line_numbers.append(line_number)

    def block(i, ind, path):
        _diagnose_split_key(lines, i, ind, path, diagnostics)
        _diagnose_flow(lines, i, ind, path, diagnostics, standalone=True)
        if lines[i][1].startswith("{"):
            if diagnostics is not None:
                diagnostics.append(("unsupported flow map", (*path, f"line {line_numbers[i]}")))
            return _value(lines[i][1], path, diagnostics), i + 1
        if lines[i][1].startswith("- "):
            res = []
            while i < len(lines) and lines[i][0] == ind and lines[i][1].startswith("- "):
                body = lines[i][1][2:]
                lines[i] = (ind + 2, body)
                child = (*path, len(res))
                if re.match(r"""^[^\s"'{\[][^:]*:(\s|$)""", body):
                    v, i = block(i, ind + 2, child)
                else:
                    v, i = _value(body, child, diagnostics), i + 1
                res.append(v)
            return res, i
        d = {}
        child = path
        while i < len(lines) and lines[i][0] == ind and not lines[i][1].startswith("- "):
            _diagnose_flow(lines, i, ind, path, diagnostics)
            k, v = _split_kv(lines[i][1])
            k, v = _unquote_key(k), v.strip()
            child = (*path, k)
            _yaml_duplicate(d, k, child, diagnostics)
            if i in tabbed:
                diagnostics.append(("invalid indentation", child))
            i += 1
            if v == "":
                if i < len(lines) and lines[i][0] > ind:
                    d[k], i = block(i, lines[i][0], child)
                elif i < len(lines) and lines[i][0] == ind and lines[i][1].startswith("- "):
                    d[k], i = block(i, ind, child)
                else:
                    d[k] = None
            else:
                d[k] = _value(v, child, diagnostics)
        if diagnostics is not None:
            _yaml_ignored_lines(lines, i, ind, child, ignored)
        return d, i

    if not lines:
        return {}
    indent, first = lines[0]
    if first.startswith(("{", "[")) or (not first.startswith("- ") and _split_kv(first)[0] == first):
        result, end = _value(first, diagnostics=diagnostics), 1
    else:
        result, end = block(0, indent, ())
    if diagnostics is not None:
        _yaml_ignored_lines(lines, end, -1, (), ignored)
        for index in sorted(ignored):
            path = ignored[index]
            diagnostics.extend(_ignored_diagnostics(lines[index][1], path))
    return result
