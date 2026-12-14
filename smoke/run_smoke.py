# Smoke v2: jobs, pipelines, DDL, data checks, determinism + sandbox validation target support.
# Canonical home: v4c-kailashm/citizen-platform smoke/run_smoke.py (push pending GitHub connector access).
"""Smoke test after a deploy. Usage: run_smoke.py <asset_dir> <target>

Works for single assets (kind dashboard, app) and for project bundles (kind project), which hold any mix of assets.
  Dashboard: every dataset query runs as the deploying service principal and returns rows.
  App: the app is started, reports RUNNING, and answers /health with 200. A Lakebase app opens its database
       at start-up (schema creation), so RUNNING plus /health also proves the Lakebase connection.
  DDL: the project's src/**/*.sql files run first (target variables substituted), so the dashboards and the
       data checks below can query the tables the project creates.
  Job: the deployed job runs (w.jobs.run_now), must terminate SUCCESS within SMOKE_TIME_LIMIT_SECONDS
       (default 1800); the duration is reported against that limit.
  Pipeline: the deployed pipeline gets an update (w.pipelines.start_update) and must reach COMPLETED within
       the same limit.
  Data: every table the deploy owns in ${var.citizen_catalog}.${var.citizen_schema} is probed - expected
       columns from the DDL when there is one, row counts, NULLs per column, full-row duplicates.
  Determinism: with SMOKE_CHECK_DETERMINISM=1 jobs and pipelines run a second time and every output table
       must fingerprint identically (same input -> same output).
The target can be staging, prod, or the sandbox validation target that run_sandbox_validation.py deploys
into a throwaway schema. Auth comes from the environment, so everything runs as the deploying service
principal, inside the time limit.
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import time

import requests
import yaml
from databricks.sdk import WorkspaceClient

asset = pathlib.Path(sys.argv[1])
target = sys.argv[2]
meta = yaml.safe_load((asset / "asset.yml").read_text(encoding="utf-8"))
bundle = yaml.safe_load((asset / "databricks.yml").read_text(encoding="utf-8"))
vars_ = bundle["targets"][target]["variables"]
w = WorkspaceClient()
failed, notes, tested = [], [], 0

TIME_LIMIT = int(os.environ.get("SMOKE_TIME_LIMIT_SECONDS", "1800"))
DETERMINISM = os.environ.get("SMOKE_CHECK_DETERMINISM", "") == "1"
POLL_S = 5   # poll jobs/pipelines every 5s (was 10): tighter feedback, faster TIMEOUT detection


def resources():
    '''{kind: {key: body}} across the bundle's resource files.'''
    out = {}
    for p in sorted((asset / "resources").glob("*.yml")):
        body = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("resources") or {}
        for kind, items in (body or {}).items():
            for k, v in ((items or {}) or {}).items():
                out.setdefault(kind, {})[k] = v or {}
    return out


def resource_keys(kind_key):
    return sorted(resources().get(kind_key, {}))


def subst(s):
    return re.sub(r"\$\{var\.(\w+)\}", lambda m: str(vars_.get(m.group(1), m.group(0))), str(s))


def q(name):
    """Backtick-quote each part of a dotted name: schemas like project-a contain hyphens."""
    return ".".join("`%s`" % part.replace("`", "") for part in str(name).split("."))


def sql(statement):
    res = w.statement_execution.execute_statement(
        warehouse_id=vars_["warehouse_id"], statement=statement, wait_timeout="50s")
    if res.status.state.value != "SUCCEEDED":
        raise RuntimeError("statement failed: %s" % (getattr(res.status, "error", None) or res.status.state))
    return (res.result.data_array if res.result else None) or []


# ------------------------------------------------------------------ DDL, dashboards, apps
def smoke_ddl():
    global tested
    for p in sorted((asset / "src").rglob("*.sql")):
        tested += 1
        try:
            sql(subst(p.read_text(encoding="utf-8")).strip().rstrip(";"))
            print("PASS ddl %s executed" % p.relative_to(asset))
        except Exception as e:
            print("FAIL ddl %s: %s" % (p.relative_to(asset), e))
            failed.append("ddl:%s" % p.name)


def smoke_dashboards():
    global tested
    for lvdash in sorted((asset / "src").rglob("*.lvdash.json")):
        for ds in json.loads(lvdash.read_text(encoding="utf-8"))["datasets"]:
            text = "".join(ds["queryLines"])
            res = w.statement_execution.execute_statement(
                warehouse_id=vars_["warehouse_id"], statement="SELECT * FROM (%s) LIMIT 5" % text, wait_timeout="50s")
            rows = (res.result.data_array if res.result else None) or []
            ok = res.status.state.value == "SUCCEEDED" and len(rows) > 0
            tested += 1
            print("%s dashboard %s, dataset %s: %d row(s)" % ("PASS" if ok else "FAIL", lvdash.stem, ds["name"], len(rows)))
            if not ok:
                failed.append("%s/%s" % (lvdash.stem, ds["name"]))


def smoke_app(key):
    global tested
    tested += 1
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


# ------------------------------------------------------------------ jobs
def deployed_job_id(name):
    for j in w.jobs.list(name=name):
        return j.job_id
    return None


def run_job(job_id):
    '''Trigger a job and wait for termination. Returns (result_state, seconds).'''
    started = time.time()
    w.jobs.run_now(int(job_id))
    time.sleep(5)
    rid = None
    for r in w.jobs.list_runs(job_id=int(job_id), limit=10):
        lc = (r.state.life_cycle_state.value if r.state and r.state.life_cycle_state else "") or ""
        if lc in ("QUEUED", "PENDING", "RUNNING", "BLOCKED", "TERMINATING"):
            rid = r.run_id
            break
    if rid is None:
        for r in w.jobs.list_runs(job_id=int(job_id), limit=1):
            rid = r.run_id
    if rid is None:
        return "NOT_STARTED", 0
    while time.time() - started < TIME_LIMIT:
        st = w.jobs.get_run(rid).state
        if st and st.result_state is not None:
            return st.result_state.value, int(time.time() - started)
        time.sleep(POLL_S)
    return "TIMEOUT", int(time.time() - started)


def smoke_job(key):
    global tested
    tested += 1
    name = subst((resources().get("jobs", {}).get(key) or {}).get("name") or key)
    jid = deployed_job_id(name)
    if jid is None:
        print("FAIL job %s: no deployed job named '%s' (did the bundle deploy run?)" % (key, name))
        failed.append("job:%s" % key)
        return False
    state, took = run_job(jid)
    ok = state == "SUCCESS"
    print("%s job %s ('%s'): %s in %ds (limit %ds)" % ("PASS" if ok else "FAIL", key, name, state, took, TIME_LIMIT))
    if not ok:
        failed.append("job:%s" % key)
    return ok


# ------------------------------------------------------------------ pipelines
def deployed_pipeline_id(name):
    pids = list(w.pipelines.list_pipelines())
    for p in pids:
        if (p.name or "").lower() == name.lower():
            return p.pipeline_id
    for p in pids:  # serverless pipelines can be missing from the list API; match on catalog+schema
        sp = getattr(p, "spec", None)
        if sp and sp.catalog == vars_["citizen_catalog"] and sp.schema == vars_["citizen_schema"]:
            return p.pipeline_id
    return None


def pipeline_name(key):
    '''The pipeline name as the deploy resolved it: a target's resource override wins over the resource
    file's name (run_sandbox_validation renames pipelines into unique per-run names in its target).'''
    t = ((bundle.get("targets", {}).get(target, {}) or {}).get("resources") or {}).get("pipelines") or {}
    return subst((t.get(key) or resources().get("pipelines", {}).get(key) or {}).get("name") or key)


def run_pipeline(pid):
    '''Start an update and wait for it. Returns (state, seconds).'''
    started = time.time()
    uid = getattr(w.pipelines.start_update(pipeline_id=pid), "update_id", None)
    if not uid:
        return "NOT_STARTED", 0
    while time.time() - started < TIME_LIMIT:
        state = getattr(w.pipelines.get_update(pipeline_id=pid, update_id=uid), "state", None)
        state = state.value if state is not None and not isinstance(state, str) else state
        if state not in (None, "CREATED", "WAITING", "IN_PROGRESS"):
            return state, int(time.time() - started)
        time.sleep(POLL_S)
    return "TIMEOUT", int(time.time() - started)


def smoke_pipeline(key):
    global tested
    tested += 1
    name = pipeline_name(key)
    pid = deployed_pipeline_id(name)
    if pid is None:
        print("FAIL pipeline %s: no deployed pipeline named '%s'" % (key, name))
        failed.append("pipeline:%s" % key)
        return False
    state, took = run_pipeline(pid)
    ok = state == "COMPLETED"
    print("%s pipeline %s ('%s'): %s in %ds (limit %ds)" % ("PASS" if ok else "FAIL", key, name, state, took, TIME_LIMIT))
    if not ok:
        failed.append("pipeline:%s" % key)
    return ok


# ------------------------------------------------------------------ data checks
def output_tables():
    try:
        return list(w.tables.list(catalog_name=vars_["citizen_catalog"], schema_name=vars_["citizen_schema"]))
    except Exception as e:
        notes.append("could not list tables in %s.%s (%s) - data checks skipped"
                     % (vars_.get("citizen_catalog"), vars_.get("citizen_schema"), e))
        return []


def fingerprint():
    '''Order-independent fingerprint of every output table: (rows, SUM(xxhash64(*)).'''
    out = {}
    for t in output_tables():
        row = sql("SELECT COUNT(*), SUM(xxhash64(*)) FROM %s" % q(t.full_name))
        out[t.name.lower()] = (row[0][0], row[0][1]) if row else ("?", "?")
    return out


def expected_columns():
    '''{table: {column: type}} from the project's src DDL files, when it has any.'''
    exp = {}
    for p in sorted((asset / "src").rglob("*.sql")):
        m = re.search(r"CREATE TABLE IF NOT EXISTS\s+\S+\.(\w+)\s*\((.*?)\)\s*USING", p.read_text(encoding="utf-8"), re.S)
        if not m:
            continue
        cols = {}
        for ln in m.group(2).splitlines():
            cm = re.match(r"\s*(\w+)\s+(\w+(?:\([^)]*\))?)", ln)
            if cm:
                cols[cm.group(1).lower()] = cm.group(2).lower()
        if cols:
            exp[m.group(1).lower()] = cols
    return exp


def base_type(t):
    m = re.match(r"\w+", str(t or "").lower())
    return m.group(0) if m else ""


def smoke_data():
    global tested
    exp = expected_columns()
    seen = set()
    for t in output_tables():
        seen.add(t.name.lower())
        cols = {c.name.lower(): (c.type_text or "").lower() for c in (t.columns or [])}
        tag = "table %s" % t.full_name
        if t.name.lower() in exp:
            want = exp[t.name.lower()]
            missing = sorted(set(want) - set(cols))
            drift = sorted(k for k in want if k in cols and base_type(cols[k]) != base_type(want[k]))
            ok = not missing and not drift
            tested += 1
            print("%s %s columns vs DDL: %s" % ("PASS" if ok else "FAIL", tag,
                  "match" if ok else "missing %s, type drift %s" % (missing, drift)))
            if not ok:
                failed.append("columns:%s" % t.name)
        rows = sql("SELECT COUNT(*) FROM %s" % q(t.full_name))
        n = int(rows[0][0]) if rows else 0
        if n == 0:
            notes.append("%s has 0 rows (expected when the DDL creates the table empty)" % tag)
            continue
        names = list(cols)
        counts = [int(x) for x in sql("SELECT %s FROM %s"
                    % (", ".join("SUM(CASE WHEN %s IS NULL THEN 1 ELSE 0 END)" % q(c) for c in names), q(t.full_name)))[0]]
        allnull = [k for k, v in zip(names, counts) if v >= n]
        partial = ["%s=%d" % (k, v) for k, v in zip(names, counts) if 0 < v < n]
        tested += 1
        if allnull:
            print("FAIL %s NULL probe: fully-NULL column(s) %s" % (tag, ", ".join(allnull)))
            failed.append("nulls:%s" % t.name)
        else:
            print("PASS %s NULL probe: %s" % (tag, "none" if not partial else ", ".join(partial) + " (partial, reported)"))
        d = int(sql("SELECT COUNT(*) FROM (SELECT DISTINCT * FROM %s)" % q(t.full_name))[0][0])
        tested += 1
        if d < n:
            msg = "%s duplicates: %d of %d row(s) are exact duplicates" % (tag, n - d, n)
            if getattr(t, "table_constraints", None):
                print("FAIL " + msg + " and the table declares a primary key")
                failed.append("duplicates:%s" % t.name)
            else:
                notes.append(msg + "; no primary key declared, reported only")
        else:
            print("PASS %s duplicates: none" % tag)
        print("INFO %s: %d row(s), %d column(s)" % (tag, n, len(names)))
    for m in sorted(set(exp) - seen):
        tested += 1
        print("FAIL table %s from the DDL was not created" % m)
        failed.append("missing:%s" % m)


# ------------------------------------------------------------------ run
kind = meta["kind"]
smoke_ddl()

# Jobs and pipelines run first: the tables a project's dashboards and apps read exist only after they run.
job_keys = resource_keys("jobs") if kind in ("project", "job") else []
pipe_keys = resource_keys("pipelines") if kind in ("project", "pipeline") else []
for key in job_keys:
    smoke_job(key)
for key in pipe_keys:
    smoke_pipeline(key)

if kind in ("dashboard", "project") and not failed:
    smoke_dashboards()
if not failed:
    if kind == "app":
        smoke_app(resource_keys("apps")[0])
    elif kind == "project":
        for key in resource_keys("apps"):
            smoke_app(key)

if DETERMINISM and (job_keys or pipe_keys) and not any(f.startswith(("job:", "pipeline:")) for f in failed):
    before = fingerprint()
    for key in job_keys:
        smoke_job(key)
    for key in pipe_keys:
        smoke_pipeline(key)
    after = fingerprint()
    drift = sorted("%s: %s vs %s" % (t, before.get(t), after[t]) for t in after if before.get(t) != after[t])
    tested += 1
    if drift:
        print("FAIL determinism: %d output table(s) differ across two identical runs: %s" % (len(drift), "; ".join(drift)))
        failed.append("determinism")
    else:
        print("PASS determinism: %d output table(s) identical across two runs" % len(after))

if kind in ("project", "table", "job", "pipeline") and "citizen_schema" in vars_:
    smoke_data()

for n in notes:
    print("NOTE " + n)
if not failed and tested == 0:
    print("FAIL nothing was smoke tested for this asset")
    failed.append("nothing tested")
sys.exit(1 if failed else 0)
