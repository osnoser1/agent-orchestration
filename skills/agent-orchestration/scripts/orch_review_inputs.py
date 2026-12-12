"""Validation and diagnostics for reviewed commits and evidence."""

import re


def review_head(core, value):
    head = (value or "").lower()
    if not core.COMMIT_SHA.fullmatch(head):
        rejected = repr(value) if value is not None else "missing"
        raise ValueError(f"--head {rejected}: pass --head with the full reviewed commit SHA and rerun review-round")
    return head


def _review_evidence_replacement(core, value):
    if re.match(r"https?://", value):
        address = re.split(r"[?#]", value, maxsplit=1)[0].split("://", 1)[1]
        authority, _, path = address.partition("/")
        forbidden = [name for present, name in (
            ("@" in authority, "credentials"), ("?" in value.split("#", 1)[0], "a query"),
            ("#" in value, "a fragment"),
        ) if present]
        reason = "HTTP(S) URL contains " + ", ".join(forbidden) if forbidden else "malformed HTTP(S) URL"
        label = authority.rsplit("@", 1)[-1] + "/" + path
    else:
        reason = "expected an HTTP(S) URL or a result label starting with a letter or digit and using only ASCII letters, digits, . _ : -"
        label = value
    return reason, core.norm(label) or "review-evidence"


def review_evidence(core, evidence, report):
    pointers = list(dict.fromkeys(evidence))
    if not pointers and not report:
        raise ValueError("pass --evidence with a result label or URL, or link the review report")
    for index, value in enumerate(evidence, 1):
        if not core._review_pointer(value):
            position = f" #{index}" if len(evidence) > 1 else ""
            reason, slug = _review_evidence_replacement(core, value)
            raise ValueError(f"--evidence{position} {value!r}: {reason}; replace with --evidence {slug} "
                             "and rerun review-round")
    return pointers
