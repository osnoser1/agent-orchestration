"""Plan handoff rendering and redaction."""

import re


_HANDOFF_FIELDS = {
    "verified head": "head", "last verified head": "head", "last verified commit": "head",
    "phase": "phase", "checks": "checks", "remaining checks": "checks", "blockers": "blockers",
    "approvals": "approvals", "approved checkpoints": "approvals", "owner decisions": "decisions",
    "artifacts": "artifacts", "skills": "skills", "phase skills": "skills",
}

_HANDOFF_SECRET_FIELD = re.compile(
    r"(?i)\b(?:[\w.-]*(?:api[ _-]*key|(?:access|private)[ _-]*key|password|passwd|pwd|secret|token|credential|cookie|session)"
    r"[\w.-]*|(?:[\w.-]+[._-])?auth|pass)[\"'*`]*\s*[:=]\s*\S.*$"
)
_HANDOFF_AUTH_HEADER = re.compile(r"(?i)^\s*[\"'*`]*authorization[\"'*`]*\s*[:=].*$|\bauthorization\s*:\s*Basic\s+\S+")
_HANDOFF_OPTION_VALUE = r"""(?:"[^"]*"|'[^']*'|\S+)"""
_HANDOFF_PASSWORD_OPTION = re.compile(
    rf"(?i)(?<![\w-])(--?(?:password|passwd|pwd)[ \t]+(?:-p[ \t]+)?){_HANDOFF_OPTION_VALUE}"
    rf"(?:([ \t]+-p[ \t]+){_HANDOFF_OPTION_VALUE})?"
)
_HANDOFF_PASSWORD_WORD = re.compile(r"""(?i)\b(password|passwd|pwd)([ \t]+)(?:"[^"]*"|'[^']*'|(?=\S*(?:\d|[^\w\s-]))\S+)""")
_HANDOFF_CREDENTIAL_URL = re.compile(r"(?<=://)[^\s/@]+@")
_HANDOFF_BEARER = re.compile(r"(?i)\bBearer\s+\S+")
_HANDOFF_TOKEN = re.compile(
    r"\b(?:AIza[A-Za-z0-9_-]{35}|(?:glpat-|xapp-)[A-Za-z0-9_-]+|(?:https?://)?hooks\.slack\.com/services/[^\s<>]+)"
)
_HANDOFF_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")


def _handoff_text(core, value, limit=155):
    value = _HANDOFF_PEM.sub("<redacted>", value)
    value = _HANDOFF_SECRET_FIELD.sub("<redacted>", value)
    value = _HANDOFF_AUTH_HEADER.sub("<redacted>", value)
    value = _HANDOFF_PASSWORD_OPTION.sub(
        lambda match: match[1] + "<redacted>" + (match[2] + "<redacted>" if match[2] else ""), value)
    value = _HANDOFF_PASSWORD_WORD.sub(r"\1\2<redacted>", value)
    value = _HANDOFF_CREDENTIAL_URL.sub("<redacted>@", value)
    value = _HANDOFF_BEARER.sub("Bearer <redacted>", value)
    value = _HANDOFF_TOKEN.sub("<redacted>", value)
    value = core._SECRETISH.sub("<redacted>", value)
    value = "".join(ch for ch in value if ch.isprintable())
    return value if limit is None else core._shown(value, limit)


def _handoff(core, plan, options, selector=None):
    state = _HANDOFF_PEM.sub("<redacted>", "\n".join(plan["plain"][slice(*plan["span"])]))
    fields = core._plan_fields(state.split("\n"), _HANDOFF_FIELDS)
    head = next((v.strip("`") for v in reversed(fields.get("head", [])) if core.COMMIT_SHA.fullmatch(v.strip("`"))), "unrecorded")
    rows = core._item_rows(plan)
    core._project_items(rows, options)
    if selector is not None:
        row = core._item_target(plan, selector)
        if row is None:
            raise ValueError("give --only an existing item ID")
        rows = [row]
    holds = [hold for row in rows if (hold := core.plan_hold(plan, ref=row["id"]))] if selector else core.plan_holds(plan)
    rows = [row for row in rows if not core.plan_hold(plan, ref=row["id"])]
    if holds and not rows:
        core._action("; ".join(dict.fromkeys(holds)))
        return
    ready = [row for row in rows if row["readiness"] == "ready"]
    active = [row for row in rows if row["readiness"] == "active"]
    decisions = [*fields.get("decisions", []), *[r["decision"] or "owner decision for " + r["id"] for r in rows if r["group"] == "needs-owner"]]
    print(f"handoff: {_handoff_text(core, core._safe_path(plan['path']))}; verified head: {head}")
    sections = {
        "phase": fields.get("phase", []), "ready": [f"{r['id']} {r['title']}" for r in ready],
        "active": [f"{r['id']} {r['title']}" for r in active],
        "blocked": fields.get("blockers", []) + [f"{r['id']}: " + ", ".join(core._capped(r["blockers"]))
                                                  for r in rows if r["readiness"] == "blocked"],
        "owner decision": decisions, "approval": fields.get("approvals", []),
        "remaining check": fields.get("checks", []), "artifact": fields.get("artifacts", []), "skill": fields.get("skills", []),
    }
    for label, values in sections.items():
        for value in core._capped(_handoff_text(core, v) for v in values):
            print(f"{label}: {value}")
    if ready or active:
        row = (ready or active)[0]
        verb = "take" if ready else "resume"
        decision = f"{verb} {_handoff_text(core, row['id'] + ' ' + row['title'])} through the existing gates"
    elif decisions:
        decision = "bring the listed decisions to the owner"
    elif sections["remaining check"]:
        decision = "run the first remaining check"
    elif sections["blocked"]:
        decision = "resolve the first blocker"
    else:
        decision = "no remaining work recorded"
    core._action("; ".join([*dict.fromkeys(holds), decision]))
