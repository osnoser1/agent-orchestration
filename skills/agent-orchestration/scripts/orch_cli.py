"""Command-line grammar and actionable parser diagnostics."""

import argparse, json, sys
import os
from difflib import SequenceMatcher, get_close_matches
from pathlib import Path
import shlex
import stat


CLI_DESCRIPTION = """  orch.py check     [--available provider:model[,...]] [--catalog F] [--assets F] [--now ISO] [--lockfile F]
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
                    --event friction --ref ITEM --note TEXT [--repo NAME] [--category SLUG] [--severity P0-P3] [--component project|skill:NAME] | --event retro --repo NAME [--repo-dir DIR] [--phase start [--if-due [--closed-issue REF]] | --claim ID [--defer-rows N,...]]
  orch.py handback --ref ITEM (--report FILE [--receipt FILE] [--expect-pr] [--design-block] | --query errors|summary)
  orch.py digest   --from codex --input FILE | --from t3 --run-id ID [--state-db FILE]
  orch.py export-sessions --from t3 --out FILE [--state-db FILE]
  orch.py usage     --from SOURCE (--run-id ID --role R [--input FILE] | --sessions DIR [--since ISO] | --input FILE)
  orch.py history   [--usage | --context | --gates [--since ISO]] [--ref ITEM] [--last N] [--role implementer|reviewer|orchestrator [--by model,effort]] [--ledger F] [--assets F] [--catalog F]
  orch.py escalate  --role R --ref ITEM --current P:M@E --cause rework|findings|status --available ... (see escalate --help)
  orch.py exhaust   <provider> "<quota error message>" [--group G | --model M]
                    [--self --coordination 0|1|2 --available ... [--schedule ID] | --role orchestrator --coordination 0|1|2 --available ...
                     | --complexity C --risk R --available ... [--role implementer|reviewer] [--implementer M]]
                    [--catalog F] [--assets F] [--now ISO]
  orch.py status    <provider> ok|low [--assets F] [--now ISO]
  orch.py failure   "<error text>" --ref ITEM --role R --repo DIR [--provider P --model M --run-id ID] [--known REGEX=>ACTION ...] [--ledger F] [--dry-run]
  orch.py scope     --base REF [--max-files N] [--max-lines N] [--expect GLOB ...] [--repo DIR]
  orch.py land-check --ref R --risk low|medium|high [--base SHA [--head SHA]] [--available ...]
  orch.py policy    [--repo DIR] [--check | --context-tokens N] [--catalog F] [--assets F]
  orch.py item      <plan> <id-or-title> [--state STATE] | item sync <plan> [--apply] | item handoff <plan>
  orch.py decide    <plan> <id> "<decision>" [--source THREAD]
  orch.py pause|resume --plan PLAN [--item ID | --ref REF] (--reason TEXT for pause)
  orch.py plan      close <plan> --note TEXT | plan reopen <plan> | orch.py plan-check <plan.md> [--max-lines N] [--max-kb N]
  orch.py ledger-check [--repo NAME] [--repo-dir DIR] [--migrate] [--repair] [--plans-dir DIR] [--ledger F] [--assets F] [--now ISO]
  orch.py backlog --repo NAME [--plan PLAN] | orch.py retro-check --repo NAME [--dispatch ITEM | --file GROUP --claim ID [--rows N,... --severity P0..P3 | --issue REF | --release]]
  orch.py snapshot  --from t3|codex <input>... [--out F]
  orch.py tick      <plan.threads.json> [--repo DIR] [--assets F] [--now ISO] | [--plans-dir DIR] (--snapshot F | --from t3|codex <input>...) [--mine THREAD]
  orch.py rebalance <plan.threads.json> --available provider:model[,...] [--repo DIR]
  orch.py review-round --ref ITEM [--run-id ID --result RESULT --base SHA --head SHA --evidence RESULT | --self --run-id ID | --text-only]
  orch.py prod-check --target PATH_OR_HOST [--landed | --active-incident ID | --plan-exception] [--revision SHA] [--remote NAME] [--observation-until ISO]
  orch.py report    --event ID --kind update|ack|resource-release|no-reply [--conversation-language TAG]
  orch.py runtime-evidence [--kind KIND --event-id ID --version V --target TARGET --evidence TEXT] [--since ISO | --seconds N] [--ledger F] [--now ISO]
  orch.py board     [--mine THREAD] [--plans-dir DIR] [--publish F] [--json] [--repo DIR] [--assets F] [--now ISO]
Exit codes (only the final `action:` line carries the decision):
  0  ok;  1  validation or invocation error
  2  no candidate meets the required tier (select / exhaust with selection args), no reviewer is usable, or no higher rung (escalate)
  3  quota, escalation, conversation authorization, landing or production hold, or a dispatch mismatch
  4  quota hit (probe >= exhausted_threshold, or select / exhaust found only exhausted providers)
  5  defer refused: a usable model exists (dispatch or stage now)
Optional dependency-free helper (Python 3.10+). Output caps lists at 10 by default. Use `--full` for every detail. `<command> --help` shows one example (tests/test_output_contract.py). Hook probe: `orch.py hook --help`. Use `--idempotency-key KEY` to replay a mutation result.
"""


