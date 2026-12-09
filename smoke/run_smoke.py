"""Smoke test after a deploy. Usage: run_smoke.py <asset_dir> <target>

Works for single assets (kind dashboard, app) and for project bundles (kind project), which hold any mix of assets.
  Dashboard: every dataset query runs as the deploying service principal and returns rows.
  App: the app is started, reports RUNNING, and answers /health with 200. A Lakebase app opens its database
       at start-up (schema creation), so RUNNING plus /health also proves the Lakebase connection.
  Jobs, pipelines: no smoke test yet; the run says so instead of passing silently.
Uses the Databricks SDK; authentication comes from the environment (stored OAuth secret in the demo, GitHub OIDC in the target design).
"""
import json
import pathlib
import subprocess
import sys

import requests
import yaml
from databricks.sdk import WorkspaceClient

asset = pathlib.Path(sys.argv[1])
target = sys.argv[2]
meta = yaml.safe_load((asset / "asset.yml").read_text(encoding="utf-8"))
bundle = yaml.safe_load((asset / "databricks.yml").read_text(encoding="utf-8"))
vars_ = bundle["targets"][target]["variables"]
w = WorkspaceClient()
failed, notes = [], []


def resource_keys(kind_key):
    keys = []
    for p in sorted((asset / "resources").glob("*.yml")):
        body = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("resources") or {}
        keys += list((body.get(kind_key) or {}).keys())
    return keys


def smoke_dashboards():
    for lvdash in sorted((asset / "src").rglob("*.lvdash.json")):
        for ds in json.loads(lvdash.read_text(encoding="utf-8"))["datasets"]:
            sql = "".join(ds["queryLines"])
            res = w.statement_execution.execute_statement(
                warehouse_id=vars_["warehouse_id"], statement="SELECT * FROM (%s) LIMIT 5" % sql, wait_timeout="50s")
            rows = (res.result.data_array if res.result else None) or []
            ok = res.status.state.value == "SUCCEEDED" and len(rows) > 0
            print("%s dashboard %s, dataset %s: %d row(s)" % ("PASS" if ok else "FAIL", lvdash.stem, ds["name"], len(rows)))
            if not ok:
                failed.append("%s/%s" % (lvdash.stem, ds["name"]))


def smoke_app(key):
    out = subprocess.run(["databricks", "bundle", "validate", "-t", target, "-o", "json"], cwd=asset, check=True,
                         capture_output=True, text=True).stdout
    name = json.loads(out)["resources"]["apps"][key]["name"]
    subprocess.run(["databricks", "bundle", "run", key, "-t", target], cwd=asset, check=True)
    app = w.apps.get(name)
    state = app.app_status.state.value if app.app_status else "UNKNOWN"
    ok = state == "RUNNING"
    print("%s app %s: %s" % ("PASS" if ok else "FAIL", name, state))
    if not ok:
        failed.append(name)
        return
    r = requests.get(app.url.rstrip("/") + "/health", headers=w.config.authenticate(), timeout=60)
    ok = r.status_code == 200
    print("%s app %s /health: HTTP %s" % ("PASS" if ok else "FAIL", name, r.status_code))
    if not ok:
        failed.append(name + "/health")


kind = meta["kind"]
if kind in ("dashboard", "project"):
    smoke_dashboards()
if kind == "app":
    smoke_app(resource_keys("apps")[0])
elif kind == "project":
    for key in resource_keys("apps"):
        smoke_app(key)
for other in ("jobs", "pipelines"):
    if kind == "project" and resource_keys(other):
        notes.append("no smoke test for %s yet: %s" % (other, ", ".join(resource_keys(other))))
for n in notes:
    print("NOTE " + n)
if not failed and not any([kind in ("dashboard", "app"), resource_keys("dashboards"), resource_keys("apps")]):
    print("FAIL nothing was smoke tested for this asset")
    failed.append("nothing tested")
sys.exit(1 if failed else 0)
