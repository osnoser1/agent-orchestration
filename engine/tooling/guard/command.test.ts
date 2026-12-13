import assert from "node:assert/strict";
import test from "node:test";

import fc from "fast-check";

import { guard } from "./command.ts";

const safe = [
  "git status --short && git diff --check",
  "git fetch origin && git worktree list",
  "git log -1 --format='%h %s'",
  "git commit -m 'block pkill and gh run watch'",
  "gh issue view 599",
  "gh pr view 42 --json state,checks",
  "gh run list --limit 5",
  "gh api rate_limit",
  "gh pr checks 42; sleep 30",
  "gh run view 32 --log-failed",
  "python3 tools/repo.py check --base origin/main",
  "python3 -m unittest discover -s tests",
  "pnpm -C engine test",
  "nice -n 19 node --test",
  "ps -eo pid,command | grep node",
  "pgrep -af node || true",
  "lsof -i :3000",
  "fuser -v 3000/tcp",
  "kill -0 1234",
  "watch -n 5 ps aux",
  "cat <<'DATA'\n$(pkill node)\nDATA",
  "watch gh api rate_limit",
  "kill -0 $(pgrep node)",
  "kill -l 0",
  "git diff 2>&1 | head -30",
  "cat <<'EOF'\nkillall node\nEOF\nkill $pid",
  "kill -TERM 1234",
  "kill -KILL $pid",
  'kill -- -"$pgid"',
  "kill -1 1234",
  "kill $(cat server.pid)",
  "ids=$(pgrep node); ids=$!; kill $ids",
  "gh pr checks --watch=false",
  "while read id; do gh run view $id; done",
  "while true; do gh api graphql -f query='mutation { x }'; done",
  "echo 'kill $(pgrep node)'",
  "rg 'killall|pkill' .",
  "printf '%s' 'while true; do gh api repos/a/b; done'",
  "echo ok # pkill node",
  "cat <<'EOF'\npkill node\ngh run watch\nEOF",
  'while IFS= read -r n; do gh pr view "$n"; done < prs',
  "while true; do gh api /rate_limit; sleep 60; done",
  "while true; do gh issue comment 1 -b hi; sleep 6; done",
  "while true; do gh api -X POST repos/a/b; sleep 6; done",
  "for n in 1 2; do gh run view $n; sleep 4; done",
  "for n in 1 2; do gh pr view $n; done; sleep 10",
  "while true; do sleep 30; done; gh pr view 42",
  "export AO_GITHUB_POLL=user-requested; gh run watch 12",
  "bash -lc 'kill -TERM $pid'",
  "echo $(pgrep node); kill $pid",
];
const processCases = [
  "pkill -f node",
  "killall node",
  "/usr/bin/pkill node",
  "sudo fuser -k 8080/tcp",
  "fuser -vk 8000/tcp",
  "fuser --kill file",
  "ids=$(pgrep node); kill $ids",
  'ids=$(lsof -ti :3000); kill -9 "${ids}"',
  "sh -c 'pgrep node' | xargs kill",
  "kill -1",
  "cat <<EOF\n$(pkill node)\nEOF",
  "cat <<<word\npkill node",
  "pkill>/dev/null worker",
  "sh <<'EOF'\npkill node\nEOF",
  "pgrep node | xargs -I{} sh -c 'kill {}'",
  "kill 0 2>&1",
  "kill -9 -- -1",
  "kill 0",
  "kill $(pgrep node)",
  'kill -TERM "$(lsof -ti :3000)"',
  "kill `ps -ef | awk '{print $2}'`",
  "ps aux | grep node | awk '{print $2}' | xargs -r kill -9",
  "pgrep node | xargs kill",
  "lsof -ti:9000 | xargs -n 1 /bin/kill",
  "sh -c 'pkill worker'",
  "bash -lc 'killall worker'",
  "eval 'kill $(pgrep node)'",
  "echo $(pkill node)",
  "cd engine && (env A=b pkill node)",
  "true || command killall node",
  "export AO_GITHUB_POLL=user-requested; pkill node",
];
const polls = [
  "gh run watch 1",
  "watch -n 30 'gh pr view 42'",
  "watch gh run list",
  "gh pr checks 42 --watch",
  "gh -R org/repo pr checks --watch --fail-fast",
  "while true; do gh run view 1; sleep 30; done",
  "until gh pr view 1; do sleep 120; done",
  "while [ $(gh pr view 1 --json state) = OPEN ]; do sleep 5; done",
  "for i in {1..10}; do gh api repos/a/b; sleep 5; done",
  "for i in 1 2; do sleep 1m; gh pr checks; done",
  "bash -c 'while :; do gh run list; done'",
  "eval 'gh run watch'",
  "export AO_GITHUB_POLL=user-requested; unset AO_GITHUB_POLL; gh run watch",
  "echo 'export AO_GITHUB_POLL=user-requested'; gh run watch",
  "until gh api -X GET repos/a/b; do sleep 10; done",
];
for (const [expected, commands] of [
  ["allow", safe],
  ["process", processCases],
  ["poll", polls],
] as const) {
  await test(`${expected} (${commands.length})`, () => {
    for (const command of commands) assert.equal(guard(command), expected, command);
  });
}
await test("quoted data stays inert", () => {
  fc.assert(
    fc.property(fc.constantFrom(...processCases, ...polls), (command) => {
      assert.equal(guard("printf %s '" + command.replaceAll("'", "'\\''") + "'"), "allow");
    }),
  );
});
