"""The workflows are a product: pin what they use, bound what they run, and keep the shape the repos rely on."""
import re
import unittest
from pathlib import Path

import yaml

WF = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def load(name):
    return yaml.safe_load((WF / name).read_text(encoding="utf-8"))


def triggers(doc):
    return doc.get("on", doc.get(True))      # PyYAML reads the key "on" as True


class Workflows(unittest.TestCase):
    def test_every_job_is_time_bounded_and_every_action_is_pinned(self):
        for f in sorted(WF.glob("*.yml")):
            doc = yaml.safe_load(f.read_text(encoding="utf-8"))
            for name, job in doc["jobs"].items():
                self.assertIn("timeout-minutes", job, "%s job %s has no timeout" % (f.name, name))
            for uses in re.findall(r"uses:\s*(\S+)", f.read_text(encoding="utf-8")):
                if uses.startswith("./"):
                    continue
                ref = uses.split("@", 1)[1] if "@" in uses else ""
                self.assertTrue(ref and ref not in ("main", "master"), "%s uses %s unpinned" % (f.name, uses))

    def test_promote_shape(self):
        doc = load("promote.yml")
        self.assertEqual(list(triggers(doc)), ["workflow_call"])
        jobs = doc["jobs"]
        self.assertEqual(list(jobs), ["checks", "validate", "prod"])
        # branch protection requires "promote / checks": it must run on every pull request, never be skipped
        self.assertNotIn("if", jobs["checks"])
        # validation happens before the merge, production after it, and only when an asset changed
        self.assertIn("pull_request", jobs["validate"]["if"])
        self.assertIn("any == 'true'", jobs["validate"]["if"])
        self.assertIn("push", jobs["prod"]["if"])
        self.assertIn("any == 'true'", jobs["prod"]["if"])
        self.assertEqual(jobs["prod"]["environment"], "prod")

    def test_platform_code_comes_from_the_same_commit_as_the_workflow(self):
        """A stale pin once ran old checks in every domain repo: by default the checks are the workflow's own commit."""
        doc = load("promote.yml")
        self.assertEqual(doc[True if True in doc else "on"]["workflow_call"]["inputs"]["platform_ref"]["default"], "")
        text = (WF / "promote.yml").read_text(encoding="utf-8")
        self.assertEqual(text.count("inputs.platform_ref || github.job_workflow_sha"), 3)   # checks, validate, prod

    def test_deploys_do_not_cancel_and_validation_does(self):
        jobs = load("promote.yml")["jobs"]
        self.assertFalse(jobs["prod"]["concurrency"]["cancel-in-progress"])
        self.assertTrue(jobs["validate"]["concurrency"]["cancel-in-progress"])

    def test_only_the_changed_assets_are_processed(self):
        text = (WF / "promote.yml").read_text(encoding="utf-8")
        self.assertNotIn("find . -name asset.yml", text)   # the old loop over every asset in the repo
        self.assertGreaterEqual(text.count("needs.checks.outputs.assets"), 2)

    def test_release_is_manual_and_tests_first(self):
        doc = load("release.yml")
        self.assertEqual(list(triggers(doc)), ["workflow_dispatch"])
        steps = [s.get("run", "") for s in doc["jobs"]["release"]["steps"]]
        order = [i for i, s in enumerate(steps) if "unittest" in s]
        tag = [i for i, s in enumerate(steps) if "git tag" in s]
        self.assertTrue(order and tag and order[0] < tag[0], "tests must run before anything is tagged")

    def test_unit_workflow_cancels_only_pull_request_runs(self):
        doc = load("test.yml")
        self.assertIn("pull_request", doc["concurrency"]["cancel-in-progress"])


if __name__ == "__main__":
    unittest.main()
