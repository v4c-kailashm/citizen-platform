"""The project folder is created by the portal service principal first: a builder has no rights on the parent folder."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "portal"))
sys.path.insert(0, str(ROOT))

import app as portal  # noqa: E402

C = portal.DOMAINS["accounting"]


def client(name, order, fail=False):
    ws = mock.Mock()

    def mkdirs(path):
        order.append(name)
        if fail:
            raise RuntimeError("does not have View permissions on the parent folder")
    ws.workspace.mkdirs.side_effect = mkdirs
    ws.workspace.get_status.return_value = mock.Mock(object_id=42)
    return ws


class ProjectFolder(unittest.TestCase):
    def test_portal_creates_first(self):
        order = []
        user_w, sp_w = client("user", order), client("portal", order)
        with mock.patch.object(portal, "WorkspaceClient", lambda: sp_w):
            msg, err = portal.create_project_folder(user_w, "accounting", C, "demoproject1")
        self.assertEqual(order, ["portal"])
        self.assertIsNone(err)
        self.assertIn("/Workspace/Projects/accounting/demoproject1", msg)

    def test_falls_back_to_the_user_and_reports_both_failing(self):
        order = []
        user_w, sp_w = client("user", order, fail=True), client("portal", order, fail=True)
        with mock.patch.object(portal, "WorkspaceClient", lambda: sp_w):
            msg, err = portal.create_project_folder(user_w, "accounting", C, "demoproject1")
        self.assertEqual(order, ["portal", "user"])
        self.assertIsNone(msg)
        self.assertIn("as the portal and as you", err)


if __name__ == "__main__":
    unittest.main()
