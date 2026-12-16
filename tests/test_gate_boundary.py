"""Static boundary for #991 clarification 11: select and review-round never reach landing-only helpers.

select and review-round call the target module's non-admitting side; only land-check calls `admit`.
The entry points are the target module functions that the two command modules name. From them the
check follows module functions, `core._sibling_module("name")` calls, literal dynamic imports
(`importlib.import_module`, `__import__`) and `getattr` with a literal name. Calls through core's
compatibility exports are checked by name only: a reached function must not name one, and none of
its string literals may name a landing module or helper.
"""

import ast
from pathlib import Path
import re
import unittest

from tools.repo_common import ORCH_SCRIPTS

SCRIPTS = Path(__file__).resolve().parents[1] / ORCH_SCRIPTS
TARGET = "orch_gate_target"
COMMANDS = ("orch_dispatch_select", "orch_review_rounds")
LANDING = re.compile(r"(?:^|_)landing_|^_?land_check|^orch_landing")
LANDING_ONLY = {"admit", "hold_unbound", "_target_hold", "high_risk_diff", "_matches_diff", "resolve_review_base"}
# Review helpers that main already reads from the landing preflight module.
SHARED = {("_landing_preflight", "_review_forge_ci")}
LOADERS = {"_sibling_module", "import_module", "__import__"}
ADMITTER = "orch_landing_policy._landing_inputs"


class Sources:
    """Parse orchestration modules from disk, or from replacement text in mutation tests."""

    disk = {}  # Parsed once per test run; mutation tests replace only the modules they change.

    def __init__(self, replaced=None):
        self.replaced, self.trees = dict(replaced or {}), {}

    def tree(self, module):
        if module in self.replaced:
            if module not in self.trees:
                self.trees[module] = ast.parse(self.replaced[module], filename=f"{module}.py")
            return self.trees[module]
        if module not in self.disk:
            path = SCRIPTS / f"{module}.py"
            self.disk[module] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        return self.disk[module]

    def modules(self):
        return sorted({path.stem for path in SCRIPTS.glob("orch*.py")} | set(self.replaced))


def loaded(node):
    """Return the module name when node loads one by a literal name, as `core._sibling_module("name")` does."""
    if not (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)):
        return None
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
    return node.args[0].value if name in LOADERS else None


def landing(name):
    return name in LANDING_ONLY or bool(LANDING.search(name))


def landing_references(tree):
    """Yield each identifier, import, loaded module or name-like literal in tree that names a landing-only helper."""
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
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"[\w.]+", node.value):
            names = (node.value,)  # importlib.import_module("..."), getattr(module, "...") or a file name.
        else:
            continue
        yield from (f"{name} at line {node.lineno}" for name in names if landing(name))


def functions(tree):
    return {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def references(function):
    """Yield (module or None, name) for each name the function body can call."""
    bound = {}
    for node in ast.walk(function):
        if isinstance(node, ast.Assign) and (module := loaded(node.value)):
            bound.update((target.id, module) for target in node.targets if isinstance(target, ast.Name))

    def owner(node):
        return loaded(node) or (bound.get(node.id) if isinstance(node, ast.Name) else None)

    for node in ast.walk(function):
        if isinstance(node, ast.Name):
            yield None, node.id
        elif isinstance(node, ast.Attribute) and (module := owner(node.value)):
            yield module, node.attr
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
              and len(node.args) >= 2 and (module := owner(node.args[0]))
              and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)):
            yield module, node.args[1].value


def entries(sources):
    """Return the target module functions that select and review-round name."""
    return {name for module in COMMANDS for function in functions(sources.tree(module)).values()
            for owner, name in references(function) if owner == TARGET}


def reached(sources, module, names):
    """Return the functions reachable from names in module, keyed by (module, name)."""
    tables, seen, pending = {}, {}, [(module, name) for name in names]
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        owner, name = key
        if owner not in tables:
            tables[owner] = functions(sources.tree(owner)) if (SCRIPTS / f"{owner}.py").exists() else {}
        seen[key] = node = tables[owner].get(name)
        if node is not None:
            pending.extend((callee_module or owner, callee) for callee_module, callee in references(node))
    return {key: node for key, node in seen.items() if node is not None}


