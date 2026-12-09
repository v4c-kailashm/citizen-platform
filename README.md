# citizen-platform

The one repo for the citizen-developer promotion platform (Elevate demo, synthetic data only).

| Folder | What it is |
|---|---|
| `checks/`, `run_checks.py`, `policy/` | Standards checks: C01-C09 all assets, D01-D06 dashboards, A01-A05 apps, J01-J05 jobs, P01-P05 pipelines |
| `.github/workflows/promote.yml` | Reusable workflow the domain repos call, pinned to a tag (`@v3`) |
| `.github/workflows/test.yml` | Runs the unit tests on every push and pull request |
| `portal/` | Promote portal v2 (Databricks App in the sandbox workspace): one pull request per project, releases and rollback |
| `smoke/` | Smoke test run after each deploy |
| `samples/`, `tests/` | Good and bad examples the tests use: `python -m unittest discover -s tests` |

## Environments

| | Workspace | Catalogs | Service principals |
|---|---|---|---|
| Sandbox | 7474659227995815 | `sandbox_<domain>` | builder groups `sbx-<domain>` |
| Staging | 7474653842584905 | `staging_<domain>` | `sp-<domain>-stg` |
| Prod | 7474655549345102 | `prod_<domain>` | `sp-<domain>-prod` |

## How a domain repo calls the workflow

```yaml
jobs:
  promote:
    uses: v4c-kailashm/citizen-platform/.github/workflows/promote.yml@v3
    with:
      staging_host: ${{ vars.DBX_STAGING_HOST }}
      prod_host: ${{ vars.DBX_PROD_HOST }}
      staging_client_id: ${{ vars.DBX_STAGING_SP_CLIENT_ID }}
      prod_client_id: ${{ vars.DBX_PROD_SP_CLIENT_ID }}
    secrets: inherit
```

Domains use a pinned tag, so they cannot weaken the checks. Release a change by merging to `main` and moving to a new tag.