EXAMPLES = {  # one example per subcommand, shown at the end of `<command> --help`
    "worktrees": "worktrees --retire --branch feature",
    "severity": "severity",
    "hook": "hook probe",
    "check": "check --available claude:claude-opus-5-5",
    "probe": "probe --available claude:claude-opus-5-5",
    "surface": "surface --phases 3 --children 4",
    "classify": "classify --size 2 --uncertainty 1 --deps 2 --consequences 1 --verification 1 --coordination 2",
    "select": "select --complexity standard --risk low --available claude:claude-opus-5-5,codex:gpt-6-2-sol",
    "dispatch-check": "dispatch-check --harness t3 --ref PR-42 --selection pr-42-run --observed result.json",
    "launch": "launch task.launch.yaml --available codex:gpt-6.2-sol,claudeAgent:claude-opus-5-5",
    "schedule-codex": "schedule-codex board orchestration-board --calendar hourly",
    "defer": "defer --ref PR-42 --role implementer --complexity standard --risk low --available claude:claude-opus-5-5,codex:gpt-6-2-sol",
    "followups": "followups --due --available claude:claude-opus-5-5",
    "log": "log --complexity standard --risk low --provider claude --model claude-opus-5-5 --effort high",
    "usage": "usage --from codex --sessions ~/.codex/sessions",
    "export-sessions": "export-sessions --from t3 --out t3-sessions.json",
    "history": "history --last 5",
    "escalate": "escalate --role implementer --ref PR-42 --current codex:gpt-6-2-sol@medium --cause rework --available codex:gpt-6-2-sol --complexity standard --risk low",
    "exhaust": 'exhaust claude "You\'ve hit your weekly limit · resets Nov 23, 3am"',
    "status": "status claude low",
    "failure": 'failure "context length exceeded" --ref item-1 --role implementer --repo .',
    "scope": "scope --base origin/main --max-files 20 --expect 'src/**'",
    "land-check": "land-check --ref PR-42 --risk high --available claude:claude-opus-5-5,antigravity:gemini-4-neon",
    "policy": "policy --check",
    "handback": "handback --ref task-42 --report report.txt --expect-pr",
    "digest": "digest --from codex --input rollout.jsonl",
    "item": 'item queue.md "Check dependency" --state pending --repo-dir .',
    "pause": 'pause --plan queue --item api --reason "Waiting for owner approval"',
    "resume": "resume --plan queue --item api",
    "plan": 'plan close queue --note "Batch complete"',
    "plan-check": "plan-check ~/.config/agent-orchestration/plans/queue.md",
    "ledger-check": "ledger-check --repo my-app",
    "retro-check": "retro-check --repo my-app",
    "backlog": "backlog --repo my-app --plan roadmap",
    "snapshot": "snapshot --from t3 page-1.json page-2.json --out snapshot.json",
    "tick": "tick --from t3 page-1.json page-2.json --mine owner-thread",
    "rebalance": "rebalance queue.threads.json --available pool-1:claude-sonnet-5-5,pool-2:claude-sonnet-5-5",
    "correct-identity": "correct-identity --repo-dir . --dry-run",
    "review-round": 'review-round --ref PR-42 --run-id "$REVIEW_RUN_ID" --base "$base" --head "$head" --evidence unit:passed --result clean',
    "prod-check": "prod-check --target deploy/live/app --landed",
    "report": "report --event resource-42 --kind resource-release --conversation-language es",
    "runtime-evidence": "runtime-evidence",
    "board": "board --mine owner-thread",
    "decide": 'decide plan.md item-a "Use the current scope" --source coordinator',
}


