"""Import reviewer verdicts and finding counts."""

import os


class BlockingReportError(ValueError):
    pass


def review_report_result(path, finding_counts, results, classes_allowed, nonblocking, blocking):
    headers = {}
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as stream:
            for line in stream:
                key, _, value = line.partition(":")
                if key not in ("VERDICT", "FINDINGS"):
                    continue
                if key in headers:
                    raise ValueError(f"use one {key}: line in --from-report")
                headers[key] = value.strip()
    except (OSError, UnicodeError):
        raise ValueError("pass a readable UTF-8 review file with --from-report") from None
    result = headers.get("VERDICT")
    if result not in results:
        raise ValueError("use VERDICT: " + "|".join(results) + " in --from-report")
    classes, severity = [], {}
    for value in headers.get("FINDINGS", "").split():
        kind, sep, number = value.partition("=")
        if kind in ("blocking", "important", "nit"):
            if not sep or not number.isdecimal() or kind in severity:
                raise ValueError("use FINDINGS: blocking=N important=N nit=N with non-negative counts")
            severity[kind] = int(number)
        elif sep and number == "0" and kind in classes_allowed:
            continue
        else:
            classes.append(value)
    counts = finding_counts(classes)
    _require_blocking_classes(result, counts, severity.get("blocking", 0), blocking)
    if counts and severity.get("important", 0):
        print("advisory: severity counts are not added to classes; verify every important finding and edit FINDINGS: CLASS=COUNT to include it")
    if not counts:
        counts = {k: v for k, v in (("other", severity.get("important", 0)),
                                     ("follow-up", severity.get("nit", 0))) if v}
    if result == "clean" and any(k not in nonblocking for k in counts):
        raise ValueError("use FINDINGS: with only follow-up or accepted-risk for VERDICT: clean")
    if result == "findings" and not counts:
        raise ValueError("include FINDINGS: CLASS=COUNT ... for VERDICT: findings")
    return result, counts


def _require_blocking_classes(result, counts, severity, blocking):
    classified = {kind: counts[kind] for kind in blocking if kind in counts}
    if severity > sum(classified.values()):
        verdict = "use VERDICT: findings and " if result == "clean" else ""
        raise BlockingReportError(
            f"hold review recording: FINDINGS: blocking={severity} needs a blocking class for each finding; "
            f"{verdict}keep blocking={severity} and add the matching CLASS=COUNT entries from {', '.join(blocking)}"
        )
    if result == "clean" and classified:
        findings = " ".join(f"{kind}={count}" for kind, count in classified.items())
        raise BlockingReportError(
            f"hold review recording: VERDICT: clean conflicts with blocking FINDINGS: {findings}; "
            "correct the report to VERDICT: findings"
        )
