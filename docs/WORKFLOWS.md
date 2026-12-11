# Workflows

How code moves from a citizen's sandbox to production, what starts when, and who has to act. Three repositories take part:

| Repository | Holds | Workflows |
|---|---|---|
| `citizen-platform` | the checks, the smoke and validation scripts, the portal, the reusable workflow | `test`, `release`, `promote` (reusable) |
| `accounting-assets`, `fieldops-assets` (one per domain) | the promoted assets, one folder per project | `promote` (a short caller) |

## The path of a change

```
sandbox  ->  portal request  ->  pull request  ->  validation run  ->  owner confirms  ->  production
 (build)      (checks, tracked)   (domain repo)     (throwaway schema)   (merge + approve)   (deploy + smoke)
```

There is no permanent staging environment. The validation run is the staging step: the asset is deployed into a throwaway
schema in the sandbox workspace, smoke-tested on standard data, and deleted.

## When does something run?

| Event | In a domain repo | In citizen-platform |
|---|---|---|
| Pull request opened or updated | `checks` for the asset folders it touches, then `validate` for the same folders. A newer push cancels the older run. | `test` (unit tests). A newer push cancels the older run. |
| Push to `main` that changes an asset folder | `checks`, then `prod`: waits for the owner's approval on the `prod` environment, then deploys only the changed assets. Queued runs are replaced by the newest; a deployment in progress is never cancelled. | `test` |
| Push to `main` that changes nothing deployable (README, `dev/**`, docs) | Nothing for `dev/**` (filtered at the trigger). Anything else: `checks` reports success in seconds, `validate` and `prod` are skipped. **Nobody is asked to approve anything.** | `test` |
| Someone clicks "Run workflow" on `release` | not applicable | tests, then tag `vX.Y.Z` and move the floating `vX` tag |

`checks` is the one status branch protection requires (`promote / checks`). It always runs and always reports, including for a
documentation-only pull request, so such a pull request can be merged. The expensive jobs are skipped, not failed.

## What counts as "the assets this change touches"

`ci/changed_assets.py` compares the change with its base (the pull request base, or the commit before the push) and returns
every folder that holds an `asset.yml` and contains a changed file. A change under `.github/workflows` on a pull request counts
as touching every asset, so a workflow edit is validated against the whole repository. Deleted files and folders are ignored:
removing an asset from the repository deploys nothing. Retiring something already in production is a separate, explicit step.

## Releasing the platform

Domain repos call `promote.yml@v4`, a floating major tag. It moves only through the `release` workflow:

1. Merge your pull request into `main` (the `test` check must pass).
2. Actions, `release`, Run workflow, enter the version (`4.1.0`).
3. It runs the unit tests on `main`, creates `v4.1.0`, and moves `v4` to the same commit. Domain repos pick it up on their next run.

Never move the tag by hand: an out-of-date tag runs old checks in every domain repo and in the portal (this happened once: the
checks still demanded a staging target after the design had dropped it).

## Settings these workflows rely on

| Where | Setting |
|---|---|
| Domain repos | Branch protection on `main`: pull request required, status check `promote / checks`. Environment `prod` with the owner as required reviewer. Variables `DBX_SANDBOX_HOST`, `DBX_SANDBOX_SP_CLIENT_ID`, `DBX_PROD_HOST`, `DBX_PROD_SP_CLIENT_ID`; secret `DBX_SANDBOX_SP_CLIENT_SECRET`; secret `DBX_PROD_SP_CLIENT_SECRET` in the `prod` environment. |
| citizen-platform | Branch protection on `main`: pull request required, status check `unit`. Workflow permission to write contents (for `release`). |
| Sandbox workspace | `sp-<domain>-sbx` with `USE CATALOG` and `CREATE SCHEMA` on `sandbox_<domain>`, a warehouse, and manage rights on `/Workspace/citizen/<domain>/validation`. |
| Prod workspace | `sp-<domain>-prod` as deployer, with the rights its bundles need. |

The domain callers use `secrets: inherit` because an environment secret (the prod principal's) cannot be passed explicitly.
The target design replaces stored secrets with GitHub OIDC federation.

## Known limits

- Removing an asset from a repository does not remove it from production (needs a retire step).
- The portal commits `dev/<project>/` scaffolding directly to `main` of the domain repo with the owner's token, so administrator
  bypass stays on in domain repos. A GitHub App with a bypass rule would let that be switched off.
- Pushes that do not touch an asset still start the `checks` job (a few seconds); only `dev/**` is filtered at the trigger.
