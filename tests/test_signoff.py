"""Tester sign-off: apps, pipelines and jobs need a named tester who is not the owner; dashboards do not."""
import unittest
from pathlib import Path

from checks.common import c10_tester, needs_signoff

APP = [{"resources": {"apps": {"a": {}}}}]
DASH = [{"resources": {"dashboards": {"d": {}}}}]


def ctx(meta, resources):
    return {"meta": meta, "resources": resources}


class Signoff(unittest.TestCase):
    def test_dashboard_needs_none(self):
        self.assertFalse(needs_signoff({"kind": "project"}, DASH))
        self.assertTrue(c10_tester(ctx({"kind": "project", "owner": "a"}, DASH)).ok)

    def test_app_needs_tester(self):
        self.assertTrue(needs_signoff({"kind": "project"}, DASH + APP))
        self.assertFalse(c10_tester(ctx({"kind": "project", "owner": "a"}, APP)).ok)

    def test_tester_is_not_owner(self):
        self.assertFalse(c10_tester(ctx({"kind": "project", "owner": "Ann", "tester": "ann"}, APP)).ok)
        self.assertTrue(c10_tester(ctx({"kind": "project", "owner": "ann", "tester": "bob"}, APP)).ok)

    def test_single_app_kind(self):
        self.assertTrue(needs_signoff({"kind": "app"}, []))
        self.assertTrue(needs_signoff({"kind": "pipeline"}, []))

    def test_workflow_gates_prod_on_signoff(self):
        wf = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "promote.yml").read_text(encoding="utf-8")
        self.assertIn("environment: staging-signoff", wf)
        self.assertIn("needs: [staging, signoff]", wf)


if __name__ == "__main__":
    unittest.main()
