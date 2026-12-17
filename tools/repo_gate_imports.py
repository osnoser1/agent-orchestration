"""Check static dependencies of the pure gate modules and their local imports."""

import ast
import sys
from functools import cache
from importlib import import_module
from types import ModuleType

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
_BLOCKED_NAMES = {
    "__builtins__", "__import__", "breakpoint", "compile", "eval", "exec",
    "exit", "globals", "help", "input", "open", "print", "quit",
}
_ATTRIBUTE_BUILTINS = {"getattr", "setattr", "delattr"}
_REFLECTION = _ATTRIBUTE_BUILTINS | {"vars"}
_ALLOWED_DUNDERS = {
    "__post_init__", "__init__", "__eq__", "__hash__", "__repr__", "__slots__", "__name__", "__members__",
}
_IMPORT_NODES = (ast.Import, ast.ImportFrom)
_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPE_NODES = (*_FUNCTION_NODES, ast.ClassDef, ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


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
        prefix = package[:max(0, len(package) - node.level + 1)] if node.level else ()
        module = ".".join((*prefix, node.module or "")).rstrip(".")
        yield module, tuple(alias.name for alias in node.names)


def _local_targets(module, members, paths):
    parts = module.split(".") if module else []
    names = [".".join(parts[:index]) for index in range(1, len(parts) + 1)]
    names.extend(f"{module}.{name}" if module else name for name in members if name != "*")
    return {paths[name] for name in names if name in paths}


def _binding(node, alias):
    return alias.asname or (alias.name.split(".")[0] if isinstance(node, ast.Import) else alias.name)


def _optional_imports(node):
    if (not isinstance(node, ast.Try) or not all(isinstance(item, _IMPORT_NODES) for item in node.body)
            or len(node.handlers) != 1 or node.orelse or node.finalbody):
        return ()
    handler = node.handlers[0]
    if not isinstance(handler.type, ast.Name) or handler.type.id != "ImportError" or handler.name:
        return ()
    names = {_binding(item, alias) for item in node.body for alias in item.names}
    assigned = set()
    for item in handler.body:
        if not isinstance(item, ast.Assign) or not isinstance(item.value, ast.Constant) or item.value.value is not None:
            return ()
        if not all(isinstance(target, ast.Name) for target in item.targets):
            return ()
        assigned.update(target.id for target in item.targets)
    return node.body if assigned == names else ()


def _dunder(name):
    return name.startswith("__") and name.endswith("__")


def _stdlib_member_blocked(module, name, *, attribute=False):
    value = vars(module).get(name)
    allowed = GATE_IMPORTS["stdlib"]
    if attribute and module.__name__ not in allowed:
        # An unaliased dotted import also binds its parent package.
        child = f"{module.__name__}.{name}"
        return child not in allowed or not isinstance(value, ModuleType) or value.__name__ != child
    if name.startswith("_") or name in sys.stdlib_module_names:
        return True
    return isinstance(value, ModuleType) and value.__name__ not in allowed


def _stdlib_bindings(imports):
    bindings = {}
    allowed = GATE_IMPORTS["stdlib"]
    for node in imports:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in allowed:
                    module = import_module(alias.name)
                    value = module if alias.asname else sys.modules[alias.name.split(".")[0]]
                    bindings.setdefault(_binding(node, alias), set()).add(value)
        elif not node.level and node.module in allowed:
            module = import_module(node.module)
            for alias in node.names:
                value = vars(module).get(alias.name)
                if isinstance(value, ModuleType) and not _stdlib_member_blocked(module, alias.name):
                    bindings.setdefault(_binding(node, alias), set()).add(value)
    return bindings


def _stdlib_modules(node, bindings):
    if isinstance(node, ast.Name):
        return bindings.get(node.id, ())
    if isinstance(node, ast.Attribute):
        return {value for module in _stdlib_modules(node.value, bindings)
                if not _stdlib_member_blocked(module, node.attr, attribute=True)
                and isinstance(value := vars(module).get(node.attr), ModuleType)}
    return ()


def _module_expression(node, module_names):
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name) and node.id in module_names


def _import_bindings(nodes, imports):
    modules = {_binding(node, alias) for node in imports for alias in node.names}
    stdlib = _stdlib_bindings(imports)
    assignments = [(node.targets if isinstance(node, ast.Assign) else [node.target], node.value)
                   for node in nodes if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr))]
    while True:
        changed = False
        for targets, value in assignments:
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                if target.id not in modules and _module_expression(value, modules):
                    modules.add(target.id)
                    changed = True
                for module in _stdlib_modules(value, stdlib):
                    bound = stdlib.setdefault(target.id, set())
                    if module not in bound:
                        bound.add(module)
                        changed = True
        if not changed:
            return modules, stdlib


def _literal_dunder(call):
    return (call.func.id in _ATTRIBUTE_BUILTINS and len(call.args) >= 2
            and isinstance(name := call.args[1], ast.Constant) and isinstance(name.value, str)
            and _dunder(name.value))


def _normalizer_receiver(call, parents):
    child = call
    while (scope := parents.get(child)) is not None:
        if isinstance(scope, _SCOPE_NODES):
            if (isinstance(scope, _FUNCTION_NODES) and scope.name in {"__post_init__", "__new__"}
                    and isinstance(parents.get(scope), ast.ClassDef) and child in scope.body):
                positional = scope.args.posonlyargs or scope.args.args
                return positional[0].arg if positional else None
            return None
        child = scope
    return None


