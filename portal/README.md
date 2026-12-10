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

- **Projects** - create a project (a shared folder `/Workspace/Projects/<domain>/<project>`, a schema
  `sandbox_<domain>.<project>`, and the naming rule for apps and jobs) and see what each project holds.
  Dashboards and pipeline sources belong to a project by folder; apps and jobs by name
  (`<project>` or `<project>-<name>`) or, for jobs, the tag `project=<project>`. Apps have no folder and no tags.
- **Promote** - pick a project, see all its assets together, add owner, backup and tester, run the platform
  checks, open ONE pull request (a first promotion or an update, detected from the repo). Assets that are in no
  project are listed but cannot be promoted.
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
