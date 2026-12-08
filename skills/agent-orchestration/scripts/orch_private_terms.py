"""Private-term source and matcher shared by filing and repository checks."""

import os


def load_terms(terms_file=None):
    """Read case-folded terms, raising FileNotFoundError when no list exists."""
    if terms_file is None:
        terms_file = os.environ.get("AO_PRIVATE_TERMS") or "~/.config/agent-orchestration/private-terms.txt"
        terms_file = os.path.expanduser(terms_file)
    with open(terms_file, encoding="utf-8-sig") as lines:
        return {line.casefold() for line in map(str.strip, lines) if line and not line.startswith("#")}


def contains_term(text, terms):
    folded = text.casefold()
    return any(term in folded for term in terms)
