"""Optional, dependency-free helper for the agent-orchestration skill (Python 3.9+).
  orch.py check     [--available provider:model[,...]] [--catalog F] [--assets F] [--now ISO] [--lockfile F]
  orch.py probe     [--fresh] [--provider P] [--low-threshold N] [--exhausted-threshold N] [--available ...] [--assets F] [--now ISO]
  orch.py classify  --size N --uncertainty N --deps N --consequences N --verification N --coordination N [--assets F]
  orch.py surface   [--phases N] [--children N] [--repo NAME] [--expected-hours N] [--stacked] [--owner-steers]
  orch.py [--harness NAME] select --available provider:model[,...] [--role R] [--complexity C --risk R | --coordination 0|1|2]
                    [--ref TEXT] [--implementer M] [--phase plan|review|supervise --current P:M@E] (see select --help)
  orch.py dispatch-check --ref ITEM --expected P:M@E[,TIER]|@RECEIPT [--observed FILE|- | setting flags]
  orch.py launch    <spec> [--harness t3|codex] [--resume UUID] [--available provider:model[,...]] [--no-probe] [--out FILE] [--assets F] [--catalog F] [--now ISO]
  orch.py schedule-codex <resume|board|tick> <unit> [--at ISO | --calendar EXPR] [--spec FILE --session UUID]
  orch.py defer     --ref ITEM [--role implementer|reviewer|orchestrator] [--complexity C --risk R | --coordination 0|1|2]
                    --available ... [--implementer M] [--ui] [--prefer-family F] [--below-tier M]
                    [--pool-busy POOL=N[,...]] [--pool-cap N]
                    [--user-hold --needs N [--after ISO] [--on-recovery]] [--catalog F] [--assets F] [--now ISO]
  orch.py followups [--due] [--add --kind K --ref R --needs N [--after ISO]] [--done R | --stale | --expire | --restore R] [--available ...] [--catalog F] [--assets F] [--now ISO]
  orch.py log       --event select --ref ITEM --complexity C --risk R --provider P --model M --effort E [--service-tier T --requested P:M@E --effective P:M@E]
                    --event complete --ref ITEM [--role R] --outcome O (inherits selection fields from its select)
                    --event friction --ref ITEM --note TEXT [--repo NAME] [--category SLUG] [--severity P0-P3] | --event retro --repo NAME [--repo-dir DIR] [--phase start [--if-due [--closed-issue REF]] | --claim ID [--defer-rows N,...]]
  orch.py usage     --from SOURCE (--run-id ID --role R [--input FILE] | --sessions DIR [--since ISO] | --input FILE)
  orch.py export-sessions --from t3 --out FILE [--state-db FILE]
  orch.py history   [--usage | --context | --gates [--since ISO]] [--ref ITEM] [--last N] [--role implementer|reviewer|orchestrator [--by model,effort]] [--ledger F] [--assets F] [--catalog F]
  orch.py escalate  --role R --ref ITEM --current P:M@E --cause rework|findings|status --available ... [--findings N]
                    [--complexity C --risk R | --coordination 0|1|2] [--implementer P:M] [--approved --to P:M@E] [--dry-run]
                    [--ledger F] [--assets F] [--catalog F] [--now ISO]
  orch.py exhaust   <provider> "<quota error message>" [--group G | --model M]
                    [--self --coordination 0|1|2 --available ... [--schedule ID] | --role orchestrator --coordination 0|1|2 --available ...
                     | --complexity C --risk R --available ... [--role implementer|reviewer] [--implementer M]]
                    [--catalog F] [--assets F] [--now ISO]
  orch.py status    <provider> ok|low [--assets F] [--now ISO]
  orch.py failure   "<error text>" --ref ITEM [--provider P --model M --run-id ID] [--known REGEX=>ACTION ...] [--repo DIR] [--ledger F] [--dry-run]
  orch.py scope     --base REF [--max-files N] [--max-lines N] [--expect GLOB ...] [--repo DIR]
  orch.py land-check --ref R --risk low|medium|high [--base SHA [--head SHA]] [--available ...]
  orch.py policy    [--repo DIR] [--check | --context-tokens N] [--catalog F] [--assets F]
  orch.py item      <plan> <id-or-title> [--state STATE] | item sync <plan> [--apply] | item handoff <plan>
  orch.py decide    <plan> <id> "<decision>" [--source THREAD]
  orch.py plan      close <plan> --note TEXT | plan reopen <plan> | orch.py plan-check <plan.md> [--max-lines N] [--max-kb N]
  orch.py ledger-check [--repo NAME] [--repo-dir DIR] [--migrate] [--plans-dir DIR] [--ledger F] [--assets F] [--now ISO]
  orch.py retro-check --repo NAME [--dispatch ITEM | --file GROUP --claim ID [--rows N,... | --issue REF | --release]]
  orch.py snapshot  --from t3|codex <input>... [--out F]
  orch.py tick      <plan.threads.json> [--repo DIR] [--assets F] [--now ISO] | [--plans-dir DIR] (--snapshot F | --from t3|codex <input>...) [--mine THREAD]
  orch.py rebalance <plan.threads.json> --available provider:model[,...] [--repo DIR]
  orch.py review-round --ref ITEM [--run-id ID --result RESULT --base SHA --head SHA --evidence RESULT | --self --run-id ID | --text-only]
  orch.py prod-check --target PATH_OR_HOST [--landed | --active-incident ID | --plan-exception] [--observation-until ISO]
  orch.py report    --event ID --kind update|ack|resource-release|no-reply [--conversation-language TAG]
  orch.py board     [--mine THREAD] [--plans-dir DIR] [--publish F] [--json] [--repo DIR] [--assets F] [--now ISO]
Exit codes (only the final `action:` line carries the decision):
  0  ok;  1  validation or invocation error
  2  no candidate meets the required tier (select / exhaust with selection args), no reviewer is usable, or no higher rung (escalate)
  3  quota, escalation, conversation authorization, landing or production hold, or a dispatch mismatch
  4  quota hit (probe >= exhausted_threshold, or select / exhaust found only exhausted providers)
  5  defer refused: a usable model exists (dispatch or stage now)
Output caps lists at 10 by default. Use `--full` for every detail. `<command> --help` shows one example (tests/test_output_contract.py).
"""
import argparse as argparse
import sys as sys
import hashlib, json, os, re, subprocess, tempfile
import shlex
from datetime import datetime, timedelta, timezone, date
from functools import lru_cache, partial
from importlib.util import module_from_spec, spec_from_file_location
from typing import Literal, NamedTuple, Optional, TypedDict

_CLI_DESCRIPTION = __doc__
HERE = os.path.dirname(os.path.abspath(__file__))


