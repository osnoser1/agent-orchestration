// Compile the supported Python re subset. Rewrite conditionals as explicit
// alternations at the call site and keep a reference case for each rewrite.
const word = "\\p{L}\\p{N}_";
const space = "\\p{White_Space}\\x1c-\\x1f";
const classes = new Map([
  ["w", word],
  ["d", "\\p{Nd}"],
  ["s", space],
]);

function escapePattern(escape: string, inClass: boolean): string {
  const members = classes.get(escape.toLowerCase());
  if (members !== undefined) {
    if (inClass && escape === escape.toUpperCase()) {
      throw new SyntaxError("Rewrite complemented Python escapes inside character classes");
    }
    return inClass ? members : `[${escape === escape.toUpperCase() ? "^" : ""}${members}]`;
  } else if (escape === "Z" || escape === "z") {
    if (inClass) throw new SyntaxError("End anchor inside character class");
    return "(?![\\s\\S])";
  } else if (escape === "A") {
    if (inClass) throw new SyntaxError("Start anchor inside character class");
    return "^";
  } else if (!inClass && (escape === "b" || escape === "B")) {
    const boundary = `(?:(?<=[${word}])(?![${word}])|(?<![${word}])(?=[${word}]))`;
    return escape === "b" ? boundary : `(?!${boundary})`;
  } else if (escape === "a") {
    return "\\x07";
  } else if (
    escape !== "" &&
    (!inClass || escape !== "-") &&
    " -/#&~,=:!%<>@;'\"".includes(escape)
  ) {
    return escape;
  } else {
    return `\\${escape}`;
  }
}

export function pythonRegex(source: string, flags = ""): RegExp {
  if (
    flags.split("").some((flag) => !"imsu".includes(flag)) ||
    new Set(flags).size !== flags.length
  ) {
    throw new SyntaxError("Expected only Python i, m, s or Unicode u flags");
  }
  let pattern = "";
  let inClass = false;
  let firstMember = -1;
  const special = (index: number, char: string | undefined) => {
    if (!inClass && source.startsWith("(?P<", index)) {
      return { pattern: "(?<", index: index + 3 };
    } else if (!inClass && source.startsWith("(?P=", index)) {
      const end = source.indexOf(")", index + 4);
      if (end < 0) throw new SyntaxError("Unclosed Python named backreference");
      return { pattern: `\\k<${source.slice(index + 4, end)}>`, index: end };
    } else if (!inClass && (source.startsWith("(?(", index) || source.startsWith("(?#", index))) {
      throw new SyntaxError("Rewrite unsupported Python regex construct before compiling");
    } else if (!inClass && char === "$") {
      return {
        pattern: flags.includes("m") ? "(?=\\n|(?![\\s\\S]))" : "(?=\\n?(?![\\s\\S]))",
        index,
      };
    } else if (!inClass && char === "^" && flags.includes("m")) {
      return { pattern: "(?:^|(?<=\\n))", index };
    } else if (!inClass && char === "." && !flags.includes("s")) {
      return { pattern: "[^\\n]", index };
    }
    return undefined;
  };
  for (let index = 0; index < source.length; index++) {
    const char = source[index];
    const result = char !== "\\" && !inClass ? special(index, char) : undefined;
    if (char === "\\") {
      pattern += escapePattern(source[++index] ?? "", inClass);
    } else if (result) {
      pattern += result.pattern;
      index = result.index;
    } else {
      if (char === "[" && !inClass) {
        inClass = true;
        firstMember = index + (source[index + 1] === "^" ? 2 : 1);
      } else if (char === "]" && inClass) {
        if (index === firstMember) {
          pattern += "\\]";
          continue;
        }
        inClass = false;
      }
      pattern += char;
    }
  }
  return new RegExp(pattern, flags.replaceAll("m", "").replaceAll("u", "") + "u");
}
