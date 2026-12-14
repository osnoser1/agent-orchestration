import json
import os
import tempfile
import unittest
from pathlib import Path

from tests._orch_test_support import CATALOG_PATH, FIXTURE_PATH, ORCH, orch
from tests._isolation import isolate_module, run_cli
import orch_approvals

setUpModule = isolate_module
NOW = "2026-11-20T21:00:00Z"


class UnprobedPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.assets = self.root / "assets.yaml"
        self.usage = self.root / "usage.json"
        agy = self.root / "agy"
        agy.write_text('#!/bin/sh\ncat "$AGY_FIXTURE"\n')
        agy.chmod(0o755)
        self.env = {**os.environ, "PATH": str(self.root) + os.pathsep + os.environ["PATH"], "AGY_FIXTURE": str(self.usage)}
        self.data = json.loads(Path(FIXTURE_PATH).read_text())
        self.groups = self.data["command"]["data"]["groups"]

    def sample(self, exhausted=False, reappear=False):
        self.data["command"]["data"]["groups"] = self.groups[:1] + (self.groups[2:3] if reappear else [])
        for bucket in self.groups[0]["buckets"]:
            bucket["remaining_fraction"] = 0 if exhausted else 0.8
        self.usage.write_text(json.dumps(self.data))

    def setup_assets(self, policy="avoid", group=False):
        self.assets.write_text(f'''providers:
  - id: antigravity
    probe: {{kind: antigravity{", group: Gemini Models" if group else ""}}}
    groups:
      - name: Gemini Models
        models: [gemini-4-argon]
        policy: {policy}
''')

    def run_orch(self, *args):
        return run_cli(ORCH, *args, "--assets", str(self.assets), "--now", NOW, env=self.env, text=True, capture_output=True)

    def probe(self, expected=0):
        result = self.run_orch("probe", "--provider", "antigravity", "--full")
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout

    def pool(self):
        return orch.load_file(str(self.assets))["providers"][0]

    def select(self, model):
        return self.run_orch("select", "--complexity", "standard", "--risk", "low", "--available", f"antigravity:{model}")

    def test_kept_policy_without_status(self):
        self.setup_assets()
        self.sample()
        output = self.probe()
        kept = next(g for g in self.pool()["groups"] if g.get("unprobed"))
        self.assertEqual(set(kept), {"name", "models", "policy", "unprobed"})
        self.assertNotIn("group " + kept["name"] + ":", output)

    def test_exhausted_group_remains_exhausted_and_unlisted_model_holds(self):
        self.setup_assets()
        self.sample(exhausted=True)
        self.probe(4)
        pool = self.pool()
        self.assertTrue(any(g.get("unprobed") for g in pool["groups"]))
        self.assertEqual(pool["status"], "exhausted")
        self.assertTrue(pool.get("exhausted_until"))
        self.assertIn("action: hold", self.select("claude-sonnet-5-5").stdout)

    def test_group_filter_is_stable_across_three_probes(self):
        self.setup_assets(group=True)
        self.sample()
        snapshots = []
        for _ in range(3):
            self.probe()
            snapshots.append(json.dumps(self.pool()["groups"], sort_keys=True))
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(snapshots[1], snapshots[2])
        self.assertEqual(len(self.pool()["groups"]), 2)

    def test_avoid_survives_disappearance_and_reappearance(self):
        self.setup_assets()
        self.sample()
        self.probe()
        self.assertNotIn("dispatch antigravity/", self.select("gemini-4-argon").stdout)
        self.sample(reappear=True)
        self.probe()
        groups = self.pool()["groups"]
        self.assertFalse(any(g.get("unprobed") for g in groups))
        self.assertEqual(next(g for g in groups if "gemini-4-argon" in g["models"])["policy"], "avoid")

    def test_unprobed_policy_does_not_hide_individual_lock(self):
        self.setup_assets(policy="normal")
        with self.assets.open("a") as stream:
            stream.write("        exhausted_models: {gemini-4-argon: '2026-11-21T00:00:00Z'}\n")
        self.sample()
        self.probe()
        self.assertIn("action: hold", self.select("gemini-4-argon").stdout)

    def test_normal_policy_does_not_change_exhausted_status(self):
        self.setup_assets(policy="normal")
        self.sample(exhausted=True)
        self.probe(4)
        self.assertTrue(any(g.get("unprobed") for g in self.pool()["groups"]))
        self.assertEqual(self.pool()["status"], "exhausted")
        self.assertTrue(self.pool().get("exhausted_until"))

    def test_filtered_probe_keeps_other_group_quota_and_policy(self):
        self.setup_assets(group=True)
        with self.assets.open("a") as stream:
            stream.write("      - name: Claude and GPT models\n        models: [claude-sonnet-5-5]\n        status: exhausted\n        exhausted_until: '2026-11-21T00:00:00Z'\n        policy: preserve\n")
        self.sample()
        self.probe()
        result = self.select("claude-sonnet-5-5")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("action: hold", result.stdout)

    def test_unprobed_policy_falls_back_to_low_provider(self):
        self.setup_assets(policy="normal")
        self.sample()
        for bucket in self.groups[0]["buckets"]:
            bucket["remaining_fraction"] = 0.1
        self.usage.write_text(json.dumps(self.data))
        self.probe(3)
        result = self.run_orch("select", "--complexity", "standard", "--risk", "low", "--available", "antigravity:gemini-4-argon", "--fail-on-low")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)

    def test_unprobed_model_exhaust_does_not_write_policy_group(self):
        for message in ("quota reached resets in 2 hours", "individual quota reached resets in 2 hours"):
            with self.subTest(message=message):
                self.setup_assets(policy="normal")
                self.sample()
                self.probe()
                result = self.run_orch("exhaust", "antigravity", message, "--model", "gemini-4-argon")
                for group in self.pool()["groups"]:
                    if group.get("unprobed"):
                        self.assertNotIn("exhausted_models", group)
                        self.assertNotIn("status", group)
                self.assertEqual(result.returncode, 0 if message.startswith("individual") else 1, result.stdout + result.stderr)
                self.probe()
                if message.startswith("individual"):
                    self.assertIn("action: hold", self.select("gemini-4-argon").stdout)

    def test_overlapping_and_name_only_policies_survive_probe(self):
        for groups in (
            "      - {name: first, models: [gemini-4-argon, gemini-4-neon], policy: normal}\n"
            "      - {name: second, models: [gemini-4-argon], policy: avoid}\n",
            "      - {name: gemini-4-argon, policy: avoid}\n",
        ):
            with self.subTest(groups=groups):
                self.assets.write_text("providers:\n  - id: antigravity\n    probe: {kind: antigravity}\n    groups:\n" + groups)
                self.sample()
                self.probe()
                self.assertNotIn("dispatch antigravity/", self.select("gemini-4-argon").stdout)

    def test_probe_reports_policy_only_overlap_in_compact_output(self):
        self.setup_assets(policy="normal")
        self.sample()
        self.probe()
        group = next(g for g in self.pool()["groups"] if not g.get("unprobed"))
        model = group["models"][0]
        self.assets.write_text(self.assets.read_text().replace(
            "    groups:\n", f"    groups:\n      - {{name: model-only, models: [{model!r}], policy: avoid}}\n"
        ))
        result = self.run_orch("probe", "--provider", "antigravity")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"group {group['name']!r} policy changed from normal to avoid", result.stdout)
        self.assertIn("policy-only group 'model-only'", result.stdout)
        self.assertIn(f"groups[{group['name']!r}].policy: normal in {self.assets}", result.stdout)

    def test_global_avoid_leaves_sampled_group_policy_unchanged(self):
        self.setup_assets(policy="normal")
        self.sample()
        self.probe()
        groups_before = self.pool()["groups"]
        group = next(g for g in groups_before if not g.get("unprobed"))
        with self.assets.open("a") as stream:
            stream.write(f"preferences: {{models: {{avoid: [{group['models'][0]!r}]}}}}\n")
        self.assertNotIn("policy changed", self.probe())
        self.assertEqual(self.pool()["groups"], groups_before)

    def test_probe_reports_policy_when_a_same_named_override_gains_quota_peers(self):
        self.setup_assets()
        self.assets.write_text(self.assets.read_text().replace("gemini-4-argon", "gemini-4-neon"))
        self.sample()
        result = self.run_orch("probe", "--provider", "antigravity")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("group 'Gemini Models' policy changed from normal to avoid", result.stdout)
        self.assertIn("policy-only group 'Gemini Models'", result.stdout)

    def test_probe_notice_names_source_when_invalid_policy_is_treated_as_avoid(self):
        notices = []
        orch._probe_module._notice_policy_change(
            orch, str(self.assets), "example", lambda text, **_: notices.append(text),
            "sampled", "normal", "avoid", [{"name": "invalid-override", "policy": None}],
        )
        self.assertIn("policy-only group 'invalid-override'", notices[0])

    def test_check_ignores_policyless_carrier_and_flags_duplicate_names(self):
        self.setup_assets(policy="avoid")
        with self.assets.open("a") as stream:
            stream.write("      - name: gemini-4-argon\n        models: [gemini-4-argon]\n        exhausted_models: {gemini-4-argon: '2026-11-21T00:00:00Z'}\n")
        self.sample()
        self.probe()
        result = self.run_orch("check")
        self.assertNotIn("appears in groups with different policies", result.stdout)

        self.assets.write_text("providers:\n  - id: antigravity\n    probe: {kind: antigravity}\n    groups:\n"
                               "      - name: gemini-4-argon\n        models: [gemini-4-argon]\n        policy: avoid\n"
                               "        exhausted_models: {gemini-4-argon: '2026-11-21T00:00:00Z'}\n")
        self.probe()
        result = self.run_orch("check")
        self.assertIn("duplicate group name", result.stdout)
        snapshots = []
        for _ in range(3):
            self.probe()
            snapshots.append(json.dumps(self.pool()["groups"], sort_keys=True))
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(snapshots[1], snapshots[2])

    def test_unprobed_groups_are_not_approval_scopes(self):
        self.setup_assets(policy="normal")
        self.sample()
        self.probe()
        self.run_orch("check")
        assets = orch.load_file(str(self.assets))
        scopes = list(orch_approvals._approval_scopes(orch, assets, "antigravity:*", None))
        self.assertFalse(any(scope.get("unprobed") for scope in scopes))

    def test_unprobed_groups_are_not_reset_candidates(self):
        self.setup_assets(policy="normal")
        self.sample()
        self.probe()
        self.run_orch("check")
        matched, _ = orch._earliest_need_reset(orch.load_file(CATALOG_PATH), orch.load_file(str(self.assets)), orch.get_now(NOW), "gemini-4-argon")
        self.assertFalse(matched)

    def test_policy_on_individual_lock_carrier_survives_probe(self):
        self.setup_assets(policy="avoid")
        with self.assets.open("a") as stream:
            stream.write("        exhausted_models: {gemini-4-argon: '2026-11-21T00:00:00Z'}\n")
        self.sample()
        self.probe()
        result = self.run_orch("exhaust", "antigravity", "individual quota reached resets in 2 hours", "--model", "gemini-4-argon")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.probe()
        self.assertIn("avoid", [g.get("policy") for g in self.pool()["groups"]])
        self.assertNotIn("dispatch antigravity/", self.select("gemini-4-argon").stdout)

    def test_carrier_policy_survives_model_reappearance_after_lock_expires(self):
        self.assets.write_text("providers:\n  - id: antigravity\n    probe: {kind: antigravity}\n    groups:\n"
                               "      - name: gemini-4-argon\n        models: [gemini-4-argon]\n        policy: avoid\n"
                               "        exhausted_models: {gemini-4-argon: '2026-11-20T20:00:00Z'}\n")
        self.sample(reappear=True)
        self.probe()
        self.assertNotIn("dispatch antigravity/", self.select("gemini-4-argon").stdout)
