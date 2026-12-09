import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from checks.engine import run_all  # noqa: E402

SAMPLES = HERE.parent / "samples"

GOOD_JOB = {"resources": {"jobs": {"nightly": {
    "name": "nightly",
    "queue": {"enabled": True},
    "schedule": {"quartz_cron_expression": "0 0 2 * * ?", "timezone_id": "UTC"},
    "email_notifications": {"on_failure": ["accounting-users@v4c.ai"]},
    "tasks": [{"task_key": "load", "max_retries": 1, "notebook_task": {"notebook_path": "../src/proj/load.py"}}],
}}}}
GOOD_PIPELINE = {"resources": {"pipelines": {"etl": {
    "name": "etl",
    "catalog": "${var.citizen_catalog}",
    "schema": "${var.citizen_schema}",
    "libraries": [{"file": {"path": "../src/proj/etl.py"}}],
}}}}


def make(kind, resource, **meta):
    tmp = Path(tempfile.mkdtemp()) / "asset"
    shutil.copytree(SAMPLES / "good_app", tmp)
    for p in (tmp / "resources").glob("*.yml"):
        p.unlink()
    m = yaml.safe_load((tmp / "asset.yml").read_text(encoding="utf-8"))
    m["kind"] = kind
    m.update(meta)
    (tmp / "asset.yml").write_text(yaml.safe_dump(m), encoding="utf-8")
    (tmp / "resources" / ("x.%s.yml" % kind)).write_text(yaml.safe_dump(resource), encoding="utf-8")
    return tmp


def failed(asset, prefix):
    _, results = run_all(asset)
    return {r.id for r in results if r.id.startswith(prefix) and not r.ok}


def variant(base, fn):
    import copy
    d = copy.deepcopy(base)
    fn(d)
    return d


class JobChecks(unittest.TestCase):
    def test_good_job_passes(self):
        self.assertEqual(failed(make("job", GOOD_JOB), "J"), set())

    def test_bad_job_fails_each_check(self):
        def bad(d):
            j = d["resources"]["jobs"]["nightly"]
            j.pop("schedule")
            j.pop("queue")
            j["email_notifications"]["on_failure"] = ["someone@v4c.ai"]
            j["tasks"] = [{"task_key": "load", "notebook_task": {"notebook_path": "/Users/x/load"}}]
        self.assertEqual(failed(make("job", variant(GOOD_JOB, bad)), "J"), {"J01", "J02", "J03", "J04", "J05"})

    def test_job_without_tasks_fails_j01(self):
        d = variant(GOOD_JOB, lambda x: x["resources"]["jobs"]["nightly"].update(tasks=[]))
        self.assertIn("J01", failed(make("job", d), "J"))


class PipelineChecks(unittest.TestCase):
    def test_good_pipeline_passes(self):
        self.assertEqual(failed(make("pipeline", GOOD_PIPELINE), "P"), set())

    def test_bad_pipeline_fails_each_check(self):
        def bad(d):
            p = d["resources"]["pipelines"]["etl"]
            p.update(catalog="staging_accounting", schema="x", development=True, continuous=True,
                     clusters=[{"label": "default"}], libraries=[])
        self.assertEqual(failed(make("pipeline", variant(GOOD_PIPELINE, bad)), "P"), {"P01", "P02", "P03", "P04", "P05"})

    def test_continuous_is_allowed_when_approved(self):
        d = variant(GOOD_PIPELINE, lambda x: x["resources"]["pipelines"]["etl"].update(continuous=True))
        self.assertEqual(failed(make("pipeline", d, approved_continuous=True), "P"), set())


if __name__ == "__main__":
    unittest.main()
