"""The whole path with a fake workspace: a pipeline, a dashboard and an app of one project become one valid bundle."""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "portal"))
sys.path.insert(0, str(ROOT))

import app as portal  # noqa: E402
from checks.engine import run_all  # noqa: E402

REAL_EXPORT = portal.export_asset   # other tests replace portal.export_asset with a fake


def file_obj(path):
    return types.SimpleNamespace(path=path, object_type=types.SimpleNamespace(value="FILE"))


class FullProject(unittest.TestCase):
    def fake_workspace(self):
        app_files = {"/src/app.py": b"print('x')\n", "/src/app.yaml": b"command: []\n", "/src/requirements.txt": b"flask==3.0.3\n"}
        dashboard = json.dumps({"datasets": [{"name": "d", "queryLines": ["SELECT site FROM sandbox_fieldops.`project-a`.orders_by_site\n"]}],
                                "pages": []}).encode()
        pipeline_file = "/Projects/fieldops/project-a/orders-pipeline/transformations/orders_by_site.sql"
        app = types.SimpleNamespace(
            name="project-a-orders", user_api_scopes=["sql"], default_source_code_path="/src",
            active_deployment=types.SimpleNamespace(source_code_path="/src"),
            resources=[types.SimpleNamespace(name="warehouse", postgres=None,
                                             sql_warehouse=types.SimpleNamespace(permission=types.SimpleNamespace(value="CAN_USE"))),
                       types.SimpleNamespace(name="postgres", sql_warehouse=None, postgres=object())])

        def ws_list(path, recursive=False):
            if path == "/src":
                return [file_obj(f) for f in app_files]
            return [file_obj(pipeline_file)]      # like the SDK: files only, directories are not yielded when recursive

        def download(w, path, source=False):
            if path.endswith(".lvdash.json"):
                return dashboard
            return app_files.get(path, b"CREATE OR REFRESH MATERIALIZED VIEW orders_by_site AS SELECT 1;\n")

        portal._download = download
        return types.SimpleNamespace(workspace=types.SimpleNamespace(list=ws_list), apps=types.SimpleNamespace(get=lambda n: app))

    def test_three_assets_one_valid_bundle(self):
        w = self.fake_workspace()
        portal.export_asset, portal.client = REAL_EXPORT, lambda: w
        name, files, notes = portal.build_project_bundle("fieldops", "project-a", [
            ("pipeline", "/Projects/fieldops/project-a/orders-pipeline"),
            ("dashboard", "/Projects/fieldops/project-a/Project A orders.lvdash.json"),
            ("app", "project-a-orders")], "kailash", "vaishnavi", "bob")
        res = sorted(k for k in files if k.startswith("resources/"))
        self.assertEqual(len(res), 3)
        self.assertEqual(len({k.split("/")[1].rsplit(".", 2)[0] for k in res}), 3)        # three distinct keys, even for the same name
        dash_file = next(v for k, v in files.items() if k.endswith(".lvdash.json"))
        self.assertNotIn(b"sandbox_", dash_file)                                          # the project's own table is made unqualified
        self.assertTrue(any("unqualified" in n for n in notes))
        pipe = next(v for k, v in files.items() if k.startswith("resources/pipeline_")).decode()
        self.assertIn("serverless: true", pipe)
        self.assertIn("orders_by_site.sql", pipe)
        b = yaml.safe_load(files["databricks.yml"])
        self.assertNotIn("run_as", b["targets"]["prod"])                                  # a bundle with an app cannot use run_as
        root = Path(tempfile.mkdtemp()) / name
        for pth, data in files.items():
            f = root / pth
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)
        os.environ.pop("SENSITIVITY_SOURCE", None)
        _, results = run_all(root)
        self.assertEqual([(r.id, r.detail) for r in results if not r.ok and r.level == "error"], [])


if __name__ == "__main__":
    unittest.main()
