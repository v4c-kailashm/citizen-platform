"""Request a space: one action creates the sandbox schema and grants, the project folder, the Git dev folder and the
members record, and records a tracked request."""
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
    def post(self, project="project-a", git=("dev/project-a/README.md", None), members=None, space_errs=()):
        calls = {"members": [], "store": []}
        with portal.app.test_request_context("/space/request", method="POST", data={"project": project}), \
             mock.patch.object(portal, "client", lambda: object()), \
             mock.patch.object(portal, "_ctx", lambda w: ("kailash.s.malani@v4c.ai", "fieldops", C)), \
             mock.patch.object(portal, "create_space", lambda w, d, c, u, p: (["schema created"], [], list(space_errs))), \
             mock.patch.object(portal, "create_project_folder", lambda w, d, c, p: ("folder ready", None)), \
             mock.patch.object(portal, "create_git_folder", lambda repo, p, o: git), \
             mock.patch.object(portal, "project_members", lambda repo, p: members), \
             mock.patch.object(portal, "write_project_members", lambda *a: calls["members"].append(a) or (True, "")), \
             mock.patch.object(portal, "store_ensure", lambda *a: None), \
             mock.patch.object(portal, "store_add", lambda w, d, rec: calls["store"].append(rec) or "rid-1"):
            html = portal.space_request_submit()
        return html, calls

    def test_one_request_creates_everything(self):
        html, calls = self.post()
        self.assertEqual(calls["members"][0][1:4], ("project-a", "kailash.s.malani@v4c.ai", []))
        self.assertEqual(calls["store"][0]["status"], "Created")
        for word in ("schema created", "folder ready", "dev/project-a/", "membership record"):
            self.assertIn(word, html)
        self.assertNotIn("problem(s)", html)

    def test_existing_record_is_not_overwritten(self):
        _, calls = self.post(members={"owner": "x", "members": ["y"], "writers": []})
        self.assertEqual(calls["members"], [])

    def test_git_failure_is_shown_and_tracked(self):
        html, calls = self.post(git=(None, "No GITHUB_TOKEN"))
        self.assertIn("No GITHUB_TOKEN", html)
        self.assertEqual(calls["store"][0]["status"], "Blocked")


class WorkflowTemplate(unittest.TestCase):
    def test_dev_only_pushes_do_not_run_promote(self):
        import yaml
        wf = yaml.safe_load(portal.PROMOTE_WORKFLOW)
        self.assertEqual(wf[True]["push"]["paths-ignore"], ["dev/**"])   # PyYAML reads the key "on" as True
        self.assertIn("promote.yml@v4", portal.PROMOTE_WORKFLOW)
        # a newer push to the same pull request replaces the older run; runs on main queue instead of being cancelled
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", portal.PROMOTE_WORKFLOW)


class SchemaOwner(unittest.TestCase):
    """The portal service principal creates the schema first, so it owns it and can grant on it."""

    def test_portal_principal_creates_first(self):
        order = []

        def client(name):
            sch = mock.Mock()
            sch.list.return_value = []
            sch.create.side_effect = lambda **k: order.append(name)
            return mock.Mock(schemas=sch)
        user_w, sp_w = client("user"), client("portal")
        grants = []
        with mock.patch.object(portal, "WorkspaceClient", lambda: sp_w),              mock.patch.object(portal, "uc_grant", lambda w, sec, name, who, privs: grants.append((sec, who, list(privs))) or (True, "granted")),             mock.patch.object(portal, "_uc_rest", lambda *a, **k: mock.Mock(status_code=404)):
            msgs, warns, errs = portal.create_space(user_w, "accounting", C, "u@x.com", "p1")
        self.assertEqual(order, ["portal"])
        self.assertFalse(errs)
        # only privileges Unity Catalog knows: there is no plain CREATE on a schema
        self.assertIn(("schema", "u@x.com", ["ALL_PRIVILEGES"]), grants)
        self.assertNotIn("CREATE", [x for g in grants for x in g[2]])


