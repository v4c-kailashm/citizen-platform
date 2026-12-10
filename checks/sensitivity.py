"""Where the checks learn which columns are sensitive.

CI (SENSITIVITY_SOURCE=unity-catalog): the 'sensitivity' column tags in Unity Catalog, read from
<gold catalog>.information_schema.column_tags as the deploying service principal. If the tags
cannot be read, the check fails loudly: it never falls back to the mock file.

Local runs and unit tests: the mock snapshot in policy/column_sensitivity.json.
"""
import json
import os
from pathlib import Path

TAG = "sensitivity"


def _from_unity_catalog(policy, bundle):
    from databricks.sdk import WorkspaceClient

    w = WorkspaceClient()
    # The warehouse: set explicitly, else the first one in the workspace the checks authenticate to (the sandbox in v4),
    # else the staging target's id (v3 callers, where the checks ran against the staging workspace).
    warehouse = os.environ.get("DATABRICKS_WAREHOUSE_ID")
    if not warehouse:
        warehouse = next((x.id for x in w.warehouses.list()), None)
    if not warehouse:
        warehouse = ((bundle.get("targets") or {}).get("staging") or {}).get("variables", {}).get("warehouse_id")
    if not warehouse:
        raise RuntimeError("no SQL warehouse id to read Unity Catalog column tags")
    out = {}
    for cat in policy.get("gold_catalogs", []):
        res = w.statement_execution.execute_statement(
            warehouse_id=warehouse, wait_timeout="50s",
            statement=("SELECT catalog_name, schema_name, table_name, column_name, tag_value "
                       "FROM %s.information_schema.column_tags WHERE tag_name = '%s'" % (cat, TAG)))
        if res.status.state.value != "SUCCEEDED":
            raise RuntimeError("could not read column tags from %s: %s" % (cat, res.status.error))
        for c, s, t, col, val in (res.result.data_array if res.result else []) or []:
            out.setdefault("%s.%s.%s" % (c, s, t), {})[col.lower()] = val
    return out


def load(platform_dir: Path, policy, bundle):
    if os.environ.get("SENSITIVITY_SOURCE") == "unity-catalog":
        return _from_unity_catalog(policy, bundle)
    return json.loads((platform_dir / "policy" / "column_sensitivity.json").read_text(encoding="utf-8"))
