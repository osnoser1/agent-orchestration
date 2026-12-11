"""Command-line grammar and actionable parser diagnostics."""

import argparse, json, sys
import os
from difflib import SequenceMatcher, get_close_matches
from pathlib import Path
import shlex
import stat


EXAMPLES = {  # one example per subcommand, shown at the end of `<command> --help`
    "severity": "severity",
    "check": "check --available claude:claude-opus-5-5",
    "probe": "probe --available claude:claude-opus-5-5",
    "surface": "surface --phases 3 --children 4",
    "classify": "classify --size 2 --uncertainty 1 --deps 2 --consequences 1 --verification 1 --coordination 2",
    "select": "select --complexity standard --risk low --available claude:claude-opus-5-5,codex:gpt-6-2-sol",
    "dispatch-check": "dispatch-check --harness t3 --ref PR-42 --expected codex:gpt-6.2-sol@high --observed result.json",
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
    "item": 'item queue.md "Check dependency" --state pending --repo-dir .',
    "plan": 'plan close queue --note "Batch complete"',
    "plan-check": "plan-check ~/.config/agent-orchestration/plans/queue.md",
    "ledger-check": "ledger-check --repo my-app",
    "retro-check": "retro-check --repo my-app",
    "snapshot": "snapshot --from t3 page-1.json page-2.json --out snapshot.json",
    "tick": "tick --from t3 page-1.json page-2.json --mine owner-thread",
    "rebalance": "rebalance queue.threads.json --available pool-1:claude-sonnet-5-5,pool-2:claude-sonnet-5-5",
    "review-round": 'review-round --ref PR-42 --run-id review-1 --base "$base" --head "$head" --evidence unit:passed --result clean',
    "prod-check": "prod-check --target deploy/live/app --landed",
    "report": "report --event resource-42 --kind resource-release --conversation-language es",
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


def _command_example(args):
    return shlex.join(["python3", sys.argv[0], *args])


class _ArgumentHelp(argparse.RawDescriptionHelpFormatter):
    def __init__(self, prog):
        super().__init__(prog, max_help_position=50, width=154)

    def _split_lines(self, text, width):
        if "choices: " in text:
            import textwrap
            return textwrap.wrap(text, width, break_long_words=False, break_on_hyphens=False)
        return super()._split_lines(text, width)


class _ReviewRoundHelp(_ArgumentHelp):
    def format_help(self):
        return super().format_help().replace("\n\nexample:", "\nexample:", 1)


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
        directory = getattr(parsed, "repo", None)
        if parsed.cmd == "review-round" and directory is not None:
            # Only the legacy spelling is ambiguous; explicit names remain names.
            selectors = [token.partition("=")[0] for token in self._input_args
                         if token.partition("=")[0] in ("--repo", "--repo-name")]
            if selectors and selectors[-1] == "--repo" and os.path.isdir(os.path.expanduser(directory)):
                corrected = []
                tokens = iter(self._input_args)
                for token in tokens:
                    flag, equals, value = token.partition("=")
                    if flag == "--repo":
                        corrected.extend(("--repo-dir", value if equals else next(tokens)))
                    elif flag == "--repo-dir":
                        if not equals:
                            next(tokens)
                    else:
                        corrected.append(token)
                parent = self._parent_parser._input_args
                command = [*parent[:len(parent) - len(self._input_args)], *corrected]
                self.error(f"{directory!r} is an existing path; --repo names a repository. "
                           "Use --repo-name for a name and --repo-dir for a checkout.\n"
                           "action: " + _command_example(command))
        if not self._has_checkout_alias or directory is None:
            return
        for_landing = parsed.cmd == "land-check"
        if normalized := _checkout_directory(directory, for_landing=for_landing):
            parsed.repo = normalized
            parsed._repo_spelling = directory
            return
        replacement = ["--repo-dir", "." if for_landing else "<checkout>"]
        if (for_landing and getattr(parsed, "repo_name", None) is None
                and directory.replace("-", "").replace("_", "").replace(".", "").isalnum()
                and any(token == "--repo" or token.startswith("--repo=") for token in self._input_args)):
            replacement = ["--repo-name", directory, *replacement]
        corrected = []
        tokens = iter(self._input_args)
        for token in tokens:
            if token == "--":
                corrected.extend((token, *tokens))
                break
            flag, equals, _ = token.partition("=")
            action = self._option_string_actions.get(flag)
            if action is None and flag.startswith("--"):
                matches = self._get_option_tuples(flag)
                if len(matches) == 1:
                    action = matches[0][0]
            if action is not None and action.dest == "repo":
                if not equals:
                    next(tokens)
                corrected.extend(replacement)
                replacement = []
            else:
                corrected.append(token)
        parent_args = self._parent_parser._input_args
        command = [*parent_args[:len(parent_args) - len(self._input_args)], *corrected]
        message = f"{directory!r} is not a directory; replace <checkout> with an existing directory"
        if for_landing:
            message = f"{directory!r} is not a usable landing checkout path; replace <checkout> with an existing directory using its direct path"
        if hasattr(parsed, "repo_name") and parsed.repo_name is None:
            message += "\nUse --repo-name NAME separately only when you need to specify the checkout's repository identity."
        if for_landing:
            message = (f"{directory!r} is not a usable landing checkout; use --repo-dir for the checkout "
                       "and --repo-name for its repository name. The command uses the current directory.")
            self.error(message + "\naction: " + _command_example(command))
        self.error(message + "\ncorrected example: " + _command_example(command))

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
            if corrected is not None and _valid_example(self._core, corrected):
                message += "\ncorrected example: " + _command_example(corrected)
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
                self._command_parsers[parsed.cmd]._normalize_checkout(parsed)
            return parsed
        command = getattr(parsed, "cmd", None)
        message = "unrecognized arguments: " + " ".join(extras)
        if command == "item" and parsed.item == "add" and len(extras) == 1 and not extras[0].startswith("-"):
            corrected = self._item_add_example(parsed, extras[0])
            if corrected is not None:
                message += "\ncorrected example: " + _command_example(corrected)
        elif command:
            message += self._command_parsers[command]._flag_hints(extras)
        else:
            message += self._flag_hints(extras)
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
            candidate = _parse_example(self._core, corrected)
            if candidate is not None and vars(candidate) == expected:
                return corrected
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
            if getattr(self, "_command", None) in ("log", "failure", "retro-check") and "--full" in self._input_args:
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
                hints.append(f"see {_command_example([*command, '--help'])} for supported flags")
        return "".join("\n" + hint for hint in dict.fromkeys(hints))


def _unique_close_choice(value, choices):
    matches = get_close_matches(value, choices, n=2)
    if len(matches) == 2:
        first, second = (SequenceMatcher(None, option, value).ratio() for option in matches)
        if first == second:
            return None
    return matches[0] if matches else None


def _valid_example(core, args):
    return _parse_example(core, args) is not None


def _parse_example(core, args):
    parser = build_parser(core)
    for candidate in (parser, *parser._command_parsers.values()):
        candidate._validating_example = True
    try:
        parsed, extras = parser.parse_known_args(args)
    except (argparse.ArgumentError, _EmptyPathOption):
        return None
    return None if extras else parsed


def build_parser(core):
    options = core._sibling_module("orch_cli_options")
    ap = _ArgumentParser(
        description=core._CLI_DESCRIPTION,
        formatter_class=_ArgumentHelp,
    )
    ap._core = core
    ap.add_argument("--harness", dest="current_harness", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<command>")  # the docstring lists the commands
    ap._command_parsers = sub.choices
    for n in EXAMPLES:
        usage = (
            f"orch.py log [options] [--event {'|'.join(core.LOG_EVENTS)}] [--handback] [--category SLUG --severity P0-P3 --note TEXT] [--phase start [--if-due [--closed-issue REF]] | --claim ID [--defer-rows N,...]] [--ui] [--surface {'|'.join(core.VALID_SURFACES)}] [--surface-rule RULE] [--service-tier {'|'.join(core.SERVICE_TIERS)}] [--repo NAME] [--repo-dir DIR] [--assets F] [--catalog F] [--ledger F] [--now ISO] [--full]"
            if n == "log"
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
            else f"orch.py {n} [options]"
        )
        if n in ("log", "failure", "retro-check"):
            usage += " (scale: --full --help)"
        p = sub.add_parser(
            n,
            usage=usage,  # the options below list everything; a wrapped usage block would repeat them
            formatter_class=_ReviewRoundHelp if n == "review-round" else _ArgumentHelp,
            epilog="example: python3 scripts/orch.py " + EXAMPLES[n],
        )
        p._parent_parser = ap
        p._core = core
        p._command = n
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
        if n not in ("log", "surface", "classify", "plan-check", "export-sessions", "ledger-check", "retro-check", "tick", "snapshot", "board", "item", "decide", "plan", "prod-check", "report"):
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
    return ap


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