class UcGrants(unittest.TestCase):
    """Unity Catalog permissions are changed with PATCH (changes[].add / remove); PUT answers 404 ENDPOINT_NOT_FOUND."""

    def run_grant(self, fn, *args, held=None):
        calls = []

        def rest(wc, method, path, body=None):
            calls.append((method, path, body))
            if method == "GET":
                return mock.Mock(status_code=200, json=lambda: {"privilege_assignments": held or []})
            return mock.Mock(status_code=200, text="")
        with mock.patch.object(portal, "_uc_rest", rest), mock.patch.object(portal, "WorkspaceClient", lambda: object()):
            return fn(object(), *args), calls

    def test_grant_uses_patch_add(self):
        (ok, _), calls = self.run_grant(portal.uc_grant, "schema", "sandbox_accounting.p", "sbx-accounting", ["USE_SCHEMA", "SELECT"])
        self.assertTrue(ok)
        self.assertEqual(calls[0], ("PATCH", "/permissions/schema/sandbox_accounting.p",
                                    {"changes": [{"principal": "sbx-accounting", "add": ["USE_SCHEMA", "SELECT"]}]}))

    def test_revoke_removes_what_is_held(self):
        held = [{"principal": "bob@x.com", "privileges": ["SELECT", "MODIFY"]}, {"principal": "other", "privileges": ["ALL_PRIVILEGES"]}]
        (ok, msg), calls = self.run_grant(portal.uc_revoke, "schema", "c.s", "bob@x.com", held=held)
        self.assertEqual((ok, msg), (True, "revoked"))
        self.assertEqual(calls[1][0:2], ("PATCH", "/permissions/schema/c.s"))
        self.assertEqual(calls[1][2], {"changes": [{"principal": "bob@x.com", "remove": ["SELECT", "MODIFY"]}]})

    def test_revoke_with_nothing_held(self):
        (ok, msg), calls = self.run_grant(portal.uc_revoke, "schema", "c.s", "bob@x.com", held=[])
        self.assertEqual((ok, msg), (True, "nothing to revoke"))
        self.assertEqual(len(calls), 1)


class GithubToken(unittest.TestCase):
    def test_trailing_newline_is_stripped(self):
        tok = 'ghp_abc' + chr(13) + chr(10)
        with mock.patch.dict('os.environ', {'GITHUB_TOKEN': tok}):
            self.assertEqual(portal._gh_headers()['Authorization'], 'Bearer ghp_abc')

    def test_no_token_no_headers(self):
        with mock.patch.dict('os.environ', {'GITHUB_TOKEN': ' ' + chr(10)}):
            self.assertIsNone(portal._gh_headers())


class ValidationFromCI(unittest.TestCase):
    def run_(self, runs):
        def get(url, **k):
            if "/pulls/" in url:
                return mock.Mock(status_code=200, json=lambda: {"head": {"sha": "abc"}})
            return mock.Mock(status_code=200, json=lambda: {"check_runs": runs})
        with mock.patch.object(portal, "_gh_headers", lambda: {"Authorization": "x"}), mock.patch.object(portal.requests, "get", get):
            return portal._validation_from_ci("v4c-kailashm/fieldops-assets", "13")

    def test_passed(self):
        st, url = self.run_([{"name": "promote / validate", "status": "completed", "conclusion": "success",
                              "started_at": "2026-12-11T10:00:00Z", "completed_at": "2026-12-11T10:04:20Z", "html_url": "u"}])
        self.assertEqual((st, url), ("Passed in 4 min 20 s", "u"))

    def test_failed_running_and_missing(self):
        self.assertEqual(self.run_([{"name": "promote / validate", "status": "completed", "conclusion": "failure",
                                     "started_at": "2026-12-11T10:00:00Z", "completed_at": "2026-12-11T10:01:00Z"}])[0], "Failed")
        self.assertEqual(self.run_([{"name": "promote / validate", "status": "in_progress"}])[0], "Running")
        self.assertEqual(self.run_([{"name": "promote / checks", "status": "completed", "conclusion": "success"}])[0], "Waiting")


if __name__ == "__main__":
    unittest.main()
