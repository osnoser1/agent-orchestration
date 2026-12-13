import { definePlugin, defineRule, type ESTree } from "@oxlint/plugins";

const message =
  "Use pythonRegex from src/parity/regex.ts for Python-compatible regular expressions.";

export default definePlugin({
  meta: { name: "parity" },
  rules: {
    "no-raw-regex": defineRule({
      create(context) {
        function checkConstructor(node: ESTree.NewExpression | ESTree.CallExpression) {
          if (node.callee.type === "Identifier" && node.callee.name === "RegExp") {
            context.report({ node, message });
          }
        }
        return {
          Literal(node) {
            if ("regex" in node) context.report({ node, message });
          },
          NewExpression: checkConstructor,
          CallExpression: checkConstructor,
        };
      },
    }),
  },
});
