"""Projects in the Sandbox: what belongs to a project, and that nothing outside a project can be promoted."""
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "portal"))
sys.path.insert(0, str(ROOT))

import app as portal  # noqa: E402


def obj(path, kind, rid=1):
    return types.SimpleNamespace(path=path, object_type=types.SimpleNamespace(value=kind), resource_id=rid)


class FakeW:
    def __init__(self, folder_items, apps, jobs):
        self.workspace = types.SimpleNamespace(list=lambda path, recursive=False: folder_items)
        self.apps = types.SimpleNamespace(list=lambda: apps)
        self._jobs = jobs
        self.jobs = types.SimpleNamespace(list=lambda limit=100: jobs)


def app_(name):
    return types.SimpleNamespace(name=name, creator="u")


def job(jid, name, tags=None):
    return types.SimpleNamespace(job_id=jid, settings=types.SimpleNamespace(name=name, tags=tags))


class Projects(unittest.TestCase):
    def setUp(self):
        portal.WorkspaceClient = lambda: None   # the fallback client is not needed here

    def test_folder_and_names(self):
        self.assertEqual(portal.project_folder("fieldops", "Project A"), "/Projects/fieldops/project-a")
        self.assertTrue(portal._belongs_by_name("project-a", "project-a-orders"))
        self.assertTrue(portal._belongs_by_name("project-a", "project-a"))
        self.assertFalse(portal._belongs_by_name("project-a", "project-ab-orders"))   # another project
        self.assertFalse(portal._belongs_by_name("project-a", "project-a-orders-stg"))  # an environment copy

    def test_membership(self):
        folder = [obj("/Projects/fieldops/project-a/Sales.lvdash.json", "DASHBOARD"),
                  obj("/Projects/fieldops/project-a/etl/transformations/clean.sql", "FILE"),
                  obj("/Projects/fieldops/project-a/etl/transformations/load.py", "FILE"),
                  obj("/Projects/fieldops/project-a/notes", "NOTEBOOK")]
        w = FakeW(folder, [app_("project-a-orders"), app_("other-app"), app_("project-ab-x")],
                  [job(1, "nightly", {"project": "project-a"}), job(2, "project-a-refresh"), job(3, "unrelated"), job(4, "x", {"project": "b"})])
        got = {(a["kind"], a["name"]) for a in portal.project_assets(w, "fieldops", "project-a")}
        self.assertEqual(got, {("dashboard", "Sales"), ("pipeline", "etl"), ("app", "project-a-orders"), ("job", "nightly"), ("job", "project-a-refresh")})

    def test_second_project_is_separate(self):
        w = FakeW([], [app_("project-b-api"), app_("project-a-orders")], [])
        self.assertEqual([a["name"] for a in portal.project_assets(w, "fieldops", "project-b")], ["project-b-api"])


if __name__ == "__main__":
    unittest.main()
