import assert from "node:assert/strict";
import test from "node:test";

import { guard } from "./command.ts";
import { commands } from "./shell.ts";

void test("heredoc expansion and nested shell discovery retain guard decisions", () => {
  const unquoted = "cat <<EOF\n$(pgrep worker)\nEOF\nkill $pid";
  const quoted = "cat <<'EOF'\n$(pgrep worker)\nEOF\nkill $pid";
  assert.deepEqual([...commands(unquoted)][0]?.nested, ["pgrep worker"]);
  assert.deepEqual([...commands(quoted)][0]?.nested, []);
  assert.equal(guard("sh <<EOF\n$(pkill worker)\nEOF"), "process");
  assert.equal(guard("ids=$(pgrep worker); kill $ids"), "process");
  assert.equal(guard("for i in 1 2; do gh api repos/a/b; sleep 5; done"), "poll");
  assert.equal(guard("while read x; do gh api repos/a/b; done"), "allow");
});
