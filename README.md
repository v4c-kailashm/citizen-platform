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
| Sandbox | 7474659227995815 | `sandbox_<domain>` | builder groups `sbx-<domain>`, `sp-<domain>-sbx` runs the validation |
| Staging (v3 only) | 7474653842584905 | `staging_<domain>` | `sp-<domain>-stg` |
| Prod | 7474655549345102 | `prod_<domain>` | `sp-<domain>-prod` |

## How a domain repo calls the workflow

```yaml
jobs:
  promote:
    uses: v4c-kailashm/citizen-platform/.github/workflows/promote.yml@v4
    with:
      sandbox_host: ${{ vars.DBX_SANDBOX_HOST }}
      sandbox_client_id: ${{ vars.DBX_SANDBOX_SP_CLIENT_ID }}
      prod_host: ${{ vars.DBX_PROD_HOST }}
      prod_client_id: ${{ vars.DBX_PROD_SP_CLIENT_ID }}
    secrets: inherit
```

v4 has no permanent staging. On a pull request: standards checks, then a validation run (the asset is deployed into a
throwaway schema in the sandbox workspace and smoke-tested, then deleted). On merge to `main`: checks, then the `prod`
environment (the owner confirms) and the production deploy. `@v3` keeps the older sandbox -> staging -> sign-off -> prod path.

Domains use a pinned tag, so they cannot weaken the checks. Release a change by merging to `main` and moving to a new tag.

See [docs/WORKFLOWS.md](docs/WORKFLOWS.md) for what runs when, how the platform is released, and the settings the workflows rely on.
