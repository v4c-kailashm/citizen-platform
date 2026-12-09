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


def run_all(asset):
    ctx = build_context(asset)
    checks = list(COMMON)
    kind = ctx["meta"].get("kind")
    by_kind = {"dashboard": DASHBOARD, "app": APP, "pipeline": PIPELINE, "job": JOB}
    if kind == "project":
        # The portal promotes a whole project: run the checks of every asset kind the project contains.
        present = set()
        for res in ctx["resources"]:
            for rk, k in (("dashboards", "dashboard"), ("apps", "app"), ("pipelines", "pipeline"), ("jobs", "job")):
                if (res.get("resources") or {}).get(rk):
                    present.add(k)
        for k in ("dashboard", "app", "pipeline", "job"):
            if k in present:
                checks += by_kind[k]
    elif kind in by_kind:
        checks += by_kind[kind]
    return ctx, [c(ctx) for c in checks]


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
