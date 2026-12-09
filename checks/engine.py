import json
from pathlib import Path
import yaml
from .common import COMMON
from .dashboard import DASHBOARD
from .app import APP
from .pipeline import PIPELINE
from .job import JOB
from . import sensitivity

PLATFORM = Path(__file__).resolve().parent.parent


def build_context(asset):
    asset = Path(asset)
    meta = yaml.safe_load((asset / "asset.yml").read_text(encoding="utf-8")) if (asset / "asset.yml").exists() else {}
    bundle = yaml.safe_load((asset / "databricks.yml").read_text(encoding="utf-8")) if (asset / "databricks.yml").exists() else {}
    resources = [yaml.safe_load(p.read_text(encoding="utf-8")) or {} for p in sorted((asset / "resources").glob("*.yml"))]
    pol = json.loads((PLATFORM / "policy" / "allowed_sources.json").read_text(encoding="utf-8"))
    sens = sensitivity.load(PLATFORM, pol, bundle or {})
    return dict(asset=asset, meta=meta or {}, bundle=bundle or {}, resources=resources, policy=pol, sensitivity=sens)


RES_KEYS = (("dashboards", "dashboard"), ("apps", "app"), ("pipelines", "pipeline"), ("jobs", "job"))


def _per_asset(ctx, by_kind):
    """Project bundles: run each asset kind's checks once per resource file, so every dashboard, app,
    pipeline and job is checked (not just the first). A check fails if it fails for any asset."""
    merged = {}
    for res in ctx["resources"]:
        body = res.get("resources") or {}
        for rk, kind in RES_KEYS:
            for key in (body.get(rk) or {}):
                one = dict(ctx, resources=[{"resources": {rk: {key: body[rk][key]}}}])
                for check in by_kind[kind]:
                    r = check(one)
                    cur = merged.get(r.id)
                    detail = ("[%s] %s" % (key, r.detail)) if (not r.ok and r.detail) else ""
                    if cur is None:
                        r.detail = detail
                        merged[r.id] = r
                    elif not r.ok:
                        cur.ok = False
                        cur.detail = "; ".join(x for x in (cur.detail, detail) if x)
    return list(merged.values())


def run_all(asset):
    ctx = build_context(asset)
    kind = ctx["meta"].get("kind")
    by_kind = {"dashboard": DASHBOARD, "app": APP, "pipeline": PIPELINE, "job": JOB}
    results = [c(ctx) for c in COMMON]
    if kind == "project":
        results += _per_asset(ctx, by_kind)
    elif kind in by_kind:
        results += [c(ctx) for c in by_kind[kind]]
    return ctx, results


def report(ctx, results):
    m = ctx["meta"]
    lines = ["Asset: %s (%s, domain %s, tier %s)" % (ctx["asset"].name, m.get("kind", "?"), m.get("domain", "?"), m.get("tier", "?"))]
    for r in results:
        mark = "PASS" if r.ok else ("FAIL" if r.level == "error" else "WARN")
        lines.append("  %s  %s  %s" % (mark, r.id, r.name))
        if not r.ok:
            lines.append("        Found: %s" % r.detail)
            lines.append("        Fix:   %s" % r.fix)
    errors = sum(1 for r in results if not r.ok and r.level == "error")
    warns = sum(1 for r in results if not r.ok and r.level == "warn")
    verdict = "merge blocked" if errors else "ready for the domain lead"
    lines.append("Result: %d error(s), %d warning(s) -> %s" % (errors, warns, verdict))
    return "\n".join(lines), errors
