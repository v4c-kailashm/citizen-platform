"""Checks for AI/BI dashboards (.lvdash.json)."""
import fnmatch
import json
import re
import sqlglot
from sqlglot import exp
from .model import Result


def _dashboard_files(ctx):
    return sorted((ctx["asset"] / "src").rglob("*.lvdash.json"))   # the portal nests files as src/<project>/


def _datasets(ctx):
    out = []
    for f in _dashboard_files(ctx):
        d = json.loads(f.read_text(encoding="utf-8"))
        for ds in d.get("datasets", []):
            lines = ds.get("queryLines") or [ds.get("query", "")]
            sql = "\n".join(l.rstrip("\n") for l in lines)
            out.append((ds.get("displayName") or ds.get("name"), sql))
    return out


def _select_star(tree):
    """True for SELECT * or SELECT t.*; COUNT(*) does not count."""
    for sel in tree.find_all(exp.Select):
        for e in sel.expressions:
            if isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)):
                return True
    return False


def _resolve(value, target, bundle):
    m = re.fullmatch(r"\$\{var\.(\w+)\}", str(value or ""))
    if not m:
        return value
    name = m.group(1)
    tv = ((bundle.get("targets", {}).get(target) or {}).get("variables") or {})
    if name in tv:
        return tv[name]
    dv = (bundle.get("variables", {}).get(name) or {})
    return dv.get("default")


def _dash_resource(ctx):
    for res in ctx["resources"]:
        for d in (res.get("resources", {}).get("dashboards") or {}).values():
            return d
    return {}


def _own_catalogs(ctx):
    d = ctx["meta"].get("domain", "")
    return {p.format(domain=d) for p in ctx["policy"]["own_catalog_patterns"]}


def d01_valid(ctx):
    files, problems = _dashboard_files(ctx), []
    if not files:
        problems.append("no .lvdash.json under src/")
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if not d.get("datasets"):
                problems.append("%s has no datasets" % f.name)
        except ValueError as e:
            problems.append("%s is not valid JSON (%s)" % (f.name, e))
    return Result("D01", "Dashboard file is valid", "error", not problems, "; ".join(problems),
                  "Re-export it with: databricks bundle generate dashboard --existing-id <id>")


def d02_sources(ctx):
    pol, problems, notes = ctx["policy"], [], []
    own = _own_catalogs(ctx)
    res = _dash_resource(ctx)
    for name, sql in _datasets(ctx):
        try:
            tree = sqlglot.parse_one(sql, read="databricks")
        except Exception as e:
            problems.append("%s: SQL does not parse (%s)" % (name, str(e)[:60]))
            continue
        ctes = {c.alias for c in tree.find_all(exp.CTE)}
        for t in tree.find_all(exp.Table):
            if not t.db and t.name in ctes:
                continue
            cat = t.catalog
            if not cat:
                continue  # unqualified: resolved by dataset_catalog/dataset_schema, checked in D06
            if cat in own or cat in pol["gold_catalogs"]:
                continue
            if any(fnmatch.fnmatch(cat, p) for p in pol["silver_catalogs_need_de_signoff"]):
                notes.append("%s reads silver table %s.%s.%s (needs DE sign-off)" % (name, cat, t.db, t.name))
            elif cat == "sandbox_%s" % ctx["meta"].get("domain", ""):
                continue  # v2: the builder's own sandbox_<domain> catalog is an approved read source
            elif cat.startswith("sandbox"):
                problems.append("%s reads another domain's sandbox object %s.%s.%s" % (name, cat, t.db, t.name))
            else:
                problems.append("%s reads %s.%s.%s, which is not an approved source" % (name, cat, t.db, t.name))
    ok = not problems
    detail = "; ".join(problems + notes)
    return Result("D02", "Reads only approved data", "error", ok, detail,
                  "Read certified gold, your sandbox_<domain> catalog in the builder workspace, or your staging_<domain>/prod_<domain> catalog. For a new silver table, ask DE to approve it first.")


def d03_sensitive(ctx):
    sens, problems = ctx["sensitivity"], []
    for name, sql in _datasets(ctx):
        try:
            tree = sqlglot.parse_one(sql, read="databricks")
        except Exception:
            continue
        tables = ["%s.%s.%s" % (t.catalog, t.db, t.name) for t in tree.find_all(exp.Table) if t.catalog]
        cols = {c.name.lower() for c in tree.find_all(exp.Column)}
        has_star = _select_star(tree)
        for tb in tables:
            for col, tag in (sens.get(tb) or {}).items():
                if col in cols or has_star:
                    problems.append("%s uses %s.%s (%s)" % (name, tb.split(".")[-1], col, tag))
    return Result("D03", "No unmasked sensitive columns", "error", not problems, "; ".join(problems),
                  "Drop the column, aggregate it away, or ask the data steward for an approved masked view.")


def d04_star(ctx):
    hits = []
    for name, sql in _datasets(ctx):
        try:
            tree = sqlglot.parse_one(sql, read="databricks")
        except Exception:
            continue
        if _select_star(tree):
            hits.append(name)
    return Result("D04", "Queries name their columns", "warn", not hits, "SELECT * in: " + ", ".join(hits),
                  "List the columns you need. It is cheaper and stops new columns appearing by accident.")


def d05_warehouse(ctx):
    wid = _dash_resource(ctx).get("warehouse_id", "")
    ok = str(wid).startswith("${var.")
    return Result("D05", "SQL warehouse is set per target", "error", ok, "" if ok else "warehouse_id is a fixed value: %s" % wid,
                  "Use warehouse_id: ${var.warehouse_id} and set the value per target.")


def d06_catalog_per_target(ctx):
    domain, problems = ctx["meta"].get("domain", ""), []
    res = _dash_resource(ctx)
    # prod_<domain> on the prod workspace; staging_<domain> only for a bundle that still has a staging target (v3)
    want = {"prod": "prod_%s" % domain}
    if "staging" in (ctx["bundle"].get("targets") or {}):
        want["staging"] = "staging_%s" % domain
    for t, cat in want.items():
        got = _resolve(res.get("dataset_catalog"), t, ctx["bundle"])
        if got != cat:
            problems.append("%s uses catalog '%s', expected '%s'" % (t, got, cat))
    return Result("D06", "Each target uses its own domain catalog", "error", not problems, "; ".join(problems),
                  "Set dataset_catalog: ${var.citizen_catalog} and give staging and prod their own value: staging_<domain> and prod_<domain>.")


def d07_no_sandbox(ctx):
    """The sandbox catalog does not exist in staging or prod. The portal makes the project's own tables unqualified;
    a sandbox_ name that is still there points at another project's tables (or an upload), which will not be promoted with this one."""
    hits = sorted({name for name, sql in _datasets(ctx) if re.search(r"sandbox_\w+", sql, re.I)})
    return Result("D07", "No sandbox table is read once promoted", "error", not hits,
                  ("dataset(s) still read a sandbox_ table: " + ", ".join(hits)) if hits else "",
                  "Read only tables of this project (they are promoted with it), or approved gold. Put a table that another project owns "
                  "through that project, or load the data into this project's schema.")


DASHBOARD = [d01_valid, d02_sources, d03_sensitive, d04_star, d05_warehouse, d06_catalog_per_target, d07_no_sandbox]
