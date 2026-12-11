"""Which asset folders does a change touch?

An asset folder is any folder that holds an asset.yml. The promote workflow runs its checks, the validation run and the
production deploy only for the folders a change touches, and runs nothing heavy when no asset changed.

Usage:
  changed_assets.py --base <sha> --head <sha> [--exclude platform] [--infra-all] [--github-output]

  --base / --head   the range to compare. A missing, all-zero or unknown base (a new branch, a force push) means "every asset".
  --exclude         top-level folders to ignore (the workflow checks the platform out into ./platform).
  --infra-all       a change under .github/workflows counts as a change to every asset (used on pull requests, so a
                    workflow edit is validated against the whole repo).
  --github-output   also write assets=<space separated paths> and any=true|false to $GITHUB_OUTPUT.
Prints one JSON line: {"assets": [...], "any": bool, "all": bool}. Deleted files and deleted folders are ignored: removing
an asset deploys nothing (retiring a deployed asset is a separate, explicit step).
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ZEROS = "0" * 40


def asset_dirs(root, exclude=()):
    """Every folder under root that holds an asset.yml, as posix paths relative to root."""
    root = Path(root)
    out = []
    for p in sorted(root.rglob("asset.yml")):
        rel = p.parent.relative_to(root)
        if rel.parts and rel.parts[0] in set(exclude):
            continue
        if ".git" in rel.parts:
            continue
        out.append(rel.as_posix() if rel.parts else ".")
    return out


def changed_files(root, base, head):
    """Files added, copied, modified, renamed or type-changed between base and head; None when the range is unknown."""
    if not base or base == ZEROS or not head:
        return None
    r = subprocess.run(["git", "diff", "--name-only", "--diff-filter=ACMRT", base, head], cwd=root, capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]


def affected(assets, files, infra_all=False):
    """The asset folders that contain a changed file (longest folder wins for nested assets)."""
    if files is None:
        return list(assets), True
    if infra_all and any(f.startswith(".github/workflows/") for f in files):
        return list(assets), True
    hit = set()
    by_depth = sorted(assets, key=lambda a: -len(a))
    for f in files:
        for a in by_depth:
            if a == "." or f == a or f.startswith(a.rstrip("/") + "/"):
                hit.add(a)
                break
    return [a for a in assets if a in hit], False


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="")
    ap.add_argument("--head", default="")
    ap.add_argument("--root", default=".")
    ap.add_argument("--exclude", action="append", default=[])
    ap.add_argument("--infra-all", action="store_true")
    ap.add_argument("--github-output", action="store_true")
    a = ap.parse_args(argv)
    assets = asset_dirs(a.root, a.exclude)
    hit, everything = affected(assets, changed_files(a.root, a.base, a.head), a.infra_all)
    result = {"assets": hit, "any": bool(hit), "all": everything}
    print(json.dumps(result))
    if a.github_output and os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write("assets=%s\n" % " ".join(hit))
            fh.write("any=%s\n" % ("true" if hit else "false"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
