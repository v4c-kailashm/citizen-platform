# Promote portal v2 (project-based)

Replaces the v1 per-asset portal. One folder per PROJECT in the domain repo; a
project can carry multiple assets of any kind (dashboards, apps, jobs, pipelines)
and is promoted with ONE pull request.

## What changed vs v1

| Area | v1 | v2 |
| --- | --- | --- |
| Unit of promotion | one asset per PR, folder = asset slug | one project per PR, folder = project slug |
| Assets listed | dashboards + apps only | dashboards, apps, jobs, pipelines (owned by the builder) |
| Multi-asset | no | checkboxes; any mix of kinds in one bundle |
| GitHub identity | per-user mapping (github_users.json) + builder PAT | portal service-principal token (GITHUB_TOKEN app resource); builders are collaborators on the domain repo |
| Domain repo | each builder promoted to their own repo | single shared repo per domain: v4c-kailashm/accounting-assets |
| Catalogs | citizen_stg_<domain> / citizen_prod_<domain>, schema default | sandbox_<domain> (this ws), staging_<domain> (ws 7474653842584905), prod_<domain> (ws 7474655549345102); schema = project name in all three |
| Tabs | single page | Provision / Promote / Promote a change / Releases and rollback / Status |
| Approval | domain lead approves on GitHub | domain leads (vaishnavi.s.borkar@v4c.ai, kailash.s.malani@v4c.ai) approve and merge in the Releases tab; everyone else sees status only |

## Tabs

- **Provision** — enter a project name; the portal checks the domain repo for an
  existing project folder and shows the catalog.schema the project gets in
  sandbox, staging and prod.
- **Promote** — pick an existing project or type a new one, tick any number of
  your sandbox assets, run the platform checks, open one PR.
- **Promote a change** — same, but scoped to an existing project (updates code;
  keeps the recorded owner/backup/config).
- **Releases and rollback** — open PRs with check status. Domain leads get an
  Approve and merge button (squash merge via the portal token). After merge,
  GitHub Actions deploys staging, then prod (gated by the repo prod env reviewer).
- **Status** — every project in the repo and its catalog.schema path across the
  three workspaces.

## Bundle layout written to the repo (per project)

```
<project>/
  asset.yml                 owner, backup, domain, kind: project
  databricks.yml            staging + prod targets, catalog/schema vars, run_as SPs
  resources/*.yml           one resource file per promoted asset
  src/<asset>/...           exported dashboard/app/pipeline/job sources
```

## Setup / open items

1. Deploy this folder as the app **promote-portal-v2** with the same app
   resources as v1: `warehouse` (SQL warehouse) and `github-token`
   (secret scope promote-portal, key github-token — the v4c-kailashm PAT with
   Contents: read/write on the domain repos).
2. `STAGING_HOST` / `PROD_HOST` in app.yaml are set to the staging (7474653842584905) and
   prod (7474655549345102) workspace hosts, and the generated databricks.yml uses one
   SQL warehouse per workspace (staging 155b39321ad3d9e8, prod 8a837ab4a465d182).
3. Staging/prod catalogs `staging_<domain>` / `prod_<domain>` exist; the project schema is created by the
   domain service principal (`sp-<domain>-stg` / `sp-<domain>-prod`) when the bundle deploys.
4. This portal runs the checks of citizen-platform tag v3 (staging_/prod_/sandbox_ naming, D06 and C04
   updated). Nothing is downgraded any more.
5. The reusable promote workflow at tag v3 takes `staging_host` and `prod_host`, so staging and prod deploy to
   their own workspaces with their own client id and secret.
6. Jobs that reference pipelines by id are rewritten to
   ${resources.pipelines.<key>.id}; promote the pipeline in the same project.

## Source of truth and deploy

The app runs from a Git folder in the sandbox workspace: `/Workspace/Shared/citizen-platform` (this repo), source path
`/Workspace/Shared/citizen-platform/portal`. Work happens in Git:

1. Edit in the Git folder (Workspace, `Shared`, `citizen-platform`) on a branch, or locally. Commit and push with your own
   GitHub link (Settings, Linked accounts). Open a pull request into `main`.
2. After the merge, deploy: `portal/deploy.sh <profile>` pulls `main` in the Git folder and redeploys the app.

A Git folder does not pull or push by itself: edits not committed stay only in the workspace, so commit often.

## Request a space

`Projects` tab, `Create project`: one action creates the sandbox folder `/Projects/<domain>/<project>`, the schema
`sandbox_<domain>.<project>`, the grants (builder group: read on silver and gold, write inside the project schema), the
Git folder `dev/<project>/` in the domain repo and the membership record `dev/<project>/members.yml`. The `Members` tab
adds or removes colleagues (read, or write as a co-builder) with the matching grants.

## Pages (v4 design)

`/` Home, `/spaces` My spaces, `/space/request` request a space, `/promote` request promotion (project, description,
acceptance criteria, owner, assets), `/requests` and `/requests/<id>` status page (checks, validation run, agent review,
owner decision), `/tracker`, `/members`. A project's assets are the dashboards and pipelines in
`/Workspace/Projects/<domain>/<project>` plus the apps and jobs named `<project>-*`.

The validation run is the CI job `validate` of the v4 workflow on the pull request (throwaway schema in the sandbox);
the status page reads its result from GitHub. Checks come from citizen-platform tag `v4`.

## What the app needs (configuration, not code)

| Item | Where | Why |
|---|---|---|
| App resource `warehouse` (SQL warehouse, CAN_USE) | app resources | `DATABRICKS_WAREHOUSE_ID` |
| App resource `github-token` (secret scope `promote-portal`, key `github-token`, READ) | app resources | `GITHUB_TOKEN`, opens and merges pull requests, creates Git folders |
| User API scopes `sql`, `workspace.workspace`, `catalog.*`, `apps` | app | act as the signed-in builder |
| App resource `postgres` (project `promote-portal-store`, CAN_CONNECT_AND_CREATE) and the endpoint enabled | app resources, Lakebase | request store (`portal.requests`); the app service principal has a Postgres role there |
| Service principal rights | workspace | CAN_MANAGE on the store project, `USE`/`CREATE SCHEMA` on `sandbox_<domain>`, read on `gold` |

`/health` reports `store: ok` when the Lakebase store is reachable. An update of the app replaces the whole spec, so
always send resources and scopes together (see `portal/configure_app.sh`).

## One-time grants (administrator, per domain)

The portal's service principal creates each project schema, so it owns it and can grant on it: it needs only the right
to create schemas in the domain's sandbox catalog, not MANAGE and not ALL PRIVILEGES. Run once per domain (replace
`accounting`; the portal service principal is the app's `service_principal_client_id`):

```sql
GRANT USE CATALOG, CREATE SCHEMA ON CATALOG sandbox_accounting TO `<portal service principal client id>`;
-- the builders read the domain's standard data (standing grant, not per project)
GRANT USE CATALOG ON CATALOG gold TO `sbx-accounting`;
GRANT USE SCHEMA, SELECT ON SCHEMA gold.accounting TO `sbx-accounting`;
```

Without the first grant, a space request cannot create the schema as the portal and falls back to the requester.

The portal also creates the project folder, so it needs manage rights on the parent folder of each domain (one-time):

```bash
databricks permissions update directories <object id of /Workspace/Projects/accounting> --profile <profile>   --json '{"access_control_list":[{"service_principal_name":"<portal service principal client id>","permission_level":"CAN_MANAGE"}]}'
```
