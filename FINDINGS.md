# Findings from the live demo (not in the docs or the prototype)

1. **Dashboard export shape matches our sample** (`datasets` with `queryLines`, `pages`). But the exported resource file is bare: it hard-codes `warehouse_id` and has no `dataset_catalog`, `embed_credentials` or `permissions`. The promotion step must rewrite it to the platform standard. Checks D05 and D06 caught this on the raw export.
2. **Apps cannot use `run_as`**: `bundle validate` fails with "apps do not support a setting a run_as user that is different from the owner". The identity for apps has to come from CI signing in as the service principal. Check C02 was changed for apps.
3. **Catalogs on Default Storage cannot be created with the CLI** (needs the UI or SQL).
4. **Groups made through the workspace CLI are workspace-local**; Unity Catalog grants need account-level groups (created in the UI).
5. **Consolidated 9 Dec**: the portal (Vaishnavi's v2), the job and pipeline checks, and the fixed workflow now live in this one repo. Catalogs are `sandbox_/staging_/prod_<domain>`; D06 and C04 were updated to match, so the portal no longer downgrades any result.
6. **Free Edition workspaces have no shared metastore**: staging and prod each carry their own copy of `gold`, so the cross-workspace promotion is proven on the code path and the grants, not on shared data.