def _allowed_dunder_call(node, parents, is_contract_file):
    call = parents.get(node)
    if not isinstance(call, ast.Call) or call.func is not node:
        return False
    receiver = node.value
    if node.attr == "__new__":
        return (isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Name)
                and receiver.func.id == "super" and not receiver.args and not receiver.keywords)
    return (node.attr == "__setattr__" and is_contract_file and isinstance(receiver, ast.Name)
            and receiver.id == "object" and len(call.args) == 3 and not call.keywords
            and isinstance(call.args[0], ast.Name) and not any(isinstance(arg, ast.Starred) for arg in call.args)
            and call.args[0].id == _normalizer_receiver(call, parents))


def _dynamic_access(nodes, imports, *, is_contract_file):
    modules, stdlib = _import_bindings(nodes, imports)
    parents = {child: parent for parent in nodes for child in ast.iter_child_nodes(parent)}
    reflection_calls = {node.func for node in nodes if isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name) and node.func.id in _REFLECTION
                        and node.args and not _module_expression(node.args[0], modules) and not _literal_dunder(node)}
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in _BLOCKED_NAMES or (node.id in _REFLECTION and node not in reflection_calls):
                yield node, node.id
        elif isinstance(node, ast.Attribute) and (
            (_dunder(node.attr) and node.attr not in _ALLOWED_DUNDERS
             and not _allowed_dunder_call(node, parents, is_contract_file))
            or any(_stdlib_member_blocked(module, node.attr, attribute=True) for module in _stdlib_modules(node.value, stdlib))
        ):
            yield node, ast.unparse(node)


def _allowed(module, role, targets):
    if not targets and module in GATE_IMPORTS["stdlib"]:
        return True
    gate_imports = GATE_IMPORTS[role]
    return module in gate_imports or ("orch_gate_rule_*" in gate_imports and gate_role(module) == "rule")


def _import_edit(node, module, members, role, targets, is_top_level):
    edits = []
    if isinstance(node, ast.ImportFrom) and (node.level or "*" in members):
        edits.append("write an absolute import naming the allowed module and, for a from-import, the required symbols")
    elif not _allowed(module, role, targets):
        edit = f"move {module!r} to the caller and pass its resolved value to this module"
        if not targets and module.split(".")[0] in sys.stdlib_module_names - {"importlib"}:
            edit += f", or for a pure stdlib dependency add {module!r} to GATE_IMPORTS['stdlib'] in tools/repo_gate_imports.py"
        edits.append(edit)
    elif members and module in GATE_IMPORTS["stdlib"]:
        forbidden = [name for name in members if _stdlib_member_blocked(import_module(module), name)]
        if forbidden:
            edits.append(f"remove {', '.join(forbidden)} from the from-import and pass any needed resolved values from the caller")
    if not is_top_level:
        edits.append("place the import directly at module scope, or use a module-scope try with only imports and an "
                     "except ImportError handler assigning None to exactly their bound names")
    return ", then ".join(edits)


def _source_module(path):
    parts = path.with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _inspect_module(tree, path, role, paths):
    nodes = list(ast.walk(tree))
    imports = [node for node in nodes if isinstance(node, _IMPORT_NODES)]
    module_scope = set(tree.body)
    module_scope.update(item for node in tree.body for item in _optional_imports(node))
    for node in imports:
        edits = []
        dependencies = set()
        for module, members in _import_names(node, path):
            targets = _local_targets(module, members, paths)
            dependencies.update(targets)
            edit = _import_edit(node, module, members, role, targets, node in module_scope)
            if edit and edit not in edits:
                edits.append(edit)
        yield node.lineno, ast.unparse(node), ", then ".join(edits), dependencies
    for node, name in _dynamic_access(nodes, imports, is_contract_file=path.parts == ("orch_gate_contract.py",)):
        yield (node.lineno, name, f"replace {name!r} with an explicit import from GATE_IMPORTS "
               "or pass a resolved value into the module", ())


def _transitive_violations(targets, role, inspect):
    pending = sorted(targets, reverse=True)
    visited = set()
    while pending:
        path = pending.pop()
        if path in visited or gate_role(_source_module(path)):
            continue
        visited.add(path)
        for line, offender, edit, dependencies in inspect(path, role):
            if edit:
                yield f"{path}:{line}: {offender!r}"
            pending.extend(sorted(dependencies, reverse=True))


def check_gate_imports(sources, report, *, feature_version):
    if not sources:
        return
    paths = {_source_module(path): path for path in sources}

    @cache
    def inspect(path, role):
        tree = ast.parse(sources[path], filename=str(path), feature_version=feature_version)
        return tuple(_inspect_module(tree, path, role, paths))

    for module, path in sorted(paths.items()):
        role = gate_role(module)
        if role is None:
            continue
        for line, offender, edit, targets in inspect(path, role):
            if not edit:
                continue
            indirect = list(_transitive_violations(targets, role, inspect))
            context = ", ".join(indirect[:3])
            if len(indirect) > 3:
                context += f", and {len(indirect) - 3} more"
            tail = f"; dependency violations under {role} policy: {context}" if context else ""
            report.error("gate-import", f"{ORCH_SCRIPTS}{path}:{line}: {offender!r}; action: {edit}{tail}")


def has_gate_sources(scripts, paths):
    """Enable import checking only when a gate source exists."""
    return any(path.is_relative_to(scripts) and gate_role(_source_module(path.relative_to(scripts))) for path in paths)
