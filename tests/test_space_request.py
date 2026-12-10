"""Request a space: one action creates the sandbox folder and schema, the grants, the Git dev folder and the members record."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "portal"))
sys.path.insert(0, str(ROOT))

import app as portal  # noqa: E402

C = portal.DOMAINS["fieldops"]


class SpaceRequest(unittest.TestCase):
    def post(self, project, git=("dev/p/README.md", None), members=None):
        calls = {"grants": [], "members": []}

        def grant(w, securable, name, principal, privs):
            calls["grants"].append((securable, name, principal, tuple(privs)))
            return True, "granted"

        with portal.app.test_request_context("/project", method="POST", data={"project": project}), \
             mock.patch.object(portal, "client", lambda: object()), \
             mock.patch.object(portal, "_ctx", lambda w: ("kailash.s.malani@v4c.ai", "fieldops", C)), \
             mock.patch.object(portal, "create_project", lambda w, d, p, u: [("Folder", "created", "x"), ("Schema", "ready", "y")]), \
             mock.patch.object(portal, "uc_grant", grant), \
             mock.patch.object(portal, "_uc_rest", lambda *a, **k: mock.Mock(status_code=200)), \
             mock.patch.object(portal, "create_git_folder", lambda repo, p, o: git), \
             mock.patch.object(portal, "project_members", lambda repo, p: members), \
             mock.patch.object(portal, "write_project_members", lambda *a: calls["members"].append(a) or (True, "")):
            html = portal.project_create()
        return html, calls

    def test_one_request_creates_everything(self):
        html, calls = self.post("project-a")
        self.assertIn(("schema", "sandbox_fieldops.project-a", "sbx-fieldops", ("USE_SCHEMA", "SELECT", "CREATE", "MODIFY")), calls["grants"])
        self.assertIn(("catalog", "gold", "sbx-fieldops", ("USE_CATALOG", "SELECT")), calls["grants"])
        self.assertEqual(calls["members"][0][1:4], ("project-a", "kailash.s.malani@v4c.ai", []))
        for word in ("Folder", "Schema", "Git folder", "Members record"):
            self.assertIn(word, html)
        self.assertNotIn("class=fail", html)

    def test_existing_record_is_not_overwritten(self):
        _, calls = self.post("project-a", members={"owner": "x", "members": [], "writers": []})
        self.assertEqual(calls["members"], [])

    def test_git_failure_is_shown(self):
        html, _ = self.post("project-a", git=(None, "No GITHUB_TOKEN"))
        self.assertIn("No GITHUB_TOKEN", html)
        self.assertIn("class=fail", html)


if __name__ == "__main__":
    unittest.main()
