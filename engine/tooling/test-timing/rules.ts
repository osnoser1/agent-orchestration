import { definePlugin, defineRule, type Context, type ESTree, type Visitor } from "@oxlint/plugins";

function threshold(key: string, fallback: number) {
  if (process.env[key] === undefined) return fallback;
  const value = Number(process.env[key]);
  if (Number.isFinite(value) && value > 0) return value;
  console.warn(`test-timing: Set ${key} to a positive number of milliseconds; using ${fallback}.`);
  return fallback;
}
const shortTimeout = threshold("AO_TEST_MIN_TIMEOUT_MS", 5000);
const longSleep = threshold("AO_TEST_MAX_FIXED_SLEEP_MS", 1000);
const name = (node: ESTree.Node | undefined): string =>
  node?.type === "Identifier"
    ? node.name
    : node?.type === "Literal" && typeof node.value === "string"
      ? node.value
      : "";
const member = (node: ESTree.Node | undefined, property: string) =>
  node?.type === "MemberExpression" && name(node.property) === property;
const duration = (node: ESTree.Node | undefined): number | undefined =>
  node?.type === "Literal" && typeof node.value === "number" ? node.value : undefined;
const report = (context: Context, node: ESTree.Node, text: string) =>
  context.report({ node, message: text });
const isTest = (filename: string) => /\.test\.[cm]?[jt]s$/u.test(filename);
const isProcess = (filename: string) => /\.process\.test\.[cm]?[jt]s$/u.test(filename);
const contains = (node: unknown, predicate: (node: ESTree.Node) => boolean): boolean => {
  if (node === null || typeof node !== "object") return false;
  if ("type" in node && typeof node.type === "string" && predicate(node as ESTree.Node))
    return true;
  return Object.entries(node).some(
    ([key, value]) =>
      key !== "parent" &&
      (Array.isArray(value)
        ? value.some((part) => contains(part, predicate))
        : contains(value, predicate)),
  );
};
const called = (node: ESTree.Node | undefined, names: string[]) =>
  node?.type === "CallExpression" &&
  (names.includes(name(node.callee)) ||
    (node.callee.type === "MemberExpression" && names.includes(name(node.callee.property))));
const rule = (create: (context: Context) => Visitor) => defineRule({ create });
const importedNames = (
  node: ESTree.ImportDeclaration,
  modules: string[],
  names: string[],
  target: Set<string>,
) => {
  if (!modules.includes(node.source.value)) return;
  for (const specifier of node.specifiers)
    if (specifier.type === "ImportSpecifier" && names.includes(name(specifier.imported)))
      target.add(specifier.local.name);
};
const isTestCall = (
  callee: ESTree.Expression | ESTree.Super,
  bindings: Set<string>,
  contexts: string[],
) =>
  bindings.has(name(callee)) ||
  (callee.type === "MemberExpression" &&
    (bindings.has(name(callee.object)) ||
      (contexts.includes(name(callee.object)) && name(callee.property) === "test")));
