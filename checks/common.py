"""Checks that apply to every asset type."""
import re
from pathlib import Path
from .model import Result

SECRET_PATTERNS = {
    "Databricks personal access token": r"\bdapi[0-9a-f]{20,}\b",
    "GitHub token": r"\bgh[pousr]_[A-Za-z0-9]{30,}\b",
    "Azure storage key": r"AccountKey=[A-Za-z0-9+/=]{20,}",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "hard-coded password or secret": r"(?i)(password|passwd|client_secret|api_key)\w*\s*[:=]\s*['\"]?[^\s'\"]{4,}",
    "bearer token": r"\bBearer\s+[A-Za-z0-9._-]{25,}",
}
# In Python code a variable is not a secret (password=token passes a short-lived token): only a quoted literal counts.
PY_LITERAL = r"(?i)(password|passwd|client_secret|api_key)\w*\s*[:=]\s*['\"][^\s'\"]{4,}['\"]"
TEXT_SUFFIXES = {".json", ".yml", ".yaml", ".py", ".sql", ".txt", ".md", ".toml", ".cfg", ".env", ""}


def text_files(asset: Path):
    for p in sorted(asset.rglob("*")):
        if p.is_file() and p.suffix.lower() in TEXT_SUFFIXES and ".git" not in p.parts:
            yield p


def c01_metadata(ctx):
    need = ["owner", "backup", "domain", "tier", "kind", "cost_tag"]
    m = ctx["meta"]
    missing = [k for k in need if not m.get(k)]
    problems = []
    if missing:
        problems.append("missing: " + ", ".join(missing))
    if m.get("owner") and m.get("owner") == m.get("backup"):
        problems.append("owner and backup are the same person")
    return Result("C01", "Owner, backup and tags are named", "error", not problems, "; ".join(problems),
                  "Fill in asset.yml. A backup keeps the asset supported if the owner is away.")


def _has_app(ctx):
    """True for an app asset and for a project bundle that contains an app (a bundle with an app cannot use run_as)."""
    if (ctx.get("meta") or {}).get("kind") == "app":
        return True
    return any((res.get("resources") or {}).get("apps") for res in ctx.get("resources", []))


def c02_bundle(ctx):
    b, problems = ctx["bundle"], []
    targets = (b or {}).get("targets", {})
    # v4 has no permanent staging: prod is required, a staging target is checked only when a bundle still has one.
    for t in ("prod",) + (("staging",) if "staging" in targets else ()):
        if t not in targets:
            problems.append("no '%s' target" % t)
            continue
        tgt = targets[t]
        if tgt.get("mode") != "production":
            problems.append("%s: mode must be production" % t)
        ra = tgt.get("run_as", {})
        if _has_app(ctx):
            # Databricks apps cannot use run_as: the app is owned by whoever deploys it,
            # so CI must sign in as the domain service principal (GitHub OIDC).
            if ra:
                problems.append("%s: apps do not support run_as; deploy from CI as the service principal" % t)
        elif not ra.get("service_principal_name"):
            problems.append("%s: run_as must be a service principal, not a person" % t)
    return Result("C02", "Bundle deploys as a service principal in production mode", "error", not problems, "; ".join(problems),
                  "Use the platform template: it sets both targets and production mode, and run_as for jobs and dashboards. Apps are deployed by CI signing in as the service principal.")


def c03_secrets(ctx):
    hits = []
    for p in text_files(ctx["asset"]):
        for n, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1):
            for name, pat in SECRET_PATTERNS.items():
                if p.suffix == ".py" and name == "hard-coded password or secret":
                    pat = PY_LITERAL
                if re.search(pat, line):
                    hits.append("%s:%d looks like a %s" % (p.relative_to(ctx["asset"]).as_posix(), n, name))
    return Result("C03", "No secrets in files", "error", not hits, "; ".join(hits[:4]),
                  "Remove it, rotate the credential, and use a secret scope or an app resource instead.")


def c04_personal(ctx):
    """v2: the builder's OWN sandbox_<domain> catalog is the sanctioned dev catalog in the
    builder workspace, so references to it pass. Personal workspace paths and OTHER
    domains' sandbox catalogs still fail."""
    dom = ctx["meta"].get("domain", "")
    own_sandbox = re.compile(r"\bsandbox_%s\." % re.escape(dom)) if dom else None
    hits = []
    for p in text_files(ctx["asset"]):
        if p.name == "asset.yml":
            continue
        for n, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1):
            if re.search(r"/(Workspace/)?Users/[^/\s\"']+", line):
                hits.append("%s:%d personal workspace path" % (p.relative_to(ctx["asset"]).as_posix(), n))
            if re.search(r"\bsandbox_[a-z0-9_]+\.", line) and not (own_sandbox and own_sandbox.search(line)):
                hits.append("%s:%d refers to a sandbox catalog that is not sandbox_%s" % (p.relative_to(ctx["asset"]).as_posix(), n, dom or "<domain>"))
    return Result("C04", "Nothing points at personal objects or other domains' sandboxes", "error", not hits, "; ".join(hits[:4]),
                  "Use your own sandbox_<domain> catalog in the builder workspace; promoted bundles point at staging_<domain>/prod_<domain> per target, or certified gold.")


