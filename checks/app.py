"""Checks for Databricks Apps."""
import re
from .model import Result


def _src_files(ctx, suffixes=(".py", ".yaml", ".yml", ".txt")):
    return [p for p in sorted((ctx["asset"] / "src").rglob("*")) if p.is_file() and p.suffix in suffixes]


def _app_resource(ctx):
    for res in ctx["resources"]:
        for a in (res.get("resources", {}).get("apps") or {}).values():
            return a
    return {}


def a01_pinned(ctx):
    # A single app keeps requirements.txt in src/; a project bundle keeps it in src/<app>/.
    reqs = sorted((ctx["asset"] / "src").rglob("requirements.txt"))
    if not reqs:
        return Result("A01", "Dependencies are pinned", "error", False, "no requirements.txt", "Add requirements.txt with exact versions.")
    loose = []
    for req in reqs:
        loose += [l.strip() for l in req.read_text(encoding="utf-8").splitlines()
                  if l.strip() and not l.startswith("#") and "==" not in l]
    return Result("A01", "Dependencies are pinned", "error", not loose, "not pinned: " + ", ".join(loose),
                  "Pin each package, e.g. streamlit==1.40.2, so staging and production run the same code.")


def a02_hardcoded(ctx):
    hits = []
    for p in _src_files(ctx, (".py",)):
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
            for m in re.finditer(r"[\"'](\w+\.\w+\.\w+)[\"']", line):
                hits.append("%s:%d hard-codes %s" % (p.name, n, m.group(1)))
    return Result("A02", "Data names come from app resources, not code", "warn", not hits, "; ".join(hits[:3]),
                  "Declare the table or database as an app resource, so staging and prod can differ.")


def a03_scopes(ctx):
    allowed = set(ctx["policy"]["allowed_app_scopes"])
    extra = [s for s in (_app_resource(ctx).get("user_api_scopes") or []) if s not in allowed]
    return Result("A03", "User API scopes are on the approved list", "error", not extra, "not approved: " + ", ".join(extra),
                  "Remove scopes the app does not need, or ask DE to review the extra scope.")


def a04_health(ctx):
    found = any("/health" in p.read_text(encoding="utf-8") for p in _src_files(ctx, (".py",)))
    return Result("A04", "App has a health endpoint", "warn", found, "" if found else "no /health route",
                  "Add a /health route so the staging smoke test can confirm the app is up.")


def a05_lakebase(ctx):
    uses = any("postgres" in str(r).lower() or "lakebase" in str(r).lower() for r in ctx["resources"])
    pol = ctx["meta"].get("lakebase_data")
    ok = (not uses) or pol in ("start_empty", "copy_once")
    return Result("A05", "Lakebase data plan is stated", "warn", ok, "" if ok else "asset.yml has no lakebase_data",
                  "Set lakebase_data to start_empty or copy_once in asset.yml.")


APP = [a01_pinned, a02_hardcoded, a03_scopes, a04_health, a05_lakebase]
