#!/usr/bin/env bash
# Deploy the portal from its Git folder in the sandbox workspace.
# The app's source is /Workspace/Shared/citizen-platform/portal, a Git folder linked to this repo. Deploying =
# pull the branch in that folder, then redeploy the app. Nobody edits the files there without committing them.
# Usage: portal/deploy.sh <databricks-profile> [branch]      (default branch: main)
set -euo pipefail
PROFILE="${1:?usage: portal/deploy.sh <databricks-profile> [branch]}"
BRANCH="${2:-main}"
FOLDER="/Workspace/Shared/citizen-platform"
export MSYS_NO_PATHCONV=1
databricks repos update "$FOLDER" --branch "$BRANCH" --profile "$PROFILE"
databricks apps deploy promote-portal --source-code-path "$FOLDER/portal" --profile "$PROFILE"
echo "deployed $BRANCH from $FOLDER to promote-portal"
