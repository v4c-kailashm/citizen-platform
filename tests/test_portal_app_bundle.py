"""The portal builds a promotable bundle for an app that uses Lakebase (no run_as, per-target Lakebase vars, names under 30)."""
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "portal"))
sys.path.insert(0, str(ROOT))

import app as portal  # noqa: E402

APP_RES = ("resources:\n  apps:\n    fieldops-orders:\n      name: ${var.app_fieldops-orders}\n      description: fieldops-orders\n"
           "      source_code_path: ../src/fieldops-orders\n      user_api_scopes:\n        - sql\n      resources:\n"
           "        - name: warehouse\n          sql_warehouse:\n            id: ${var.warehouse_id}\n            permission: CAN_USE\n"
           "        - name: postgres\n          postgres:\n            branch: ${var.lakebase_branch}\n"
           "            database: ${var.lakebase_database}\n            permission: CAN_CONNECT_AND_CREATE\n")


class AppBundle(unittest.TestCase):
    def build(self):
        def fake_export(w, kind, aid, key, scope=None):
            return "fieldops-orders", {"%s/app.py" % key: b"print('hi')\n", "%s/app.yaml" % key: b"command: []\n",
                                       "%s/requirements.txt" % key: b"flask==3.0.3\n"}, APP_RES, []
        portal.export_asset, portal.client = fake_export, lambda: None
        return portal.build_project_bundle("fieldops", "fieldops-orders", [("app", "fieldops-orders")], "o", "b", "t")

    def test_bundle_shape(self):
        name, files, _ = self.build()
        b = yaml.safe_load(files["databricks.yml"])
        self.assertNotIn("staging", b["targets"])      # v4: no permanent staging, the validation run is the pre-merge step
        self.assertNotIn("run_as", b["targets"]["prod"])
        self.assertEqual(b["targets"]["prod"]["mode"], "production")
        self.assertEqual(b["targets"]["prod"]["variables"]["lakebase_branch"], "projects/fieldops-orders-prod/branches/production")
        self.assertEqual(b["targets"]["prod"]["variables"]["app_fieldops-orders"], "fieldops-orders-prod")
        self.assertIn("lakebase_data: start_empty", files["asset.yml"].decode())

    def test_checks_pass(self):
        from checks.engine import run_all
        name, files, _ = self.build()
        root = Path(tempfile.mkdtemp()) / name
        for p, data in files.items():
            f = root / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)
        import os
        os.environ.pop("SENSITIVITY_SOURCE", None)
        _, results = run_all(root)
        bad = [(r.id, r.detail) for r in results if not r.ok and r.level == "error"]
        self.assertEqual(bad, [])

    def test_password_variable_ok_but_literal_fails(self):
        import re
        from checks.common import PY_LITERAL, SECRET_PATTERNS
        self.assertIsNone(re.search(PY_LITERAL, "conn = connect(user=u, password=token, sslmode='require')"))
        self.assertIsNotNone(re.search(PY_LITERAL, 'conn = connect(user=u, password="hunter2hunter2")'))
        # outside Python files the strict rule still applies
        self.assertIsNotNone(re.search(SECRET_PATTERNS["hard-coded password or secret"], "password: hunter2hunter2"))

    def test_long_names_fit(self):
        self.assertLessEqual(len(portal._app_name("field-operations-tracker", "orders-with-notes-and-photos", "prod")), 30)


if __name__ == "__main__":
    unittest.main()
