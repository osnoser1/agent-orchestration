"""Parse the supported YAML subset with optional structural diagnostics."""

import re


def _unquoted(s):
    q, i = None, 0
    while i < len(s):
        c = s[i]
        if q == "'" and c == "'" and i + 1 < len(s) and s[i + 1] == "'":
            i += 2
            continue
        if q == '"' and c == "\\":
            i += 2
            continue
        if q:
            if c == q:
                q = None
        elif c in "\"'" and (i == 0 or s[i - 1].isspace() or s[i - 1] in "[{,:"):
            q = c
        else:
            yield i, c
        i += 1


def _strip(line):
    for i, c in _unquoted(line):
        if c == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line.rstrip()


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
    parts, depth, start = [], 0, 0
    for i, c in _unquoted(s):
        if c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append(s[start:i])
            start = i + 1
    if s[start:].strip():
        parts.append(s[start:])
    return parts


def _split_kv(p):
    for i, c in _unquoted(p):
        if c == ":":
            return p[:i], p[i + 1 :]
    return p, ""


def _unquote_key(k):
    k = k.strip()
    return k[1:-1] if len(k) > 1 and k[0] in "\"'" and k[-1] == k[0] else k


def _yaml_duplicate(mapping, key, path, diagnostics):
    if diagnostics is not None and key in mapping:
        diagnostics.append(("duplicate key", path))


def _flow_item(s, path, diagnostics):
    s = s.strip()
    content = re.sub(r"^(?:(?:&\S+|!\S+)\s+)+", "", s)
    if not content.startswith(("[", "{")):
        key, value = _split_kv(s)
        if key != s and key.strip() and (not value or value[0].isspace()):
            key = _unquote_key(key)
            return {key: _value(value, (*path, key), diagnostics)}
    return _value(s, path, diagnostics)


def _value(s, path=(), diagnostics=None):
    s = s.strip()
    s = re.sub(r"^(?:(?:&\S+|!\S+)\s+)+(?=[\[{])", "", s)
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
        return [_flow_item(p, (*path, index), diagnostics) for index, p in enumerate(_split(s[1:-1]))]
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


def _diagnose_split_key(lines, index, indent, path, diagnostics):
    if (diagnostics is not None and index + 1 < len(lines)
            and lines[index + 1][0] >= indent and lines[index + 1][1].startswith(":")
            and ":" not in lines[index][1]):
        content = lines[index][1] + " " + lines[index + 1][1]
        diagnostics.append(("split key", (*path, content)))


def _flow_value(content):
    body = content.removeprefix("- ").strip()
    candidate = re.sub(r"^(?:(?:&\S+|!\S+)\s+)+", "", body)
    if candidate.startswith(("[", "{")):
        return candidate
    _, value = _split_kv(body)
    return re.sub(r"^(?:(?:&\S+|!\S+)\s+)+", "", value.strip())


def _flow_balance(value):
    stack = []
    for i, c in _unquoted(value):
        if c in "[{":
            stack.append(c)
        elif c in "]}":
            if not stack or stack.pop() != {']': '[', '}': '{'}[c]:
                return None
            if not stack and value[i + 1:].strip():
                return None
    return stack


def _own_line_flow(content, opening):
    return content.lstrip().startswith((opening, "&", "!")) and _flow_value(content).startswith(opening)


def _block_flow(content, index, path, diagnostics, line_number):
    if _own_line_flow(content, "["):
        return _value(content, path, diagnostics), index + 1
    if _own_line_flow(content, "{"):
        if diagnostics is not None:
            diagnostics.append(("unsupported flow map", (*path, f"line {line_number}")))
        return _value(content, path, diagnostics), index + 1
    return None


def _join_flow_lines(lines, line_numbers, tabbed):
    i = 0
    while i < len(lines):
        indent, content = lines[i]
        flow = _flow_value(content)
        balance = _flow_balance(flow) if flow.startswith(("[", "{")) else None
        if balance:
            combined, end = content, i + 1
            while end < len(lines) and lines[end][0] > indent:
                if end in tabbed:
                    break
                combined += " " + lines[end][1]
                balance = _flow_balance(_flow_value(combined))
                if balance is None:
                    break
                if not balance:
                    lines[i] = (indent, combined)
                    del lines[i + 1:end + 1]
                    del line_numbers[i + 1:end + 1]
                    removed = end - i
                    tabbed = {n if n <= i else n - removed for n in tabbed if n <= i or n > end}
                    break
                end += 1
        i += 1
    return tabbed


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

    tabbed = _join_flow_lines(lines, line_numbers, tabbed)

    def block(i, ind, path):
        _diagnose_split_key(lines, i, ind, path, diagnostics)
        if flow := _block_flow(lines[i][1], i, path, diagnostics, line_numbers[i]):
            return flow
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
