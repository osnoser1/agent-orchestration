"""Fresh-context review evidence across model and repository identities."""

import json
from pathlib import Path
import unittest

from tests._isolation import isolate_module
from tests._orch_test_support import smoke_each_command
from tests.test_land_receipts import INPUTS, ReceiptFixture

setUpModule = isolate_module


class SameModelReview(ReceiptFixture, unittest.TestCase):
    def test_repo_requirement_accepts_same_family_when_only_author_family_is_exposed(self):
        self.scope()
        self.review("same", "pool-a", "engine-z")
        for assets in ("version: 1\n", "preferences: {review: {cross_family_high_risk: false}}\n"):
            with self.subTest(assets=assets):
                Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text(assets)
                self.assertIn("review receipt: same-family", self.land("--available", "pool-a:engine-z"))

    def test_no_discovery_reports_same_family_relation(self):
        self.configure_target("- Repo-name: example\n- High risk: index.txt\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text((INPUTS / "receipts.yaml").read_text())
        self.scope()
        self.review("same", "pool-c", "engine-z")
        self.assertIn("review receipt: same-family family-a -> family-a", self.land())

    def test_same_model_fresh_runs_can_approve(self):
        self.configure_target("- Repo-name: example\n- High risk: index.txt\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text((INPUTS / "receipts.yaml").read_text())
        self.scope()
        initial = self.ledger.read_text()
        for run, reviewer in (("other-pool", "pool-c:engine-a@high"),
                              ("other-effort", "pool-a:engine-a@medium"),
                              ("same-setting", "pool-a:engine-a@high")):
            with self.subTest(reviewer=reviewer):
                self.ledger.write_text(initial)
                recorded = self.record(run, self.head, reviewer=reviewer, rc=0)
                self.assertIn("same-model, fresh context", recorded)
                receipt = self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=0)
                self.assertIn("review receipt: same-family (same-model, fresh context)", receipt)

    def test_implementer_run_cannot_be_a_fresh_review(self):
        self.configure_target("- Repo-name: example\n- High risk: index.txt\n")
        Path(self.env["AGENT_ORCHESTRATION_ASSETS"]).write_text((INPUTS / "receipts.yaml").read_text())
        self.scope()
        initial = self.ledger.read_text()
        for repo_args in ((), ("--repo", "alternate")):
            with self.subTest(repo_args=repo_args):
                self.ledger.write_text(initial)
                self.cli("log", "--outcome", "incomplete", "--role", "implementer", "--run-id", "worker",
                         "--effective", "pool-a:engine-a@high", "--provider", "pool-a", "--model", "engine-a",
                         "--effort", "high", "--complexity", "standard", "--risk", "high", "--ref", self.ref,
                         "--repo-dir", str(self.checkout), *repo_args)
                self.record("worker", self.head, reviewer="pool-a:engine-z@high")
                self.assertIn("hold landing", self.land("--available", "pool-a:engine-a,pool-b:engine-b", rc=3))



class LocalReview(ReceiptFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.configure_target("- Repo-name: example\n")
        self.assets = Path(self.env["AGENT_ORCHESTRATION_ASSETS"])
        self.local = self.assets.with_name("catalog.local.yaml")
        self.author = dict(id="engine-y", name="First", family="family-a", cost="normal",
                           rating="estimated", scores={"high": 70}, review_distinct=True)
        self.reviewer = dict(self.author, id="engine-x", name="Second")

    def install(self, *models):
        self.local.write_text(json.dumps({"models": models}))

    def select(self, author, reviewer, rc=0, risk="low"):
        return self.cli("select", "--role", "reviewer", "--complexity", "standard", "--risk", risk,
                        "--implementer", author, "--available", "pool-a:" + reviewer, rc=rc)

    def test_three_gates(self):
        self.cli_runner = smoke_each_command()
        for i, (left, right, allowed) in enumerate((
            ({}, {"review_distinct": False}, False), ({}, {}, True), ({}, {"id": "engine-y-mini"}, False),
            ({"id": "engine-a:free:latest"}, {"id": "engine-b:nitro:latest", "family": "family-b"}, True),
            ({}, {"family": "   "}, False), ({}, {"family": 1}, False), ({}, {"family": None}, False),
            ({}, {"review_distinct": 1}, False), ({}, {"review_distinct": "true"}, False),
            ({}, {"family": " FAMILY-A ", "review_distinct": False}, False),
            ({}, {"family": " FAMILY-A "}, True),
        )):
            with self.subTest(left=left, right=right):
                self.ref = f"EX-{100+i}"
                author, reviewer = dict(self.author, **left), dict(self.reviewer, **right)
                if reviewer["family"] is None:
                    del reviewer["family"]
                self.install(author, reviewer)
                a, b = author["id"], reviewer["id"]
                self.cli("scope", "--repo", str(self.checkout), "--base", self.base, "--ref", self.ref,
                         "--author", f"pool-a:{a}@high", "--author-role", "implementer")
                selected = self.select(a, b, rc=0 if allowed else 2)
                self.assertEqual("dispatch reviewer" in selected, allowed)
                if not allowed:
                    self.record(f"old-{i}", self.head, "--implementer", a, "--reviewer", "pool-a:engine-z@high", reviewer=None)
                    rows = [json.loads(row) for row in self.ledger.read_text().splitlines()]
                    rows[-1]["model"] = b
                    self.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
                out = self.record(f"run-{i}", self.head, "--implementer", a, "--reviewer", f"pool-a:{b}@high",
                                  reviewer=None, rc=0 if allowed else 1)
                if not isinstance(reviewer.get("family"), str) or not reviewer["family"].strip():
                    self.assertIn("non-empty family", selected)
                    self.assertIn("non-empty family", out)
                else:
                    self.assertIn("review complete" if allowed else "different model", out)
                self.assertIn("land now" if allowed else "hold landing", self.land(risk="low", rc=0 if allowed else 3))

    def test_author_family_removed_after_scope(self):
        self.scope()
        self.review("same", "pool-a", "engine-z")
        self.install({k: v for k, v in dict(self.author, id="engine-a").items() if k != "family"})
        self.assertIn("independent review", self.land(risk="low", rc=3))
        self.assertIn("non-empty family", self.select("engine-a", "engine-z", rc=2))
        self.assertIn("non-empty family", self.record("new", self.head, rc=1))

    def test_high_risk_policy(self):
        self.install(self.reviewer)
        self.scope()
        self.review("same", "pool-a", "engine-x")
        for required in (True, False):
            self.configure_target("- Repo-name: example\n- Review-options: " +
                                   json.dumps({"cross_family_high_risk": required}) + "\n")
            self.assertIn("dispatch reviewer", self.select("engine-a", "engine-x", risk="high"))
            self.land("--available", "pool-a:engine-x,pool-b:engine-b", rc=3 if required else 0)

    def test_advisories(self):
        self.install(self.reviewer)
        self.assertNotIn("only the user vouches", self.cli("check"))
        for model in (dict(self.reviewer, id="pool:engine-x"), dict(self.reviewer, aliases=["US.vendor.engine"])):
            self.install(model)
            self.assertIn("ignored for routed ID, name, or alias", self.cli("check"))
        self.install(dict(self.reviewer, id="engine-a-mini"))
        out = self.cli("check")
        self.assertIn("engine-a-mini and engine-a", out)
        self.assertIn("rerun select --role reviewer with a different model in --available", out)
        self.assertNotIn("Choose another reviewer", out)
        self.install(dict(self.reviewer, family="  "))
        self.assertIn("non-empty string", self.cli("check", rc=1))
        self.install(dict(self.author, review_distinct=1), dict(self.reviewer, review_distinct=False))
        out = self.cli("check", "--available", "pool-a:engine-y,pool-a:engine-x")
        self.assertIn("non-boolean review_distinct for engine-y: set it to lowercase true or false", out)
        self.assertEqual(out.count("2 local entries excluded"), 1)
        self.assertNotIn("or run orch.py check --available", out)
        for mid in ("engine-x", "engine-y"):
            self.assertIn(f"if {mid} is a different model", out)
        self.assertNotIn("add review_distinct", self.cli("check", "--available", "pool-a:engine-x"))
        self.assertIn("if engine-x is a different model", self.cli("check", "--available", "pool-a:engine-x,pool-a:engine-z,pool-a:engine-a"))
        warning = ("warning: only the user vouches; if engine-x is a different model from every family-a entry, "
                   "add review_distinct: true to it in catalog.local.yaml")
        self.assertIn(warning, self.cli("check", "--available", "pool-a:engine-x,pool-a:engine-a"))
        self.assertIn(warning, self.select("engine-a", "engine-x", rc=2))
        self.assertIn(warning, self.select("engine-x", "engine-a", rc=2))
        self.install(dict(self.reviewer, id="engine-a-mini", review_distinct=False))
        self.assertNotIn("add review_distinct", self.select("engine-a", "engine-a-mini", rc=2))

    def test_advisory_parity_and_cap(self):
        plain = dict(self.reviewer, review_distinct=False)
        for extra in (dict(self.author, id="pool/engine-r", review_distinct=False),
                      dict(self.author, id="engine-a-mini")):
            self.install(plain, extra)
            offers = f"pool-a:engine-a,pool-a:engine-x,pool-a:{extra['id']}"
            self.assertIn("if engine-x is a different model", self.cli("check", "--available", offers))
            self.assertIn("if engine-x is a different model", self.select("engine-a", "engine-x", rc=2))
        for count in (3, 12):
            models = [dict(plain, id=f"engine-local-{i}", name=f"Local {i}") for i in range(count)]
            self.install(*models)
            offers = ",".join("pool-a:" + m["id"] for m in models)
            out = self.cli("check", "--available", offers)
            self.assertEqual(out.count("add review_distinct: true"), min(count, 10))
            self.assertEqual("… 2 more (rerun with --full)" in out, count > 10)
            out = self.select("engine-a", offers.removeprefix("pool-a:"), rc=2)
            self.assertEqual(out.count("add review_distinct: true"), min(count, 10))
            self.assertEqual("… 2 more (rerun with --full)" in out, count > 10)

    def test_coordinator_override_is_ignored(self):
        from tests._orch_test_support import orch

        catalog = json.loads(Path(self.catalog).read_text()) if str(self.catalog).endswith(".json") else orch._assets.load_file(self.catalog)
        catalog["models"].append(dict(self.author, id="engine-coord", coordinator=True))
        self.catalog = self.root / "coordinator-catalog.json"
        self.catalog.write_text(json.dumps(catalog))
        self.install(dict(self.author, id="engine-coord", coordinator=False))
        model = next(m for m in orch.load_catalog_with_local(self.catalog, self.assets)["models"] if m["id"] == "engine-coord")
        self.assertIs(model["coordinator"], True)
        rules = orch._sibling_module("orch_review_policy")
        self.assertFalse(rules.independent(model, self.author))
        self.assertFalse(rules.independent(self.author, model))
        out = self.cli("check")
        self.assertIn("coordinator override ignored for engine-coord; remove coordinator from its entry in catalog.local.yaml", out)

    def test_vouching_cannot_unlock_a_paid_reviewer(self):
        self.install(dict(self.reviewer, review_distinct=False))
        self.assets.write_text("preferences: {pay_per_use: ask}\nproviders: [{id: pool-a, pay_per_use: true}]\n")
        output = self.select("engine-a", "engine-x", rc=2)
        self.assertIn("no independent reviewer available", output)
        self.assertNotIn("add review_distinct", output)

    def test_provenance_changes_digests_only(self):
        from tests._orch_test_support import orch

        self.git("remote", "set-url", "origin", "https://github.com/team/example")
        self.ref = "github.com/team/example#7"
        self.scope()
        self.record("outside", self.head)
        forge, receipt = self.root / "state.json", self.root / "receipt.json"
        forge.write_text(json.dumps(dict(repo="github.com/team/example", target=self.ref, base=self.base,
                                         base_ref="main", head=self.head)))
        self.range = []
        catalog = orch._assets.load_file(self.catalog)
        self.catalog = self.root / "catalog.yaml"
        entry = dict(self.reviewer, review_distinct=False)
        gates = self.ledger.with_suffix(".jsonl.gates.json")
        digests = []
        for local in (True, False):
            self.install(*([entry] if local else []))
            if not local:
                catalog["models"].append(entry)
            self.catalog.write_text(json.dumps(catalog))
            self.cli("select", "--role", "reviewer", "--ref", "EX-88", "--complexity", "standard", "--risk", "low",
                     "--implementer", "engine-a", "--available", "pool-a:unknown-model", rc=2)
            self.land("--target", self.ref, "--forge-state", str(forge), "--write-receipt", str(receipt), risk="low")
            for path in (receipt, gates, self.ledger):
                self.assertNotIn("_review_vouched", path.read_text())
            state = next(row for row in json.loads(gates.read_text()).values() if row["gate"] == "select")
            digests.append((json.loads(receipt.read_text())["policy"], state["inputs"]))
        for before, after in zip(*digests):
            self.assertNotEqual(before, after)

    def test_escalation_routes(self):
        def escalate(current, target, *options, rc=2):
            return self.cli("escalate", "--role", "reviewer", "--implementer", "engine-a", "--ref", "EX-89",
                            "--cause", "rework", "--complexity", "standard", "--risk", "low",
                            "--current", f"pool-a:{current}@high", "--available", f"pool-a:{current},pool-a:{target}", *options, rc=rc)

        for mid in ("engine-a-mini", "engine-y"):
            with self.subTest(mid=mid):
                model = dict(self.reviewer, id=mid, scores={"high": 70, "xhigh": 75},
                             review_distinct=mid == "engine-a-mini")
                self.install(model)
                self.assertIn("no non-emergency escalation", escalate("engine-z", mid))
                self.assertIn("no non-emergency escalation", escalate(mid, mid))
                self.assertIn("cannot establish independence", escalate("engine-z", mid, "--approved", "--to", f"pool-a:{mid}@high", rc=1))
                self.install(dict(model, cost="emergency"))
                self.assertIn("no non-emergency escalation", escalate("engine-z", mid))
        self.install(self.reviewer)
        self.assertIn("pool-a/engine-x", escalate("engine-z", "engine-x", rc=0))