class _EmptyPathOption(Exception):
    """An explicitly empty CLI path, with its command and flag for recovery."""


def _path_option_type(command, flag):
    def parse(value):
        if not value.strip():
            raise _EmptyPathOption(command, flag)
        return value

    return parse


class _ArgumentHelp(argparse.RawDescriptionHelpFormatter):
    def __init__(self, prog):
        super().__init__(prog, max_help_position=50, width=154)

    def _split_lines(self, text, width):
        if "choices: " in text:
            import textwrap
            return textwrap.wrap(text, width, break_long_words=False, break_on_hyphens=False)
        return super()._split_lines(text, width)


class _CompactHelp(_ArgumentHelp):
    def format_help(self):
        return super().format_help().replace("\n\noptions:", "\noptions:", 1).replace("\n\nexample:", "\nexample:", 1)


class _RetroHelp(_CompactHelp):
    def format_help(self):
        return super().format_help().replace("\noptions:\n", "\n", 1)


def _recover_checkout(expanded, normalized):
    """Cancel missing directory components while respecting existing links and their parents."""
    if not os.path.isdir(normalized):
        return None
    absolute = Path.cwd() / expanded
    resolved = Path(absolute.anchor)
    try:
        for part in absolute.parts[1:]:
            if part == "..":
                resolved = resolved.parent
                continue
            resolved /= part
            try:
                resolved.lstat()
            except FileNotFoundError:
                continue
            resolved = resolved.resolve(strict=True)
            if not resolved.is_dir():
                return None
        return normalized if resolved == Path(normalized).resolve(strict=True) else None
    except (OSError, RuntimeError):
        return None


def _checkout_directory(directory, *, for_landing=False):
    expanded = os.path.expanduser(directory)
    normalized = os.path.abspath(expanded)
    try:
        if not stat.S_ISDIR(os.stat(expanded).st_mode):
            return None
    except FileNotFoundError:
        return None if for_landing else _recover_checkout(expanded, normalized)
    except OSError:
        return None
    if ".." in expanded.split(os.sep) and os.path.realpath(expanded) != os.path.realpath(normalized):
        # Landing resolves the repository root with abspath, which would redirect this checkout.
        return None if for_landing else expanded
    return normalized


