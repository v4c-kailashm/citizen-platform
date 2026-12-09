"""Prints 'true' when any asset in the repo needs a tester's sign-off in staging, else 'false'.
Usage: signoff_needed.py <repo_dir>. Used by the promote workflow to decide whether the staging-signoff step runs."""
import sys
from pathlib import Path

import yaml

from checks.common import needs_signoff

repo = Path(sys.argv[1])
needed = False
for meta_file in repo.rglob("asset.yml"):
    if "platform" in meta_file.relative_to(repo).parts[:1]:
        continue
    asset = meta_file.parent
    meta = yaml.safe_load(meta_file.read_text(encoding="utf-8")) or {}
    resources = [yaml.safe_load(p.read_text(encoding="utf-8")) or {} for p in sorted((asset / "resources").glob("*.yml"))]
    needed = needed or needs_signoff(meta, resources)
print("true" if needed else "false")
