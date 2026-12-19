"""Pure observations for the identity shadow. Discovery never establishes proof."""

import re

_ROUTE = r"pull-requests|pulls?|merge_requests|issues"
_TAIL = re.compile(rf"/({_ROUTE})/(?:[./]+)?([^/?#]+)", re.I | re.ASCII)
_FLAT = re.compile(rf"(?=-({_ROUTE})-)", re.I | re.ASCII)
_FLAT_NAV = re.compile(r"([0-9]+)-(?:files|commits(?:-[a-fA-F0-9]+)?|changes|diffs|checks|overview)")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
_SHORT = re.compile(r"(pr[-_ #]+)?([0-9]+)", re.I | re.ASCII)
_NAV = re.compile(r"(?:/(?:files|commits|changes|diffs|checks|overview)(?:/[a-fA-F0-9]+)?)?/?$")
_AUTH = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?")
_PATH = re.compile(r"[A-Za-z0-9_.~-]+(?:/[A-Za-z0-9_.~-]+)+")
_DIGITS = re.compile(r"[0-9]+")


def token(text):
    if not _TOKEN.fullmatch(text):
        return None
    return (text.lstrip("0") or "0") if _DIGITS.fullmatch(text) else text


def spelling(raw):
    """Read tails without URL parsing, even with malformed authority or path."""
    path, marker, suffix = raw.partition("#")
    path = path.partition("?")[0]
    suffix = suffix.partition("?")[0]
    routes = list(_TAIL.finditer(path))
    if routes:
        match = routes[-1]
        prefix = path[:match.start()].removesuffix("/-")
        repository = prefix.partition("://")[2]
        valid = (len(routes) == 1 and path.startswith(("https://", "http://"))
                 and repository and not any(segment in ("", ".", "..") for segment in repository.split("/"))
                 and _NAV.fullmatch(path[match.end():]) and match[0].count("/") == 2
                 and raw.isprintable() and "@" not in path)
        return "web" if valid else "candidate", match[1].lower(), tuple(m[2] for m in routes)
    if marker:
        shape = "transport" if "://" in path or "@" in path else "hash"
        return shape, None, (suffix.lstrip("./"),)
    if short := _SHORT.fullmatch(raw):
        return "pr" if short[1] else "short", None, (short[2],)
    flat = None
    for flat in _FLAT.finditer(path):
        pass
    if flat:
        tail = path[flat.end(1)+1:]
        if _TOKEN.fullmatch(tail):
            nav = _FLAT_NAV.fullmatch(tail)
            return "flattened", flat[1].lower(), (nav[1] if nav else tail,)
    if "://" in raw or "@" in raw or "?" in raw or re.search(rf"/(?:{_ROUTE})/?$", raw):
        return "candidate", None, ()
    if raw.startswith(("/", "./", "../", "~", "\\")) or re.match(r"^[A-Za-z]:[/\\]", raw):
        raw = re.split(r"[/\\]", raw.rstrip("/\\"))[-1]
    return "local", None, (raw,)


def _safe(value):
    return isinstance(value, str) and value.strip() and value.isprintable()


def _spellings(keys, clean, text, shape, parts, truncated):
    """Keep public spellings and bounded prefix witnesses in separate domains."""
    if truncated:
        if _safe(text) and not any(char in text for char in "@?/"):
            keys.add("prefix:"+text)
        return
    if shape == "local":
        value = parts[0]
    elif shape == "web":
        value = text.partition("?")[0].partition("#")[0]
    elif shape in ("short", "pr", "hash", "flattened") and not re.match(r"(?:[/~]|[A-Za-z]:[/\\]|\.)", text):
        value = text
    else:
        return
    if not _safe(value) or value == "item" or "@" in value or "?" in value:
        return
    keys.add("spelling:"+value)
    projection = clean(value)
    if len(projection) == 64:
        keys.add("prefix:"+projection)
    elif projection != "item":
        keys.add("spelling:"+projection)


def _discover(c, data, label, clean, source, cut):
    """Build the denial index before decoding any proof."""
    origin, position, digest = source.shape, source.position, source.digest
    stored = origin == "legacy"
    witnesses = []
    keys = set()
    routes = set()
    invalid = False

    def witness(value, src):
        if value and value != "item" and _safe(value):
            witnesses.append(c.Valid(value, src))
            keys.add("item:" + value)

    def observe(text, field, truncated=False):
        nonlocal invalid
        shape, route, parts = spelling(text)
        src = c.Source(field+"."+shape, position, digest)
        if route:
            routes.add(route)
        if (shape in ("candidate", "transport") or shape == "flattened" and not (stored and field == origin and data.get("proof"))
                or len(parts) > 1 or not text.isprintable()):
            invalid = True
        _spellings(keys, clean, text, shape, parts, truncated)
        if truncated:
            return
        for part in parts:
            if shape == "local":
                # A stored display projection cannot contradict its lossless local ID.
                if field != "legacy" or not data.get("local_id"):
                    witness(token(part) or part, src)
            else:
                value = re.sub(r"%3([0-9])", r"\1", part)
                witness(token(value), src)
                if value != part or not token(value):
                    invalid = True

    observe(label, origin, cut)
    for field in ("claim", "local_id"):
        value = data.get(field)
        if isinstance(value, str) and value and (field == "local_id" or "#" in value or _TAIL.search(value) or _FLAT.search(value)):
            observe(value, field)
    item = data.get("item_id")
    if isinstance(item, str):
        witness(token(item), c.Source("item_id", position, digest))
    return keys, tuple(witnesses), routes, invalid


