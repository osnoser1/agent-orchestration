const message =
  "Use pythonRegex from src/parity/regex.ts for Python-compatible regular expressions.";

export default {
  meta: { name: "parity" },
  rules: {
    "no-raw-regex": {
      create(context) {
        function checkConstructor(node) {
          if (node.callee.type === "Identifier" && node.callee.name === "RegExp") {
            context.report({ node, message });
          }
        }
        return {
          Literal(node) {
            if (node.regex) context.report({ node, message });
          },
          NewExpression: checkConstructor,
          CallExpression: checkConstructor,
        };
      },
    },
  },
};
