#!/usr/bin/env bash
# Attach the resources and scopes the portal app needs. An app update REPLACES the whole spec, so resources and
# user_api_scopes are always sent together. Usage: portal/configure_app.sh <databricks-profile> <warehouse-id>
set -euo pipefail
PROFILE="${1:?usage: portal/configure_app.sh <profile> <warehouse-id>}"
WAREHOUSE="${2:?warehouse id}"
export MSYS_NO_PATHCONV=1
cat > /tmp/portal_app_update.json <<JSON
{
  "update_mask": "resources,user_api_scopes",
  "app": {
    "name": "promote-portal",
    "user_api_scopes": ["apps", "sql", "workspace.workspace", "catalog.catalogs", "catalog.schemas", "catalog.tables"],
    "resources": [
      {"name": "warehouse", "sql_warehouse": {"id": "${WAREHOUSE}", "permission": "CAN_USE"}},
      {"name": "github-token", "secret": {"scope": "promote-portal", "key": "github-token", "permission": "READ"}},
      {"name": "postgres", "postgres": {"branch": "projects/promote-portal-store/branches/production",
        "database": "projects/promote-portal-store/branches/production/databases/databricks-postgres",
        "permission": "CAN_CONNECT_AND_CREATE"}}
    ]
  }
}
JSON
databricks apps create-update promote-portal --json @/tmp/portal_app_update.json --profile "$PROFILE"