def admit_callers(sources):
    callers = set()
    for module in sources.modules():
        tree = sources.tree(module)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            found = set(references(node))
            if (TARGET, "admit") in found or (module == TARGET and node.name != "admit" and (None, "admit") in found):
                callers.add(f"{module}.{node.name}")
        if any(isinstance(node, ast.ImportFrom) and node.module == TARGET for node in ast.walk(tree)):
            callers.add(module)
    return callers


def command_violations(sources):
    return [f"{module}: {ref}" for module in COMMANDS for ref in landing_references(sources.tree(module))]


def target_violations(sources):
    found = reached(sources, TARGET, entries(sources))
    problems = ["select or review-round reach admit"] if (TARGET, "admit") in found else []
    for (module, name), node in found.items():
        problems += [f"{module}.{name}: {ref}" for ref in landing_references(node)]
    for module in {module for module, _ in found}:
        # Module-level code, class bodies and imports run when select or review-round load the module.
        for node in sources.tree(module).body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                problems += [f"{module}: {ref}" for ref in landing_references(node)]
    return problems


def violations(sources):
    callers = admit_callers(sources)
    return [*command_violations(sources), *target_violations(sources),
            *([f"admit callers {sorted(callers)}"] if callers != {ADMITTER} else [])]


def inject(text, function, statement):
    """Insert statement as the first statement of a module-level function, after its docstring."""
    node = functions(ast.parse(text))[function]
    body = node.body[1:] if (isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
                             and len(node.body) > 1) else node.body
    lines = text.splitlines(keepends=True)
    lines.insert(body[0].lineno - 1, " " * body[0].col_offset + statement + "\n")
    return "".join(lines)


ADAPTER = 'core._sibling_module("orch_landing_preflight")._validate_adapter(a, root)'
# The reviewer's controls and the three mutations the first version of this test missed (#1012 review r1, F18).
MUTATIONS = {
    "sibling call in select": {"orch_dispatch_select": ("_selection_hold", ADAPTER.replace("root", "a.repo_dir"))},
    "sibling call in review-round": {"orch_review_rounds": ("_round_policy", ADAPTER)},
    "sibling call in gather": {TARGET: ("gather", ADAPTER)},
    "import_module in gather": {TARGET: ("gather", 'import importlib; '
                                         'importlib.import_module("orch_landing_preflight")._validate_adapter(a, root)')},
    "new target entry from select": {
        "orch_dispatch_select": ("_selection_hold", 'core._sibling_module("orch_gate_target").validate(core, a)'),
        TARGET: (None, "def validate(core, a):\n"
                       '    return core._sibling_module("orch_landing_preflight")._validate_adapter(a, a.repo_dir)\n'),
    },
    "getattr admit in gather": {TARGET: ("gather", 'import importlib; '
                                         'getattr(importlib.import_module("orch_gate_target"), "admit")')},
}


def mutated(changes):
    replaced = {}
    for module, (function, code) in changes.items():
        text = (SCRIPTS / f"{module}.py").read_text(encoding="utf-8")
        replaced[module] = text + "\n\n" + code if function is None else inject(text, function, code)
    return Sources(replaced)


class GateBoundary(unittest.TestCase):
    def test_select_and_review_round_name_no_landing_helper(self):
        self.assertEqual(command_violations(Sources()), [])

    def test_target_functions_they_call_reach_no_landing_helper(self):
        sources = Sources()
        names = entries(sources)
        self.assertLessEqual({"review", "promote", "round_target"}, names)
        found = reached(sources, TARGET, names)
        self.assertIn((TARGET, "gather"), found)
        self.assertIn((TARGET, "merge_base"), found)
        self.assertIn(("orch_risk_paths", "diff_matches"), found)
        self.assertEqual(target_violations(sources), [])

    def test_only_land_check_admits(self):
        self.assertEqual(admit_callers(Sources()), {ADMITTER})

    def test_each_reviewer_mutation_is_caught(self):
        for name, changes in MUTATIONS.items():
            with self.subTest(mutation=name):
                self.assertNotEqual(violations(mutated(changes)), [])


if __name__ == "__main__":
    unittest.main()
