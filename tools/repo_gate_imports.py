"""Check static dependencies of the pure gate modules and their local imports."""

import ast

from .repo_common import ORCH_SCRIPTS


GATE_IMPORTS = {
    "stdlib": (
        "collections.abc",
        "dataclasses",
        "enum",
        "functools",
        "itertools",
        "re",
        "types",
        "typing",
    ),
    "contract": (),
    "rule": ("orch_gate_contract",),
    "core": ("orch_gate_contract", "orch_gate_rule_*"),
}
RULE_PREFIX = "orch_gate_rule_"
_BLOCKED_NAMES = {"__builtins__", "__import__", "compile", "eval", "exec", "globals", "input", "open", "print"}
_REFLECTION = {"getattr", "vars"}
_MODULE_ATTRIBUTES = {"__dict__", "__getattr__", "__getattribute__", "__loader__", "__spec__"}


def gate_role(module):
    if module == "orch_gate_contract":
        return "contract"
    if module == "orch_gate_core":
        return "core"
    if module.isidentifier() and module.startswith(RULE_PREFIX):
        return "rule"
    return None


def _import_names(node, path):
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name, ()
    else:
        # Resolve relative imports for traversal even though the policy rejects them.
        package = path.parent.parts
        prefix = package[:len(package) - node.level + 1] if node.level else ()
        module = ".".join((*prefix, node.module or "")).rstrip(".")
        yield module, tuple(alias.name for alias in node.names)


def _local_targets(module, members, paths):
    parts = module.split(".") if module else []
    names = [".".join(parts[:index]) for index in range(1, len(parts) + 1)]
    names.extend(f"{module}.{name}" if module else name for name in members if name != "*")
    return {paths[name] for name in names if name in paths}


def _module_bindings(imports):
    # A from-import may bind a re-exported module. Treat its names conservatively.
    names = set()
    for node in imports:
        if isinstance(node, ast.Import):
            names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        else:
            names.update(alias.asname or alias.name for alias in node.names)
    return names


def _module_expression(node, module_names):
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name) and node.id in module_names


def _dynamic_access(nodes, imports):
    modules = _module_bindings(imports)
    # Record name-to-module assignments, including aliases of aliases.
    assignments = [(node.targets if isinstance(node, ast.Assign) else [node.target], node.value)
                   for node in nodes if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr))]
    while True:
        aliases = {target.id for targets, value in assignments if _module_expression(value, modules)
                   for target in targets if isinstance(target, ast.Name)}
        if aliases <= modules:
            break
        modules.update(aliases)
    reflection_calls = {node.func for node in nodes if isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name) and node.func.id in _REFLECTION
                        and node.args and not _module_expression(node.args[0], modules)}
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in _BLOCKED_NAMES or (node.id in _REFLECTION and node not in reflection_calls):
                yield node, node.id
        elif isinstance(node, ast.Attribute) and (
            node.attr in _BLOCKED_NAMES or
            (_module_expression(node.value, modules) and node.attr in _MODULE_ATTRIBUTES | _REFLECTION)
        ):
            yield node, ast.unparse(node)


def _allowed(module, role, targets):
    if not targets and module in GATE_IMPORTS["stdlib"]:
        return True
    gate_imports = GATE_IMPORTS[role]
    return module in gate_imports or ("orch_gate_rule_*" in gate_imports and gate_role(module) == "rule")


def _import_edit(node, module, members, role, targets, is_top_level):
    edits = []
    if not _allowed(module, role, targets):
        edit = f"move {module!r} to the caller and pass its resolved value to this module"
        if module and not targets and not gate_role(module) and module.split(".")[0] != "importlib":
            edit += f", or for a pure stdlib dependency add {module!r} to GATE_IMPORTS['stdlib'] in tools/repo_gate_imports.py"
        edits.append(edit)
    if not is_top_level:
        edits.append("move any replacement import to module scope")
    if isinstance(node, ast.ImportFrom) and (node.level or "*" in members):
        edits.append("write the replacement as an absolute import with explicit names")
    return ", then ".join(edits)


def check_gate_imports(sources, report, *, feature_version):
    if not sources:
        return
    paths = {}
    for path in sources:
        parts = path.with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        paths[".".join(parts)] = path
    pending = [(path, role) for path in sorted(sources)
               if len(path.parts) == 1 and (role := gate_role(path.stem))]
    visited = set()
    while pending:
        path, role = pending.pop()
        if (path, role) in visited:
            continue
        visited.add((path, role))
        tree = ast.parse(sources[path], filename=str(path), feature_version=feature_version)
        nodes = list(ast.walk(tree))
        imports = [node for node in nodes if isinstance(node, (ast.Import, ast.ImportFrom))]
        top_level = set(tree.body)
        for node in imports:
            for module, members in _import_names(node, path):
                targets = _local_targets(module, members, paths)
                # Ordinary helpers inherit the policy of the module that reached them.
                for target in sorted(targets):
                    target_role = gate_role(target.stem) if len(target.parts) == 1 else None
                    pending.append((target, target_role or role))
                edit = _import_edit(node, module, members, role, targets, node in top_level)
                if edit:
                    report.error("gate-import", f"{ORCH_SCRIPTS}{path}:{node.lineno}: {ast.unparse(node)!r}; action: {edit}")
        for node, name in _dynamic_access(nodes, imports):
            report.error("gate-import", f"{ORCH_SCRIPTS}{path}:{node.lineno}: {name!r}; action: "
                         f"replace {name!r} with an explicit import from GATE_IMPORTS or pass a resolved value into the module")


def has_gate_sources(scripts, paths):
    """Enable import checking only when a gate source exists."""
    return any(path.parent == scripts and gate_role(path.stem) for path in paths)
