"""Import reviewer verdicts and finding counts."""

import os


class BlockingVerdictMismatch(ValueError):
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
    if result in ("clean", "findings"):
        classified = " ".join(f"{kind}={counts[kind]}" for kind in blocking if kind in counts)
        if classified:
            raise BlockingVerdictMismatch(
                f"hold review recording: VERDICT: {result} conflicts with blocking FINDINGS: {classified}; "
                "correct the report to VERDICT: regression or VERDICT: design-gap as appropriate"
            )
    if severity.get("blocking", 0) and not any(k not in nonblocking for k in counts):
        corrected = dict(counts)
        corrected["other"] = severity["blocking"] + severity.get("important", 0)
        if severity.get("nit") and "follow-up" not in corrected:
            corrected["follow-up"] = severity["nit"]
        line = "FINDINGS: " + " ".join(f"{k}={v}" for k, v in corrected.items())
        verdict = "change to VERDICT: findings and " if result == "clean" else ""
        raise ValueError(f"{verdict}classify blocking findings and replace the line with {line}; replace other with a more specific class when known")
    if counts and severity.get("important", 0):
        print("advisory: severity counts are not added to classes; verify every important finding and edit FINDINGS: CLASS=COUNT to include it")
    if not counts:
        counts = {k: v for k, v in (("other", severity.get("important", 0)),
                                     ("follow-up", severity.get("nit", 0))) if v}
    if result == "clean" and severity.get("blocking", 0):
        line = "FINDINGS: " + " ".join(f"{k}={v}" for k, v in counts.items())
        raise ValueError(f"change to VERDICT: findings and use {line}")
    if result == "clean" and any(k not in nonblocking for k in counts):
        raise ValueError("use FINDINGS: with only follow-up or accepted-risk for VERDICT: clean")
    if result == "findings" and not counts:
        raise ValueError("include FINDINGS: CLASS=COUNT ... for VERDICT: findings")
    return result, counts
