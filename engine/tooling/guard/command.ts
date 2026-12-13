import { basename } from "node:path";

import { commands, type Command } from "./shell.ts";

type Verdict = "allow" | "process" | "poll";
type Loop = { kind: string; read: boolean; delay: boolean };
const optIn = "AO_GITHUB_POLL=user-requested";
const wrappers = new Set([
  "command",
  "builtin",
  "env",
  "sudo",
  "exec",
  "xargs",
  "nohup",
  "nice",
  "timeout",
]);

function executable(words: string[]) {
  let index = 0;
  while (index < words.length) {
    const name = basename(words[index] ?? "");
    if (
      /^[\w]+=/u.test(words[index] ?? "") ||
      ["if", "then", "elif", "else", "!", "{", "time"].includes(name)
    ) {
      index++;
      continue;
    }
    if (!wrappers.has(name)) break;
    index++;
    while (words[index]?.startsWith("-") === true) {
      const option = words[index++] ?? "";
      if (option === "--") break;
      if (name === "command" && /^-p*[vV]/u.test(option)) return { name: "", args: [] };
      if (name === "timeout") {
        if (["-s", "--signal", "-k", "--kill-after"].includes(option)) index++;
        continue;
      }
      if (
        ["-u", "-g", "-n", "-I", "-P", "-L", "-d"].includes(option) &&
        !(name === "sudo" && option === "-n")
      )
        index++;
    }
    if (name === "timeout") index++; // Duration
  }
  return { name: basename(words[index] ?? ""), args: words.slice(index + 1) };
}

function githubApi(args: string[]) {
  if (args.some((a) => /^\/?rate_limit\/?$/u.test(a))) return "other";
  const method = args.join(" ").match(/(?:^| )(?:-X ?|--method[= ])(\w+)/u)?.[1];
  if (method !== undefined && method !== "")
    return /^(GET|HEAD)$/iu.test(method) ? "read" : "other";
  if (args.includes("graphql")) return args.some((a) => /\bmutation\b/u.test(a)) ? "other" : "read";
  return args.some((a) => /^(?:-[fF]|--(?:raw-field|field|input)(?:=|$))/u.test(a))
    ? "other"
    : "read";
}

function github(args: string[]) {
  let i = 0;
  while (args[i]?.startsWith("-") === true)
    i += ["-R", "--repo", "--hostname"].includes(args[i] ?? "") ? 2 : 1;
  const [group, action, ...flags] = args.slice(i);
  if (
    (group === "run" && action === "watch") ||
    (group === "pr" && action === "checks" && flags.some((f) => /^--watch(?:=true)?$/u.test(f)))
  )
    return "watch";
  if (group === "api") return githubApi(args);
  return ["view", "list", "checks", "status", "diff"].includes(action ?? "") ||
    ["search", "status"].includes(group ?? "")
    ? "read"
    : "other";
}

function watchCommand(args: string[]) {
  let i = 0;
  while (args[i]?.startsWith("-") === true) {
    const option = args[i++];
    if (option === "-n" || option === "--interval") i++;
  }
  return args.slice(i).join(" ");
}

function longSleep(value: string) {
  const match = /^(\d+(?:\.\d+)?)([smhd]?)$/u.exec(value);
  const factor = match?.[2];
  return (
    Number(match?.[1]) *
      (factor === "d" ? 86400 : factor === "h" ? 3600 : factor === "m" ? 60 : 1) >=
    5
  );
}

