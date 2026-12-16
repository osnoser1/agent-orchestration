"""Synthetic fetched target policies for review tests."""

from tools import behaviour
from tests.test_retro_stack import NOW


class TargetFixture:
    def git(self, *args):
        from subprocess import run

        return run(["git", "-C", str(self.checkout), *args], env=self.env,
                   capture_output=True, text=True, check=True).stdout.strip()

    def configure_target(self, text):
        """Start a fresh reviewed range with a committed policy on both sides."""
        self.git("checkout", "-q", "--detach", self.base)
        self.policy.write_text(text)
        self.git("commit", "-qam", "Configure target", "--allow-empty")
        self.base = self.git("rev-parse", "HEAD")
        behaviour.fixture_target(self.checkout, self.env, self.base)
        self.git("cherry-pick", self.head)
        self.head = self.git("rev-parse", "HEAD")
        self.range = ["--base", self.base, "--head", self.head]

    def advance_policy(self, text, *, base=None):
        """Publish a new target policy without changing the candidate or index."""
        target_env = self.env
        self.env = {**target_env, "GIT_INDEX_FILE": str(self.root / "target-index")}
        try:
            base = base or self.base
            self.git("read-tree", base)
            source = self.root / "target-policy"
            source.write_text(text)
            blob = self.git("hash-object", "-w", str(source))
            self.git("update-index", "--cacheinfo", f"100644,{blob},.agents/orchestration.md")
            tip = self.git("commit-tree", self.git("write-tree"), "-p", base, "-m", "Change policy")
            behaviour.fixture_target(self.checkout, self.env, tip)
        finally:
            self.env = target_env


class ReviewCheckout:
    def publish_policy(self):
        self.git("init", "-q")
        self.git("add", ".agents/orchestration.md")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Policy")
        self.set_target(self.root, "HEAD")

    def review_checkout(self):
        checkout = self.root / "example"
        checkout.mkdir()
        self.git("init", "-q", cwd=checkout)
        self.git("remote", "add", "origin", ".", cwd=checkout)
        return checkout

    def review_commit(self, checkout, text):
        (checkout / "file.txt").write_text(text, encoding="utf-8")
        if (checkout / "AGENTS.md").exists():
            self.git("add", "AGENTS.md", cwd=checkout)
        self.git("add", "file.txt", cwd=checkout)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=/dev/null", "commit", "--date", NOW, "-m", text, cwd=checkout)
        head = self.git("rev-parse", "HEAD", cwd=checkout)
        if not (checkout / ".git/refs/remotes/origin/HEAD").exists():
            self.git("update-ref", "refs/remotes/origin/main", head, cwd=checkout)
            self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main", cwd=checkout)
        return head
