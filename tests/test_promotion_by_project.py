"""Request promotion works through a project: nothing is listed until a project is chosen, only that project's assets are,
and assets the form was not offered cannot be promoted."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "portal"))
sys.path.insert(0, str(ROOT))

import app as portal  # noqa: E402

C = portal.DOMAINS["accounting"]
ASSETS = [dict(kind="dashboard", id="/Projects/accounting/p1/Sales.lvdash.json", name="Sales", creator="a@x.com")]


def patched(user="a@x.com", spaces=(("p1", "a@x.com"),), workspace=("p1", "p2")):
    return [
        mock.patch.object(portal, "client", lambda: object()),
        mock.patch.object(portal, "_ctx", lambda w: (user, "accounting", C)),
        mock.patch.object(portal, "list_projects", lambda w, d: list(workspace)),
        mock.patch.object(portal, "_my_space_list", lambda repo, u: list(spaces)),
        mock.patch.object(portal, "project_assets", lambda w, d, p: list(ASSETS) if p == "p1" else []),
        mock.patch.object(portal, "list_assets", mock.Mock(side_effect=AssertionError("loose assets must never be listed"))),
    ]


class PromotionByProject(unittest.TestCase):
    def render(self, project="", user="a@x.com"):
        ps = patched(user=user)
        for p in ps:
            p.start()
        try:
            with portal.app.test_request_context("/promote"):
                return portal._promotion_form(object(), user, "accounting", C, project)
        finally:
            for p in ps:
                p.stop()

    def test_nothing_listed_before_a_project_is_chosen(self):
        html = self.render()
        self.assertNotIn("name=asset", html)
        self.assertIn(">p1<", html)          # the user's own space is offered
        self.assertNotIn(">p2<", html)       # a project the user does not belong to is not

    def test_only_the_projects_assets_are_listed(self):
        html = self.render("p1")
        self.assertIn("Sales", html)
        self.assertIn("name=asset", html)

    def test_a_project_that_is_not_yours_is_refused(self):
        html = self.render("p2")
        self.assertIn("not one of your spaces", html)
        self.assertNotIn("name=asset", html)

    def post(self, project, assets, user="a@x.com"):
        ps = patched(user=user)
        done = mock.Mock(return_value="promoted")
        ps.append(mock.patch.object(portal, "_do_promote", done))
        for p in ps:
            p.start()
        try:
            with portal.app.test_request_context("/promote", method="POST", data={"project": project, "asset": assets}):
                out = portal.promote_submit()
        finally:
            for p in ps:
                p.stop()
        return out, done

    def test_assets_outside_the_project_are_dropped(self):
        out, done = self.post("p1", ["dashboard:/Projects/accounting/p1/Sales.lvdash.json", "app:someone-elses-app"])
        self.assertEqual(done.call_args[0][5], [("dashboard", "/Projects/accounting/p1/Sales.lvdash.json")])

    def test_only_outside_assets_means_nothing_is_promoted(self):
        out, done = self.post("p1", ["app:someone-elses-app"])
        done.assert_not_called()
        self.assertIn("Tick at least one asset", out)

    def test_foreign_project_is_not_promoted(self):
        out, done = self.post("p2", ["dashboard:x"])
        done.assert_not_called()


class BackupContact(unittest.TestCase):
    """The backup is its own field: a colleague other than the owner, never the business owner by accident."""

    def submit(self, backup, business_owner="boss@x.com"):
        stop = RuntimeError("past the backup check")
        data = {"project": "p1", "business_owner": business_owner, "backup": backup}
        with portal.app.test_request_context("/promote", method="POST", data=data),              mock.patch.object(portal, "project_members", lambda repo, p: {"owner": "a@x.com", "members": [], "writers": []}),              mock.patch.object(portal, "_my_projects", lambda *a: ["p1"]),              mock.patch.object(portal, "_promotion_form", lambda *a, **k: "FORM:" + k.get("err", "")),              mock.patch.object(portal, "page", lambda body, cur="/": body),              mock.patch.object(portal, "build_project_bundle", mock.Mock(side_effect=stop)):
            try:
                return portal._do_promote(object(), "a@x.com", "accounting", C, "p1", [("dashboard", "d")], portal.request.form)
            except RuntimeError as e:
                return str(e)

    def test_missing_or_same_person_is_refused(self):
        for bad in ("", "no-at-sign", "a@x.com", "A@other.com"):
            self.assertIn("Name a backup contact", self.submit(bad), bad)

    def test_a_colleague_passes_the_check(self):
        self.assertEqual(self.submit("colleague@x.com"), "past the backup check")
        self.assertEqual(self.submit("colleague@x.com", business_owner="a@x.com"), "past the backup check")   # business owner may be the owner


class BuildPanel(unittest.TestCase):
    def test_tells_the_user_where_to_work(self):
        with mock.patch.object(portal, "project_folder_url", lambda d, p: "https://h/browse/folders/42"):
            html = portal.build_panel("accounting", C, "demoproject1")
        for text in ("https://h/browse/folders/42", "/Workspace/Projects/accounting/demoproject1", "sandbox_accounting.demoproject1",
                     "demoproject1-&lt;name&gt;", "dev/demoproject1/", "/promote?project=demoproject1"):
            self.assertIn(text, html)


if __name__ == "__main__":
    unittest.main()
