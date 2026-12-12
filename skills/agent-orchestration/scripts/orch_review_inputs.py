"""Validation and diagnostics for reviewed commits and evidence."""

import re


def review_head(core, value):
    head = (value or "").lower()
    if not core.COMMIT_SHA.fullmatch(head):
        rejected = repr(value) if value is not None else "missing"
        raise ValueError(f"--head {rejected}: pass --head with the full reviewed commit SHA and rerun review-round")
    return head


def _review_evidence_diagnostic(core, value):
    url = value.lstrip()
    if re.match(r"(?:[a-zA-Z][a-zA-Z0-9+.-]*:)?//", url):
        address = url.split("//", 1)[1]
        authority = re.split(r"[/?#]", address, maxsplit=1)[0]
        forbidden = [name for present, name in (
            ("@" in authority, "credentials"), ("?" in address.split("#", 1)[0], "a query"),
            ("#" in address, "a fragment"),
        ) if present]
        reason = "URL contains " + ", ".join(forbidden) if forbidden else "expected a well-formed HTTP(S) URL"
        # Keep URL components out of both the diagnosis and the suggested label.
        return " URL", reason, "review-evidence"
    if re.search(r"[@?#=/\\]", value):
        # URL- or path-shaped values may still carry secrets (missing scheme, one slash); never echo them.
        return " value", "looks like a malformed URL or path; pass a well-formed HTTP(S) URL or a result label", \
            "review-evidence"
    reason = "expected an HTTP(S) URL or a result label starting with a letter or digit and using only ASCII letters, digits, . _ : -"
    return f" {value!r}", reason, core.norm(value) or "review-evidence"


def review_evidence(core, evidence, report):
    pointers = list(dict.fromkeys(evidence))
    if not pointers and not report:
        raise ValueError("pass --evidence with a result label or URL, or link the review report")
    for index, value in enumerate(evidence, 1):
        if not core._review_pointer(value):
            position = f" #{index}" if len(evidence) > 1 else ""
            display, reason, slug = _review_evidence_diagnostic(core, value)
            raise ValueError(f"--evidence{position}{display}: {reason}; replace with --evidence {slug} "
                             "and rerun review-round")
    return pointers
