"""Change detection: which asset folders does a change touch? Real throwaway git repositories, no mocks."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ci"))

import changed_assets as ca  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def write(root, rel, text="x"):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class Detect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r = self.tmp.name
        git(self.r, "init", "-q")
        write(self.r, "README.md")
        write(self.r, "alpha/asset.yml")
        write(self.r, "alpha/src/a.sql")
        write(self.r, "beta/asset.yml")
        write(self.r, "platform/checks/asset.yml")     # the platform checkout must never count as an asset
        write(self.r, ".github/workflows/promote.yml")
        git(self.r, "add", "-A")
        git(self.r, "commit", "-qm", "base")
        self.base = git(self.r, "rev-parse", "HEAD")

    def tearDown(self):
        self.tmp.cleanup()

    def run_(self, *extra):
        head = git(self.r, "rev-parse", "HEAD")
        assets = ca.asset_dirs(self.r, ["platform"])
        return ca.affected(assets, ca.changed_files(self.r, self.base, head), "--infra-all" in extra)

    def commit(self, msg="c"):
        git(self.r, "add", "-A")
        git(self.r, "commit", "-qm", msg)

    def test_asset_folders_exclude_the_platform_checkout(self):
        self.assertEqual(ca.asset_dirs(self.r, ["platform"]), ["alpha", "beta"])

    def test_only_the_touched_asset(self):
        write(self.r, "alpha/src/a.sql", "changed")
        self.commit()
        self.assertEqual(self.run_(), (["alpha"], False))

    def test_two_assets(self):
        write(self.r, "alpha/src/b.sql")
        write(self.r, "beta/src/c.sql")
        self.commit()
        self.assertEqual(self.run_()[0], ["alpha", "beta"])

    def test_readme_and_dev_changes_touch_no_asset(self):
        write(self.r, "README.md", "edit")
        write(self.r, "dev/p1/README.md")
        self.commit()
        self.assertEqual(self.run_(), ([], False))

    def test_deleting_an_asset_deploys_nothing(self):
        git(self.r, "rm", "-rq", "beta")
        self.commit()
        self.assertEqual(self.run_(), ([], False))

    def test_workflow_change_means_every_asset_only_when_asked(self):
        write(self.r, ".github/workflows/promote.yml", "edit")
        self.commit()
        self.assertEqual(self.run_(), ([], False))
        self.assertEqual(self.run_("--infra-all"), (["alpha", "beta"], True))

    def test_unknown_base_means_every_asset(self):
        for base in ("", ca.ZEROS, "deadbeef" * 5):
            files = ca.changed_files(self.r, base, "HEAD")
            self.assertIsNone(files)
            self.assertEqual(ca.affected(["alpha", "beta"], files), (["alpha", "beta"], True))

    def test_nested_asset_wins_over_its_parent(self):
        assets = ["team", "team/inner"]
        self.assertEqual(ca.affected(assets, ["team/inner/x.sql"]), (["team/inner"], False))
        self.assertEqual(ca.affected(assets, ["team/other/y.sql"]), (["team"], False))

    def test_output_file_for_github_actions(self):
        write(self.r, "alpha/src/a.sql", "changed")
        self.commit()
        out = Path(self.r) / "gh_output"
        head = git(self.r, "rev-parse", "HEAD")
        import os
        old = os.environ.get("GITHUB_OUTPUT")
        os.environ["GITHUB_OUTPUT"] = str(out)
        try:
            ca.main(["--root", self.r, "--base", self.base, "--head", head, "--exclude", "platform", "--github-output"])
        finally:
            if old is None:
                os.environ.pop("GITHUB_OUTPUT")
            else:
                os.environ["GITHUB_OUTPUT"] = old
        self.assertEqual(out.read_text(encoding="utf-8").splitlines(), ["assets=alpha", "any=true"])


if __name__ == "__main__":
    unittest.main()
