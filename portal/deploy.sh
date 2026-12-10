#!/usr/bin/env bash
# Deploy the portal from Git to the sandbox workspace. The workspace copy is a deploy of this folder, never edited in place.
# Usage: portal/deploy.sh <databricks-profile>      (run from the repo root, on an up-to-date main)
set -euo pipefail
PROFILE="${1:?usage: portal/deploy.sh <databricks-profile>}"
APP=promote-portal
DEST="/Workspace/Users/kailash.s.malani@v4c.ai/citizen-platform-portal"
export MSYS_NO_PATHCONV=1
git diff --quiet HEAD -- portal || { echo "portal/ has uncommitted changes: commit them first"; exit 1; }
databricks workspace import-dir portal "$DEST" --overwrite --profile "$PROFILE"
databricks apps deploy "$APP" --source-code-path "$DEST" --profile "$PROFILE"
echo "deployed $(git rev-parse --short HEAD) to $APP"
