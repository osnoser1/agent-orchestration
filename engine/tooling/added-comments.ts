import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";

const directives =
  /^(?:#!|(?:\/\/|\/\*)\s*(?:eslint\b|oxlint\b|prettier\b|@ts-(?:ignore|expect-error|check|nocheck)\b|@?ts-check\b|istanbul\b|c8\b|v8\b|coverage\b|SPDX-License-Identifier\s*:|copyright\b|license\b))/iu;

export function comments(source: string): string[] {
  const found: string[] = [];
  let i = 0;
  let regexAllowed = true;
  const skipQuoted = (quote: string) => {
    i++;
    while (i < source.length) {
      const char = source[i++];
      if (char === "\\") i++;
      else if (char === quote) break;
    }
  };
  const skipComment = (next: string) => {
    const start = i;
    const end = source.indexOf(next === "/" ? "\n" : "*/", i + 2);
    i = end < 0 ? source.length : end + (next === "*" ? 2 : 0);
    const value = source.slice(start, i).replaceAll(/\s+/gu, " ").trim();
    const licenseBlock =
      next === "*" &&
      /^\/\*+!?\s*\*?\s*(?:copyright\b|SPDX-License-Identifier\s*:|licen[cs]e\b)/iu.test(value);
    if (!licenseBlock && !directives.test(value)) found.push(value);
    return;
  };
  const skipTemplate = () => {
    i++;
    while (i < source.length) {
      if (source[i] === "\\") {
        i += 2;
        continue;
      }
      if (source[i] === "`") {
        i++;
        break;
      }
      if (source[i] === "$" && source[i + 1] === "{") {
        i += 2;
        regexAllowed = true;
        scan(true);
      } else i++;
    }
    regexAllowed = false;
    return;
  };
  const skipRegex = () => {
    i++;
    let inClass = false;
    while (i < source.length) {
      const part = source[i++];
      if (part === "\\") i++;
      else if (part === "[") inClass = true;
      else if (part === "]") inClass = false;
      else if (part === "/" && !inClass) break;
      else if (part === "\n") break;
    }
    while (/[a-z]/iu.test(source[i] ?? "")) i++;
    regexAllowed = false;
    return;
  };
  const readWord = () => {
    const start = i++;
    while (/[\w$]/u.test(source[i] ?? "")) i++;
    const lastWord = source.slice(start, i);
    regexAllowed =
      /^(?:return|throw|case|delete|void|typeof|instanceof|in|of|yield|await|new)$/u.test(lastWord);
    return lastWord;
  };
  const scan = (templateExpression = false) => {
    let braces = 0;
    let lastWord = "";
    const parentheses: boolean[] = [];
    const punctuation = (char: string) => {
      i++;
      if (char === "(") parentheses.push(/^(?:if|while|for|with|switch|catch)$/u.test(lastWord));
      if (char === ")") {
        regexAllowed = parentheses.pop() ?? false;
        lastWord = "";
        return false;
      }
      lastWord = "";
      if (char === "{") braces++;
      if (char === "}") {
        if (templateExpression && braces === 0) return true;
        braces--;
      }
      regexAllowed = !/[\])}]/u.test(char);
      return false;
    };
    while (i < source.length) {
      const char = source[i] ?? "";
      const next = source[i + 1] ?? "";
      if (/\s/u.test(char)) {
        i++;
        continue;
      }
      if (i === 0 && char === "#" && next === "!") {
        i = source.indexOf("\n", i);
        if (i < 0) i = source.length;
        continue;
      }
      if (char === "/" && (next === "/" || next === "*")) {
        skipComment(next);
        continue;
      }
      if (char === '"' || char === "'") {
        skipQuoted(char);
        regexAllowed = false;
        continue;
      }
      if (char === "`") {
        skipTemplate();
        continue;
      }
      if (char === "/" && regexAllowed) {
        skipRegex();
        continue;
      }
      if (/[\w$]/u.test(char)) {
        lastWord = readWord();
        continue;
      }
      if (punctuation(char)) return;
    }
  };
  scan();
  return found;
}

export function addedComments(base: string, head: string): string[] {
  const counts = new Map<string, number>();
  for (const comment of comments(base)) counts.set(comment, (counts.get(comment) ?? 0) + 1);
  return comments(head).filter((comment) => {
    const count = counts.get(comment) ?? 0;
    if (count === 0) return true;
    counts.set(comment, count - 1);
    return false;
  });
}

function git(root: string, ...args: string[]) {
  return execFileSync("git", args, {
    cwd: root,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
}

function authorized(root: string, path: string) {
  try {
    const value: unknown = JSON.parse(
      readFileSync(join(root, "tools/added-comments", path + ".json"), "utf8"),
    );
    return (
      typeof value === "object" &&
      value !== null &&
      "path" in value &&
      value.path === path &&
      "request" in value &&
      typeof value.request === "string" &&
      value.request.trim().length > 0
    );
  } catch {
    return false;
  }
}

export function check(root: string, base: string): string[] {
  const warnings: string[] = [];
  const mergeBase = git(root, "merge-base", base, "HEAD").trim();
  const rows = git(root, "diff", "--name-status", "--find-renames", "-z", mergeBase).split("\0");
  const changed = new Set<string>();
  const previous = new Map<string, string>();
  for (let i = 0; i < rows.length;) {
    const status = rows[i++] ?? "";
    if (!status) continue;
    let path = rows[i++] ?? "";
    if (status.startsWith("R") || status.startsWith("C")) {
      const oldPath = path;
      path = rows[i++] ?? "";
      previous.set(path, oldPath);
    }
    changed.add(path);
  }
  for (const path of git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"))
    changed.add(path);
  for (const path of [...changed].sort()) {
    if (
      !/^engine\/.*\.(?:ts|tsx|mts|cts)$/u.test(path) ||
      !existsSync(join(root, path)) ||
      authorized(root, path)
    )
      continue;
    const oldPath = previous.get(path) ?? path;
    const existsAtBase = git(root, "ls-tree", "-z", mergeBase, "--", oldPath).length > 0;
    const old = existsAtBase ? git(root, "show", `${mergeBase}:${oldPath}`) : "";
    const added = addedComments(old, readFileSync(join(root, path), "utf8"));
    if (added.length)
      warnings.push(
        `added-comments: ${path}: ${added.length} new comment(s); remove them or add tools/added-comments/${path}.json with path and request, then rerun pnpm -C engine comments -- ${base}`,
      );
  }
  return warnings;
}

if (import.meta.main) {
  const base = process.argv.slice(2).find((arg) => arg !== "--") ?? "origin/main";
  try {
    for (const warning of check(resolve(import.meta.dirname, "../.."), base)) console.warn(warning);
  } catch (error) {
    console.warn(
      `added-comments: comparison failed (${String(error)}); fetch ${base} and rerun pnpm -C engine comments -- ${base}`,
    );
  }
}
