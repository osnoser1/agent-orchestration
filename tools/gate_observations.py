"""Version-controlled exceptions for comparing gate replays.

Declare the exact ledger paths or output forms in the PR that introduces them.
Remove an entry when the corresponding data starts controlling a decision.
The shadow admission emitter reports one comparison with a named ledger reader.
"""

import json
import re


LEDGER_FIELDS = {
    ("ref_shadow",): "Records disagreements with the existing admission predicate.",
    ("ref_identity",): "Stores identity evidence while admission still uses the existing predicate.",
    ("item_kind",): "Records the item classification for shadow identity comparisons.",
    ("ref_identity", "item_kind"): "Records the item classification inside an existing shadow identity.",
}

SHADOW_ADVISORY = re.compile(
    r"advisory: [^\r\n]{1,160} "
    r"\((?:attempt|author|binding|cap|cap-update|checkout|dispatch|exception|moved|peers|"
    r"review-round|scope|selected-review|self-review)\) "
    r"(?:current=same shadow=(?:distinct|unresolved)|current=distinct shadow=(?:same|unresolved))"
)


def ledger_row_changes(before, after, path=()):
    """Return the presence changes, or None if any other part of the row changed."""
    observations = set()
    for key in before.keys() | after.keys():
        field = (*path, key)
        if key not in before or key not in after:
            if field not in LEDGER_FIELDS:
                return None
            observations.add((key, "added" if key in after else "removed"))
            continue
        left, right = before[key], after[key]
        if isinstance(left, dict) and isinstance(right, dict):
            nested = ledger_row_changes(left, right, field)
            if nested is None:
                return None
            observations.update(nested)
        elif json.dumps(left, sort_keys=True) != json.dumps(right, sort_keys=True):
            return None
    return observations


def decision_output(lines):
    return [line for line in lines if not (isinstance(line, str) and SHADOW_ADVISORY.fullmatch(line))]