class _ArgumentParser(argparse.ArgumentParser):
    _validating_example = False
    _has_checkout_alias = False

    def _command_example(self, args):
        root = getattr(self, "_parent_parser", self)
        return shlex.join(["python3", root._invocation, *args])

    def add_checkout_alias(self):
        legacy = self._option_string_actions.get("--repo")
        if legacy is not None and legacy.metavar == "DIR":
            legacy.option_strings.append("--repo-dir")
            self.add_argument("--repo-dir", dest=legacy.dest, metavar=legacy.metavar,
                              default=argparse.SUPPRESS, help=argparse.SUPPRESS)
            self._has_checkout_alias = True

    def _get_option_tuples(self, option_string):
        matches = super()._get_option_tuples(option_string)
        if self._has_checkout_alias:
            # Keep existing long-option abbreviations and ambiguity diagnostics.
            return [match for match in matches if match[1] != "--repo-dir"] or matches
        return matches

    def _normalize_checkout(self, parsed):
        if self._has_checkout_alias:
            parsed._checkout_option = True  # --repo is this command's checkout; omitted means cwd
        directory = getattr(parsed, "repo", None)
        if not self._has_checkout_alias or directory is None:
            return
        for_landing = parsed.cmd == "land-check"
        board_json = parsed.cmd == "board" and parsed.json
        if not board_json and (normalized := _checkout_directory(directory, for_landing=for_landing)):
            parsed.repo = normalized
            parsed._repo_spelling = directory
            return
        # Replace only the last checkout selector: argparse uses its value and all
        # earlier arguments must survive in the suggested command.
        selectors = []
        tokens = iter(enumerate(self._input_args))
        for index, token in tokens:
            if token == "--":
                break
            flag, equals, value = token.partition("=")
            action = self._option_string_actions.get(flag)
            if action is None and flag.startswith("--"):
                matches = self._get_option_tuples(flag)
                if len(matches) == 1:
                    action = matches[0][0]
            if action is not None and action.dest == "repo":
                end = index + 1
                if not equals:
                    end, value = next(tokens)
                    end += 1
                selectors.append((index, end, flag, value))
        if board_json:
            checkouts = []
            for selector in selectors:
                _, _, flag, value = selector
                if (flag != "--repo-dir" and self._core._forge_repo(value)
                        and not os.path.isdir(os.path.expanduser(value))):
                    parsed.board_repo = value
                else:
                    checkouts.append(selector)
            if not checkouts:
                parsed.repo = None
                return
            selectors = checkouts
            parsed.repo = directory = selectors[-1][3]
        index, end, flag, value = selectors[-1]
        if normalized := _checkout_directory(directory, for_landing=for_landing):
            parsed.repo = normalized
            parsed._repo_spelling = directory
            return
        replacement = ["--repo-dir", "<checkout>"]
        if for_landing and flag == "--repo" and getattr(parsed, "repo_name", None) is None:
            replacement = ["--repo-name", value, *replacement]
        corrected = [*self._input_args[:index], *replacement, *self._input_args[end:]]
        parent_args = self._parent_parser._input_args
        command = [*parent_args[:len(parent_args) - len(self._input_args)], *corrected]
        message = f"{directory!r} is not a directory; replace <checkout> with an existing directory"
        if for_landing:
            self.error(f"{directory!r} is not a usable landing checkout. If it is a checkout path, "
                       "fix the path; if it is a repository name, use --repo-name and --repo-dir. "
                       "Replace <checkout> with the checkout path.\naction: " + self._command_example(command))
        if hasattr(parsed, "repo_name") and parsed.repo_name is None:
            message += "\nUse --repo-name NAME separately only when you need to specify the checkout's repository identity."
        self.error(message + "\ncorrected example: " + self._command_example(command))

    def parse_known_args(self, args=None, namespace=None):
        self._input_args = list(sys.argv[1:] if args is None else args)
        return super().parse_known_args(self._input_args, namespace)

    def _check_value(self, action, value):
        if action.choices is None or value in action.choices:
            return
        choices = list(map(str, action.choices))
        message = f"invalid choice: {value!r}; valid values: {'|'.join(choices)}"
        if not self._validating_example and action.type is not int:
            replacement = _unique_close_choice(str(value), choices)
        else:
            replacement = None
        if replacement is not None:
            message += f"; did you mean {replacement!r}?"
            corrected = self._correct_choice(action, value, replacement)
            if corrected is not None:
                candidate, safe = _parse_example(self._core, corrected)
                if candidate is not None:
                    message += "\ncorrected example: " + self._command_example(safe)
        if action.dest == "severity" and getattr(self, "_command", None) == "retro-check":
            message += "\n" + self._severity_guidance()
        raise argparse.ArgumentError(action, message)

    def _correct_choice(self, action, value, replacement):
        args = self._input_args.copy()
        skip_value = False
        for index, token in enumerate(args):
            if skip_value:
                skip_value = False
                continue
            flag, equals, inline = token.partition("=")
            if action.option_strings:
                option = self._option_string_actions.get(flag)
                if option is None and flag.startswith("--"):
                    candidates = self._get_option_tuples(flag)
                    if len(candidates) == 1:
                        option = candidates[0][0]
                if option is not action or (not equals and index + 1 == len(args)):
                    continue
                raw = inline if equals else args[index + 1]
            else:
                option = self._option_string_actions.get(flag)
                if option is not None:
                    skip_value = not equals and option.nargs != 0
                    continue
                raw = token
            if raw == str(value):
                if action.option_strings and equals:
                    args[index] = f"{flag}={replacement}"
                else:
                    args[index + bool(action.option_strings)] = replacement
                if hasattr(self, "_parent_parser"):
                    parent_args = self._parent_parser._input_args
                    return [*parent_args[:len(parent_args) - len(args)], *args]
                return args
        return None

    def parse_args(self, args=None, namespace=None):
        parsed, extras = self.parse_known_args(args, namespace)
        if not extras:
            if parsed.cmd:
                command_parser = self._command_parsers[parsed.cmd]
                command_parser._normalize_checkout(parsed)
                if parsed.cmd in ("pause", "resume"):
                    parsed._retry_args = command_parser._input_args
            return parsed
        command = getattr(parsed, "cmd", None)
        message = "unrecognized arguments: " + " ".join(extras)
        if command == "item" and parsed.item == "add" and len(extras) == 1 and not extras[0].startswith("-"):
            corrected = self._item_add_example(parsed, extras[0])
            if corrected is not None:
                message += "\ncorrected example: " + self._command_example(corrected)
        elif command:
            message += self._command_parsers[command]._flag_hints(extras)
        else:
            message += self._flag_hints(extras)
        if command in ("pause", "resume"):
            self._command_parsers[command].error(message)
        self.error(message)

    def _item_add_example(self, parsed, title):
        expected = vars(parsed) | {"item": title, "new": parsed.new or len(title.split()) == 1}
        args = self._input_args
        for index, token in enumerate(args):
            if token != "add":
                continue
            corrected = [*args[:index], *args[index + 1:]]
            if expected["new"] and not parsed.new:
                stop = corrected.index("--") if "--" in corrected else len(corrected)
                corrected.insert(stop, "--new")
            candidate, safe = _parse_example(self._core, corrected)
            if candidate is not None and vars(candidate) == expected:
                return safe
        return None

    def _severity_guidance(self):
        args = self._input_args
        path = self._core.def_assets()
        for i, token in enumerate(args):
            if token == "--assets" and i + 1 < len(args):
                path = args[i + 1]
            elif token.startswith("--assets="):
                path = token.partition("=")[2]
        parent_args = getattr(getattr(self, "_parent_parser", None), "_input_args", [])
        explicit = None
        for i, token in enumerate(parent_args):
            if token == "--harness" and i + 1 < len(parent_args):
                explicit = parent_args[i + 1]
            elif token.startswith("--harness="):
                explicit = token.partition("=")[2]
        harness = self._core._harness_config().detect_harness(explicit, os.environ)
        try:
            return self._core._severity_text(path, harness=harness)
        except (self._core._AssetsReadError, self._core._AssetsChoiceError,
                self._core._harness_config().ProviderConfigurationError):
            return "\n".join(f"{k}: {v}" for k, v in self._core.SEVERITY_SCALE.items())

    def print_help(self, file=None):
        if not self._validating_example:
            super().print_help(file)
            command = getattr(self, "_command", None)
            if command in ("log", "failure", "retro-check") and "--full" in self._input_args:
                if command == "log":
                    print("\nrevert: --event revert --ref ITEM [--pr-head SHA] [--revert-sha SHA] [--note TEXT]",
                          file=file)
                print("\n" + self._severity_guidance(), file=file)

    def exit(self, status=0, message=None):
        if self._validating_example:
            raise argparse.ArgumentError(None, message or "example exits during parsing")
        super().exit(status, message)

    def error(self, message):
        if self._validating_example:
            raise argparse.ArgumentError(None, message)
        if "the following arguments are required:" in message:
            unknown = []
            for token in self._input_args:
                if token == "--":
                    break
                flag = token.partition("=")[0]
                if flag.startswith("--") and flag not in self._option_string_actions and not self._get_option_tuples(flag):
                    unknown.append(token)
            if unknown:
                message += "\nunrecognized arguments: " + " ".join(unknown) + self._flag_hints(unknown)
        if getattr(self, "_command", None) in ("pause", "resume"):
            message += "\naction: " + self._command_example([self._command, "--help"])
        super().error(message)

    def _flag_hints(self, tokens):
        hints = []
        for token in tokens:
            flag = token.partition("=")[0]
            if not flag.startswith("--") or flag == "--":
                continue
            if getattr(self, "_command", None) == "select" and flag == "--tier":
                hints.append("use --complexity/--risk to specify the selection tier")
                continue
            visible = [option for option, action in self._option_string_actions.items()
                       if action.help != argparse.SUPPRESS]
            matches = get_close_matches(flag, visible, n=1, cutoff=0.8)
            if matches:
                hints.append(f"unknown flag {flag!r}; did you mean {matches[0]!r}?")
            else:
                command = [self._command] if hasattr(self, "_command") else []
                hints.append(f"see {self._command_example([*command, '--help'])} for supported flags")
        return "".join("\n" + hint for hint in dict.fromkeys(hints))


