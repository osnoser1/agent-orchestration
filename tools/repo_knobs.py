"""Inspect how the skill's Python sources access registered preferences."""

import ast
from pathlib import Path


def load_sources(root, scripts):
    project = Path(root)
    sources = {}
    for path in sorted((project / scripts).rglob("*.py")):
        if path.is_file():
            relative = path.relative_to(project).as_posix()
            sources[relative] = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
    return sources


def module_assignments(statements, nested=False):
    for node in statements:
        if isinstance(node, ast.If):
            yield from module_assignments(node.body, nested=True)
            yield from module_assignments(node.orelse, nested=True)
        elif isinstance(node, ast.AugAssign) or (not nested and isinstance(node, (ast.Assign, ast.AnnAssign))):
            yield node


def knob_registry(sources, scripts, name):
    definitions = []
    for source, tree in sources.items():
        for node in module_assignments(tree.body):
            if isinstance(node, ast.Assign):
                targets = node.targets
            else:
                targets = [node.target]
            if isinstance(node, ast.AugAssign) and getattr(node.target, "attr", None) == name:
                raise ValueError(f"{source}:{node.lineno}: {name} cannot use augmented assignment")
            if not any(isinstance(target, ast.Name) and target.id == name for target in targets):
                continue
            if isinstance(node, ast.AugAssign):
                raise ValueError(f"{source}:{node.lineno}: {name} cannot use augmented assignment")
            if node.value is not None and not isinstance(node.value, (ast.Name, ast.Attribute)):
                definitions.append((source, node))
    if not definitions:
        raise ValueError(f"{scripts} is missing {name}")
    if len(definitions) != 1:
        locations = ", ".join(f"{source}:{node.lineno}" for source, node in definitions)
        raise ValueError(f"{name} must have exactly one literal definition: {locations}")
    source, node = definitions[0]
    try:
        keys = ast.literal_eval(node.value)
    except (ValueError, SyntaxError) as exc:
        raise ValueError(f"{source}:{node.lineno}: {name} must list unique literal keys") from exc
    if (not isinstance(keys, (list, tuple)) or not keys
            or not all(isinstance(key, str) and key for key in keys) or len(keys) != len(set(keys))):
        raise ValueError(f"{source}:{node.lineno}: {name} must list unique literal keys")
    return set(keys)


def raw_preference_owner(node):
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "preferences":
        return node.value
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "setdefault", "pop")
            and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "preferences"):
        return node.func.value
    return None


def preference_uses(sources, scripts, report):
    """Check bare and qualified accessor calls and remember their first source locations."""
    uses = {}
    for source, tree in sources.items():
        for scope in tree.body:
            name = getattr(scope, "name", "")
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) and name == "_preference":
                continue
            checks_namespace = source == scripts + "orch_assets.py" and name in (
                "_invalid_preference_namespaces", "_preference_namespace_keys",
            )
            owns_container = source == scripts + "orch_assets.py" and name == "_preference_container"
            # HarnessAssets assembles the preference map that the accessor will read.
            assembles_preferences = source == scripts + "orch_harness.py" and name == "HarnessAssets"
            initializer_nodes = {
                node
                for member in scope.body
                if isinstance(member, ast.FunctionDef) and member.name == "__init__"
                for node in ast.walk(member)
            } if assembles_preferences and isinstance(scope, ast.ClassDef) else set()
            for node in ast.walk(scope):
                callee = getattr(node.func, "id", getattr(node.func, "attr", "")) if isinstance(node, ast.Call) else ""
                if callee == "_preference":
                    key = node.args[1] if len(node.args) > 1 else None
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        uses.setdefault(key.value, f"{source}:{node.lineno}")
                    else:
                        report.error("knobs", f"{source}:{node.lineno}: pass a literal key to _preference")
                elif callee == "_preference_value" and not checks_namespace:
                    report.error("knobs", f"{source}:{node.lineno}: use the registered _preference accessor")
                elif (owner := raw_preference_owner(node)) is not None:
                    if not (owns_container or (node in initializer_nodes and isinstance(owner, ast.Name) and owner.id == "self")):
                        report.error("knobs", f"{source}:{node.lineno}: read assets preferences through _preference")
    return uses
