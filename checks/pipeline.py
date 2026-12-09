"""Checks for Lakeflow Spark Declarative Pipelines (resources/pipelines)."""
from .model import Result


def _pipeline_resource(ctx):
    for res in ctx["resources"]:
        for p in (res.get("resources", {}).get("pipelines") or {}).values():
            return p
    return {}


def _is_var(value, name):
    return str(value or "").strip() == "${var.%s}" % name


def p01_declared(ctx):
    p, problems = _pipeline_resource(ctx), []
    if not p:
        problems.append("no pipeline under resources: -> pipelines:")
    elif not p.get("libraries"):
        problems.append("pipeline has no libraries")
    return Result("P01", "Pipeline is declared with its transformation code", "error", not problems, "; ".join(problems),
                  "Export the pipeline again from the promote portal, or add libraries pointing at ../src/<project>/*.py.")


def p02_catalog_schema(ctx):
    """v2 layout: catalog must be ${var.citizen_catalog} (staging_<domain> on the staging workspace,
    prod_<domain> on the prod workspace) and schema must be ${var.citizen_schema} (the project name)."""
    p, problems = _pipeline_resource(ctx), []
    if p:
        if not _is_var(p.get("catalog"), "citizen_catalog"):
            problems.append("catalog is a fixed value: %s (expected ${var.citizen_catalog})" % p.get("catalog"))
        if not _is_var(p.get("schema"), "citizen_schema"):
            problems.append("schema is a fixed value: %s (expected ${var.citizen_schema})" % p.get("schema"))
    return Result("P02", "Catalog and schema are set per target", "error", not problems, "; ".join(problems),
                  "Set catalog: ${var.citizen_catalog} and schema: ${var.citizen_schema}; each target then points at its staging_<domain>/prod_<domain> catalog and the project schema.")


def p03_serverless(ctx):
    """Fixed clusters are not portable across workspaces; the platform runs pipelines serverless."""
    p = _pipeline_resource(ctx)
    fixed = p.get("clusters") or []
    return Result("P03", "Pipeline runs on serverless compute", "warn", not fixed,
                  "" if not fixed else "pipeline pins %d cluster(s)" % len(fixed),
                  "Remove the clusters block and let the pipeline run on serverless; fixed clusters do not exist in staging/prod.")


def p04_development_off(ctx):
    p = _pipeline_resource(ctx)
    dev = p.get("development")
    return Result("P04", "Development mode is off", "error", dev is not True, "" if dev is not True else "development: true",
                  "Remove development: true. It reuses dev compute and skips production retries.")


def p05_continuous(ctx):
    """Continuous pipelines run 24/7 and cost real money; they need an explicit opt-in."""
    p = _pipeline_resource(ctx)
    on = p.get("continuous") is True
    ok = (not on) or bool(ctx["meta"].get("approved_continuous"))
    return Result("P05", "Continuous mode is approved", "warn", ok,
                  "" if ok else "pipeline is continuous but asset.yml has no approved_continuous",
                  "If the pipeline really must process data as it lands, set approved_continuous: true in asset.yml; otherwise use a triggered pipeline.")


PIPELINE = [p01_declared, p02_catalog_schema, p03_serverless, p04_development_off, p05_continuous]