def _unique_close_choice(value, choices):
    matches = get_close_matches(value, choices, n=2)
    if len(matches) == 2:
        first, second = (SequenceMatcher(None, option, value).ratio() for option in matches)
        if first == second:
            return None
    return matches[0] if matches else None


def _parse_example(core, args):
    parser = build_parser(core, lazy=True)
    parser._validating_example = True
    try:
        parsed, extras = parser.parse_known_args(args)
    except (argparse.ArgumentError, _EmptyPathOption):
        return None, ()
    return (None if extras else parsed), parser._input_args


class _LazyCommands(argparse._SubParsersAction):
    def __call__(self, parser, namespace, values, option_string=None):
        command = values[0]
        if self.choices[command] is None:
            del self.choices[command]
            _build_command(parser, self, command, parser._core)
        subparser = self.choices[command]
        if "--ref" in subparser._option_string_actions:
            safe = self._safe_ref_args(subparser, values[1:])
            if safe != values[1:]:
                # Corrections can quote the original argv from either parser.
                parser._input_args[len(parser._input_args) - len(safe):] = safe
                values = [command, *safe]
                if not subparser._validating_example:
                    print("advisory: removed URL credentials or forge query/fragment from --ref", file=sys.stderr)
        super().__call__(parser, namespace, values, option_string)

    @staticmethod
    def _safe_ref_args(parser, args):
        refs = parser._core._refs
        clean = refs.strip_ref_list_credentials if parser._command == "item" else refs.strip_url_credentials
        for index, token in enumerate(args):
            if token == "--":
                break
            flag, equals, value = token.partition("=")
            if not flag.startswith("--r"):
                continue
            if flag != "--ref":
                if flag in parser._option_string_actions:
                    continue
                matches = parser._get_option_tuples(flag)
                if not (any(match[1] == "--ref" for match in matches)
                        or not matches and flag.startswith("--ref")):
                    continue
            if not equals:
                index += 1
                if index == len(args) or args[index].startswith("-"):
                    continue
                value = args[index]
            try:
                safe = clean(value)
            except ValueError:
                parser.error("invalid --ref URL; supply a valid URL without credentials")
            if safe != value:
                args[index] = f"{flag}={safe}" if equals else safe
        return args


