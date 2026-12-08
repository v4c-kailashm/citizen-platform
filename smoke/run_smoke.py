"""Smoke test after a deploy. Usage: run_smoke.py <asset_dir> <target>

Dashboard: every dataset query runs as the deploying service principal and returns rows.
App: the app is started and reports a running state.
Uses the Databricks SDK; authentication comes from the environment (GitHub OIDC in CI).
"""
import json
import pathlib
import subprocess
import sys

import yaml
from databricks.sdk import WorkspaceClient

asset = pathlib.Path(sys.argv[1])
target = sys.argv[2]
meta = yaml.safe_load((asset / "asset.yml").read_text(encoding="utf-8"))
bundle = yaml.safe_load((asset / "databricks.yml").read_text(encoding="utf-8"))
vars_ = bundle["targets"][target]["variables"]
w = WorkspaceClient()
failed = []

if meta["kind"] == "dashboard":
    lvdash = next((asset / "src").glob("*.lvdash.json"))
    for ds in json.loads(lvdash.read_text(encoding="utf-8"))["datasets"]:
        sql = "".join(ds["queryLines"])
        res = w.statement_execution.execute_statement(
            warehouse_id=vars_["warehouse_id"], statement="SELECT * FROM (%s) LIMIT 5" % sql, wait_timeout="50s")
        rows = (res.result.data_array if res.result else None) or []
        ok = res.status.state.value == "SUCCEEDED" and len(rows) > 0
        print("%s dataset %s: %d row(s)" % ("PASS" if ok else "FAIL", ds["name"], len(rows)))
        if not ok:
            failed.append(ds["name"])
elif meta["kind"] == "app":
    key = next(iter(next(iter(asset.glob("resources/*.app.yml"))).read_text(encoding="utf-8").split("apps:")[1].split(":")[0].split()))
    subprocess.run(["databricks", "bundle", "run", key, "-t", target], cwd=asset, check=True)
    app = w.apps.get(vars_["app_name"])
    ok = app.app_status.state.value == "RUNNING"
    print("%s app %s: %s" % ("PASS" if ok else "FAIL", vars_["app_name"], app.app_status.state.value))
    if not ok:
        failed.append(vars_["app_name"])

sys.exit(1 if failed else 0)
