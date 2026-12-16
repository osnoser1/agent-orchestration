"""Static guard for the command modules and their orchestration dependencies."""

import ast
from collections import Counter
from pathlib import Path

from .repo_common import ORCH_SCRIPTS


ROOTS = {
    "orch_dispatch_select", "orch_dispatch_launch", "orch_escalation", "orch_tick",
    # These commands also reach readers through core's compatibility exports.
    "orch_dispatch_candidates", "orch_ranking", "orch_review_rounds", "orch_ledger_fields",
}
READERS = {"_ledger_entries", "iter_entries", "_ledger_lines", "_ledger_snapshot", "_ledger_archives",
           "_ledger_attempt", "_usage_rows", "read_ledger_refs"}
EXCEPTIONS = {
    ("orch_selection_history", "ranking_rows", "_ledger_snapshot"): "shared cached reader owns snapshots",
    ("orch_selection_history", "ranking_rows", "iter_entries"): "legacy encoding fallback",
    ("orch_identity_corrections", "load_bindings", "_ledger_snapshot"):
        "cached correction index rescans only new segments and appended bytes",
    ("orch_calibration_cache", "selection_fit", "Dataset"): "cached fit rebuilds on a miss or earlier cutoff",
    ("orch_capacity", "state", "iter_entries"): "strict capacity read, tracked in #555",
    ("orch_escalation", "escalate_cmd", "iter_entries"): "counts escalations for all roles, tracked in #555",
    ("orch_ranking", "scoped_handback_count", "iter_entries"): "scoped status evidence, tracked in #555",
    ("orch_review_rounds", "_finding_total", "iter_entries"): "strict findings read, tracked in #555",
    ("orch_review_rounds", "_review_rows", "iter_entries"): "review audit needs original rows",
    ("orch_review_rounds", "_review_author_runs", "iter_entries"): "review attribution needs all author runs",
    ("orch_review_rounds", "_selected_rung", "iter_entries"): "review reporting needs original requested rungs",
    ("orch_instance_limits", "_active_selections", "iter_entries"): "configured instance caps need all roles and original instance bindings",
    ("orch_scope", "_scope_receipts", "iter_entries"): "land-check and review receipts need strict implementation rows, one read per command",
    ("orch_selection_receipts", "_rows", "iter_entries"): "receipt verification needs raw run records",
    ("orch_selection_receipts", "audit", "iter_entries"): "receipt audit needs original rows and positions",
    ("orch_tick", "_observe_tick", "iter_entries"): "tick reconciliation scans all roles and events",
    ("orch_calibration_report", "fit_at", "Dataset"): "offline report fits historical cutoffs",
    ("orch_calibration_report", "calibration_history_report", "Dataset"): "offline report compares fitted history",
    ("orch_projection", "manifest", "_ledger_archives"): "projection manifest enumerates segment metadata",
    ("orch_ledger_audit", "_ledger_gaps", "iter_entries"): "audit needs unprojected ledger data",
    ("orch_ledger_audit", "_ledger_daily", "iter_entries"): "audit needs unprojected ledger data",
    ("orch_ledger_reports", "ledger_rows", "iter_entries"): "strict report needs original rows",
    ("orch_ledger_reports", "_history_report", "read_ledger_refs"): "offline report lists all logged refs",
    ("orch_ledger_reports", "_history_report", "_usage_rows"): "offline report shows raw usage",
    ("orch_ledger_reports", "history_by", "iter_entries"): "offline report reads every event",
    ("orch_ledger_reports", "history_by", "_usage_rows"): "offline report shows raw usage",
}


LOCKED_READERS = {"_ledger_entries", "_ledger_lines", "iter_entries", "iter_decisions", "query_ref", "query_window", "has_idempotency_key"}
LOCKED_SCAN_DEBT = {
    ("orch_failure", "_refusal_failure", "iter_entries"),
    ("orch_store", "append_decision", "has_idempotency_key"),
}


def name(node):
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _strings(nodes):
    return {node.value for node in nodes if isinstance(node, ast.Constant) and isinstance(node.value, str)}


def _dependencies(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                yield node.module
            else:
                yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.Call) and name(node.func) == "_sibling_module":
            yield from _strings(node.args[:1])


def _trees(root):
    return {path.stem: ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for path in (Path(root) / ORCH_SCRIPTS).glob("orch_*.py")}


def _reachable(trees):
    pending = set(ROOTS) & trees.keys()
    seen = set()
    while pending:
        module = pending.pop()
        seen.add(module)
        pending.update((set(_dependencies(trees[module])) & trees.keys()) - seen)
    return sorted(seen)


class _Calls(ast.NodeVisitor):
    def __init__(self):
        self.function = "<module>"
        self.loops = 0
        self.calls = []
        self.locked_calls = []
        self.locks = 0

    def visit_FunctionDef(self, node):
        previous, locks = self.function, self.locks
        self.function, self.locks = node.name, 0
        self.generic_visit(node)
        self.function, self.locks = previous, locks

    visit_AsyncFunctionDef = visit_FunctionDef

    def _loop(self, node):
        self.loops += 1
        self.generic_visit(node)
        self.loops -= 1

    visit_For = visit_AsyncFor = visit_While = _loop
    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _loop

    def visit_With(self, node):
        previous = self.locks
        for item in node.items:
            self.visit(item)
            call = item.context_expr
            if isinstance(call, ast.Call) and name(call.func) in {"_file_lock", "write_lock", "both_locks"}:
                self.locks += 1
        for statement in node.body:
            self.visit(statement)
        self.locks = previous

    visit_AsyncWith = visit_With

    def visit_Call(self, node):
        symbol = name(node.func)
        if symbol in READERS or symbol == "Dataset" or (symbol == "_catalog_model_resolver" and self.loops):
            self.calls.append((self.function, symbol, node))
        if self.locks and symbol in LOCKED_READERS:
            self.locked_calls.append((self.function, symbol, node))
        self.generic_visit(node)


def _excepted(module, function, symbol, node):
    if (module, function, symbol) not in EXCEPTIONS:
        return False
    if (module, function) == ("orch_capacity", "state"):
        return any(kw.arg == "strict" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                   for kw in node.keywords)
    return True


def check_hot_path(root, report):
    try:
        trees = _trees(root)
    except SyntaxError as exc:
        report.error("hot-path", f"{exc.filename}:{exc.lineno}: {exc.msg}")
        return
    used = Counter()
    hot_path = set(_reachable(trees))
    for module in sorted(trees):
        visitor = _Calls()
        visitor.visit(trees[module])
        for function, symbol, node in visitor.locked_calls:
            key = module, function, symbol
            used[("locked", *key)] += 1
            if key not in LOCKED_SCAN_DEBT or used[("locked", *key)] > 1:
                report.error("locked-scan", f"{ORCH_SCRIPTS}{module}.py:{node.lineno}: {function} calls {symbol} "
                             "under a write lock; move the scan outside the lock or use a bounded lookup")
        if module not in hot_path:
            continue
        for function, symbol, node in visitor.calls:
            if _excepted(module, function, symbol, node):
                key = module, function, symbol
                used[key] += 1
                # Separate fit builds for a historical cutoff and a cache miss.
                limit = 2 if key == ("orch_calibration_cache", "selection_fit", "Dataset") else 1
                if used[key] <= limit:
                    continue
            replacement = {"Dataset": "orch_calibration_cache.selection_fit()",
                           "_catalog_model_resolver": "one resolver built before the loop"}.get(symbol, "ranking_rows()")
            report.error("hot-path", f"{ORCH_SCRIPTS}{module}.py:{node.lineno}: {function} calls {symbol}; use {replacement}")