@lru_cache(maxsize=None)
def _sibling_module(name):
    spec = spec_from_file_location(name, os.path.join(HERE, name + ".py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ledger_writes():
    return _sibling_module("orch_ledger_writes")


_ledger = _sibling_module("orch_ledger")
_ledger_log = _sibling_module("orch_ledger_log")
_ledger_reports = _sibling_module("orch_ledger_reports")


class _CoreGlobals:
    def __getattr__(self, name):
        try:
            return globals()[name]
        except KeyError:
            raise AttributeError(name) from None


_core_globals = _CoreGlobals()


_approvals_module = _sibling_module("orch_approvals")
_emergency_efforts = _approvals_module._emergency_efforts
_approval_lists = partial(_approvals_module._approval_lists, _core_globals)
_approval_entries = partial(_approvals_module._approval_entries, _core_globals)
_known_approval_window = partial(_approvals_module._known_approval_window, _core_globals)
_approval_reset = partial(_approvals_module._approval_reset, _core_globals)
_active_approvals = partial(_approvals_module._active_approvals, _core_globals)


_usage_commands_module = _sibling_module("orch_usage_commands")
CONTEXT_UNKNOWN_WINDOW_RATIO = _usage_commands_module.CONTEXT_UNKNOWN_WINDOW_RATIO
_quality_claim_rows = partial(_usage_commands_module._quality_claim_rows, _core_globals)
_usage_item_label = partial(_usage_commands_module._usage_item_label, _core_globals)
_quality_item_owners = partial(_usage_commands_module._quality_item_owners, _core_globals)
t3_sessions_cmd = partial(_usage_commands_module.t3_sessions_cmd, _core_globals)
usage_cmd = partial(_usage_commands_module.usage_cmd, _core_globals)
_usage_model_resolver = partial(_usage_commands_module._usage_model_resolver, _core_globals)
_quality_recapture = partial(_usage_commands_module._quality_recapture, _core_globals)
_quality_claim_ledger = partial(_usage_commands_module._quality_claim_ledger, _core_globals)

_usage_tiers_module = _sibling_module("orch_usage_tiers")
_emergency_access = partial(_usage_tiers_module._emergency_access, _core_globals)
_fast_multiplier = partial(_usage_tiers_module._fast_multiplier, _core_globals)
_fast_approved = partial(_usage_tiers_module._fast_approved, _core_globals)
_is_fast_tier = partial(_usage_tiers_module._is_fast_tier, _core_globals)
_native_usage_provider = partial(_usage_tiers_module._native_usage_provider, _core_globals)
_fast_provider_defaults = partial(_usage_tiers_module._fast_provider_defaults, _core_globals)
_fast_default_actions = partial(_usage_tiers_module._fast_default_actions, _core_globals)
_valid_fast_multiplier = _usage_tiers_module._valid_fast_multiplier
_service_tier = partial(_usage_tiers_module._service_tier, _core_globals)
_flag_unapproved_fast = partial(_usage_tiers_module._flag_unapproved_fast, _core_globals)
_print_tier_actions = partial(_usage_tiers_module._print_tier_actions, _core_globals)
_tier_run_actions = partial(_usage_tiers_module._tier_run_actions, _core_globals)
_tick_tier_actions = partial(_usage_tiers_module._tick_tier_actions, _core_globals)

_codex_schedule_module = _sibling_module("orch_codex_schedule")
_validate_scheduled_codex_assets = partial(_codex_schedule_module._validate_scheduled_codex_assets, _core_globals)
_run_scheduled_codex_resume = partial(_codex_schedule_module._run_scheduled_codex_resume, _core_globals)
schedule_codex_cmd = partial(_codex_schedule_module.schedule_codex_cmd, _core_globals)

_reset_module = _sibling_module("orch_reset")
_relative_reset = _reset_module._relative_reset
_quota_reset_zone = _reset_module._quota_reset_zone
_absolute_reset = partial(_reset_module._absolute_reset, _core_globals)
parse_reset = partial(_reset_module.parse_reset, _core_globals)

_assets_edit_module = _sibling_module("orch_assets_edit")
_assets_edit = partial(_assets_edit_module._assets_edit, _core_globals)
ensure_assets = partial(_assets_edit_module.ensure_assets, _core_globals)
_update_top_updated = partial(_assets_edit_module._update_top_updated, _core_globals)
_providers_span = _assets_edit_module._providers_span
_format_yaml_field = _assets_edit_module._format_yaml_field
edit_provider = partial(_assets_edit_module.edit_provider, _core_globals)
_top_section_span = _assets_edit_module._top_section_span
_refresh_approvals = partial(_assets_edit_module._refresh_approvals, _core_globals)
status_cmd = partial(_assets_edit_module.status_cmd, _core_globals)

_followups_module = _sibling_module("orch_followups")
_expired_followup = partial(_followups_module._expired_followup, _core_globals)
due_followups = partial(_followups_module.due_followups, _core_globals)
pending_ready_followups = partial(_followups_module.pending_ready_followups, _core_globals)
_due_lines = partial(_followups_module._due_lines, _core_globals)
print_followups_status = partial(_followups_module.print_followups_status, _core_globals)
_plus_margin = partial(_followups_module._plus_margin, _core_globals)
_resume_ref = _followups_module._resume_ref
_record_resume_lines = partial(_followups_module._record_resume_lines, _core_globals)
_schedule_resume_line = partial(_followups_module._schedule_resume_line, _core_globals)
_FollowupEditError = _followups_module._FollowupEditError
_edit_followups = partial(_followups_module._edit_followups, _core_globals)
_observe_followups = partial(_followups_module._observe_followups, _core_globals)
record_followup = partial(_followups_module.record_followup, _core_globals)
_followups_with_ref = _followups_module._followups_with_ref
_followup_selectors = partial(_followups_module._followup_selectors, _core_globals)
_pick_followup = partial(_followups_module._pick_followup, _core_globals)
_followup_edit_command = partial(_followups_module._followup_edit_command, _core_globals)
followups_cmd = partial(_followups_module.followups_cmd, _core_globals)
_followup_origin = partial(_followups_module._followup_origin, _core_globals)

_exhaust_module = _sibling_module("orch_exhaust")
_find_provider_group = partial(_exhaust_module._find_provider_group, _core_globals)
exhaust = partial(_exhaust_module.exhaust, _core_globals)
_earliest_need_reset = partial(_exhaust_module._earliest_need_reset, _core_globals)

_quota_probes_module = _sibling_module("orch_quota_probes")
_fmt_pct = _quota_probes_module._fmt_pct
probe_codex = partial(_quota_probes_module.probe_codex, _core_globals)
USAGE_CACHE_TTL = _quota_probes_module.USAGE_CACHE_TTL
probe_claude = partial(_quota_probes_module.probe_claude, _core_globals)
parse_antigravity_usage = partial(_quota_probes_module.parse_antigravity_usage, _core_globals)
probe_antigravity = partial(_quota_probes_module.probe_antigravity, _core_globals)

_probe_module = _sibling_module("orch_probe")
_summarize_groups = partial(_probe_module._summarize_groups, _core_globals)
_is_error_exhaustion = _probe_module._is_error_exhaustion
probe = partial(_probe_module.probe, _core_globals)
_probe = partial(_probe_module._probe, _core_globals)

_check_module = _sibling_module("orch_check")
check = partial(_check_module.check, _core_globals)

_policy_parser_module = _sibling_module("orch_policy_parser")
_default_repo_dir = partial(_policy_parser_module._default_repo_dir, _core_globals)
_base_policy_reader = _policy_parser_module._base_policy_reader
_locate_repo_policy = partial(_policy_parser_module._locate_repo_policy, _core_globals)
_parse_policy_bullets = partial(_policy_parser_module._parse_policy_bullets, _core_globals)
_parse_models_field = _policy_parser_module._parse_models_field
_parse_high_risk_field = partial(_policy_parser_module._parse_high_risk_field, _core_globals)
_parse_known_failures_field = partial(_policy_parser_module._parse_known_failures_field, _core_globals)
_check_policy_links = partial(_policy_parser_module._check_policy_links, _core_globals)
_typed_process_field = partial(_policy_parser_module._typed_process_field, _core_globals)

_policy_module = _sibling_module("orch_policy")
_board_options = partial(_policy_module._board_options, _core_globals)
_signal_map = partial(_policy_module._signal_map, _core_globals)
_project_options = partial(_policy_module._project_options, _core_globals)
_friction_defaults = partial(_policy_module._friction_defaults, _core_globals)
_process_choice = partial(_policy_module._process_choice, _core_globals)
_worker_self_review = partial(_policy_module._worker_self_review, _core_globals)
_review_availability = partial(_policy_module._review_availability, _core_globals)
_load_repo_policy = partial(_policy_module._load_repo_policy, _core_globals)
_load_repo_known_failures = partial(_policy_module._load_repo_known_failures, _core_globals)
_cap_inline_list = partial(_policy_module._cap_inline_list, _core_globals)
policy_cmd = partial(_policy_module.policy_cmd, _core_globals)

_snapshot_module = _sibling_module("orch_snapshot")
_THREAD_SNAPSHOT = _snapshot_module._THREAD_SNAPSHOT
_CONVERSATION_STATE = _snapshot_module._CONVERSATION_STATE
_OPEN_STATES = _snapshot_module._OPEN_STATES
_CLOSED_STATES = _snapshot_module._CLOSED_STATES
_thread_id = _snapshot_module._thread_id
_read_json = _snapshot_module._read_json
_read_snapshot = partial(_snapshot_module._read_snapshot, _core_globals)
_snapshot_data = partial(_snapshot_module._snapshot_data, _core_globals)
_snapshots = partial(_snapshot_module._snapshots, _core_globals)
_CONVERSATION_ALERTS = _snapshot_module._CONVERSATION_ALERTS
_CONTINUE_WORK = _snapshot_module._CONTINUE_WORK
_codex_session_id = _snapshot_module._codex_session_id
_LISTING_ADAPTERS = {
    "codex": partial(_snapshot_module._codex_listing_rows, _core_globals),
    "t3": partial(_snapshot_module._t3_listing_rows, _core_globals),
}
_adapt_listings = partial(_snapshot_module._adapt_listings, _core_globals)
snapshot_cmd = partial(_snapshot_module.snapshot_cmd, _core_globals)
_conversation_snapshot = partial(_snapshot_module._conversation_snapshot, _core_globals)
_active_conversation_items = partial(_snapshot_module._active_conversation_items, _core_globals)
_conversation_observations = partial(_snapshot_module._conversation_observations, _core_globals)
_conversation_item_action = partial(_snapshot_module._conversation_item_action, _core_globals)
_conversation_command = partial(_snapshot_module._conversation_command, _core_globals)

_tick_module = _sibling_module("orch_tick")
_tick_options = partial(_tick_module._tick_options, _core_globals)
_stall_limit = _tick_module._stall_limit
_conversation_steps = partial(_tick_module._conversation_steps, _core_globals)
_active_worker_ids = partial(_tick_module._active_worker_ids, _core_globals)
tick_cmd = partial(_tick_module.tick_cmd, _core_globals)
rebalance_cmd = partial(_tick_module.rebalance_cmd, _core_globals)

_cli_module = _sibling_module("orch_cli")
_EmptyPathOption = _cli_module._EmptyPathOption
_unique_close_choice = _cli_module._unique_close_choice
build_parser = partial(_cli_module.build_parser, _core_globals)
_t3_discovered_providers = partial(_cli_module._t3_discovered_providers, _core_globals)
_t3_child_capability = _cli_module._t3_child_capability
_t3_available_pairs = partial(_cli_module._t3_available_pairs, _core_globals)
_expand_available = partial(_cli_module._expand_available, _core_globals)


_plans_module = _sibling_module("orch_plans")
DEFAULT_PLAN_CLOSE_OUTCOME = _plans_module.DEFAULT_PLAN_CLOSE_OUTCOME
PLAN_MAX_LINES = _plans_module.PLAN_MAX_LINES
PLAN_MAX_KB = _plans_module.PLAN_MAX_KB
_plans_dir = partial(_plans_module._plans_dir, _core_globals)
_THREAD_HARNESS = _plans_module._THREAD_HARNESS
_OWNER_RE = _plans_module._OWNER_RE
_ITEM_ID = _plans_module._ITEM_ID
_ITEMS_TABLE_REF = _plans_module._ITEMS_TABLE_REF
_after_ids = _plans_module._after_ids
_read_plan = partial(_plans_module._read_plan, _core_globals)
_item_rows = _plans_module._item_rows
_state_kind = _plans_module._state_kind
_item_index = _plans_module._item_index
_project_items = _plans_module._project_items
_item_path = partial(_plans_module._item_path, _core_globals)
_item_action_path = _plans_module._item_action_path
_item_action = partial(_plans_module._item_action, _core_globals)
_item_target = partial(_plans_module._item_target, _core_globals)
_item_changes = partial(_plans_module._item_changes, _core_globals)
_update_thread_harnesses = _plans_module._update_thread_harnesses
_apply_item = partial(_plans_module._apply_item, _core_globals)
_write_items = partial(_plans_module._write_items, _core_globals)
_plan_fields = _plans_module._plan_fields
_plan_repo = partial(_plans_module._plan_repo, _core_globals)
_plan_owner = partial(_plans_module._plan_owner, _core_globals)
plan_cmd = partial(_plans_module.plan_cmd, _core_globals)
_check_managed_plan = partial(_plans_module._check_managed_plan, _core_globals)
plan_check_cmd = partial(_plans_module.plan_check_cmd, _core_globals)
_owning_thread = partial(_plans_module._owning_thread, _core_globals)
_board_paths = partial(_plans_module._board_paths, _core_globals)

_item_refs_module = _sibling_module("orch_item_refs")
_FORGE_REPO_PATTERN = _item_refs_module._FORGE_REPO_PATTERN
_FORGE_CACHE = _item_refs_module._FORGE_CACHE
_FORGE_NOTE = _item_refs_module._FORGE_NOTE
_forge_matches = _item_refs_module._forge_matches
_forge_refs = partial(_item_refs_module._forge_refs, _core_globals)
_forge_states = partial(_item_refs_module._forge_states, _core_globals)
_collect_plan_refs = partial(_item_refs_module._collect_plan_refs, _core_globals)
_lagging_rows = partial(_item_refs_module._lagging_rows, _core_globals)
_sync_items = partial(_item_refs_module._sync_items, _core_globals)

_item_handoff_module = _sibling_module("orch_item_handoff")
_handoff_text = partial(_item_handoff_module._handoff_text, _core_globals)
_handoff = partial(_item_handoff_module._handoff, _core_globals)

_item_dispatch_module = _sibling_module("orch_item_dispatch")
_selection_plan = partial(_item_dispatch_module._selection_plan, _core_globals)
_selection_action = partial(_item_dispatch_module._selection_action, _core_globals)
_dispatch_receipts = partial(_item_dispatch_module._dispatch_receipts, _core_globals)
_write_dispatch_receipts = partial(_item_dispatch_module._write_dispatch_receipts, _core_globals)
_transition_key = _item_dispatch_module._transition_key
_unsettled_dispatch = _item_dispatch_module._unsettled_dispatch
_pending_dispatch = partial(_item_dispatch_module._pending_dispatch, _core_globals)
_retire_item_dispatches = partial(_item_dispatch_module._retire_item_dispatches, _core_globals)
_reconcile_dispatch = _item_dispatch_module._reconcile_dispatch
_workspace_ref = _item_dispatch_module._workspace_ref
_workspace_root = _item_dispatch_module._workspace_root
_workspace_pr_commands = partial(_item_dispatch_module._workspace_pr_commands, _core_globals)
_item_dispatch = partial(_item_dispatch_module._item_dispatch, _core_globals)
_plan_gate = partial(_item_dispatch_module._plan_gate, _core_globals)
_dispatch_key = _item_dispatch_module._dispatch_key
_dispatch_assignment = partial(_item_dispatch_module._dispatch_assignment, _core_globals)
_record_dispatch_worker = _item_dispatch_module._record_dispatch_worker
_completion_key = _item_dispatch_module._completion_key
_item_completion = partial(_item_dispatch_module._item_completion, _core_globals)
_ready_items = partial(_item_dispatch_module._ready_items, _core_globals)
_unreserved_successors = _item_dispatch_module._unreserved_successors
_advance_items = partial(_item_dispatch_module._advance_items, _core_globals)

_item_lifecycle_module = _sibling_module("orch_item_lifecycle")
_snapshot_lifecycle_event = partial(_item_lifecycle_module._snapshot_lifecycle_event, _core_globals)
_lifecycle_event = partial(_item_lifecycle_module._lifecycle_event, _core_globals)
_current_dispatch_worker = _item_lifecycle_module._current_dispatch_worker
_finish_milestone = partial(_item_lifecycle_module._finish_milestone, _core_globals)
_progress_mode = partial(_item_lifecycle_module._progress_mode, _core_globals)
_print_lifecycle_report = partial(_item_lifecycle_module._print_lifecycle_report, _core_globals)
_apply_lifecycle = partial(_item_lifecycle_module._apply_lifecycle, _core_globals)

_item_module = _sibling_module("orch_item")
_item_owner_action = partial(_item_module._item_owner_action, _core_globals)
_needs_decision = partial(_item_module._needs_decision, _core_globals)
_relay_state = _item_module._relay_state
item_cmd = partial(_item_module.item_cmd, _core_globals)

_board_module = _sibling_module("orch_board")
_plan_refresh_reason = partial(_board_module._plan_refresh_reason, _core_globals)
_plan_refresh_action = partial(_board_module._plan_refresh_action, _core_globals)
_report_item_hint = partial(_board_module._report_item_hint, _core_globals)
_nudge_day = partial(_board_module._nudge_day, _core_globals)
_read_nudge_days = partial(_board_module._read_nudge_days, _core_globals)
release_notification_threads = partial(_board_module.release_notification_threads, _core_globals)
board_cmd = partial(_board_module.board_cmd, _core_globals)


_gate_state_module = _sibling_module("orch_gate_state")
_gate_label = partial(_gate_state_module._gate_label, _core_globals)
_gate_digest = _gate_state_module._gate_digest
_gate_followup = _gate_state_module._gate_followup
_Gate = partial(_gate_state_module._Gate, _core_globals)
_gate_followups_cleared = partial(_gate_state_module._gate_followups_cleared, _core_globals)
_gate_stats = partial(_gate_state_module._gate_stats, _core_globals)
_report_gate_friction = partial(_gate_state_module._report_gate_friction, _core_globals)
_gate_policy_module = _sibling_module("orch_gate_policy")
SURFACE_RULES = _gate_policy_module.SURFACE_RULES
_rule_surface = _gate_policy_module._rule_surface
surface_cmd = partial(_gate_policy_module.surface_cmd, _core_globals)
prod_check_cmd = partial(_gate_policy_module.prod_check_cmd, _core_globals)
_gate_defer_module = _sibling_module("orch_gate_defer")
_selection_gate_inputs = _gate_defer_module._selection_gate_inputs
_gate_resume_entries = partial(_gate_defer_module._gate_resume_entries, _core_globals)
defer_cmd = partial(_gate_defer_module.defer_cmd, _core_globals)

_retro_module = _sibling_module("orch_retro")
RETRO_BYPASS = _retro_module.RETRO_BYPASS
_retro_config = partial(_retro_module._retro_config, _core_globals)
_retro_lock = partial(_retro_module._retro_lock, _core_globals)
_retro_state = partial(_retro_module._retro_state, _core_globals)
_live_retro_start = partial(_retro_module._live_retro_start, _core_globals)
_retro_running = partial(_retro_module._retro_running, _core_globals)
_retro_filing_events = partial(_retro_module._retro_filing_events, _core_globals)
_retro_linked_rows = partial(_retro_module._retro_linked_rows, _core_globals)
_retro_due = partial(_retro_module._retro_due, _core_globals)
_retro_gap = partial(_retro_module._retro_gap, _core_globals)
_closed_issues = partial(_retro_module._closed_issues, _core_globals)
_friction_line_ids = _retro_module._friction_line_ids
retro_check_cmd = partial(_retro_module.retro_check_cmd, _core_globals)
_escalation_module = _sibling_module("orch_escalation")
VALID_CAUSES = _escalation_module.VALID_CAUSES
_rung_score = _escalation_module._rung_score
escalation_target = partial(_escalation_module.escalation_target, _core_globals)
escalate_cmd = partial(_escalation_module.escalate_cmd, _core_globals)
_failure_module = _sibling_module("orch_failure")
DEFAULT_REFUSAL_ROLE = _failure_module.DEFAULT_REFUSAL_ROLE
RERUN_ACTION_TEXT = _failure_module.RERUN_ACTION_TEXT
failure_cmd = partial(_failure_module.failure_cmd, _core_globals)
_decisions_module = _sibling_module("orch_decisions")
REPORT_KINDS = _decisions_module.REPORT_KINDS
_owner_language = partial(_decisions_module._owner_language, _core_globals)
report_cmd = partial(_decisions_module.report_cmd, _core_globals)
_item_decisions = _decisions_module._item_decisions
_decision_keys = partial(_decisions_module._decision_keys, _core_globals)
_decision_rows = partial(_decisions_module._decision_rows, _core_globals)
_decision_matches = partial(_decisions_module._decision_matches, _core_globals)
_known_answer = partial(_decisions_module._known_answer, _core_globals)
_earlier_decision_note = _decisions_module._earlier_decision_note
_selection_owner_answer = partial(_decisions_module._selection_owner_answer, _core_globals)
_decision_command_line = partial(_decisions_module._decision_command_line, _core_globals)
_decision_owner = partial(_decisions_module._decision_owner, _core_globals)
_decide_action = partial(_decisions_module._decide_action, _core_globals)
decide_cmd = partial(_decisions_module.decide_cmd, _core_globals)


VALID_ROLES = _ledger.VALID_ROLES
QUALITY_CLAIM_EVENTS = _ledger.QUALITY_CLAIM_EVENTS
NON_ATTEMPT_EVENTS = _ledger.NON_ATTEMPT_EVENTS
NOTE_MAX = _ledger.NOTE_MAX
_PROMPTISH = _ledger._PROMPTISH
_SECRETISH = _ledger._SECRETISH
_PATHISH = _ledger._PATHISH
_file_lock = _ledger._file_lock
_clean_ref = _ledger._clean_ref
_ledger_ref_key = _ledger._ledger_ref_key
_append_ledger = _ledger._append_ledger
_append_usage = _ledger._append_usage
_ledger_entries = _ledger._ledger_entries
_entry_role = _ledger._entry_role
_clean_note = _ledger._clean_note
_repo_key = _ledger._repo_key
_suspicious_repo = _ledger._suspicious_repo
_repo_alias_map = _ledger._repo_alias_map
_ledger_attempt = _ledger._ledger_attempt
_shown = _ledger._shown
_ts = _ledger._ts
_alias_repo = _ledger._alias_repo
read_ledger_refs = _ledger.read_ledger_refs
_ledger_zone = _ledger._ledger_zone
_timezone_valid = _ledger._timezone_valid
LOG_EVENTS = _ledger.LOG_EVENTS
_append_tier_friction = _ledger._append_tier_friction
_append_quality_claims = _ledger._append_quality_claims
_usage_rows = _ledger._usage_rows
def_ledger = partial(_ledger.def_ledger, _core_globals)
_repo_aliases = partial(_ledger_log._repo_aliases, _core_globals)
_log_repo = partial(_ledger_log._log_repo, _core_globals)
log_cmd = partial(_ledger_log.log_cmd, _core_globals)
_report_ledger_gaps = partial(_ledger_reports._report_ledger_gaps, _core_globals)
_report_ledger_drops = partial(_ledger_reports._report_ledger_drops, _core_globals)
_ledger_audit_action = _ledger_reports._ledger_audit_action
ledger_check_cmd = partial(_ledger_reports.ledger_check_cmd, _core_globals)
history_cmd = partial(_ledger_reports.history_cmd, _core_globals)


_assets = _sibling_module("orch_assets")
_assets_check = _sibling_module("orch_assets_check")
_process_preference_errors = partial(_assets_check._process_preference_errors, _core_globals)
DEF_CATALOG = _assets.DEF_CATALOG
DEFAULT_LOW_THRESHOLD = _assets.DEFAULT_LOW_THRESHOLD
DEFAULT_EXHAUSTED_THRESHOLD = _assets.DEFAULT_EXHAUSTED_THRESHOLD
DEFAULT_LAND_HOLD_HOURS = _assets.DEFAULT_LAND_HOLD_HOURS
DEFAULT_RELATIVE_RESET_LAG_MINUTES = _assets.DEFAULT_RELATIVE_RESET_LAG_MINUTES
VALID_UI_FALLBACK = _assets.VALID_UI_FALLBACK
VALID_BELOW_TIER = _assets.VALID_BELOW_TIER
VALID_PAY_PER_USE = _assets.VALID_PAY_PER_USE
VALID_NEW_CONVERSATIONS = _assets.VALID_NEW_CONVERSATIONS
VALID_DESIGN_CHECKPOINTS = _assets.VALID_DESIGN_CHECKPOINTS
SERVICE_TIERS = _assets.SERVICE_TIERS
SERVICE_TIER_POLICIES = _assets.SERVICE_TIER_POLICIES
ORCH_TIERS_DEFAULT = _assets.ORCH_TIERS_DEFAULT
ORCH_EFFORTS = _assets.ORCH_EFFORTS
SURFACE_DEFAULTS = _assets.SURFACE_DEFAULTS
PREFERENCE_KEYS = _assets.PREFERENCE_KEYS
COST = _assets.COST
POLICY = _assets.POLICY
FLOORS = _assets.FLOORS
POOL_ID = _assets.POOL_ID
VALID_FOLLOWUP_KINDS = _assets.VALID_FOLLOWUP_KINDS
norm = _assets.norm
def_assets = _assets.def_assets
_preference = _assets._preference
_invalid_preference_namespaces = _assets._invalid_preference_namespaces
_map = _assets._map
_AssetsReadError = _assets._AssetsReadError
_AssetsProviderLayoutError = _assets._AssetsProviderLayoutError
_AssetsChoiceError = _assets._AssetsChoiceError
_print_assets_choice_errors = _assets._print_assets_choice_errors
_provider_choice_errors = _assets._provider_choice_errors
_read_assets = _assets._read_assets
_harness_config = _assets._harness_config
_pool_id = _assets._pool_id
_harness_offers = _assets._harness_offers
_provider_config = _assets._provider_config
_infer_probe = _assets._infer_probe
_provider_inferred_family = _assets._provider_inferred_family
_pool_need = _assets._pool_need
_provider_quirk = _assets._provider_quirk
load_yaml = _assets.load_yaml
load_file = _assets.load_file
load_catalog_with_local = _assets.load_catalog_with_local
_model_keys = _assets._model_keys
_catalog_model_resolver = _assets._catalog_model_resolver
_resolve_offer_model = _assets._resolve_offer_model
_catalog_family = _assets._catalog_family
_match_catalog_offer = _assets._match_catalog_offer
model_group = _assets.model_group
_show_entry = _assets._show_entry
bad_available_entries = _assets.bad_available_entries
resolve_implementer = _assets.resolve_implementer
_implementer_provider = _assets._implementer_provider
_rung_model = _assets._rung_model
_catalog_name_map = _assets._catalog_name_map
check_available_notes = _assets.check_available_notes
EFFORT_ORDER = _assets.EFFORT_ORDER
_parse_orch_tier_key = _assets._parse_orch_tier_key
_orchestrator_prefs = _assets._orchestrator_prefs
_is_int = _assets._is_int
_escalation_prefs = _assets._escalation_prefs
_surface_preferences = _assets._surface_preferences
_board_preferences = _assets._board_preferences
_strip = _assets._strip
_split = _assets._split
_split_kv = _assets._split_kv
_unquote_key = _assets._unquote_key


_dispatch_quota_module = _sibling_module("orch_dispatch_quota")
find_usable_in_available = partial(_dispatch_quota_module.find_usable_in_available, _core_globals)
find_usable_in_assets = partial(_dispatch_quota_module.find_usable_in_assets, _core_globals)
SHORT_RESET_WAIT = _dispatch_quota_module.SHORT_RESET_WAIT
STATUS_RANK = _dispatch_quota_module.STATUS_RANK
_WINDOW_ALIAS = _dispatch_quota_module._WINDOW_ALIAS
WINDOW_DURATIONS = _dispatch_quota_module.WINDOW_DURATIONS
_window_label = _dispatch_quota_module._window_label
_window_seconds = _dispatch_quota_module._window_seconds
_sampled_windows = _dispatch_quota_module._sampled_windows
_window_active = partial(_dispatch_quota_module._window_active, _core_globals)
_confirm_exhausted_window = partial(_dispatch_quota_module._confirm_exhausted_window, _core_globals)
_scope_exhausted_until = partial(_dispatch_quota_module._scope_exhausted_until, _core_globals)
_scope_state = partial(_dispatch_quota_module._scope_state, _core_globals)
provider_next_reset = partial(_dispatch_quota_module.provider_next_reset, _core_globals)
provider_state = partial(_dispatch_quota_module.provider_state, _core_globals)
partitions_quota = partial(_dispatch_quota_module.partitions_quota, _core_globals)
group_state = partial(_dispatch_quota_module.group_state, _core_globals)
model_lock = partial(_dispatch_quota_module.model_lock, _core_globals)
_is_lock_carrier = _dispatch_quota_module._is_lock_carrier
_locked = partial(_dispatch_quota_module._locked, _core_globals)
candidate_next_reset = partial(_dispatch_quota_module.candidate_next_reset, _core_globals)
_quota_pace = partial(_dispatch_quota_module._quota_pace, _core_globals)
_short_reset_target = partial(_dispatch_quota_module._short_reset_target, _core_globals)
_cand_reset_dt = partial(_dispatch_quota_module._cand_reset_dt, _core_globals)

_dispatch_candidates_module = _sibling_module("orch_dispatch_candidates")
TIER = _dispatch_candidates_module.TIER
_rated_efforts = partial(_dispatch_candidates_module._rated_efforts, _core_globals)
best_effort = partial(_dispatch_candidates_module.best_effort, _core_globals)
top_effort = partial(_dispatch_candidates_module.top_effort, _core_globals)
_model_matches_need = partial(_dispatch_candidates_module._model_matches_need, _core_globals)
classify_unmet_preference = partial(_dispatch_candidates_module.classify_unmet_preference, _core_globals)
exhausted_tier_candidates = partial(_dispatch_candidates_module.exhausted_tier_candidates, _core_globals)
earliest_exhausted_tier_reset = partial(_dispatch_candidates_module.earliest_exhausted_tier_reset, _core_globals)
candidates = partial(_dispatch_candidates_module.candidates, _core_globals)
_candidate_pace_notes = partial(_dispatch_candidates_module._candidate_pace_notes, _core_globals)
_picked_pace_notes = partial(_dispatch_candidates_module._picked_pace_notes, _core_globals)
_fmt_cand = _dispatch_candidates_module._fmt_cand
_harness_mid = _dispatch_candidates_module._harness_mid
_offer_ref = _dispatch_candidates_module._offer_ref
_cand_ref = _dispatch_candidates_module._cand_ref
_dispatch_ref = _dispatch_candidates_module._dispatch_ref

_dispatch_reviewer_module = _sibling_module("orch_dispatch_reviewer")
reviewer_tier = _dispatch_reviewer_module.reviewer_tier
_reviewer_why = _dispatch_reviewer_module._reviewer_why
_reviewer_lines = partial(_dispatch_reviewer_module._reviewer_lines, _core_globals)
print_reviewer = partial(_dispatch_reviewer_module.print_reviewer, _core_globals)
_reviewer_action_suffix = _dispatch_reviewer_module._reviewer_action_suffix
choose_reviewer = partial(_dispatch_reviewer_module.choose_reviewer, _core_globals)
_review_discovery = partial(_dispatch_reviewer_module._review_discovery, _core_globals)
_exposed_review_models = partial(_dispatch_reviewer_module._exposed_review_models, _core_globals)
_review_families = _dispatch_reviewer_module._review_families
_review_need_label = _dispatch_reviewer_module._review_need_label
_review_implementer_effort = partial(_dispatch_reviewer_module._review_implementer_effort, _core_globals)
_eval_select_reviewer = partial(_dispatch_reviewer_module._eval_select_reviewer, _core_globals)

_dispatch_orchestrator_module = _sibling_module("orch_dispatch_orchestrator")
RUBRIC_KEYS = _dispatch_orchestrator_module.RUBRIC_KEYS
_parse_rubric = _dispatch_orchestrator_module._parse_rubric
_classify_rubric = partial(_dispatch_orchestrator_module._classify_rubric, _core_globals)
classify_cmd = partial(_dispatch_orchestrator_module.classify_cmd, _core_globals)
_eval_explicit_ladder = partial(_dispatch_orchestrator_module._eval_explicit_ladder, _core_globals)
_compute_orchestrator_ladder = partial(_dispatch_orchestrator_module._compute_orchestrator_ladder, _core_globals)
_orch_action_suffix = partial(_dispatch_orchestrator_module._orch_action_suffix, _core_globals)
_eval_select_orchestrator = partial(_dispatch_orchestrator_module._eval_select_orchestrator, _core_globals)

_dispatch_select_module = _sibling_module("orch_dispatch_select")
DEFAULT_SELECT_ROLE = _dispatch_select_module.DEFAULT_SELECT_ROLE
EARLY_HANDBACK_WINDOW_HOURS = _dispatch_select_module.EARLY_HANDBACK_WINDOW_HOURS
_gate_cause = _dispatch_select_module._gate_cause
_stop_action_text = _dispatch_select_module._stop_action_text
_queue_short_reset = partial(_dispatch_select_module._queue_short_reset, _core_globals)
_manual_reset_action = _dispatch_select_module._manual_reset_action
_manual_reset_selection = _dispatch_select_module._manual_reset_selection
_eval_select = partial(_dispatch_select_module._eval_select, _core_globals)
_handback_rung = partial(_dispatch_select_module._handback_rung, _core_globals)
_early_handbacks = partial(_dispatch_select_module._early_handbacks, _core_globals)
select = partial(_dispatch_select_module.select, _core_globals)

_dispatch_check_module = _sibling_module("orch_dispatch_check")
_DISPATCH_FIELDS = _dispatch_check_module._DISPATCH_FIELDS
_DISPATCH_VERIFY = _dispatch_check_module._DISPATCH_VERIFY
_dispatch_flags = _dispatch_check_module._dispatch_flags
_check_dispatch = partial(_dispatch_check_module._check_dispatch, _core_globals)
_dispatch_result = partial(_dispatch_check_module._dispatch_result, _core_globals)
dispatch_check_cmd = partial(_dispatch_check_module.dispatch_check_cmd, _core_globals)

_dispatch_launch_module = _sibling_module("orch_dispatch_launch")
_effort_option_key = partial(_dispatch_launch_module._effort_option_key, _core_globals)
_t3_selection_options = partial(_dispatch_launch_module._t3_selection_options, _core_globals)
_cleanup_stale_payload = _dispatch_launch_module._cleanup_stale_payload
_build_launch_header = partial(_dispatch_launch_module._build_launch_header, _core_globals)
launch_cmd = partial(_dispatch_launch_module.launch_cmd, _core_globals)

VALID_OUTCOMES = ("ok", "failed", "quota", "stall", "rework", "incomplete")
VALID_SURFACES = ("subagent", "conversation")
VALID_PHASES = ("plan", "review", "supervise")  # orchestrator per-phase effort (references/orchestrator.md)
VALID_FAILURE_CLASSES = ("quota", "infra", "refusal", "context-cap", "tool", "unknown")
RESUME_MARGIN = timedelta(minutes=2)
RETRO_CATEGORIES = ("navigation", "automated-checks", "coding-standards", "agents-md", "tool-economy", "no-ops", "information-access", "refusal", "unknown")
CONTEXT_REFRESH_PERCENT = 75
SEVERITIES = ("P0", "P1", "P2", "P3")
COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
RUN_ID = re.compile(r"[A-Za-z0-9._:/-]+")
APPROVAL_RESET = re.compile(r"reset(?::[A-Za-z0-9][A-Za-z0-9_-]*)?")


def _opt_str(a, name, default=None):
    v = getattr(a, name, None)
    return v if isinstance(v, str) else default


def _opt_bool(a, name, default=False):
    v = getattr(a, name, default)
    return v if isinstance(v, bool) else default


def _opt_list(a, name):
    value = getattr(a, name, None)
    return value if isinstance(value, list) else []


def _opt_int(a, name, default=None):
    v = getattr(a, name, None)
    return v if (isinstance(v, int) and not isinstance(v, bool)) else default


def _opt_num(a, name, default=None):
    v = getattr(a, name, None)
    return v if (isinstance(v, (int, float)) and not isinstance(v, bool)) else default


# ---------- output contract (tests/test_output_contract.py is the source of truth) ----------
# Compact by default: one `action:` or `ok:` line, repeated notes grouped by reason, lists capped at CAP.
# `--full` prints every detail line and removes the caps.
CAP = 10
_FULL = False
PROVIDER_LEVEL_NOTES = (  # notes about a whole provider: group by provider; any other note names its model
    "provider exhausted",
    "pay-per-use/avoid, skipped",
    "previous exhaustion expired -> treating provider as ok",
    "provider low (blocked by pre-flight threshold)",
)


def _begin(a):
    """Read `--full` once per command; helpers below read the module flag."""
    global _FULL
    _FULL = _opt_bool(a, "full")
    return _FULL


def _more(n):
    return f"… {n} more (rerun with --full)"


def _capped(items, limit=CAP):
    """`items` limited to `limit` (default CAP) unless --full, plus a trailing `… N more` entry when some were cut."""
    items = list(items)
    if _FULL or len(items) <= limit:
        return items
    return items[:limit] + [_more(len(items) - limit)]


def _detail(text):
    """Print a line only under --full."""
    if _FULL:
        print(text)


def _note_lines(notes):
    """`note:` lines for select's candidate notes: grouped by reason (compact) or one per candidate (--full)."""
    if _FULL:
        return ["  note: " + n for n in notes]
    groups = {}
    for n in notes:
        pair, sep, reason = n.partition(": ")
        if not sep:
            pair, reason = "", n
        label = pair.partition(":")[0] if reason in PROVIDER_LEVEL_NOTES else pair
        counts = groups.setdefault(reason, {})
        counts[label] = counts.get(label, 0) + 1
    lines = []
    for reason, counts in groups.items():
        items = [f"{k} ({v})" if v > 1 else k for k, v in counts.items() if k]
        lines.append(f"note: {reason}" + (": " + ", ".join(_capped(items)) if items else ""))
    return _capped(lines)


def _print_notes(notes):
    for line in _note_lines(notes):
        print(line)


_CURRENT_HARNESS = None


@lru_cache(maxsize=1)
def _usage_module():
    spec = spec_from_file_location("orch_usage", os.path.join(HERE, "orch_usage.py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _asset_view(raw):
    return _assets.effective_asset_view(raw, _CURRENT_HARNESS)


def _assets_at(path, *, validate=False):
    return _asset_view(_read_assets(path, validate=validate))


def _atomic_text(path, text, *, mode=None):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".orch-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# ---------- model data ----------
def get_now(iso_arg=None):
    base = datetime.now(timezone.utc).astimezone()
    if not iso_arg:
        return base
    parsed = parse_time(iso_arg, base)
    return parsed if parsed else base


def parse_time(s, now):
    if s is None:
        return None
    if isinstance(s, (date, datetime)):
        s = str(s)
    text = str(s).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            d = date.fromisoformat(text)
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=now.tzinfo)
        except ValueError:
            return None
    try:
        d = datetime.fromisoformat(text)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=now.tzinfo)


def parse_cadence_or_time(val, now):
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    dt = parse_time(s, now)
    if dt:
        return dt
    low = s.lower()
    cadences = {
        "session": timedelta(hours=5),
        "5h": timedelta(hours=5),
        "daily": timedelta(days=1),
        "24h": timedelta(days=1),
        "weekly": timedelta(days=7),
        "7d": timedelta(days=7),
        "monthly": timedelta(days=30),
        "30d": timedelta(days=30),
    }
    if low in cadences:
        return now + cadences[low]
    return None


def _action(text):
    """Print the final `action:` line: the one next step for the outcome `select` just decided (SKILL.md Step 3)."""
    print("action: " + text)


def _orch_command(a, command, *args, preserve=(), executable=("orch.py",)):
    values = [str(value) for value in args]
    if (command == "followups" and "ledger" not in preserve
            and any(value == "--done" or value.startswith("--done=") for value in values)):
        preserve = (*preserve, "ledger")
    for name in preserve:
        if (value := _opt_str(a, name)) is not None:
            values.extend(("--" + name.replace("_", "-"), value))
    harness = ["--harness", current] if (current := _opt_str(a, "current_harness")) else []
    return shlex.join([*executable, *harness, command, *values])


def _parse_pme(val, allow_slash=False, allow_unknown=False):
    """Parse `provider:model@effort` (and `provider/model @ effort` if `allow_slash`) -> `(provider, model, effort)` or None."""
    if not isinstance(val, str) or not val.strip() or not val.isprintable() or ";" in val:
        return None
    pair, sep, eff = val.strip().rpartition("@")
    if not sep:
        return None
    pair = pair.strip()
    if ":" in pair:
        prov, _, mid = pair.partition(":")
    elif allow_slash and "/" in pair:
        prov, _, mid = pair.partition("/")
    else:
        return None
    prov, mid, eff = prov.strip(), mid.strip(), eff.strip().lower()
    if not prov or not mid or any(c.isspace() for c in prov) or (eff not in EFFORT_ORDER and not (allow_unknown and eff == "unknown")):
        return None
    return prov, mid, eff


def _canon_pme(val, catalog, key=False, allow_unknown=False):
    """Parse `--requested`/`--effective` to `provider:model-id@effort` or None. The provider id stays verbatim (it must match
    assets.yaml and the harness); `key=True` normalises it for comparing and grouping rows (old lowercase and verbatim alike)."""
    parsed = _parse_pme(val, allow_slash=True, allow_unknown=allow_unknown)
    if not parsed:
        return None
    prov, mid, eff = parsed
    resolve = _catalog_model_resolver(catalog)
    model, _ = resolve(mid, allow_prefixes=False)
    if model:
        canon_mid = norm(model["id"])
    elif resolve(mid)[0]:
        canon_mid = mid  # Preserve the vendor route in dispatch and attestation records.
    else:
        canon_mid = norm(mid)
    return f"{norm(prov) if key else prov}:{canon_mid}@{eff}"


def _quota_status(used_percent, threshold, exhausted_threshold=DEFAULT_EXHAUSTED_THRESHOLD):
    if used_percent >= exhausted_threshold:
        return "exhausted"
    if used_percent >= threshold:
        return "low"
    return "ok"


def _land_ref_key(ref):
    s = str(ref or "").strip()
    return re.sub(r"[^a-z0-9]+", "-", _clean_ref(s).lower()).strip("-") if s else ""


_LANDING_PATH_PART = r"[A-Za-z0-9_.~-]+"
_LANDING_PATH = rf"{_LANDING_PATH_PART}(?:/{_LANDING_PATH_PART})*"
_LANDING_REPO = rf"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?/{_LANDING_PATH}"
_LANDING_ID = r"[A-Za-z0-9][A-Za-z0-9_.:-]*"
_LANDING_ITEM = re.compile(rf"(?P<repo>{_LANDING_REPO})#(?P<item>{_LANDING_ID})")
_LEGACY_QUALIFIED_REF = re.compile(rf"(?P<path>{_LANDING_PATH_PART}/{_LANDING_PATH})#(?P<item>{_LANDING_ID})")
_LEGACY_PR_URL = re.compile(
    rf"(?P<scheme>https?)://(?P<repo>{_LANDING_REPO})/pull/(?P<item>[1-9][0-9]*)"
    r"(?:/(?:files|commits|checks|conversation|changes))?/?(?:[?#]\S*)?", re.I)


def _forge_repo_identity(repo):
    return repo.lower() if repo.startswith("github.com/") else repo


def _policy_forge_repo(repo, default_port=None):
    host, _, path = repo.partition("/")
    name, separator, port = host.lower().partition(":")
    if default_port and port.lstrip("0") == default_port:
        separator, port = "", ""
    return _forge_repo_identity(f"{name}{separator}{port}/{path.removesuffix('.git')}")


def _legacy_pr_url_key(ref):
    if url := _LEGACY_PR_URL.fullmatch(ref):
        default_port = "443" if url["scheme"].lower() == "https" else "80"
        return _policy_forge_repo(url["repo"], default_port), url["item"]
    return None


class ForgeItem(NamedTuple):
    repo: str
    item_id: str

    @classmethod
    def parse(cls, ref: str) -> Optional["ForgeItem"]:
        match = _LANDING_ITEM.fullmatch(ref)
        return cls(match["repo"], match["item"]) if match else None

    @property
    def ref(self) -> str:
        return f"{self.repo}#{self.item_id}"

    @property
    def policy_key(self) -> tuple[str, str]:
        return _policy_forge_repo(self.repo, "443"), self.item_id

    def policy_scope(self, ref: str) -> Literal["canonical", "possible", "unrelated", "unscoped"]:
        def possible(key):
            return "possible" if tuple(part.casefold() for part in key) == folded else "unrelated"

        folded = tuple(part.casefold() for part in self.policy_key)
        if ref == self.ref:
            return "canonical"
        if url_key := _legacy_pr_url_key(ref):
            return possible(url_key)
        first, _, rest = ref.partition("/")
        host = self.repo.partition("/")[0]
        if first.casefold() == host.casefold() and (hosted := self.parse(f"{host}/{rest}")):
            return possible(hosted.policy_key)
        if qualified := _LEGACY_QUALIFIED_REF.fullmatch(ref):
            # A path without a host can still refer to this forge, but needs an owner association.
            repo = _policy_forge_repo(f"{host}/{qualified['path']}", "443")
            return possible((repo, qualified["item"]))
        if canonical := self.parse(ref):
            return possible(canonical.policy_key)
        short = re.fullmatch(r"(?:#|pr[-_ #]+)([1-9][0-9]*)", ref, re.I)
        if short:
            return "unrelated" if self.item_id.isdecimal() and short[1] != self.item_id else "possible"
        if ref and _ledger_ref_key(ref) == _ledger_ref_key(self.ref):
            return "possible"
        return "unscoped"


def _landing_remote_repo(url):
    from urllib.parse import urlsplit

    try:
        if "://" in url:
            parsed = urlsplit(url)
            ports = {"http": 80, "https": 443, "git": 9418, "ssh": 22, "git+ssh": 22, "ssh+git": 22}
            if parsed.scheme not in ports or parsed.query or parsed.fragment:
                return None
            host = parsed.hostname or ""
            if host == "ssh.github.com" and parsed.scheme in ("ssh", "git+ssh", "ssh+git") and parsed.port == 443:
                host = "github.com"
            elif parsed.port and parsed.port != ports[parsed.scheme]:
                host += f":{parsed.port}"
            path = parsed.path.strip("/")
        else:
            match = re.fullmatch(r"(?:[^@/]+@)?([^:/]+):/?(.+)", url)
            if not match:
                return None
            host, path = match.groups()
        return f"{host.lower()}/{path.rstrip('/').removesuffix('.git')}"
    except ValueError:
        return None


def _checkout_forge_remotes(root, repo):
    # Git resolves insteadOf and selects the first fetch URL. A matching upstream is enough for a fork.
    rc, names = _git(root, "remote")
    if rc == 0:
        for name in names.splitlines():
            status, url = _git(root, "remote", "get-url", "--", name)
            if status:
                continue
            actual = _landing_remote_repo(url.strip())
            if actual and (repo is None or _forge_repo_identity(actual) == _forge_repo_identity(repo)):
                yield name


def _checkout_has_forge_repo(root, repo):
    return next(_checkout_forge_remotes(root, repo), None) is not None


def _review_checkout_ref(root, ref):
    label = ref.strip()
    if (item := ForgeItem.parse(label)) and _checkout_has_forge_repo(root, item.repo):
        return label
    # A dotted first segment can be a historical namespace. Only retain forge refs verified by Git.
    return _clean_ref(label)


class ForgeRange(TypedDict):
    repo: str
    target: str
    base: str
    base_ref: str
    head: str


class LandingDecision(TypedDict):
    version: Literal[1]
    decision: Literal["land"]
    repo: str
    target: str
    base_tip: str
    base_ref: str
    base: str
    head: str
    ledger_repo: str
    ref: str
    risk: Literal["low", "medium", "high"]
    policy: str
    evidence: str


class LandingPreflight(NamedTuple):
    item: ForgeItem
    state: ForgeRange
    coordinates: dict[str, str]
    saved: Optional[LandingDecision]


def _is_qualified_policy_ref(ref):
    return bool(_LEGACY_QUALIFIED_REF.fullmatch(ref) or _LEGACY_PR_URL.fullmatch(ref))


def _valid_policy_ref(ref):
    return ref == _clean_ref(ref) or _is_qualified_policy_ref(ref) or ForgeItem.parse(ref) is not None


_review_rounds = _sibling_module("orch_review_rounds")
_review_relation = _review_rounds._review_relation
DEFAULT_REVIEW_RESULT = _review_rounds.DEFAULT_REVIEW_RESULT
REVIEW_RESULTS = _review_rounds.REVIEW_RESULTS
REVIEW_FINDING_CLASSES = _review_rounds.REVIEW_FINDING_CLASSES
_review_rows = partial(_review_rounds._review_rows, _core_globals)
_review_commit = partial(_review_rounds._review_commit, _core_globals)
_review_pointer = _review_rounds._review_pointer
_review_report = _review_rounds._review_report
_has_range_diff = _review_rounds._has_range_diff
_review_row_shape = partial(_review_rounds._review_row_shape, _core_globals)
_receipt_family = partial(_review_rounds._receipt_family, _core_globals)
_unresolved_reviews = _review_rounds._unresolved_reviews
review_round_cmd = partial(_review_rounds.review_round_cmd, _core_globals)
_review_effective = partial(_review_rounds._review_effective, _core_globals)
_review_blocking_classes = _review_rounds._review_blocking_classes
_review_nonblocking_classes = _review_rounds._review_nonblocking_classes
_review_options = partial(_review_rounds._review_options, _core_globals)
_review_outcome = partial(_review_rounds._review_outcome, _core_globals)

_review_ranges = _sibling_module("orch_review_ranges")
_review_range = partial(_review_ranges._review_range, _core_globals)
_review_patch_id = partial(_review_ranges._review_patch_id, _core_globals)
_range_diff_catalog = partial(_review_ranges._range_diff_catalog, _core_globals)
_range_diff_prerequisites = partial(_review_ranges._range_diff_prerequisites, _core_globals)
_check_range_diff = partial(_review_ranges._check_range_diff, _core_globals)
_checked_range_diffs = partial(_review_ranges._checked_range_diffs, _core_globals)
_review_delta_history = _review_ranges._review_delta_history
_landing_review = partial(_review_ranges._landing_review, _core_globals)

_landing_preflight = _sibling_module("orch_landing_preflight")
DEFAULT_GITHUB_MERGE_METHOD = _landing_preflight.DEFAULT_GITHUB_MERGE_METHOD
_local_default_branch_hint = partial(_landing_preflight._local_default_branch_hint, _core_globals)
_local_landing_range = partial(_landing_preflight._local_landing_range, _core_globals)
_landing_forge_call = partial(_landing_preflight._landing_forge_call, _core_globals)
_prepare_landing = partial(_landing_preflight._prepare_landing, _core_globals)
_finish_landing = partial(_landing_preflight._finish_landing, _core_globals)
_landing_followups = _sibling_module("orch_landing_followups")
_landing_check = _sibling_module("orch_landing_check")
_LEGACY_REFS_BASE_ONLY = _landing_followups._LEGACY_REFS_BASE_ONLY
_has_scoped_legacy_item_refs = partial(_landing_followups._has_scoped_legacy_item_refs, _core_globals)
_legacy_item_refs = partial(_landing_followups._legacy_item_refs, _core_globals)
land_check_cmd = partial(_landing_check.land_check_cmd, _core_globals)
_qualifying_review = partial(_landing_check._qualifying_review, _core_globals)
_authorized_review_exception = partial(_landing_check._authorized_review_exception, _core_globals)
_review_signal = _landing_check._review_signal

_scope = _sibling_module("orch_scope")
_implementation_receipt = partial(_scope._implementation_receipt, _core_globals)
scope_cmd = partial(_scope.scope_cmd, _core_globals)


def _landing_fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


_I = re.IGNORECASE
def _glob_re(glob, *, subtree=True):
    """`*` and `?` stay inside one directory, `**` crosses them; a bare path or trailing `/` means that file or directory."""
    if glob.endswith("/"):
        glob += "**"
    elif subtree and not re.search(r"[*?[]", glob):
        return re.compile(re.escape(glob) + r"(?:/.*)?\Z")
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "[":
            end = glob.find("]", i + 1)
            if end > i + 1 and "/" not in glob[i + 1 : end]:
                inner = glob[i + 1 : end]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append("[" + inner + "]")
                i = end + 1
            else:
                out.append(re.escape("["))
                i += 1
        else:
            c = glob[i]
            out.append("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _git(root, *argv):
    try:
        p = subprocess.run(["git", *argv], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as exc:
        return 127, str(exc)
    return p.returncode, p.stdout if p.returncode == 0 else p.stdout + p.stderr


# ---------- repo orchestration policy ----------
POLICY_KEYS = (
    "Implement",
    "Review",
    "PR",
    "Land",
    "High risk",
    "Models",
    "Conversations",
    "Surface",
    "Evidence",
    "Checkpoints",
    "Known failures",
    "Retro land",
    "Repo-name",
    "Ledger",
    "Usage",
    "Context",
    "Tick",
    "Board",
    "Supervision",
    "Release",
    "Review-options",
    "Refusal",
    "Review-skip",
    "Rebalance",
    "Worker-self-review",
    "Review-signal",
    "Review-attest",
    "Prod",
    "Prod-changes",
    "Prod-window-override",
    "Owner-language",
    "Report-acks",
    "Retro",
)
POLICY_KEY_MAP = {k.lower(): k for k in POLICY_KEYS}
REVIEW_GATE_FIELDS = ("Review-signal", "Review-attest", "Review-options")
_POLICY_GATE_NAME = (
    r"(?<![a-z0-9])review[\s_*`-]*("
    + "|".join(re.escape(field.removeprefix("Review-")) for field in REVIEW_GATE_FIELDS)
    + r")(?![a-z0-9])"
)
_POLICY_GATE_MENTION = re.compile(_POLICY_GATE_NAME, re.I)
_POLICY_GATE_DECLARATION = re.compile(r"^\s*(?:\|\s*)?[*_`]*" + _POLICY_GATE_NAME + r"[*_`]*\s*[:|]", re.I)
POLICY_LINK_RE = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
POLICY_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_NONNEGATIVE_INT = lambda v: _is_int(v) and 0 <= v <= 2**31 - 1  # noqa: E731 (bounded for timedelta conversions)
_POSITIVE_INT = lambda v: _NONNEGATIVE_INT(v) and v > 0  # noqa: E731
_CONTEXT_PERCENT = lambda v: _is_int(v) and 1 <= v <= 100  # noqa: E731
_NAMES = lambda v: isinstance(v, list) and all(isinstance(name, str) and re.fullmatch(r"[\w.-]+", name) for name in v)  # noqa: E731
_LANGUAGE = lambda v: isinstance(v, str) and bool(re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", v))  # noqa: E731
_RATIO = lambda v: type(v) in (int, float) and 0 <= v <= 1  # noqa: E731
_ARGV = lambda v: isinstance(v, list) and bool(v) and all(isinstance(arg, str) and arg for arg in v)  # noqa: E731
_FRICTION_CATEGORY = lambda v: v in RETRO_CATEGORIES  # noqa: E731
_FRICTION_SEVERITY = lambda v: v in SEVERITIES  # noqa: E731
_WORK_TYPE = re.compile(r"[a-z][a-z0-9_-]*")


def _stall_bounds(value):
    return isinstance(value, dict) and all(
        isinstance(key, str) and _WORK_TYPE.fullmatch(key) and _POSITIVE_INT(minutes)
        for key, minutes in value.items()
    )


_BOOL = lambda v: isinstance(v, bool)  # noqa: E731
_RETRY_COUNT = lambda v: _is_int(v) and v >= 0  # noqa: E731
_PROCESS_CHOICES = {
    "Rebalance": ("auto", "suggest", "off"),
    "Worker-self-review": ("none", "cheap", "full"),
    "Review-attest": ("reviewer", "orchestrator-with-run-id"),
    "Prod-changes": ("delegate", "direct-on-incident", "ask"),
    "Prod-window-override": ("ask", "allow"),
}


def _valid_refusal_patterns(value):
    if not isinstance(value, dict):
        return False
    for key, patterns in value.items():
        if not isinstance(key, str) or not (key == "*" or RUN_ID.fullmatch(key)) or not _ARGV(patterns):
            return False
        try:
            for pattern in patterns:
                re.compile(pattern)
        except re.error:
            return False
    return True


_BOARD_PREFIXES = {
    "needs-owner": ("needs owner", "needs-owner", "owner decision"),
    "in-progress": ("in progress", "in-progress", "running", "review", "implementing", "queued"),
    "pending": ("pending", "open", "opened", "backlog", "not started", "scheduled", "observing", "waiting", "ready"),
    "done": ("done", "closed", "complete", "completed", "landed", "merged", "cancelled", "canceled", "aborted"),
    "blocked": ("blocked", "failed", "held", "quota"),
}


def _forge_repo(value):
    if isinstance(value, str) and re.fullmatch(_FORGE_REPO_PATTERN, value, re.I) and value.split("/")[1] not in (".", ".."):
        return value.lower()
    return None


def _valid_state_prefixes(value):
    if not isinstance(value, dict) or not value.keys() <= _BOARD_PREFIXES.keys():
        return False
    if not all(_ARGV(prefixes) and all(p == p.strip() and p.isprintable() and p[0].isalnum() for p in prefixes)
               for prefixes in value.values()):
        return False
    merged = {**_BOARD_PREFIXES, **value}
    prefixes = [p.casefold() for group in merged.values() for p in group]
    return len(prefixes) == len(set(prefixes))


_BOARD_OPTIONS = {
    "language": ("en", _LANGUAGE, "language tag"),
    "stale_hours": (24, _POSITIVE_INT, "positive integer"),
    "state_prefixes": ({}, _valid_state_prefixes, "map of item groups to distinct non-empty lists of state prefixes"),
    "default_repo": (None, lambda v: v is None or _forge_repo(v), "owner/repo or null"),
    "reconcile": (False, _BOOL, "boolean"),
    "forge_cache_ttl_seconds": (1800, _NONNEGATIVE_INT, "non-negative integer"),
    "forge_batch_size": (100, _POSITIVE_INT, "positive integer"),
    "forge_timeout_seconds": (10, _POSITIVE_INT, "positive integer"),
    "nudge_timezone": ("UTC", _timezone_valid, "local or an IANA time zone"),
    "close_after_days": (2, _NONNEGATIVE_INT, "non-negative integer"),
    "thread_id_max_chars": (200, _POSITIVE_INT, "positive integer"),
}

def _review_harness_scopes(value):
    return isinstance(value, dict) and all(
        isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name)
        and isinstance(options, dict) and set(options) == {"cross_family_high_risk"}
        and _BOOL(options["cross_family_high_risk"])
        for name, options in value.items()
    )


_PROCESS_MAPS = {
    "Context": {"refresh_tokens": lambda v: v is None or _POSITIVE_INT(v),
                "refresh_percent": lambda v: v is None or _CONTEXT_PERCENT(v)},
    "Usage": {"flag_unapproved_fast": _BOOL},
    "Ledger": {"daily_min_ratio": _RATIO, "daily_min_baseline_rows": _POSITIVE_INT, "daily_timezone": _timezone_valid,
               "friction_default_category": _FRICTION_CATEGORY, "friction_default_severity": _FRICTION_SEVERITY,
               "usage_enabled": _BOOL, "usage_source_bytes": _POSITIVE_INT, "usage_max_rows": _POSITIVE_INT},
    "Tick": {"interval_minutes": _POSITIVE_INT, "jitter_seconds": _NONNEGATIVE_INT, "stall_minutes": _POSITIVE_INT,
             "stall_minutes_by_work_type": _stall_bounds, "max_quiet_ticks": _POSITIVE_INT,
             "pr_hold_hours": _POSITIVE_INT, "signal_timeout_seconds": _POSITIVE_INT, "signals": _NAMES},
    "Board": {key: valid for key, (_, valid, _) in _BOARD_OPTIONS.items()},
    "Supervision": {"report_progress": ("on-state-change", "always").__contains__},
    "Release": {"notify": ("active-only", "all", "none").__contains__},
    "Surface": {key: _BOOL if isinstance(default, bool) else _POSITIVE_INT
                for key, default in SURFACE_DEFAULTS.items()},
    "Review-options": {"max_rounds": _POSITIVE_INT, "stop_on_regression": _BOOL,
                       "after_cap_blocking": _review_blocking_classes,
                       "after_cap_nonblocking": _review_nonblocking_classes, "max_self_passes": _RETRY_COUNT,
                       "cross_family_high_risk": _BOOL, "allow_authorized_exception": _BOOL, "by_harness": _review_harness_scopes},
    "Refusal": {"retries": _RETRY_COUNT, "reword_first": _BOOL, "max_families": _POSITIVE_INT},
    "Retro": {"gate_manual_clear_ratio": _RATIO, "gate_min_resolved": _POSITIVE_INT, "max_groups_per_day": _POSITIVE_INT, "min_gap_hours": lambda v: _RETRY_COUNT(v) and v <= 2**31 - 1,
              "bypass_severity": lambda v: isinstance(v, str) and v in RETRO_BYPASS},
}


def _process_option(override, key, value, default, valid=_POSITIVE_INT):
    return override.get(key, value if valid(value) else default)


PLAN_LINE_MAX = 350  # tests/test_output_contract.py LINE_CHARS


def _safe_path(p):
    """A path for output: `~`-relative under the home folder, else its last segment; never an absolute local path."""
    full, home = os.path.abspath(os.path.expanduser(p)), os.path.expanduser("~").rstrip(os.sep)
    if full == home or full.startswith(home + os.sep):
        return "~" + full[len(home):]
    return os.path.basename(full.rstrip(os.sep)) or "?"


def main():
    global _CURRENT_HARNESS
    try:
        a = build_parser().parse_args()
    except _EmptyPathOption as exc:
        command, flag = exc.args
        print(f"error: {flag} requires a non-empty path")
        help_command = shlex.join(["python3", os.path.join(HERE, "orch.py"), command, "--help"])
        print(f"error: 1 problem(s); action: supply a non-empty path to {flag}; see {help_command}")
        return 1
    if bad := _expand_available(a):
        print(f"error: --available file {_show_entry(bad)}" + ("" if bad.endswith(")") else " is not readable"))
        print(f"error: 1 problem(s); action: fix --available (comma-separated <provider>:<model-id> pairs, or @<readable file>) and rerun {a.cmd}")
        return 1
    _CURRENT_HARNESS = _harness_config().detect_harness(a.current_harness, os.environ,
                                                        getattr(a, "capabilities_discovery", False))
    a.discovery_supplied = (available := _opt_str(a, "available")) is not None
    if available is not None:
        ap = _opt_str(a, "assets") or def_assets()
        try:
            with _dispatch_launch_module._launch_assets_guard(_core_globals, a):
                offers = _harness_offers(_assets_at(ap, validate=a.cmd in ("select", "escalate", "launch") or (a.cmd == "defer" and not a.user_hold)), [part.strip() for part in available.split(",") if part.strip()])
        except _AssetsChoiceError as exc:
            _print_assets_choice_errors(*exc.args)
            return 1
        except _AssetsReadError:
            _action("restore read access to assets.yaml and rerun")
            return 1
        except _harness_config().ProviderConfigurationError as exc:
            if a.cmd != "check":
                _action(exc.action)
                return 1
            offers = []
        a.available = ",".join(offers)
        if not offers and a.cmd in ("select", "escalate"):
            _action("discover a model in a pool exposed by this harness and rerun")
            return 2
    handler = {
        "check": check,
        "probe": probe,
        "classify": classify_cmd,
        "select": select,
        "dispatch-check": dispatch_check_cmd,
        "launch": launch_cmd,
        "schedule-codex": schedule_codex_cmd,
        "defer": defer_cmd,
        "followups": followups_cmd,
        "log": log_cmd,
        "usage": usage_cmd,
        "export-sessions": t3_sessions_cmd,
        "history": history_cmd,
        "escalate": escalate_cmd,
        "exhaust": exhaust,
        "status": status_cmd,
        "failure": failure_cmd,
        "scope": scope_cmd,
        "land-check": land_check_cmd,
        "policy": policy_cmd,
        "item": item_cmd,
        "decide": decide_cmd,
        "plan": plan_cmd,
        "plan-check": plan_check_cmd,
        "ledger-check": ledger_check_cmd,
        "retro-check": retro_check_cmd,
        "snapshot": snapshot_cmd,
        "tick": tick_cmd,
        "rebalance": rebalance_cmd,
        "surface": surface_cmd,
        "review-round": review_round_cmd,
        "prod-check": prod_check_cmd,
        "report": report_cmd,
        "board": board_cmd,
    }[a.cmd]
    try:
        with _dispatch_launch_module._launch_assets_guard(_core_globals, a):
            return handler(a)
    except _AssetsReadError as exc:
        print(f"error: 1 problem(s); action: restore read access to {_shown(_safe_path(str(exc)), 100)}")
        return 1
    except _AssetsChoiceError as exc:
        _print_assets_choice_errors(*exc.args)
        return 1
    except _AssetsProviderLayoutError:
        _action("write providers as a block list with each entry starting with an unquoted id in assets.yaml, then rerun")
        return 1
    except _harness_config().ProviderConfigurationError as exc:
        _action(exc.action)
        return 1
