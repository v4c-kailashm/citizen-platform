# Sandbox validation gate (pre-merge). Canonical home: v4c-kailashm/citizen-platform smoke/.
"""Sandbox validation gate (pre-merge). Usage: run_sandbox_validation.py <asset_dir>

The validation run replaces staging as the pre-merge step: the project bundle is deployed into a
THROWAWAY schema inside sandbox_<domain> in this (sandbox) workspace, the full smoke suite
(run_smoke.py: DDL, dashboards, apps, jobs, pipelines, data checks, determinism) runs against it as
the authenticating service principal, and the schema is deleted afterwards no matter what happened.
Pipeline NAMES are workspace-global (unlike tables and schemas), so the validation target renames
them into unique per-run names - a project's real pipeline must never block its own validation.
The validation copies also run ONE-SHOT (continuous: false): a serverless pipeline with materialized
views auto-starts a refresh on deploy, and the smoke suite's own update would queue behind that - two
back-to-back full refreshes for one tiny dataset, more than double the wall time.

Everything happens in the workspace the environment authenticates to (DATABRICKS_HOST etc.), so in
CI point those variables at the sandbox workspace with the domain service principal. Optional
SMOKE_WAREHOUSE_ID selects the SQL warehouse (otherwise the first warehouse is used). Determinism
is opt-in: SMOKE_CHECK_DETERMINISM=1 makes the smoke suite re-run jobs and pipelines and compare
output fingerprints - it roughly doubles validation time, so routine pull-request pushes skip it.
"""
import os
import pathlib
import re
import subprocess
import sys
import time

import yaml
from databricks.sdk import WorkspaceClient

asset = pathlib.Path(sys.argv[1]).resolve()
meta = yaml.safe_load((asset / "asset.yml").read_text(encoding="utf-8"))
dom = meta["domain"]
project = meta.get("project") or asset.name
s = re.sub(r"[^a-z0-9]+", "_", project.lower()).strip("_")
cat = "sandbox_%s" % dom
stamp = int(time.time())
schema = "validation_%s_%d" % (s, stamp)

w = WorkspaceClient()
db = asset / "databricks.yml"
backup = db.read_text(encoding="utf-8")

wh = os.environ.get("SMOKE_WAREHOUSE_ID") or os.environ.get("DATABRICKS_WAREHOUSE_ID")
if not wh:
    warehouses = list(w.warehouses.list())
    if not warehouses:
        sys.exit("FAIL no SQL warehouse in the sandbox workspace - set SMOKE_WAREHOUSE_ID")
    wh = warehouses[0].id

# App names: lowercase letters, digits and hyphens, at most 30 characters, unique per run.
appvars = {}
pipevars = {}   # {resource key: unique pipeline name}; see the per-target override below
for p in sorted((asset / "resources").glob("*.yml")):
    body = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("resources") or {}
    for k, spec in ((body.get("pipelines") or {}) or {}).items():
        # Pipeline names are workspace-global: deploying the validation copy with the project's real
        # name dies with 409 RESOURCE_CONFLICT once the real pipeline exists in the workspace. Give
        # every pipeline a unique per-run name, the same scheme the apps already use.
        orig = str((spec or {}).get("name") or k)
        tail = "-%d" % (stamp % 10**6)
        base = re.sub(r"[^a-z0-9]+", "-", orig.lower()).strip("-")
        pipevars[k] = ("v-" + base)[:60 - len(tail)].rstrip("-") + tail
    for k in ((body.get("apps") or {}) or {}):
        tail = "-%d" % (stamp % 10**6)
        base = re.sub(r"[^a-z0-9]+", "-", k.lower()).strip("-")
        appvars["app_%s" % k] = ("v-" + base)[:30 - len(tail)].rstrip("-") + tail

print("sandbox validation: catalog %s, throwaway schema %s, warehouse %s" % (cat, schema, wh))
rc = 1
try:
    w.schemas.create(catalog_name=cat, name=schema,
                     comment="throwaway validation schema for %s - deleted after the run" % project)
    doc = yaml.safe_load(backup)
    # Start from the variables of the staging target (older bundles) or the prod target (v4 bundles, no staging) so every
    # declared variable has a value (hosts, Lakebase paths...). Lakebase: the sandbox keeps its own project per app,
    # named like the staging or prod one with -sbx in place of -stg / -prod.
    tgts = doc.get("targets") or {}
    src = tgts.get("staging") or tgts.get("prod") or {}
    base_vars = dict(src.get("variables") or {})
    for k, v in list(base_vars.items()):
        if k.startswith("lakebase_"):
            base_vars[k] = re.sub(r"-(stg|prod)(?=/|$)", "-sbx", str(v))
    tgt = {
        "mode": "production",
        "workspace": {"host": w.config.host,
                      "root_path": "/Workspace/citizen/%s/validation/%s" % (dom, schema)},
        "variables": {**base_vars, "warehouse_id": wh, "citizen_catalog": cat, "citizen_schema": schema, **appvars},
    }
    if pipevars:
        # Per-target resource override: the validation copies of the pipelines get unique names, so
        # they can never collide with (or leak onto) the project's real pipelines. continuous: False
        # makes them one-shot: a serverless pipeline with materialized views auto-starts a refresh
        # right when the deploy creates it, and the smoke suite then triggers its own update, which
        # queues behind the auto-started one - two back-to-back full refreshes of the same tiny
        # dataset (observed: >15 min wall time, then the SMOKE_TIME_LIMIT_SECONDS TIMEOUT failure).
        # Validation only needs the one refresh the smoke suite runs and polls.
        tgt["resources"] = {"pipelines": {k: {"name": n, "continuous": False} for k, n in pipevars.items()}}
    doc.setdefault("targets", {})["sandbox-validation"] = tgt
    db.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    subprocess.run(["databricks", "bundle", "deploy", "-t", "sandbox-validation"], cwd=asset, check=True)
    # Determinism (SMOKE_CHECK_DETERMINISM=1) is inherited from the environment instead of forced here:
    # the caller decides whether jobs and pipelines run a second time for the fingerprint comparison.
    # It roughly doubles validation time, so routine pull-request pushes skip it; the portal's
    # owner-triggered validation run keeps it on as the final gate.
    env = dict(os.environ)
    rc = subprocess.run([sys.executable, str(pathlib.Path(__file__).resolve().parent / "run_smoke.py"),
                         str(asset), "sandbox-validation"], env=env).returncode
finally:
    # Destroy FIRST, while databricks.yml still holds the sandbox-validation target. Restoring the file before the destroy
    # made it fail silently ("no such target") and left the deployed dashboards and apps behind.
    try:
        d = subprocess.run(["databricks", "bundle", "destroy", "-t", "sandbox-validation", "--auto-approve"],
                           cwd=asset, capture_output=True, text=True, timeout=600)
        if d.returncode != 0:
            print("WARN bundle destroy failed (exit %d), deployed resources may linger: %s" % (d.returncode, (d.stdout + d.stderr)[-600:]))
        else:
            print("destroyed the validation deployment")
    except Exception as e:
        print("WARN bundle destroy did not finish (%s) - deployed resources may linger" % e)
    db.write_text(backup, encoding="utf-8")
    try:
        w.schemas.delete(full_name="%s.%s" % (cat, schema))
        print("deleted throwaway schema %s.%s" % (cat, schema))
    except Exception as e:
        print("WARN could not delete %s.%s: %s" % (cat, schema, e))
sys.exit(rc)
