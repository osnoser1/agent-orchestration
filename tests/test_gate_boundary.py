"""Static boundary for #991 clarification 11: select and review-round never reach landing-only helpers.

select and review-round call the target module's `gather` side; only land-check calls `admit`.
The check follows module-level functions and `core._sibling_module("name")` calls. Calls through
core's compatibility exports are checked by name only: a reached function must not name one.
"""

import ast
from pathlib import Path
import re
import unittest

from tools.repo_common import ORCH_SCRIPTS

SCRIPTS = Path(__file__).resolve().parents[1] / ORCH_SCRIPTS
TARGET = "orch_gate_target"
COMMANDS = ("orch_dispatch_select", "orch_review_rounds")
# The target module functions select and review-round call.
ENTRIES = ("gather", "review", "promote", "round_target", "merge_base")
LANDING = re.compile(r"(?:^|_)landing_|^_?land_check|^orch_landing")
LANDING_ONLY = {"admit", "_target_hold", "high_risk_diff", "_matches_diff", "resolve_review_base"}
# Review helpers that main already reads from the landing preflight module.
SHARED = {("_landing_preflight", "_review_forge_ci")}


def parse(module):
    path = SCRIPTS / f"{module}.py"
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def sibling(node):
    """Return the module name when node is `core._sibling_module("name")`."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_sibling_module"
            and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
        return node.args[0].value
    return None


def landing_references(tree):
    """Yield each identifier, import or sibling module name in tree that names a landing-only helper."""
    shared = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)
              and isinstance(node.value, ast.Attribute) and (node.value.attr, node.attr) in SHARED}
    for node in ast.walk(tree):
        if id(node) in shared:
            continue
        if isinstance(node, ast.Name):
            names = (node.id,)
        elif isinstance(node, ast.Attribute):
            names = (node.attr,)
        elif isinstance(node, ast.Import):
            names = tuple(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names = (node.module or "", *(alias.name for alias in node.names))
        elif module := sibling(node):
            names = (module,)
        else:
            continue
        yield from (f"{name} at line {node.lineno}" for name in names if name in LANDING_ONLY or LANDING.search(name))


def functions(tree):
    return {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def references(function):
    """Yield (module or None, name) for each name the function body can call."""
    bound = {}
    for node in ast.walk(function):
        if isinstance(node, ast.Assign) and (module := sibling(node.value)):
            bound.update((target.id, module) for target in node.targets if isinstance(target, ast.Name))
    for node in ast.walk(function):
        if isinstance(node, ast.Name):
            yield None, node.id
        elif isinstance(node, ast.Attribute):
            owner = sibling(node.value) or (bound.get(node.value.id) if isinstance(node.value, ast.Name) else None)
            if owner:
                yield owner, node.attr


def reached(module, entries):
    """Return the functions reachable from entries, keyed by (module, name)."""
    tables, seen, pending = {}, {}, [(module, name) for name in entries]
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        owner, name = key
        if owner not in tables:
            tables[owner] = functions(parse(owner))
        seen[key] = node = tables[owner].get(name)
        if node is not None:
            pending.extend((callee_module or owner, callee) for callee_module, callee in references(node))
    return {key: node for key, node in seen.items() if node is not None}


class GateBoundary(unittest.TestCase):
    def test_select_and_review_round_name_no_landing_helper(self):
        for module in COMMANDS:
            with self.subTest(module=module):
                self.assertEqual(list(landing_references(parse(module))), [])

    def test_target_functions_they_call_reach_no_landing_helper(self):
        self.assertLessEqual(set(ENTRIES), functions(parse(TARGET)).keys())
        found = reached(TARGET, ENTRIES)
        self.assertIn(("orch_risk_paths", "diff_matches"), found)
        self.assertNotIn((TARGET, "admit"), found)
        for (module, name), node in found.items():
            with self.subTest(function=f"{module}.{name}"):
                self.assertEqual(list(landing_references(node)), [])
        for module in {module for module, _ in found}:
            imports = [node for node in parse(module).body if isinstance(node, (ast.Import, ast.ImportFrom))]
            self.assertEqual([ref for node in imports for ref in landing_references(node)], [], module)

    def test_only_land_check_admits(self):
        callers = set()
        for path in SCRIPTS.glob("orch*.py"):
            tree = parse(path.stem)
            for name, node in functions(tree).items():
                if (TARGET, "admit") in set(references(node)) or (path.stem == TARGET and name != "admit"
                                                                    and (None, "admit") in set(references(node))):
                    callers.add(f"{path.stem}.{name}")
            if any(isinstance(node, ast.ImportFrom) and node.module == TARGET for node in ast.walk(tree)):
                callers.add(path.stem)
        self.assertEqual(callers, {"orch_landing_policy._landing_inputs"})


if __name__ == "__main__":
    unittest.main()
