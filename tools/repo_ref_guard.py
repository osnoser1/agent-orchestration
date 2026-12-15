"""Static guard: guarded review and landing modules compare external refs only through the identity layer.

GUARDED lists the modules migrated so far (#908 part A1); add a module once its ref comparisons go through it.
"""

import ast
from pathlib import Path

from .repo_common import ORCH_SCRIPTS


IDENTITY_MODULE = "orch_gate_identity_refs"
GUARDED = {
    "orch_cap_update", "orch_landing_check", "orch_landing_policy", "orch_repo_identity", "orch_review_cap",
    "orch_review_receipts", "orch_review_rounds", "orch_scope",
}
EXCEPTIONS = {
    ("orch_landing_check", "_valid_attestation"): "attestation provenance names the adapter's exact target",
    ("orch_landing_policy", "_live_signal"): "attestation provenance names the adapter's exact target",
    ("orch_review_rounds", "_review_rows"): "shared reader compares the keys its caller's matcher built",
}
RAW_HELPERS = {"_ledger_ref_key", "_clean_ref", "_land_ref_key", "_review_checkout_ref", "github_receipt_key"}
_COMPARE = (ast.Eq, ast.NotEq, ast.In, ast.NotIn)


def _is_ref(node):
    """A ref value: x["ref"], x.get("ref"), a name or attribute called ref or ending in _ref."""
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value == "ref"
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        return bool(node.args) and isinstance(node.args[0], ast.Constant) and node.args[0].value == "ref"
    label = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
    return isinstance(label, str) and (label == "ref" or label.endswith("_ref"))


def _has_ref(node):
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(_has_ref(item) for item in node.elts)
    return _is_ref(node)


def _empty(node):
    return isinstance(node, ast.Constant) and node.value in (None, "")


def violations(source, filename="<module>"):
    """Return (line, function, message) for raw ref helper calls and direct ref comparisons."""
    found = []

    class Visitor(ast.NodeVisitor):
        function = "<module>"

        def visit_FunctionDef(self, node):
            previous, self.function = self.function, node.name
            self.generic_visit(node)
            self.function = previous

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            callee = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            if callee in RAW_HELPERS:
                found.append((node.lineno, self.function, f"{self.function} calls {callee}; use {IDENTITY_MODULE}"))
            self.generic_visit(node)

        def visit_Compare(self, node):
            left = node.left
            for op, right in zip(node.ops, node.comparators):
                key_test = isinstance(op, (ast.In, ast.NotIn)) and isinstance(left, ast.Constant)
                if (isinstance(op, _COMPARE) and not key_test and not (_empty(left) or _empty(right))
                        and (_has_ref(left) or _has_ref(right))):
                    found.append((node.lineno, self.function,
                                  f"{self.function} compares a ref directly; use {IDENTITY_MODULE}"))
                left = right
            self.generic_visit(node)

    Visitor().visit(ast.parse(source, filename=filename))
    return found


def check_ref_identity_guard(root, report):
    scripts = Path(root) / ORCH_SCRIPTS
    for module in sorted(GUARDED):
        path = scripts / f"{module}.py"
        if not path.is_file():
            continue
        try:
            found = violations(path.read_text(encoding="utf-8"), str(path))
        except (SyntaxError, UnicodeDecodeError) as exc:
            report.error("ref-identity", f"{ORCH_SCRIPTS}{module}.py: cannot parse ({exc})")
            continue
        for line, function, message in found:
            if (module, function) not in EXCEPTIONS:
                report.error("ref-identity", f"{ORCH_SCRIPTS}{module}.py:{line}: {message}")
