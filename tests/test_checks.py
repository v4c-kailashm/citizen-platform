import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from checks.engine import run_all  # noqa: E402

SAMPLES = HERE.parent / "samples"


def failed(name, level=None):
    _, results = run_all(SAMPLES / name)
    return {r.id for r in results if not r.ok and (level is None or r.level == level)}


class Checks(unittest.TestCase):
    def test_good_dashboard_has_no_findings(self):
        self.assertEqual(failed("good_dashboard"), set())

    def test_good_app_has_no_findings(self):
        self.assertEqual(failed("good_app"), set())

    def test_bad_dashboard_blocks_on_expected_checks(self):
        self.assertEqual(failed("bad_dashboard", "error"), {"C01", "C03", "C04", "C05", "C06", "D02", "D03", "D05", "D06", "D07"})
        self.assertEqual(failed("bad_dashboard", "warn"), {"D04"})

    def test_bad_app_blocks_on_expected_checks(self):
        self.assertEqual(failed("bad_app", "error"), {"C03", "C04", "C05", "A01", "A03"})
        self.assertEqual(failed("bad_app", "warn"), {"A02", "A04"})

    def test_environment_isolation_checks(self):
        import shutil, tempfile
        tmp = Path(tempfile.mkdtemp()) / "asset"
        shutil.copytree(SAMPLES / "good_dashboard", tmp)
        b = tmp / "databricks.yml"
        s = b.read_text(encoding="utf-8").replace("/Workspace/citizen/accounting/prod/", "/Workspace/citizen/accounting/")
        nl = chr(10)
        extra = "    mode: production" + nl + "    permissions:" + nl + "      - level: CAN_RUN" + nl + "        group_name: accounting-users" + nl
        s = s.replace("    mode: production" + nl, extra)
        b.write_text(s, encoding="utf-8")
        _, results = run_all(tmp)
        self.assertEqual({r.id for r in results if not r.ok}, {"C07", "C08"})

    def test_cross_domain_read_is_blocked(self):
        import shutil, tempfile
        tmp = Path(tempfile.mkdtemp()) / "asset"
        shutil.copytree(SAMPLES / "good_app", tmp)
        y = tmp / "src" / "app.yaml"
        y.write_text(y.read_text(encoding="utf-8") + "  - name: OTHER" + chr(10) + "    value: gold.hr.salary" + chr(10), encoding="utf-8")
        _, results = run_all(tmp)
        self.assertEqual({r.id for r in results if not r.ok and r.level == "error"}, {"C09"})


if __name__ == "__main__":
    unittest.main()


class ProjectKind(unittest.TestCase):
    """The portal writes kind: project; the checks for each asset kind in it must still run."""

    def _project(self, sample):
        import shutil, tempfile, yaml
        tmp = Path(tempfile.mkdtemp()) / "asset"
        shutil.copytree(SAMPLES / sample, tmp)
        m = yaml.safe_load((tmp / "asset.yml").read_text(encoding="utf-8"))
        m["kind"] = "project"
        (tmp / "asset.yml").write_text(yaml.safe_dump(m), encoding="utf-8")
        return tmp

    def test_project_runs_dashboard_checks(self):
        _, results = run_all(self._project("bad_dashboard"))
        ids = {r.id for r in results if not r.ok}
        self.assertTrue({"D02", "D03", "D05", "D06", "D07"} <= ids)

    def test_project_runs_app_checks(self):
        _, results = run_all(self._project("bad_app"))
        self.assertTrue({"A01", "A03"} <= {r.id for r in results if not r.ok})

    def test_good_project_is_clean(self):
        _, results = run_all(self._project("good_dashboard"))
        self.assertEqual({r.id for r in results if not r.ok}, set())

    def test_dashboard_found_in_nested_project_folder(self):
        """Portal layout is src/<project>/<name>.lvdash.json; the dashboard checks must still see the file."""
        import shutil
        tmp = self._project("bad_dashboard")
        nested = tmp / "src" / "proj"
        nested.mkdir()
        for f in (tmp / "src").glob("*.lvdash.json"):
            shutil.move(str(f), str(nested / f.name))
        _, results = run_all(tmp)
        ids = {r.id for r in results if not r.ok}
        self.assertNotIn("D01", ids)
        self.assertTrue({"D02", "D03", "D05"} <= ids)

    def test_every_dashboard_in_a_project_is_checked(self):
        """A good dashboard first and a bad one second: the bad one must still be caught."""
        import shutil, yaml
        tmp = self._project("good_dashboard")
        bad = SAMPLES / "bad_dashboard"
        for f in (bad / "resources").glob("*.yml"):
            data = yaml.safe_load(f.read_text(encoding="utf-8"))
            for d in data["resources"]["dashboards"].values():
                d["file_path"] = "../src/" + Path(d["file_path"]).name
            data["resources"]["dashboards"] = {"zz_bad": next(iter(data["resources"]["dashboards"].values()))}
            (tmp / "resources" / "zz_bad.dashboard.yml").write_text(yaml.safe_dump(data), encoding="utf-8")
        for f in (bad / "src").glob("*.lvdash.json"):
            shutil.copy(f, tmp / "src" / f.name)
        _, results = run_all(tmp)
        d05 = next(r for r in results if r.id == "D05")
        self.assertFalse(d05.ok)
        self.assertIn("zz_bad", d05.detail)
