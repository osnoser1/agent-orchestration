"""Exercise land-check and a forge adapter through the CLI."""

import json
from pathlib import Path
import sys

from tests.test_land_receipts import ReceiptFixture


class LandingAdapterFixture(ReceiptFixture):
    def setUp(self):
        super().setUp()
        old_head = self.head
        policy = self.policy.read_text().split("- Surface:", 1)[0]
        self.git("checkout", "--quiet", "--detach", self.base)
        self.policy.write_text(policy)
        self.git("add", ".agents/orchestration.md")
        self.git("commit", "--quiet", "-m", "base policy")
        self.base = self.git("rev-parse", "HEAD")
        self.git("cherry-pick", old_head)
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.ref = "forge.example/team/example#7"
        self.git("remote", "set-url", "origin", "git@forge.example:team/example.git")
        self.target = dict(repo="forge.example/team/example", target=self.ref, base=self.base, base_ref="main", head=self.head)
        self.forge = self.root / "forge.json"
        self.calls = self.root / "calls.jsonl"
        self.receipt = self.root / "receipt.json"
        self.live_attestation = self.root / "live-attestation.json"
        self.adapter = self.root / "adapter"
        self.adapter.write_text(f"#!{sys.executable}\n" + """
import json
from pathlib import Path
import sys

state = Path("forge.json")
target = json.loads(state.read_text())
request = json.load(sys.stdin)
with Path("calls.jsonl").open("a") as calls:
    calls.write(json.dumps(request) + "\\n")
assert request.pop("target") == target["target"]
operation = request.pop("operation")
supplied = request.pop("attestation", None)
live_file = Path("live-attestation.json")
live = json.loads(live_file.read_text()) if live_file.exists() else None
verified = (live is not None and supplied == live and live["head"] == target["head"]
            and live["target"] == target["target"])
if operation == "read":
    next_head = target.pop("next_head", None)
    print(json.dumps(dict(target, attestation=live) if verified else target))
    if next_head:
        state.write_text(json.dumps(dict(target, head=next_head)))
else:
    assert supplied is None or verified
    assert request == dict(repo=target["repo"], expected_base=target["base"],
                           expected_base_ref=target["base_ref"], expected_head=target["head"])
""")
        self.adapter.chmod(0o700)
        self.set_forge()
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.scope()
        self.review("cross", "pool-b", "engine-b")

    def set_forge(self, **fields):
        state = {**self.target, **fields}
        if state["base"] in (self.base, self.target["base"]) or "base_ref" in fields:
            self.git("update-ref", "refs/remotes/origin/" + state["base_ref"], state["base"])
        self.forge.write_text(json.dumps(state))

    def set_base_policy(self, text, path=".agents/orchestration.md", *, mode="100644", tree=None, fallback=False):
        """Build a commit on the base side without changing the candidate or its index."""
        content = self.root / "base-policy.txt"
        content.write_text(text)
        base_env = self.env
        self.env = {**base_env, "GIT_INDEX_FILE": str(self.root / "base-index")}
        try:
            self.git("read-tree", tree or self.base)
            if fallback:
                self.git("update-index", "--force-remove", ".agents/orchestration.md")
            blob = self.git("hash-object", "-w", str(content))
            self.git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
            tree = self.git("write-tree")
            tip = self.git("commit-tree", tree, "-p", self.base, "-m", "base policy")
        finally:
            self.env = base_env
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.target["base"] = tip
        state = json.loads(self.forge.read_text())
        self.forge.write_text(json.dumps(dict(state, base=tip)))
        return tip

    def base_policy(self):
        return self.git("show", self.target["base"] + ":.agents/orchestration.md") + "\n"

    def operations(self):
        return [json.loads(line)["operation"] for line in self.calls.read_text().splitlines()]

    def gate(self, *options, rc=0):
        return self.cli("land-check", "--repo", str(self.checkout), "--ref", self.ref, "--risk", "high",
                        "--adapter", str(self.adapter), "--target", self.ref, *options, rc=rc)

    def prepare(self, *options, rc=0):
        return self.gate("--write-receipt", str(self.receipt), *options, rc=rc)

    def execute(self, operation, *options, rc=0):
        return self.gate("--receipt", str(self.receipt), "--operation", operation, *options, rc=rc)

    def rebase(self):
        old_head = self.head
        self.git("checkout", "--quiet", "--detach", self.base)
        (self.checkout / "unrelated").write_text("new base\n")
        self.git("add", "unrelated")
        self.git("commit", "--quiet", "-m", "advance base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("cherry-pick", old_head)
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        self.target["base"] = self.base
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.set_forge(head=self.head)
        self.scope()

    def adopt_policy_tip(self, *, review=True):
        old_head = self.head
        self.base = self.target["base"]
        self.git("checkout", "--quiet", "--detach", self.base)
        self.git("cherry-pick", old_head)
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]
        state = json.loads(self.forge.read_text())
        self.forge.write_text(json.dumps(dict(state, head=self.head)))
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.scope()
        if review:
            self.review("policy-update", "pool-b", "engine-b")

    def write_legacy_policy(self, association=None, *, followup_ref=None, approval=None):
        assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        preferences = {}
        if association is not None:
            preferences["legacy_item_refs"] = association
        if approval is not None:
            preferences["authorized_exceptions"] = [approval]
        content = "preferences:\n  review: " + json.dumps(preferences) + "\n"
        if followup_ref is not None:
            content += "followups: " + json.dumps([
                {"kind": "preferred-review", "ref": followup_ref, "needs": "!family-a/T4"},
            ]) + "\n"
        assets.write_text(content)
        return assets

    def review_attestation(self, signal="status:independent"):
        self.set_base_policy(self.base_policy() + f"- Review-signal: {signal}\n")
        self.adopt_policy_tip()
        for role, pool, model in (("implementer", "pool-a", "engine-a"), ("reviewer", "pool-b", "engine-b")):
            effective = f"{pool}:{model}@high"
            self.cli("log", "--event", "select", "--repo-dir", str(self.checkout), "--repo", "example",
                     "--ref", self.ref, "--role", role,
                     "--complexity", "standard", "--risk", "high", "--provider", pool, "--model", model,
                     "--effort", "high", "--requested", effective, "--effective", effective)
        attestation = self.root / "signal.json"
        evidence = dict(signal=signal, run_id="cross", author_run_id="cross", provider="pool-b",
                        model="engine-b", head=self.head, posted_by="reviewer", target=self.ref)
        return attestation, evidence