function isProcess(
  name: string,
  args: string[],
  expanded: boolean,
  context: { pipeline: boolean; discovered: Set<string> },
) {
  if (["pkill", "killall"].includes(name) && !["--help", "--version"].includes(args[0] ?? ""))
    return true;
  if (name === "fuser" && args.some((a) => a === "--kill" || /^-[^-]*k/u.test(a))) return true;
  if (
    name !== "kill" ||
    args[0] === "-0" ||
    args[0] === "-l" ||
    ((args[0] === "-s" || args[0] === "-n") && args[1] === "0")
  )
    return false;
  return (
    context.pipeline ||
    expanded ||
    args.some((arg, i) => {
      if (arg === "0" || arg === "-1") return i !== 0 || args.length === 1 || arg === "0";
      const variable = /^\$\{?(\w+)/u.exec(arg)?.[1];
      return variable !== undefined && context.discovered.has(variable);
    })
  );
}

function prepare(words: string[], loops: Loop[], inherited: Loop[], allowed: boolean) {
  if (words[0] === "done" && loops.length > inherited.length) loops.pop();
  if (words[0] === "do") words.shift();
  if (["while", "until", "for"].includes(words[0] ?? "")) {
    const kind = words.shift() ?? "";
    const { name } = executable(words);
    loops.push({ kind: name === "read" ? "input" : kind, read: false, delay: false });
    if (kind === "for") words.length = 0;
  }
  if (
    words[0] === "export" &&
    words[1]?.startsWith("AO_GITHUB_POLL=") === true &&
    words.length === 2
  )
    return words[1] === optIn;
  if (words[0] === "unset" && words.includes("AO_GITHUB_POLL")) return false;
  return allowed;
}

export function guard(text: string, pollAllowed = false): Verdict {
  let verdict: Verdict = "allow";
  function scan(
    script: string,
    state: { allowed: boolean; inherited: Loop[]; depth: number; piped?: boolean },
  ): boolean {
    let { allowed } = state;
    const { inherited, depth, piped = false } = state;
    if (depth > 32) return false;
    const loops = [...inherited];
    const discovered = new Set<string>();

    let pipeline = piped;
    let discovery = false;
    function recurse(name: string, args: string[], body: string, initialSource: boolean) {
      let source = initialSource;
      if (name === "watch") {
        scan(watchCommand(args), {
          allowed,
          inherited: [...loops, { kind: "watch", read: false, delay: false }],
          depth: depth + 1,
        });
      } else if (name === "eval" || ["sh", "bash", "dash", "zsh", "ksh"].includes(name)) {
        const option = args.findIndex((a) => /^-[a-z]*c/iu.test(a));
        const inner =
          name === "eval" ? args.join(" ") : option < 0 ? body : (args[option + 1] ?? "");
        if (inner) {
          source =
            scan(inner, { allowed, inherited: loops, depth: depth + 1, piped: pipeline }) || source;
          discovery ||= source;
        }
      }
      return source;
    }
    function checkPolling(name: string, args: string[]) {
      if (allowed || verdict === "process") return;
      const operation = name === "gh" ? github(args) : "other";
      if (operation === "watch") verdict = "poll";
      for (const loop of loops) {
        loop.read ||= operation === "read";
        loop.delay ||= name === "sleep" && longSleep(args[0] ?? "");
        if (loop.read && loop.kind !== "input" && (loop.kind !== "for" || loop.delay))
          verdict = "poll";
      }
    }
    function visit({ words, nested, pipe, body }: Command) {
      allowed = prepare(words, loops, inherited, allowed);
      let expanded = false;
      for (const inner of nested)
        expanded = scan(inner, { allowed, inherited: loops, depth: depth + 1 }) || expanded;
      const { name, args } = executable(words);
      const assigned = /^([a-zA-Z_]\w*)=/u.exec(words[0] ?? "")?.[1];
      if (assigned !== undefined && assigned !== "" && !name) {
        if (expanded) discovered.add(assigned);
        else discovered.delete(assigned);
      }
      const found = ["pgrep", "ps", "lsof", "pidof", "fuser"].includes(name);
      discovery ||= found || expanded;
      if (isProcess(name, args, expanded, { pipeline, discovered })) {
        verdict = "process";
        return false;
      }
      const source = recurse(name, args, body, found || expanded);
      pipeline = pipe && (pipeline || source);
      checkPolling(name, args);
      return true;
    }
    for (const command of commands(script)) if (!visit(command)) return false;
    return discovery;
  }
  scan(text, { allowed: pollAllowed, inherited: [], depth: 0 });
  return verdict;
}