def c05_permissions(ctx):
    bad = []
    for res in list(ctx["resources"]) + [ctx["bundle"]]:
        for key, val in _walk(res):
            if key == "permissions" and isinstance(val, list):
                for perm in val:
                    if perm.get("user_name"):
                        bad.append("%s is granted to a person (%s)" % (perm.get("level"), perm["user_name"]))
    return Result("C05", "Access is granted to groups, not people", "error", not bad, "; ".join(bad),
                  "Share with the domain's Entra consumer group (e.g. accounting-users).")


def c06_embed(ctx):
    on = [k for res in list(ctx["resources"]) + [ctx["bundle"]] for k, v in _walk(res) if k == "embed_credentials" and v is True]
    ok = not on or bool(ctx["meta"].get("approved_embed_credentials"))
    return Result("C06", "Viewers use their own permissions", "error", ok,
                  "" if ok else "embed_credentials is true: every viewer would see data as the publisher",
                  "Set embed_credentials to false so row filters and masks apply to each viewer.")


def c07_paths(ctx):
    """Each target deploys under /Workspace/citizen/<domain>/<staging|prod>/<bundle>, so a service principal only reaches its own environment."""
    dom, name = ctx["meta"].get("domain"), (ctx["bundle"].get("bundle") or {}).get("name")
    problems = []
    tgts = ctx["bundle"].get("targets") or {}
    for t in ("prod",) + (("staging",) if "staging" in tgts else ()):
        rp = (tgts.get(t) or {}).get("workspace", {}).get("root_path", "")
        want = "/Workspace/citizen/%s/%s/%s" % (dom, t, "${bundle.name}")
        if rp != want and rp != "/Workspace/citizen/%s/%s/%s" % (dom, t, name):
            problems.append("%s deploys to %s, expected %s" % (t, rp or "(not set)", want))
    return Result("C07", "Each target deploys under its own domain and environment folder", "error", not problems, "; ".join(problems),
                  "Set root_path: /Workspace/citizen/<domain>/<staging|prod>/${bundle.name} for each target.")


def c08_audiences(ctx):
    """Staging must not be shared with the production consumer groups."""
    targets = ctx["bundle"].get("targets") or {}
    def groups(t):
        return {perm.get("group_name") for k, val in _walk(targets.get(t) or {}) if k == "permissions" and isinstance(val, list)
                for perm in val if perm.get("group_name")}
    shared = groups("staging") & groups("prod")
    return Result("C08", "Staging is not shared with production consumers", "error", not shared,
                  "both targets share: %s" % ", ".join(sorted(shared)) if shared else "",
                  "Give staging its own audience (the builders' group); production viewers come only through the consumer group.")


TABLE_REF = re.compile(r"\b([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)\b")


def c09_domain_data(ctx):
    """An asset reads only its own domain's gold schema (gold.<domain>.*), plus tables the data steward approved in asset.yml."""
    dom = ctx["meta"].get("domain")
    approved = set(ctx["meta"].get("approved_sources") or [])
    gold = set(ctx["policy"].get("gold_catalogs", []))
    hits = []
    for p in text_files(ctx["asset"]):
        if p.name in ("asset.yml", "databricks.yml") or p.suffix.lower() in (".md", ".txt"):
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        for m in TABLE_REF.finditer(text):
            cat, sch, tbl = m.groups()
            ref = "%s.%s.%s" % (cat, sch, tbl)
            if cat in gold and sch != dom and ref not in approved:
                hits.append("%s reads %s, which belongs to the %s domain" % (p.relative_to(ctx["asset"]).as_posix(), ref, sch))
    hits = sorted(set(hits))
    return Result("C09", "Reads only its own domain's data, or data the steward approved", "error", not hits, "; ".join(hits[:3]),
                  "Ask the data steward to approve the table, then list it under approved_sources in asset.yml.")


def _walk(d):
    if isinstance(d, dict):
        for k, v in d.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(d, list):
        for i in d:
            yield from _walk(i)


def needs_signoff(meta, resources):
    """Dashboards deploy on checks and approval alone. Apps, pipelines and jobs (and anything else that does something
    when it runs) need a named person to try them in staging and sign off before production."""
    if (meta or {}).get("kind") in ("app", "pipeline", "job"):
        return True
    for res in resources or []:
        for kind_key in (res.get("resources") or {}):
            if kind_key != "dashboards":
                return True
    return False


def c10_tester(ctx):
    """v4: the owner confirms on the promotion request, so a tester is optional. When asset.yml names one, it must not
    be the owner: nobody signs off their own work."""
    tester = str(ctx["meta"].get("tester") or "").strip().lower().split("@")[0]
    owner = str(ctx["meta"].get("owner") or "").strip().lower().split("@")[0]
    # Compare the person, not the spelling: kailash.s.malani and kailash.s.malani@v4c.ai are the same owner.
    detail = "the tester is the owner (%s)" % tester if tester and tester == owner else ""
    return Result("C10", "A named tester is not the owner", "error", not detail, detail,
                  "Name a colleague in asset.yml (tester:), or leave it out: the owner confirms on the promotion request.")


COMMON = [c01_metadata, c02_bundle, c03_secrets, c04_personal, c05_permissions, c06_embed, c07_paths, c08_audiences, c09_domain_data, c10_tester]