def build_parser(core=None, *, lazy=False, prog=None):
    ap = _ArgumentParser(
        description=CLI_DESCRIPTION,
        prog=prog,
        formatter_class=_ArgumentHelp,
    )
    ap._invocation = prog or sys.argv[0]
    ap._core = core
    ap.add_argument("--harness", dest="current_harness", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<command>", action=_LazyCommands)
    if lazy:
        sub.choices.update(dict.fromkeys(EXAMPLES))
    else:
        for command in EXAMPLES:
            _build_command(ap, sub, command, core)
    ap._command_parsers = sub.choices
    return ap


def _build_command(ap, sub, n, core):
    options = core._sibling_module("orch_cli_options")
    usage = (
        f"orch.py log [options] [--event {'|'.join(core.LOG_EVENTS)}] [--handback] [--failure-stage dispatch|delegate] [--category SLUG --severity P0-P3 --note TEXT [--issue REF | --unlinked]] [--phase start [--if-due [--closed-issue REF]] | --claim ID [--defer-rows N,...]] [--ui] [--surface {'|'.join(core.VALID_SURFACES)}] [--surface-rule RULE] [--service-tier {'|'.join(core.SERVICE_TIERS)}] [--repo NAME] [--repo-dir DIR] [--assets F] [--catalog F] [--ledger F] [--now ISO] [--full]"
        if n == "log"
        else "orch.py history [options] [--ledger FILE]"
        if n == "history"
        else "orch.py launch <spec> [options]"
        if n == "launch"
        else "orch.py defer [options] [--assets F] [--catalog F] [--now ISO]"
        if n == "defer"
        else "orch.py exhaust [options] [--assets F] [--catalog F] [--now ISO]"
        if n == "exhaust"
        else "orch.py item <plan> <id-or-title> [options] | item lifecycle <plan> (--event-file JSON | --snapshot JSON) | item sync <plan> [--receipt] [--apply] | item ready <plan> | item handoff <plan>"
        if n == "item"
        else "orch.py plan-check <plan.md> [options]"
        if n == "plan-check"
        else "orch.py review-round [options] [--assets FILE]"
        if n == "review-round"
        else f"orch.py {n} [options] [--repo-dir DIR]"
        if n in ("select", "dispatch-check")
        else f"orch.py {n} [options]"
    )
    if n in ("log", "failure", "retro-check"):
        usage += " (scale: --full --help)"
    p = sub.add_parser(
        n,
        usage=usage,  # the options below list everything; a wrapped usage block would repeat them
        formatter_class=_RetroHelp if n == "retro-check" else _CompactHelp if n in ("exhaust", "followups", "history", "review-round", "select", "dispatch-check", "land-check") else _ArgumentHelp,
        epilog="example: python3 scripts/orch.py " + EXAMPLES[n],
    )
    p._parent_parser = ap
    p._core = core
    p._command = n
    p._validating_example = ap._validating_example
    if n == "runtime-evidence":
        p.add_argument("--kind", choices=("compiler-gap", "upgrade-failed", "upgrade-success", "target-missing", "native-build", "slice-missed", "slice-success", "primary-outage", "npm-need"))
        p.add_argument("--event-id")
        p.add_argument("--version")
        p.add_argument("--target")
        p.add_argument("--evidence")
        p.add_argument("--since")
        p.add_argument("--seconds", type=float)
        p.add_argument("--ledger")
    if n == "worktrees":
        p.add_argument("--repo", metavar="DIR")
        p.add_argument("--retire", action="store_true")
        p.add_argument("--branch")
        p.add_argument("--adapter", choices=("github",))
    if n == "hook":
        p.add_argument("operation", choices=("probe",))
        return
    p.add_argument(
        "--full",
        action="store_true",
        help=argparse.SUPPRESS if n in ("log", "item", "review-round") else "print every detail line and remove the list caps",
    )
    if n not in ("policy", "classify", "plan-check", "export-sessions"):
        p.add_argument("--assets", help=argparse.SUPPRESS if n in ("log", "defer", "exhaust", "item", "review-round") else None)
        p.add_argument("--now", help=argparse.SUPPRESS if n in ("log", "defer", "exhaust", "review-round", "select", "item", "scope", "usage", "retro-check") else None)
    elif n in ("policy", "classify", "export-sessions"):
        p.add_argument("--assets")
    if n not in ("log", "surface", "classify", "plan-check", "export-sessions", "ledger-check", "retro-check", "backlog", "tick", "snapshot", "board", "item", "decide", "plan", "prod-check", "report"):
        p.add_argument("--catalog", help=argparse.SUPPRESS if n in ("defer", "exhaust", "review-round") else None)
    options._check_and_probe_options(core, n, p)
    options._selection_options(core, n, p)
    options._launch_and_defer_options(core, n, p)
    options._followup_and_log_options(core, n, p)
    options._usage_and_history_options(core, n, p)
    options._escalation_and_landing_options(core, n, p)
    options._failure_and_item_options(core, n, p)
    options._plan_and_snapshot_options(core, n, p)
    options._review_command_options(core, n, p)
    options._ledger_and_policy_options(core, n, p)
    options._exhaust_and_status_options(core, n, p)
    if n in ("board", "item"):
        structured = core._sibling_module("orch_json")
        p.add_argument("--fields", type=structured.parse_fields, metavar="KEY[,KEY...]",
                       help="project the selected JSON data fields" if n == "board" else argparse.SUPPRESS)
        p.add_argument("--limit", type=structured.parse_limit, metavar="BYTES",
                       help=f"JSON byte budget (default: {structured.DEFAULT_LIMIT})" if n == "board" else argparse.SUPPRESS)
        if n == "board":
            p.add_argument("--cursor", type=structured.parse_cursor, help="resume with next_cursor from the previous board JSON page (plans are under data)")
            p.add_argument("--exceptions", action="store_true", help="show only plans with exceptions in JSON")
    p.add_argument("--idempotency-key", metavar="KEY", default=argparse.SUPPRESS,
                   help=argparse.SUPPRESS)  # Keep existing compact help output.
    p.add_checkout_alias()
    for act in p._actions:
        if act.option_strings and (act.metavar in ("DIR", "FILE", "PATH", "PATH_OR_HOST", "GLOB", ("HARNESS", "FILE"))
                                   or act.dest in ("assets", "catalog", "ledger", "lockfile")):
            act.type = _path_option_type(n, act.option_strings[0])
        if act.choices is not None and act.metavar is not None and act.help != argparse.SUPPRESS:
            choices = "choices: " + "|".join(map(str, act.choices))
            act.help = f"{act.help} ({choices})" if act.help else choices
        if act.option_strings and act.required:
            act.help = "(required) " + (act.help or "")


def _t3_discovered_providers(core, discovery):
    for entry in discovery.get("providers") or []:
        provider = core._map(entry)
        pid = provider.get("providerInstanceId") or provider.get("id")
        if isinstance(pid, str) and pid.strip():
            yield pid.strip(), provider


def _t3_child_capability(provider):
    supported = provider.get("canRunChildTask")
    if supported is False or provider.get("disabled") or provider.get("enabled") is False:
        return "unsupported"
    return "supported" if supported is True else "unknown"


def _t3_available_pairs(core, discovery):
    for pid, provider in _t3_discovered_providers(core, discovery):
        if _t3_child_capability(provider) == "supported":
            for entry in provider.get("models") or []:
                model = entry.get("id") if isinstance(entry, dict) else entry
                if isinstance(model, str) and model.strip():
                    yield f"{pid}:{model.strip()}"


def _expand_available(core, a):
    """`--available @path`: read pairs from a file (T3 `orchestrator_capabilities` JSON, or comma/newline-separated pairs
    with `#` comments) into `a.available` for every command. Returns the unreadable path, else None."""
    raw = getattr(a, "available", None)
    if not isinstance(raw, str) or not raw.startswith("@"):
        return None
    path = raw[1:].lstrip()
    if not path:
        return "@"
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError):
        return path or raw
    looks_json = text.lstrip()[:1] in ("{", "[")
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if looks_json and data is None:
        return f"{path} (not valid JSON)"
    if isinstance(data, dict) and isinstance(data.get("providers"), list):
        pairs = list(_t3_available_pairs(core, data))
        if not pairs:
            return f"{path} (capabilities JSON lists no provider that can run a child task)"
        a.available = ",".join(pairs)
        a.capabilities_discovery = True
        return None
    a.available = ",".join(x.strip() for ln in text.splitlines() for x in ln.partition("#")[0].split(",") if x.strip())
    return None