const timerModules = ["node:timers", "timers", "node:timers/promises", "timers/promises"];
export default definePlugin({
  meta: { name: "test-timing" },
  rules: {
    "no-real-time-sleeps": rule((context) => {
      const names = ["setTimeout", "setInterval"];
      const aliases = new Set(names);
      return {
        ImportDeclaration(node) {
          importedNames(node, timerModules, names, aliases);
        },
        CallExpression(node) {
          if (
            isTest(context.filename) &&
            !isProcess(context.filename) &&
            called(node, [...aliases])
          )
            report(
              context,
              node,
              "Replace the real timer with a fake timer or move the process test to *.process.test.ts.",
            );
        },
      };
    }),
    "no-wall-clock-assertions": rule((context) => {
      const assertionObjects = new Set(["assert"]);
      const assertionFunctions = new Set(["assert"]);
      return {
        ImportDeclaration(node) {
          if (
            !["assert", "node:assert", "assert/strict", "node:assert/strict"].includes(
              node.source.value,
            )
          )
            return;
          for (const specifier of node.specifiers) {
            if (specifier.type === "ImportSpecifier") assertionFunctions.add(specifier.local.name);
            else assertionObjects.add(specifier.local.name);
          }
        },
        CallExpression(node) {
          if (!isTest(context.filename) || isProcess(context.filename)) return;
          const assertion =
            assertionFunctions.has(name(node.callee)) ||
            (node.callee.type === "MemberExpression" &&
              assertionObjects.has(name(node.callee.object)));
          if (
            assertion &&
            contains(
              node.arguments,
              (part) =>
                part.type === "CallExpression" &&
                (member(part.callee, "now") || member(part.callee, "getTime")),
            )
          )
            report(context, node, "Assert against a controlled clock instead of wall-clock time.");
        },
      };
    }),
    "no-file-handoff-by-existence": rule((context) => {
      let loops = 0;
      const names = ["existsSync", "access", "accessSync"];
      const aliases = new Set(names);
      const enter = () => {
        loops++;
      };
      const leave = () => {
        loops--;
      };
      return {
        ImportDeclaration(node) {
          importedNames(node, ["fs", "node:fs", "fs/promises", "node:fs/promises"], names, aliases);
        },
        WhileStatement: enter,
        "WhileStatement:exit": leave,
        ForStatement: enter,
        "ForStatement:exit": leave,
        DoWhileStatement: enter,
        "DoWhileStatement:exit": leave,
        CallExpression(node) {
          if (
            loops &&
            isTest(context.filename) &&
            !isProcess(context.filename) &&
            called(node, [...aliases])
          )
            report(
              context,
              node,
              "Use an explicit completion signal instead of polling file existence.",
            );
        },
      };
    }),
    "no-fixed-listen-ports": rule((context) => ({
      CallExpression(node) {
        if (
          !isTest(context.filename) ||
          isProcess(context.filename) ||
          !member(node.callee, "listen")
        )
          return;
        const first = node.arguments[0];
        const port =
          first?.type === "ObjectExpression"
            ? first.properties.find((p) => p.type === "Property" && name(p.key) === "port")
            : first;
        const portValue = port?.type === "Property" ? port.value : port;
        if ((duration(portValue) ?? 0) > 0)
          report(context, node, "Listen on port 0 and read the assigned port.");
      },
    })),
    "no-unit-child-processes": rule((context) => ({
      ImportDeclaration(node) {
        if (
          isTest(context.filename) &&
          !isProcess(context.filename) &&
          ["child_process", "node:child_process"].includes(node.source.value)
        )
          report(context, node, "Move the test to a *.process.test.ts file.");
      },
      CallExpression(node) {
        if (
          isTest(context.filename) &&
          !isProcess(context.filename) &&
          ["require", "import"].includes(name(node.callee)) &&
          node.arguments[0]?.type === "Literal" &&
          typeof node.arguments[0].value === "string" &&
          ["child_process", "node:child_process"].includes(node.arguments[0].value)
        )
          report(context, node, "Move the test to a *.process.test.ts file.");
      },
      ImportExpression(node) {
        if (
          isTest(context.filename) &&
          !isProcess(context.filename) &&
          node.source.type === "Literal" &&
          typeof node.source.value === "string" &&
          ["child_process", "node:child_process"].includes(node.source.value)
        )
          report(context, node, "Move the test to a *.process.test.ts file.");
      },
    })),
    "no-short-runtime-timeouts": rule((context) => {
      const bindings = new Set(["test", "it", "describe"]);
      return {
        ImportDeclaration(node) {
          if (["node:test", "test"].includes(node.source.value))
            for (const specifier of node.specifiers) bindings.add(specifier.local.name);
        },
        CallExpression(node) {
          if (!isTest(context.filename)) return;
          if (!bindings.has(name(node.callee))) return;
          for (const arg of node.arguments) {
            if (arg.type !== "ObjectExpression") continue;
            for (const prop of arg.properties)
              if (
                prop.type === "Property" &&
                name(prop.key) === "timeout" &&
                (duration(prop.value) ?? 0) > 0 &&
                (duration(prop.value) ?? 0) < shortTimeout
              )
                report(
                  context,
                  prop,
                  `Set the runtime timeout to at least ${shortTimeout} ms or add a reviewed exemption fragment.`,
                );
          }
        },
      };
    }),
    "no-long-fixed-sleeps": rule((context) => {
      const names = ["setTimeout", "setInterval"];
      const aliases = new Set(names);
      return {
        ImportDeclaration(node) {
          importedNames(node, timerModules, names, aliases);
        },
        CallExpression(node) {
          if (!isTest(context.filename) || !called(node, [...aliases])) return;
          const delay = node.arguments.find((arg) => duration(arg) !== undefined);
          if ((duration(delay) ?? 0) >= longSleep)
            report(
              context,
              node,
              "Replace the fixed sleep with a completion signal or bounded backoff.",
            );
        },
      };
    }),
    "no-skipped-node-tests": rule((context) => {
      const bindings = new Set<string>();
      const callbacks = new WeakSet<object>();
      const contexts: string[] = [];
      const rememberCallbacks = (node: ESTree.CallExpression) => {
        for (const arg of node.arguments)
          if (
            (arg.type === "ArrowFunctionExpression" || arg.type === "FunctionExpression") &&
            arg.params[0]?.type === "Identifier"
          )
            callbacks.add(arg);
      };
      const checkOptions = (node: ESTree.CallExpression) => {
        for (const arg of node.arguments)
          if (arg.type === "ObjectExpression")
            for (const prop of arg.properties)
              if (
                prop.type === "Property" &&
                ["skip", "only", "todo"].includes(name(prop.key)) &&
                (prop.value.type !== "Literal" || prop.value.value !== false)
              )
                report(context, prop, "Enable the test or add a reviewed exemption fragment.");
      };
      return {
        ImportDeclaration(node) {
          if (["node:test", "test"].includes(node.source.value))
            for (const specifier of node.specifiers) bindings.add(specifier.local.name);
        },
        ":matches(ArrowFunctionExpression, FunctionExpression)"(node) {
          if (
            (node.type === "ArrowFunctionExpression" || node.type === "FunctionExpression") &&
            callbacks.has(node) &&
            node.params[0]?.type === "Identifier"
          )
            contexts.push(node.params[0].name);
        },
        ":matches(ArrowFunctionExpression, FunctionExpression):exit"(node) {
          if (callbacks.has(node)) contexts.pop();
        },
        CallExpression(node) {
          if (!isTest(context.filename) || bindings.size === 0) return;
          const callee = node.callee;
          const testCall = isTestCall(callee, bindings, contexts);
          if (testCall) rememberCallbacks(node);
          if (
            callee.type === "MemberExpression" &&
            ["skip", "only", "todo"].includes(name(callee.property)) &&
            (bindings.has(name(callee.object)) || contexts.includes(name(callee.object)))
          )
            report(context, node, "Enable the test or add a reviewed exemption fragment.");
          if (testCall) checkOptions(node);
        },
      };
    }),
  },
});
