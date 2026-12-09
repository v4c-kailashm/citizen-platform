"""Checks for Lakeflow Jobs (resources/jobs)."""
import re
from .model import Result

# a plain personal address (e.g. someone@company.com); group aliases like
# accounting-users@ and accounting-leads@ end in -users@ / -leads@
PERSONAL_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+$")

TASK_KINDS = ("notebook_task", "pipeline_task", "spark_python_task", "spark_jar_task", "sql_task", "for_each_task", "run_job_task", "dbt_task")


def _job_resource(ctx):
    for res in ctx["resources"]:
        for j in (res.get("resources", {}).get("jobs") or {}).values():
            return j
    return {}


def j01_tasks(ctx):
    j, problems = _job_resource(ctx), []
    tasks = j.get("tasks") or []
    if not tasks:
        problems.append("job has no tasks")
    for t in tasks:
        name = t.get("task_key") or "?"
        if not any(k in t for k in TASK_KINDS):
            problems.append("task %s has no known task type" % name)
            continue
        nb = (t.get("notebook_task") or {}).get("notebook_path")
        if nb and not (nb.startswith("../src/") or nb.startswith("${workspace.")):
            problems.append("task %s hard-codes notebook path %s" % (name, nb))
        if t.get("pipeline_task") and t["pipeline_task"].get("pipeline_name") is None:
            problems.append("task %s references a pipeline by no name" % name)
    return Result("J01", "Tasks resolve inside the bundle", "error", not problems, "; ".join(problems[:3]),
                  "Point notebook tasks at ../src/<project>/<file>.py (the portal export does this) and pipeline tasks at the pipeline's resource name.")


def j02_retries(ctx):
    j, problems = _job_resource(ctx), []
    for t in (j.get("tasks") or []):
        r = t.get("max_retries") or 0
        if int(r) < 1:
            problems.append("task %s has no retries" % (t.get("task_key") or "?"))
    return Result("J02", "Tasks retry on failure", "warn", not problems, ", ".join(problems),
                  "Set max_retries: 1 (or more) with a short retry period, so a transient failure does not page anyone.")


def j03_schedule(ctx):
    j = _job_resource(ctx)
    has = any(j.get(k) for k in ("schedule", "trigger", "continuous"))
    if not has:
        triggered = any(t.get("run_job_task") for t in (j.get("tasks") or []))
        has = triggered  # runs as part of a parent job
    return Result("J03", "Job runs on a schedule or trigger", "warn", has, "" if has else "no schedule, trigger, or parent job",
                  "Add a schedule or trigger in the job resource, or run it from a parent job, so it is not forgotten after the merge.")


def j04_alerts(ctx):
    """Failure alerts must reach the domain group, never one person's inbox."""
    j = _job_resource(ctx)
    emails = ((j.get("email_notifications") or {}).get("on_failure") or [])
    personal = []
    for e in emails:
        if not e:
            continue
        local = e.split('@')[0].lower()
        if local.endswith(('-users', '-leads', '-team', '-oncall')):
            continue  # a domain group alias, e.g. accounting-users@v4c.ai
        if PERSONAL_EMAIL.match(e):
            personal.append(e)
    problems = personal or (['no failure notifications'] if not emails else [])
    return Result("J04", "Failures alert the domain group", "warn", not problems, "; ".join(problems[:3]),
                  "Set email_notifications.on_failure to the domain's Entra group (e.g. accounting-users@) instead of a personal address.")


def j05_queue(ctx):
    j = _job_resource(ctx)
    q = j.get("queue")
    return Result("J05", "Runs queue instead of being skipped", "warn", bool(q and q.get("enabled")),
                  "" if q and q.get("enabled") else "queue is not enabled",
                  "Set queue: {enabled: true} so overlapping runs wait their turn rather than failing on the concurrency limit.")


JOB = [j01_tasks, j02_retries, j03_schedule, j04_alerts, j05_queue]
