"""Data that moves with a project: sandbox names become unqualified, pipelines export as serverless files, D07 catches leftovers."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "portal"))
sys.path.insert(0, str(ROOT))

import app as portal  # noqa: E402
from checks.dashboard import d07_no_sandbox  # noqa: E402

REAL_EXPORT = portal.export_asset   # other tests replace portal.export_asset with a fake


def dash(lines):
    return json.dumps({"datasets": [{"name": "d", "queryLines": lines}], "pages": []}).encode()


class Unqualify(unittest.TestCase):
    def test_own_project_tables_lose_the_sandbox_prefix(self):
        body, n = portal.unqualify_project_tables(dash(["SELECT a FROM sandbox_fieldops.`project-a`.orders_by_site\n"]), "fieldops", "project-a")
        self.assertEqual(n, 1)
        self.assertIn("FROM orders_by_site", json.loads(body)["datasets"][0]["queryLines"][0])

    def test_backticks_spacing_and_case(self):
        body, n = portal.unqualify_project_tables(dash(["SELECT 1 FROM `Sandbox_FieldOps` . `project-a` . t\n"]), "fieldops", "project-a")
        self.assertEqual(n, 1)

    def test_other_projects_and_gold_untouched(self):
        original = dash(["SELECT 1 FROM sandbox_fieldops.other.t JOIN gold.fieldops.fct_field_order g ON 1=1\n"])
        body, n = portal.unqualify_project_tables(original, "fieldops", "project-a")
        self.assertEqual((n, body), (0, original))


class D07(unittest.TestCase):
    def run_check(self, lines):
        root = Path(tempfile.mkdtemp())
        (root / "src").mkdir()
        (root / "src" / "x.lvdash.json").write_bytes(dash(lines))
        return d07_no_sandbox({"asset": root})

    def test_leftover_sandbox_name_fails(self):
        self.assertFalse(self.run_check(["SELECT * FROM sandbox_fieldops.other.t\n"]).ok)

    def test_unqualified_and_gold_pass(self):
        self.assertTrue(self.run_check(["SELECT * FROM orders_by_site JOIN gold.fieldops.fct_field_order USING (site)\n"]).ok)


class PipelineExport(unittest.TestCase):
    def test_sql_and_py_files_become_file_libraries_and_serverless(self):
        items = [types.SimpleNamespace(path="/P/etl/transformations/a.sql", object_type=types.SimpleNamespace(value="FILE")),
                 types.SimpleNamespace(path="/P/etl/transformations/b.py", object_type=types.SimpleNamespace(value="FILE")),
                 types.SimpleNamespace(path="/P/etl/transformations/readme.md", object_type=types.SimpleNamespace(value="FILE"))]
        w = types.SimpleNamespace(workspace=types.SimpleNamespace(list=lambda p, recursive=False: items))
        portal._download = lambda w_, path, source=False: b"-- code\n"
        display, files, res, notes = REAL_EXPORT(w, "pipeline", "/P/etl", "pipeline_etl", scope=("fieldops", "project-a"))
        self.assertEqual(sorted(files), ["pipeline_etl/a.sql", "pipeline_etl/b.py"])
        self.assertIn("serverless: true", res)
        self.assertIn("- file:\n            path: ../src/pipeline_etl/a.sql", res)


if __name__ == "__main__":
    unittest.main()
