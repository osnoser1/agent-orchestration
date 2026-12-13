"""Workflow estimates use routed Markdown and compare committed PR trees."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from tools import repo
from tests._isolation import isolate_module

setUpModule = isolate_module


class WorkflowLoad(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.write("SKILL.md", "---\nname: example\n---\n# Skill\nSee `references/a.md`.")
        self.write("references/a.md", "# Guide\n\n## Parent\nParent text.\n"
                   "### Child\n[Read more](b.md#next).\n## Unused\nNot loaded.\n")
        self.write("references/b.md", "# A guide\n## Next\nNext text.\n```md\n## Fake\n```\n"
                   "## Other\nNot loaded.\n")
        self.routes = {"example": ["references/a.md#parent", "references/a.md#child", "references/b.md#next"]}
        self.write_routes()
        repo._write(self.root, repo.VERSIONS_PATH, repo.FIX_FILES[repo.VERSIONS_PATH])

    def write(self, path, text):
        target = self.root / repo.SKILL_PATH / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def write_routes(self):
        path = self.root / "tools/workflow-load.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(self.routes), encoding="utf-8")

    def git(self, *argv):
        return subprocess.check_output(["git", *repo.GIT_FIXTURE_CFG, *argv], cwd=self.root, text=True).strip()

    def load(self, full=False):
        lines = []
        rc = repo.cmd_load(self.root, full=full, out=lines.append)
        return rc, "\n".join(lines)

    def test_counts_nested_and_transitive_sections_once(self):
        rc, output = self.load(full=True)
        self.assertEqual(rc, 0, output)
        self.assertIn("example: 24 words, ~37 tokens", output)
        self.assertIn("references/a.md#parent", output)
        self.assertIn("references/b.md#next", output)
        del self.routes["example"][1]
        self.write_routes()
        self.assertIn("example: 24 words, ~37 tokens", self.load()[1])

    def test_rejects_missing_anchors_and_unreachable_paths(self):
        self.routes["example"][-1] = "references/b.md#fake"
        self.write_routes()
        self.assertEqual(self.load()[0], 1)
        self.assertIn("references/b.md#fake", self.load()[1])
        self.routes["example"] = ["references/b.md#next"]
        self.write_routes()
        self.assertEqual(self.load()[0], 1)
        self.assertIn("not routed", self.load()[1])

    def check_pr(self, base):
        body = self.root / "body.md"
        body.write_text("## Generality\nAll users\n## Configurability\nDefaults\n## Determinism\nGit diff\n## Verification\nOffline checks passed.\n## Not verified\nNo gaps.\n",
                        encoding="utf-8")
        lines = []
        rc = repo.cmd_check_pr(self.root, base, body, out=lines.append)
        return rc, "\n".join(lines)

    def test_check_pr_compares_merge_base_and_head_not_dirty_files(self):
        self.git("init", "-qb", "main")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        base = self.git("rev-parse", "HEAD")
        self.write("references/b.md", "## New on base\nThis is outside the PR.\n")
        self.git("commit", "-qam", "base moved")
        self.git("checkout", "-qb", "topic", base)
        self.write("references/b.md", "## Next\nNext text and three more.\n")
        repo._write(self.root, repo.FIX_FRAGMENT_PATH, repo.FIX_FRAGMENT)
        self.git("add", repo.FIX_FRAGMENT_PATH)
        self.git("commit", "-qam", "trim")
        self.write("references/b.md", "## Different\nThe dirty file is ignored.\n")
        rc, output = self.check_pr("main")
        self.assertEqual(rc, 0, output)
        self.assertIn("load delta example: -1 words, +0 approx tokens", output)

    def test_check_pr_bootstraps_then_rejects_committed_broken_route(self):
        self.git("init", "-q")
        self.git("add", "skills", repo.VERSIONS_PATH)
        self.git("commit", "-qm", "before load map")
        base = self.git("rev-parse", "HEAD")
        self.git("add", repo.LOAD_ROUTES)
        self.git("commit", "-qm", "add load map")
        rc, output = self.check_pr(base)
        self.assertEqual(rc, 0, output)
        self.assertIn("load delta example: +0 words, +0 approx tokens", output)
        self.routes["example"][0] = "references/a.md#unused"
        del self.routes["example"][1]
        self.write_routes()
        self.git("commit", "-qam", "remove the route to b")
        rc, output = self.check_pr("HEAD~1")
        self.assertEqual(rc, 1, output)
        self.assertIn("references/b.md#next is not routed", output)