def _components(c, decoded, data, schema, code, hint, route):
    fail = c.DerivationFailure
    missing = c.Failed(code, schema)
    authority = path = namespace = kind = missing
    identity = c.Failed(code, schema, hint)
    if decoded and code == fail.UNVERIFIED:
        domain, location, identifier = decoded
        proof = data.get("proof")
        proof = proof if isinstance(proof, dict) else {}
        if domain in ("local", "legacy") and _safe(location) and _safe(identifier) and spelling(identifier)[0] == "local":
            authority = path = c.Failed(fail.INAPPLICABLE, schema)
            if (domain != "legacy" or "-" not in identifier) and hint == identifier:
                namespace = c.Valid(location, schema)
                identity = c.Valid(identifier, schema)
                kind = c.Valid("local", schema)
        elif domain in ("pr", "issue", "unknown", "github"):
            host, _, repo = location.partition("/")
            src = c.Source("live" if "adapter" in proof else "fetch" if proof else "legacy", schema.position, schema.digest)
            if _AUTH.fullmatch(host) and ".." not in host:
                authority = c.Valid(host, src)
            if _PATH.fullmatch(repo) and not {".", ".."}.intersection(repo.split("/")):
                path = c.Valid(repo, src)
            if hint == identifier and re.fullmatch("[1-9][0-9]*", identifier):
                identity = c.Valid(identifier, schema)
            if proof.get("route"):
                if isinstance(route, c.Valid) and route.value != proof["route"]:
                    return namespace, authority, path, identity, c.Failed(fail.CONTRADICTORY, src), route
                route = c.Valid(proof["route"], src)
            if domain != "unknown" and (proof.get("route") or domain == "github" or host == "github.com" or not proof):
                kind = c.Valid("pr" if domain == "github" else domain, src)
    return namespace, authority, path, identity, kind, route


def derive(c, row, decode, clean, *, raw=None, position=None, digest=None):
    """Take decoded proof from the existing strict decoder, never from label similarity."""
    fail = c.DerivationFailure
    stored = raw is None
    fact = row.get("ref_identity")
    versioned = "ref_identity" in row
    data = fact if isinstance(fact, dict) else {}
    label = row.get("ref") if stored else raw
    label = label if isinstance(label, str) else ""
    cut = stored and len(label) == 64
    origin = "legacy" if stored else "input"
    source = c.Source(origin, position, digest)
    schema = c.Source("stored" if stored else "input", position, digest)
    keys, witnesses, routes, invalid = _discover(c, data, label, clean, source, cut)
    decoded = decode()
    project = row.get("repo")
    project = project if _safe(project) else None
    project_fact = c.Valid(project, source) if project else c.Failed(fail.MISSING, source)
    values = {w.value for w in witnesses}
    hint = next(iter(values)) if len(values) == 1 else None
    code = fail.TRUNCATED if cut and not hint else fail.UNVERIFIED
    if versioned and not decoded and (data.get("kind") != "unverified" or type(data.get("version")) is not int
                                     or data.get("version") != 1):
        code = fail.MALFORMED
    if invalid:
        code = fail.MALFORMED
    if len(values) > 1 or len(routes) > 1:
        code = fail.CONTRADICTORY
    if not values and code == fail.UNVERIFIED:
        code = fail.MISSING
    route = c.Valid(next(iter(routes)), source) if len(routes) == 1 else c.Failed(
        fail.AMBIGUOUS if routes else fail.MISSING, source)
    namespace, authority, path, item, kind, route = _components(c, decoded, data, schema, code, hint, route)
    if not decoded and code == fail.UNVERIFIED and not cut and hint:
        shape, _, parts = spelling(label)
        if shape in ("web", "pr", "short", "hash") and parts == (hint,) and re.fullmatch("[1-9][0-9]*", hint):
            item = c.Valid(hint, witnesses[0].source)
    if isinstance(kind, c.Failed) and any(w.source.shape.endswith(".pr") for w in witnesses):
        kind = c.Failed(kind.code, schema, "pr")
    facts = c.Derivation(project_fact, namespace, authority, path, item, kind, route, witnesses)
    return c.Row(project, tuple(sorted(keys)), derivation=facts)


def compare_sources(c, left, right):
    """Only complete observations can demonstrate separation. No permission result."""
    a, b = left.derivation, right.derivation
    if any(key.startswith("spelling:") for key in set(left.keys).intersection(right.keys)):
        return c.SameItem.UNRESOLVED
    if a.complete and b.complete and (a.item.value != b.item.value or
            isinstance(a.authority, c.Valid) and isinstance(b.authority, c.Valid)
            and a.authority.value != b.authority.value):
        return c.SameItem.DISTINCT
    return c.SameItem.UNRESOLVED
