'''Promote portal v2: project-based promotion of a builder Sandbox assets.

Tabs:
  Provision         add a project name, check it, and create the space: schema
                    sandbox_<domain>.<project> with grants (read on silver/gold,
                    write inside the project schema only) plus a dev/<project>/
                    folder in the domain repo.
  Members           the project owner adds colleagues from the same sbx-<domain>
                    builder group as members: schema grants (read, or write as a
                    co-builder) and the right to promote each other's assets.
  Promote           pick the project and any number of Sandbox assets
                    (dashboards, apps, jobs, pipelines) -> ONE pull request.
  Promote a change  update the assets of an existing project.
  Releases          open pull requests; DOMAIN LEADS approve (merge) here.
  Status            projects in the repo and where each one stands.

Identity: the signed-in builders token lists their own assets. GitHub uses the
portal service-principal token (the GITHUB_TOKEN app resource): every domain
promotes into ONE domain repo (v4c-kailashm/<domain>-assets). Builders are repo
collaborators, so there is no per-user PAT and no github_users.json mapping.

Layout: ONE folder per project in the domain repo. Catalogs per workspace are
sandbox_<domain> (this sandbox workspace), staging_<domain> (staging workspace
7474653842584905) and prod_<domain> (prod workspace 7474655549345102). The
schema is the project name in every environment.

Checks: citizen-platform @ v2 (staging_/prod_/sandbox_ naming, job and pipeline checks).
'''
import base64
import io
import json
import os
import re
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import requests
import yaml
from flask import Flask, redirect, render_template_string, request
from databricks.sdk import WorkspaceClient
from databricks.sdk.core import Config
from databricks.sdk.service.workspace import ExportFormat

PLATFORM_ZIP = 'https://github.com/v4c-kailashm/citizen-platform/archive/refs/tags/v4.zip'
HOST = 'https://dbc-bf541c80-c370.cloud.databricks.com'
WAREHOUSES = {'staging': '155b39321ad3d9e8', 'prod': '8a837ab4a465d182'}   # one SQL warehouse per workspace
DOMAIN_LEADS = {'vaishnavi.s.borkar@v4c.ai', 'kailash.s.malani@v4c.ai'}

# The three environments. Staging and prod are separate workspaces; CI deploys
# there with the domain service principals (DBX_STAGING_SP_CLIENT_ID / DBX_PROD_SP_CLIENT_ID).
# Set STAGING_HOST / PROD_HOST in the app env once the workspace hosts are known.
WORKSPACES = {
    'sandbox': dict(host=HOST, ws_id=None, catalog='sandbox_{domain}'),
    'staging': dict(host=os.environ.get('STAGING_HOST') or 'https://dbc-1e7c50c9-d097.cloud.databricks.com', ws_id='7474653842584905', catalog='staging_{domain}'),
    'prod': dict(host=os.environ.get('PROD_HOST') or 'https://dbc-a0d6d1a5-df08.cloud.databricks.com', ws_id='7474655549345102', catalog='prod_{domain}'),
}
DOMAINS = {
    'accounting': dict(repo='v4c-kailashm/accounting-assets', stg_sp='6a1c633d-47eb-4120-a989-0f65111a2ec8',
                       prod_sp='3092236e-25d2-4341-9495-41ed96f0b23f', builders='sbx-accounting', consumers='accounting-users'),
    'fieldops': dict(repo='v4c-kailashm/fieldops-assets', stg_sp='19ea7640-5ec2-4a69-8520-55bc03045306',
                     prod_sp='52db7b9a-3728-4faa-ba32-b65625a02eb9', builders='sbx-fieldops', consumers='fieldops-users'),
}

PROMOTE_WORKFLOW = '''name: promote
on:
  pull_request:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  promote:
    uses: v4c-kailashm/citizen-platform/.github/workflows/promote.yml@v4
    with:
      sandbox_host: ${{ vars.DBX_SANDBOX_HOST }}
      sandbox_client_id: ${{ vars.DBX_SANDBOX_SP_CLIENT_ID }}
      prod_host: ${{ vars.DBX_PROD_HOST }}
      prod_client_id: ${{ vars.DBX_PROD_SP_CLIENT_ID }}
    secrets: inherit

'''

app = Flask(__name__)


# ------------------------------------------------------------------ identity
def client():
    tok = request.headers.get('X-Forwarded-Access-Token')
    if tok:
        host = os.environ.get('DATABRICKS_HOST', HOST)
        host = host if host.startswith('http') else 'https://' + host
        return WorkspaceClient(config=Config(host=host, token=tok, auth_type='pat'))
    return WorkspaceClient()


def whoami(w):
    me = w.current_user.me()
    groups = [g.display for g in (me.groups or [])]
    dom = next((d for d, c in DOMAINS.items() if c['builders'] in groups), None)
    return me.user_name, dom


def is_lead(user):
    return (user or '').lower() in DOMAIN_LEADS


def display_name(w):
    me = w.current_user.me()
    return me.display_name or (me.user_name or '').split('@')[0]


def group_members(w, group, me_name):
    try:
        found = list(w.groups.list(filter='displayName eq "%s"' % group))
        g = w.groups.get(found[0].id) if found else None
        me = w.current_user.me()
        return sorted({m.display for m in (g.members or []) if m.display and m.value != me.id and m.display != me.user_name})
    except Exception:
        return []


def slug(s):
    return re.sub(r'[^a-z0-9]+', '-', (s or '').lower()).strip('-')


# ------------------------------------------------------------------ assets (all four kinds)
def list_assets(w, user, dom=None, creators=None):
    '''Everything the builder and their project members own in the Sandbox: dashboards, apps,
    jobs, pipelines, tables.
    Dashboards/apps come from the builder token. Jobs and pipelines often need the
    portal service principal (the builder token has no jobs scope, and the SDP list
    API hides serverless pipelines), so both clients are tried per kind. Pipelines
    are also discovered from the builder's pipeline source folders.'''
    team = {(x or '').strip().lower() for x in (creators or []) if (x or '').strip()}
    team.add((user or '').lower())
    out = []

    def add(kind, aid, name, creator=None):
        if all(not (o['kind'] == kind and o['name'].lower() == (name or '').lower()) for o in out):
            out.append(dict(kind=kind, id=aid, name=name, creator=creator))

    # dashboards sit in each member's home folder; the builder token lists the
    # builder's own home, the portal service principal lists everyone's
    def _dash(wc, u):
        try:
            for o in wc.workspace.list('/Users/%s' % u):
                if o.object_type and o.object_type.value == 'DASHBOARD' and o.resource_id:
                    add('dashboard', o.path, o.path.rsplit('/', 1)[-1].replace('.lvdash.json', ''), u)
            return True
        except Exception:
            return False

    for u in sorted(team):
        for wc in (w, WorkspaceClient()):
            if _dash(wc, u):
                break
    for wc in (w, WorkspaceClient()):
        try:
            for a in wc.apps.list():
                if (a.creator or '').lower() in team and a.name not in ('promote-portal', 'promote-portal-v2') and not a.name.endswith(('-stg', '-prod')):
                    add('app', a.name, a.name, a.creator)
        except Exception:
            pass

    # jobs: builder token first, then the portal service principal; the list item
    # itself carries creator_user_name, so no per-job GET is needed here
    job_rows = []
    pipe_ids = []
    for wc in (w, WorkspaceClient()):
        try:
            for j in wc.jobs.list(limit=100, expand_tasks=True):
                for t in (j.settings.tasks if j.settings else []) or []:
                    pt = getattr(t, 'pipeline_task', None)
                    if pt and pt.pipeline_id and pt.pipeline_id not in pipe_ids:
                        pipe_ids.append(pt.pipeline_id)
                if (j.creator_user_name or '').lower() in team:
                    job_rows.append((j.job_id, j.settings.name, j.creator_user_name))
        except Exception:
            continue
    for jid, nm, cu in job_rows:
        add('job', str(jid), nm, cu)

    # pipelines: list API (usually empty for serverless SDP), then ids referenced
    # by jobs, then the builder's pipeline source folders
    pipe_rows = []
    for wc in (w, WorkspaceClient()):
        try:
            for p in wc.pipelines.list_pipelines():
                if (p.creator_user_name or '').lower() in team:
                    pipe_rows.append((p.pipeline_id, p.name))
        except Exception:
            continue
    for pid in pipe_ids:
        if any(str(x[0]) == str(pid) for x in pipe_rows):
            continue
        for wc in (w, WorkspaceClient()):
            try:
                spec = wc.pipelines.get(pid)
                if (spec.creator_user_name or '').lower() in team:
                    pipe_rows.append((pid, spec.name))
                break
            except Exception:
                continue
    for u in sorted(team):
        for wc in (w, WorkspaceClient()):
            try:
                for o in wc.workspace.list('/Users/%s' % u):
                    if not (o.object_type and o.object_type.value == 'DIRECTORY'):
                        continue
                    try:
                        kids = list(wc.workspace.list(o.path))
                    except Exception:
                        continue
                    if any(k.object_type and k.object_type.value == 'DIRECTORY' and k.path.rstrip('/').endswith('/transformations') for k in kids):
                        if all(x[1].lower() != o.path.rsplit('/', 1)[-1].lower() for x in pipe_rows):
                            pipe_rows.append((o.path, o.path.rsplit('/', 1)[-1]))
                break
            except Exception:
                continue
    for pid, nm in pipe_rows:
        add('pipeline', str(pid), nm)

    # tables: the builder's own tables in the domain sandbox catalog. Bundles cannot
    # deploy tables directly, so the DDL is exported as src/<table>/<table>.sql and a
    # sql_task job re-creates the table in staging/prod (CREATE TABLE IF NOT EXISTS).
    if dom:
        cat = 'sandbox_%s' % dom
        for wc in (w, WorkspaceClient()):
            try:
                for sch in wc.schemas.list(catalog_name=cat):
                    for t in wc.tables.list(catalog_name=cat, schema_name=sch.name):
                        if not t.name or 'VIEW' in (t.table_type or ''):
                            continue
                        if (t.created_by or '').lower() in team:
                            add('table', t.full_name, t.name, t.created_by)
            except Exception:
                pass
    return sorted(out, key=lambda a: (a['kind'], a['name']))


# ------------------------------------------------------------------ projects in the Sandbox
# A project is created once, in the Sandbox, and everything the builder makes for it belongs to it:
#   folder   /Workspace/Projects/<domain>/<project>   dashboards and pipeline sources are saved here; the builder group can edit
#   schema   sandbox_<domain>.<project>                tables the project's assets write; promoted as staging_/prod_<domain>.<project>
#   apps     named <project> or <project>-<something>   (apps have no folder and no tags)
#   jobs     tag project=<project>, or named like apps
# The Promote tab lists a project's assets together; anything outside a project cannot be promoted.
PROJECTS_ROOT = '/Projects'


def project_folder(dom, project):
    return '%s/%s/%s' % (PROJECTS_ROOT, dom, slug(project))


def _belongs_by_name(project, name):
    n = (name or '').lower()
    p = slug(project)
    return (n == p or n.startswith(p + '-')) and not n.endswith(('-stg', '-prod'))


def list_projects(w, dom):
    '''Names of the projects in the domain: the folders under /Projects/<domain>.'''
    try:
        return sorted(o.path.rsplit('/', 1)[-1] for o in w.workspace.list('%s/%s' % (PROJECTS_ROOT, dom))
                      if o.object_type and o.object_type.value == 'DIRECTORY')
    except Exception:
        return []


def create_project(w, dom, project, user):
    '''Idempotent. Returns [(what, status, detail)] so the page can show exactly what exists afterwards.'''
    c = DOMAINS[dom]
    s = slug(project)
    out = []
    folder = project_folder(dom, s)
    try:
        existed = True
        try:
            w.workspace.get_status(folder)
        except Exception:
            existed = False
        w.workspace.mkdirs(folder)
        oid = w.workspace.get_status(folder).object_id
        from databricks.sdk.service.iam import AccessControlRequest, PermissionLevel
        w.permissions.update(request_object_type='directories', request_object_id=str(oid), access_control_list=[
            AccessControlRequest(group_name=c['builders'], permission_level=PermissionLevel.CAN_EDIT)])
        out.append(('Folder', 'exists' if existed else 'created', '/Workspace' + folder + ' (%s can edit)' % c['builders']))
    except Exception as e:
        out.append(('Folder', 'failed', str(e)[:200]))
    cat = WORKSPACES['sandbox']['catalog'].format(domain=dom)
    try:
        res = w.statement_execution.execute_statement(
            warehouse_id=os.environ['DATABRICKS_WAREHOUSE_ID'], wait_timeout='50s',
            statement="CREATE SCHEMA IF NOT EXISTS `%s`.`%s` COMMENT 'Project %s (%s), created by %s'" % (cat, s, s, dom, user))
        ok = res.status.state.value == 'SUCCEEDED'
        out.append(('Schema', 'ready' if ok else 'failed', '%s.%s' % (cat, s) if ok else str(res.status.error)[:200]))
    except Exception as e:
        out.append(('Schema', 'failed', str(e)[:200]))
    return out


def project_assets(w, dom, project):
    '''The promotable assets that belong to the project: [dict(kind, id, name)].'''
    s = slug(project)
    folder = project_folder(dom, s)
    out = []
    try:
        for o in w.workspace.list(folder, recursive=True):
            t = o.object_type.value if o.object_type else ''
            if t == 'DASHBOARD' and o.resource_id:
                out.append(dict(kind='dashboard', id=o.path, name=o.path.rsplit('/', 1)[-1].replace('.lvdash.json', '')))
            elif t == 'FILE' and '/transformations/' in o.path:
                # a recursive listing yields files only, never directories: a pipeline is the folder above transformations/
                src = o.path.split('/transformations/')[0]
                out.append(dict(kind='pipeline', id=src, name=src.rsplit('/', 1)[-1]))
    except Exception:
        pass
    try:
        for a in w.apps.list():
            if _belongs_by_name(s, a.name):
                out.append(dict(kind='app', id=a.name, name=a.name))
    except Exception:
        pass
    for wc in (w, WorkspaceClient()):
        try:
            found = False
            for j in wc.jobs.list(limit=100):
                tags = (j.settings.tags if j.settings and j.settings.tags else {}) or {}
                if tags.get('project') == s or _belongs_by_name(s, j.settings.name if j.settings else ''):
                    out.append(dict(kind='job', id=str(j.job_id), name=j.settings.name))
                found = True
            if found:
                break
        except Exception:
            continue
    seen, uniq = set(), []
    for a in out:
        k = (a['kind'], a['id'])
        if k not in seen:
            seen.add(k)
            uniq.append(a)
    return sorted(uniq, key=lambda a: (a['kind'], a['name']))


def unassigned_assets(w, user, dom):
    '''Assets the builder owns that are in no project of the domain: shown, but they cannot be promoted.'''
    inside = set()
    for p in list_projects(w, dom):
        inside |= {(a['kind'], a['id']) for a in project_assets(w, dom, p)}
    return [a for a in list_assets(w, user) if (a['kind'], a['id']) not in inside]


def _download(w, path, source=False):
    '''Builder token first, then the portal service principal, so files created
    by project members can be exported too (home folders are owner-only).'''
    err = None
    for wc in (w, WorkspaceClient()):
        try:
            if source:
                with wc.workspace.download(path, format=ExportFormat.SOURCE) as f:
                    return f.read()
            with wc.workspace.download(path) as f:
                return f.read()
        except Exception as e:
            err = err or e
    raise err


def export_asset(w, kind, aid, key):
    '''Export one asset. Returns (display, src_files, resource_yaml, warnings).'''
    warns = []
    if kind == 'dashboard':
        display = aid.rsplit('/', 1)[-1].replace('.lvdash.json', '')
        body = _download(w, aid, source=True)
        res = ('resources:\n  dashboards:\n    %s:\n      display_name: "%s"\n      file_path: ../src/%s/%s.lvdash.json\n'
               '      warehouse_id: ${var.warehouse_id}\n      dataset_catalog: ${var.citizen_catalog}\n'
               '      dataset_schema: ${var.citizen_schema}\n      embed_credentials: false\n') % (key, display, key, key)
        return display, {'%s/%s.lvdash.json' % (key, key): body}, res, warns
    if kind == 'app':
        try:
            a = w.apps.get(aid)
        except Exception:
            a = WorkspaceClient().apps.get(aid)   # a co-member's app: the portal SP can read it
        src = (a.active_deployment.source_code_path if a.active_deployment else None) or a.default_source_code_path
        files = {}
        for o in w.workspace.list(src, recursive=True):
            if o.object_type and o.object_type.value == 'FILE' and '__pycache__' not in o.path:
                files['%s/%s' % (key, o.path[len(src):].lstrip('/'))] = _download(w, o.path)
        rlines = []
        for r in (a.resources or []):
            if r.sql_warehouse:
                perm = r.sql_warehouse.permission.value if r.sql_warehouse.permission else 'CAN_USE'
                rlines.append('        - name: %s\n          sql_warehouse:\n            id: ${var.warehouse_id}\n            permission: %s\n' % (r.name, perm))
            elif getattr(r, 'postgres', None):
                # One Lakebase project per environment: the bundle takes the branch and database per target.
                rlines.append('        - name: %s\n          postgres:\n            branch: ${var.lakebase_branch}\n'
                              '            database: ${var.lakebase_database}\n            permission: CAN_CONNECT_AND_CREATE\n' % r.name)
            else:
                warns.append('resource %s is not carried over (only SQL warehouse and Lakebase are supported); declare it by hand' % r.name)
        scopes = ''.join('        - %s\n' % sc for sc in (a.user_api_scopes or []))
        res = ('resources:\n  apps:\n    %s:\n      name: ${var.app_%s}\n      description: %s\n      source_code_path: ../src/%s\n%s'
               '      resources:\n%s') % (key, key, a.name, key, ('      user_api_scopes:\n' + scopes) if scopes else '', ''.join(rlines))
        return a.name, files, res, warns
    if kind == 'pipeline':
        if not str(aid).isdigit():
            # serverless SDP pipelines are hidden from the list API, so standalone
            # pipelines are identified by their source folder; export from disk
            display = aid.rsplit('/', 1)[-1]
            files, libs = {}, []
            for o in w.workspace.list(aid, recursive=True):
                if o.object_type and o.object_type.value == 'FILE' and o.path.endswith('.py'):
                    fname = o.path.rsplit('/', 1)[-1]
                    files['%s/%s' % (key, fname)] = _download(w, o.path, source=True)
                    libs.append('        - notebook:\n            path: ../src/%s/%s\n' % (key, fname))
            res = ('resources:\n  pipelines:\n    %s:\n      name: %s\n      catalog: ${var.citizen_catalog}\n      schema: ${var.citizen_schema}\n'
                   '      libraries:\n%s') % (key, display, ''.join(libs) or '        []\n')
            return display, files, res, ['pipeline id unknown (list API hides serverless pipelines); exported from the source folder %s' % aid]
        try:
            p = w.pipelines.get(int(aid))
        except Exception:
            p = WorkspaceClient().pipelines.get(int(aid))
        display = p.name
        files = {}
        libs = []
        for lib in (p.spec.libraries or []):
            if lib.notebook and lib.notebook.path:
                body = _download(w, lib.notebook.path, source=True)
                fname = lib.notebook.path.rsplit('/', 1)[-1]
                if not fname.endswith('.py'):
                    fname += '.py'
                files['%s/%s' % (key, fname)] = body
                libs.append('        - notebook:\n            path: ../src/%s/%s\n' % (key, fname))
            elif lib.file and lib.file.path:
                body = _download(w, lib.file.path)
                fname = lib.file.path.rsplit('/', 1)[-1]
                files['%s/%s' % (key, fname)] = body
                libs.append('        - file:\n            path: ../src/%s/%s\n' % (key, fname))
        res = ('resources:\n  pipelines:\n    %s:\n      name: %s\n      catalog: ${var.citizen_catalog}\n      schema: ${var.citizen_schema}\n'
               '      libraries:\n%s') % (key, display, ''.join(libs) or '        []\n')
        if p.spec.catalog or p.spec.schema:
            warns.append('pipeline currently targets %s.%s in the Sandbox; the promoted bundle points it at ${var.citizen_catalog}.${var.citizen_schema}' % (p.spec.catalog, p.spec.schema))
        return display, files, res, warns
    if kind == 'table':
        try:
            t = w.tables.get(aid)
        except Exception:
            t = WorkspaceClient().tables.get(aid)
        display = t.name
        cols = []
        for c in (t.columns or []):
            col = '  %s %s' % (c.name, c.type_text or c.type_name or 'string')
            if c.comment:
                col += " COMMENT '%s'" % c.comment.replace("'", "''")
            cols.append(col)
        if not cols:
            raise ValueError('table %s has no columns' % aid)
        body = ('CREATE TABLE IF NOT EXISTS ${var.citizen_catalog}.${var.citizen_schema}.%s (\n%s\n)\nUSING DELTA;\n'
                % (t.name, ',\n'.join(cols)))
        res = ('resources:\n  jobs:\n    %s:\n      name: ${var.citizen_schema}-ddl-%s\n'
               '      schedule:\n        quartz_cron_expression: "0 0 3 * * ?"\n        timezone_id: UTC\n'
               '      tasks:\n        - task_key: create_table\n          max_retries: 1\n          min_retry_interval_millis: 10000\n'
               '          sql_task:\n            file:\n              path: ../src/%s/%s.sql\n            warehouse_id: ${var.warehouse_id}\n'
               '      queue:\n        enabled: true\n') % (key, t.name, key, t.name)
        warns = ['the DDL creates the table EMPTY in staging/prod - no data is copied',
                 'reference the table in dashboards as <project-schema>.%s (two-part name) so each target catalog resolves it' % t.name]
        if (t.table_constraints or []) or (t.cluster_by or []) or (t.properties or {}):
            warns.append('constraints, clustering or table properties on the sandbox table are not carried over by the simple DDL export')
        return display, {'%s/%s.sql' % (key, t.name): body.encode()}, res, warns
    if kind == 'job':
        try:
            j = w.jobs.get(int(aid))
        except Exception:
            j = WorkspaceClient().jobs.get(int(aid))
        display = j.settings.name
        settings = j.settings.as_dict()
        for t in settings.get('tasks', []):
            pt = t.get('pipeline_task')
            if pt and pt.get('pipeline_id'):
                t['pipeline_task']['pipeline_id'] = '${resources.pipelines.pipeline_%s.id}' % pt['pipeline_id']
                warns.append('job task %s references pipeline %s by id; the bundle rewrites it to the promoted pipeline resource. Promote that pipeline in the same project.' % (t.get('task_key'), pt['pipeline_id']))
        body = yaml.safe_dump(settings, sort_keys=False, default_flow_style=False)
        indented = '\n'.join('      ' + ln for ln in body.splitlines())
        res = 'resources:\n  jobs:\n    %s:\n%s\n' % (key, indented)
        return display, {}, res, warns
    raise ValueError('unknown kind %s' % kind)


# ------------------------------------------------------------------ project bundle
def _target_perms(assets, group):
    lines = []
    for kind, _aid, key in assets:
        if kind == 'dashboard':
            lines += ['      dashboards:', '        %s:' % key, '          permissions:',
                      '            - level: CAN_RUN', '              group_name: %s' % group]
        elif kind == 'app':
            lines += ['      apps:', '        %s:' % key, '          permissions:',
                      '            - level: CAN_USE', '              group_name: %s' % group]
    return ('    resources:\n' + '\n'.join(lines) + '\n') if lines else ''


def _app_name(proj, key, env):
    '''App names are workspace-global, lowercase, at most 30 characters; do not repeat the project name.'''
    base = key if key.startswith(proj) else '%s-%s' % (proj, key)
    return '%s-%s' % (base[:30 - len(env) - 1].rstrip('-'), env)


def _app_vars(assets, proj):
    defs, stg, prd = [], [], []
    for kind, _aid, key in assets:
        if kind == 'app':
            defs.append('  app_%s:\n    description: App name for this target\n' % key)
            stg.append('      app_%s: %s\n' % (key, _app_name(proj, key, 'stg')))
            prd.append('      app_%s: %s\n' % (key, _app_name(proj, key, 'prod')))
    return ''.join(defs), ''.join(stg), ''.join(prd)


def _lakebase_vars(proj, env):
    b = 'projects/%s-%s/branches/production' % (proj, env)
    return '      lakebase_branch: %s\n      lakebase_database: %s/databases/databricks-postgres\n' % (b, b)


def build_project_bundle(dom, project, chosen, owner, backup, tester=''):
    '''chosen: list of (kind, asset_id). Returns (name, files dict, notes).
    tester: the colleague who tries the asset in staging and signs off (required, and not the owner, for apps, pipelines and jobs).'''
    c = DOMAINS[dom]
    name = slug(project)
    w = client()
    files = {'asset.yml': ('owner: %s\nbackup: %s\n%sdomain: %s\ntier: 1\nkind: project\nproject: %s\ncost_tag: %s-%s\n'
                           % (owner, backup, ('tester: %s\n' % tester) if tester else '', dom, project, dom, name)).encode()}
    assets, res_files, notes = [], [], []
    for kind, aid in chosen:
        base = slug(aid if kind == 'app' else aid.rsplit('/', 1)[-1].split('.')[0] if kind == 'dashboard' else (aid.rsplit('.', 1)[-1] if kind == 'table' else aid))
        key = {'job': 'job_%s' % base, 'pipeline': 'pipeline_%s' % base, 'table': 'table_%s' % base}.get(kind, base)
        display, src, res, warns = export_asset(w, kind, aid, key)
        notes += ['%s (%s): %s' % (display, kind, x) for x in warns]
        assets.append((kind, aid, key))
        files.update({'src/' + p: b for p, b in src.items()})
        res_files.append((key, kind, res))
    for key, kind, res in res_files:
        files['resources/%s.%s.yml' % (key, kind)] = res.encode()
    adefs, astg, aprd = _app_vars(assets, name)
    has_app = any(k == 'app' for k, _a, _k in assets)
    pg_keys = [key for key, kind, res in res_files if kind == 'app' and '${var.lakebase_branch}' in res]
    if pg_keys:
        # Platform convention: one Lakebase project per app and environment, <app>-stg and <app>-prod,
        # created at provisioning with the default production branch and database.
        lb = pg_keys[0]
        if len(pg_keys) > 1:
            notes.append('more than one app uses Lakebase; the bundle wires them all to the project %s-stg / %s-prod' % (lb, lb))
        adefs += '  lakebase_branch:\n    description: Lakebase branch for this target\n  lakebase_database:\n    description: Lakebase database for this target\n'
        astg += _lakebase_vars(lb, 'stg')
        aprd += _lakebase_vars(lb, 'prod')
        files['asset.yml'] += b'lakebase_data: start_empty\n'
    # A bundle that contains an app cannot use run_as (the app is owned by whoever deploys it),
    # so CI signs in as the domain service principal instead.
    stg_ra = '' if has_app else '    run_as:\n      service_principal_name: "%s"\n' % c['stg_sp']
    prod_ra = '' if has_app else '    run_as:\n      service_principal_name: "%s"\n' % c['prod_sp']
    tmpl = ('bundle:\n  name: @NAME@\ninclude:\n  - resources/*.yml\nvariables:\n'
            '  warehouse_id:\n    description: SQL warehouse for this target\n'
            '  citizen_catalog:\n    description: Domain catalog for this target\n'
            '  citizen_schema:\n    description: Schema for this project (the project name)\n@APPDEFS@'
            'targets:\n'
            '  staging:\n    mode: production\n@STG_RA@'
            '    workspace:\n@STG_HOST_LINE@      root_path: /Workspace/citizen/@DOM@/staging/${bundle.name}\n@STG_PERMS@'
            '    variables:\n      warehouse_id: @WH_STG@\n      citizen_catalog: staging_@DOM@\n      citizen_schema: @SCHEMA@\n@APPSTG@'
            '  prod:\n    mode: production\n@PROD_RA@'
            '    workspace:\n@PROD_HOST_LINE@      root_path: /Workspace/citizen/@DOM@/prod/${bundle.name}\n@PROD_PERMS@'
            '    variables:\n      warehouse_id: @WH_PROD@\n      citizen_catalog: prod_@DOM@\n      citizen_schema: @SCHEMA@\n@APPPRD@')
    # Emit workspace.host only when it is actually known. When omitted, the bundle CLI
    # signs into whatever DATABRICKS_HOST the caller sets - CI sets it per environment
    # (staging_host / prod_host), the three-workspace layout: staging deploys to the
    # staging workspace, prod to the prod workspace. A hard-coded placeholder host
    # (TODO-SET-...) would fail bundle validate.
    stg_host = WORKSPACES['staging']['host']
    prod_host = WORKSPACES['prod']['host']
    for a, b in {'@NAME@': name, '@DOM@': dom, '@SCHEMA@': name, '@WH_STG@': WAREHOUSES['staging'], '@WH_PROD@': WAREHOUSES['prod'],
                 '@STG_RA@': stg_ra, '@PROD_RA@': prod_ra,
                 '@STG_HOST_LINE@': ('      host: %s\n' % stg_host) if stg_host else '',
                 '@PROD_HOST_LINE@': ('      host: %s\n' % prod_host) if prod_host else '',
                 '@APPDEFS@': adefs, '@APPSTG@': astg, '@APPPRD@': aprd,
                 '@STG_PERMS@': _target_perms(assets, c['builders']),
                 '@PROD_PERMS@': _target_perms(assets, c['consumers'])}.items():
        tmpl = tmpl.replace(a, b)
    files['databricks.yml'] = tmpl.encode()
    return name, files, notes


# ------------------------------------------------------------------ platform rules (pinned tag)
def load_platform():
    dest = Path(tempfile.gettempdir()) / 'citizen-platform-v3'
    if not (dest / 'checks').exists():
        r = requests.get(PLATFORM_ZIP, timeout=60)
        r.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            z.extractall(dest.parent / '_pf')
        src = next((dest.parent / '_pf').iterdir())
        src.rename(dest)
    if str(dest) not in sys.path:
        sys.path.insert(0, str(dest))
    return dest


def run_checks(files, name):
    load_platform()
    os.environ.setdefault('SENSITIVITY_SOURCE', 'unity-catalog')
    from checks.engine import run_all
    root = Path(tempfile.mkdtemp()) / name
    for p, b in files.items():
        f = root / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b)
    ctx, results = run_all(root)
    return results


def adjudicate(results, dom):
    '''Pass results through: citizen-platform v2 already has the naming rules, so nothing is downgraded.'''
    out = []
    for r in results:
        ok, lvl, detail = r.ok, r.level, r.detail
        out.append(dict(id=r.id, name=r.name, ok=ok, level=lvl, detail=detail, fix=r.fix))
    return out


# ------------------------------------------------------------------ GitHub (service principal)
def _gh_headers():
    tok = os.environ.get('GITHUB_TOKEN')
    return {'Authorization': 'Bearer ' + tok, 'Accept': 'application/vnd.github+json'} if tok else None


def repo_projects(repo):
    '''Existing project folders at the repo root.'''
    h = _gh_headers()
    if not h:
        return None
    r = requests.get('https://api.github.com/repos/%s/git/trees/main?recursive=1' % repo, headers=h, timeout=30)
    if r.status_code != 200:
        return None
    projects = set()
    for item in r.json().get('tree', []):
        if item['type'] in ('blob', 'tree') and '/' in item['path'] and not item['path'].startswith('.'):
            projects.add(item['path'].split('/', 1)[0])
    return sorted(projects)


def project_files(repo, name):
    '''{path inside the project folder: (bytes, blob sha)} for an existing project.'''
    h = _gh_headers()
    if not h:
        return None
    api = 'https://api.github.com/repos/' + repo
    tree = requests.get(api + '/git/trees/main?recursive=1', headers=h, timeout=30).json().get('tree', [])
    out = {}
    for item in tree:
        if item['type'] == 'blob' and item['path'].startswith(name + '/'):
            blob = requests.get(item['url'], headers=h, timeout=30).json()
            out[item['path'][len(name) + 1:]] = (base64.b64decode(blob['content']), item['sha'])
    return out


def _norm(path, data):
    if path.endswith('.json'):
        try:
            return json.dumps(json.loads(data), indent=2, sort_keys=True).encode()
        except Exception:
            return data
    return data


def _uc_rest(wc, method, path, body=None):
    return requests.request(method, '%s/api/2.1/unity-catalog%s' % (wc.config.host.rstrip('/'), path),
                            headers=wc.config.authenticate(), json=body, timeout=30)


def uc_grant(w, securable, full_name, principal, privileges):
    '''PUT a Unity Catalog grant; the builder token is tried first, then the portal
    service principal, because catalog-level rights often sit with the portal SP.'''
    detail = 'not attempted'
    for wc in (w, WorkspaceClient()):
        try:
            r = _uc_rest(wc, 'PUT', '/permissions/%s/%s' % (securable, full_name),
                         {'changes': [{'principal': principal, 'privileges': privileges}]})
            if r.status_code in (200, 201):
                return True, 'granted'
            detail = 'HTTP %s %s' % (r.status_code, r.text[:150])
        except Exception as e:
            detail = str(e)
    return False, detail


def uc_revoke(w, securable, full_name, principal):
    '''Best-effort removal of all privileges a principal holds on a securable (an
    empty privilege list clears them); builder token first, then the portal SP.'''
    detail = 'not attempted'
    for wc in (w, WorkspaceClient()):
        try:
            r = _uc_rest(wc, 'PUT', '/permissions/%s/%s' % (securable, full_name),
                         {'changes': [{'principal': principal, 'privileges': []}]})
            if r.status_code in (200, 201):
                return True, 'revoked'
            detail = 'HTTP %s %s' % (r.status_code, r.text[:150])
        except Exception as e:
            detail = str(e)
    return False, detail


def grant_space(w, dom, c, project):
    '''Grants for a project space: the builder group may read silver/gold and work inside the project schema
    (write stays inside it). Idempotent. Returns [(what, status, detail)].'''
    s = slug(project)
    cat = 'sandbox_%s' % dom
    out = []
    ok, why = uc_grant(w, 'schema', '%s.%s' % (cat, s), c['builders'], ['USE_SCHEMA', 'SELECT', 'CREATE', 'MODIFY'])
    out.append(('Schema grants', 'granted' if ok else 'failed',
                '%s on %s.%s for %s' % ('USE_SCHEMA, SELECT, CREATE, MODIFY', cat, s, c['builders']) if ok else why))
    for ref in ('silver', 'gold'):
        if _uc_rest(w, 'GET', '/catalogs/%s' % ref).status_code != 200:
            out.append(('Read on %s' % ref, 'skipped', 'catalog %s does not exist in this workspace' % ref))
            continue
        ok, why = uc_grant(w, 'catalog', ref, c['builders'], ['USE_CATALOG', 'SELECT'])
        out.append(('Read on %s' % ref, 'granted' if ok else 'failed', c['builders'] if ok else why))
    return out


def create_git_folder(repo, project, owner):
    '''Create dev/<project>/ in the domain repo: PUT a placeholder README to main via the
    contents API (the same mechanism open_project_pr uses). Returns (path_or_None, error_or_None).'''
    h = _gh_headers()
    if not h:
        return None, 'No GITHUB_TOKEN is configured on the portal app, so the git folder was not created.'
    s = slug(project)
    api = 'https://api.github.com/repos/' + repo
    pth = 'dev/%s/README.md' % s
    if requests.get(api + '/contents/' + pth + '?ref=main', headers=h, timeout=30).status_code == 200:
        return None, None
    body = ('# %s\n\nProject space created from the Promote portal.\n\n'
            '* Sandbox schema: `sandbox_<domain>.%s` (schema = project name)\n'
            '* Everything for this project lives under `dev/%s/`\n'
            '* Owner: %s\n\nOne pull request per project promotes these assets to prod.\n'
            % (project, s, s, owner)).encode()
    r = requests.put(api + '/contents/' + pth, headers=h, timeout=30,
                     json={'message': 'Create project space %s from the Promote portal' % s,
                           'content': base64.b64encode(body).decode(), 'branch': 'main'})
    if r.status_code in (200, 201):
        return pth, None
    return None, 'creating the git folder failed: HTTP %s %s' % (r.status_code, r.text[:200])


def open_project_pr(repo, name, files, title, body, existing=None):
    h = _gh_headers()
    if not h:
        return None, 'No GITHUB_TOKEN is configured on the portal app, so the pull request was not opened.'
    existing = existing or {}
    changes = {}
    for pth, data in files.items():
        data = _norm(pth, data)
        if pth in existing and _norm(pth, existing[pth][0]) == data:
            continue
        changes[pth] = data
    if not changes:
        return None, 'No changes: the project in the repo is identical to what you selected, so there is nothing to promote.'
    api = 'https://api.github.com/repos/' + repo
    sha = requests.get(api + '/git/ref/heads/main', headers=h, timeout=30).json()['object']['sha']
    branch = '%s/%s' % ('update' if existing else 'promote', name)
    r = requests.post(api + '/git/refs', headers=h, json={'ref': 'refs/heads/' + branch, 'sha': sha}, timeout=30)
    if r.status_code == 422:
        branch += '-%d' % int(time.time())
        r = requests.post(api + '/git/refs', headers=h, json={'ref': 'refs/heads/' + branch, 'sha': sha}, timeout=30)
    r.raise_for_status()
    wpath = '.github/workflows/promote.yml'
    if requests.get(api + '/contents/' + wpath + '?ref=' + branch, headers=h, timeout=30).status_code == 404:
        requests.put(api + '/contents/' + wpath, headers=h,
                     json={'message': 'Add promote workflow', 'content': base64.b64encode(PROMOTE_WORKFLOW.encode()).decode(), 'branch': branch},
                     timeout=30).raise_for_status()
    for pth, data in changes.items():
        payload = {'message': '%s %s: %s' % ('Update' if existing else 'Promote', name, pth),
                   'content': base64.b64encode(data).decode(), 'branch': branch}
        if pth in existing:
            payload['sha'] = existing[pth][1]
        requests.put(api + '/contents/%s/%s' % (name, pth), headers=h, json=payload, timeout=30).raise_for_status()
    pr = requests.post(api + '/pulls', headers=h, json={'title': title, 'head': branch, 'base': 'main', 'body': body}, timeout=30)
    pr.raise_for_status()
    return pr.json()['number'], pr.json()['html_url']


def list_prs(repo):
    h = _gh_headers()
    if not h:
        return None
    r = requests.get('https://api.github.com/repos/%s/pulls?state=open&per_page=30' % repo, headers=h, timeout=30)
    if r.status_code != 200:
        return None
    prs = []
    for p in r.json():
        st = requests.get('https://api.github.com/repos/%s/commits/%s/check-runs' % (repo, p['head']['sha']), headers=h, timeout=30).json()
        runs = [(c['name'], c['conclusion'] or c['status']) for c in st.get('check_runs', [])]
        prs.append(dict(number=p['number'], title=p['title'], user=p['user']['login'], url=p['html_url'],
                        head=p['head']['ref'], checks=runs))
    return prs


def merge_pr(repo, number):
    h = _gh_headers()
    pr = requests.get('https://api.github.com/repos/%s/pulls/%s' % (repo, number), headers=h, timeout=30).json()
    mergeable = pr.get('mergeable')
    r = requests.put('https://api.github.com/repos/%s/pulls/%s/merge' % (repo, number), headers=h,
                     json={'merge_method': 'squash', 'commit_title': '%s (#%s)' % (pr.get('title', 'pr'), number)}, timeout=30)
    return r.status_code == 200, r.json().get('message', ''), mergeable


# ------------------------------------------------------------------ project members (membership record)
def project_members(repo, project):
    '''The membership record dev/<project>/members.yml: {owner, members, writers}, or None when absent.'''
    h = _gh_headers()
    if not h:
        return None
    r = requests.get('https://api.github.com/repos/%s/contents/dev/%s/members.yml' % (repo, slug(project)),
                     headers=h, params={'ref': 'main'}, timeout=30)
    if r.status_code != 200:
        return None
    try:
        doc = yaml.safe_load(base64.b64decode(r.json()['content']).decode()) or {}
    except Exception:
        return None
    return dict(owner=(doc.get('owner') or '').strip(),
                members=sorted({(m or '').strip() for m in (doc.get('members') or []) if (m or '').strip()}, key=lambda x: x.lower()),
                writers=[(m or '').strip() for m in (doc.get('writers') or []) if (m or '').strip()])


def write_project_members(repo, project, owner, members, writers):
    '''Create or update dev/<project>/members.yml on main. Returns (ok, error).'''
    h = _gh_headers()
    if not h:
        return False, 'No GITHUB_TOKEN is configured on the portal app, so the membership record was not written.'
    api = 'https://api.github.com/repos/%s/contents/dev/%s/members.yml' % (repo, slug(project))
    doc = yaml.safe_dump({'owner': owner, 'members': list(members), 'writers': list(writers)},
                         sort_keys=False, default_flow_style=False)
    payload = {'message': 'Update project members for %s' % slug(project),
               'content': base64.b64encode(doc.encode()).decode(), 'branch': 'main'}
    r = requests.get(api, headers=h, params={'ref': 'main'}, timeout=30)
    if r.status_code == 200:
        payload['sha'] = r.json()['sha']
    put = requests.put(api, headers=h, json=payload, timeout=30)
    return (put.status_code in (200, 201)), 'HTTP %s %s' % (put.status_code, put.text[:200])


# ------------------------------------------------------------------ pages
TABS = [('/', 'Projects'), ('/members', 'Members'), ('/promote', 'Promote'), ('/releases', 'Releases and rollback'), ('/status', 'Status')]
PAGE = '''<!doctype html><html><head><meta charset=utf-8><title>Promote portal v2</title>
<style>body{font:15px Arial;margin:0;background:#f4f1fd;color:#262b3d}header{background:#10163f;color:#fff;padding:14px 28px;font-size:20px;font-weight:700}
main{max-width:980px;margin:16px auto 24px;padding:0 20px}.card{background:#fff;border:2px solid #8b5cf6;border-radius:14px;padding:18px 22px;margin-bottom:18px}
h2{margin:0 0 10px;color:#3e4b6b}table{border-collapse:collapse;width:100%}td,th{padding:8px;border-bottom:1px solid #e3def7;text-align:left}
.btn{background:#8b5cf6;color:#fff;border:0;border-radius:8px;padding:8px 16px;font-size:14px;cursor:pointer}.pass{color:#1f8c50}.fail{color:#c82832;font-weight:700}.warn{color:#d9822b}
small{color:#6e768c}input,select{padding:6px;border:1px solid #cfc8ea;border-radius:6px}.tabs{margin:14px auto 0;max-width:980px;padding:0 20px}
.tabs a{display:inline-block;padding:6px 14px;margin-right:6px;border-radius:14px;background:#fff;color:#3e4b6b;text-decoration:none;border:1px solid #cfc8ea}
.tabs a.on{background:#8b5cf6;color:#fff;border-color:#8b5cf6}</style></head><body>
<header>Promote portal <small style="color:#c9ccee;font-weight:400">· v2 · projects</small></header>
<div class=tabs>{% for u, t in tabs %}<a href="{{ u }}" class="{{ 'on' if u == cur else '' }}">{{ t }}</a>{% endfor %}</div>
<main>{{ body|safe }}</main></body></html>'''


def page(body, cur='/'):
    return render_template_string(PAGE, body=body, tabs=TABS, cur=cur)


def results_table(rows):
    out = ['<table><tr><th>Check</th><th>Result</th><th>Detail</th></tr>']
    for r in rows:
        cls = 'pass' if r['ok'] else ('fail' if r['level'] == 'error' else 'warn')
        txt = 'PASS' if r['ok'] else ('FAIL' if r['level'] == 'error' else 'WARN')
        extra = '<br><small>Found: %s<br>Fix: %s</small>' % (r['detail'], r['fix']) if not r['ok'] else ''
        out.append('<tr><td>%s</td><td class=%s>%s</td><td>%s%s</td></tr>' % (r['id'], cls, txt, r['name'], extra))
    return ''.join(out) + '</table>'


def mapping_table(dom, project):
    rows = []
    for env in ('sandbox', 'staging', 'prod'):
        ws = WORKSPACES[env]
        note = 'this workspace' if env == 'sandbox' else 'workspace %s%s' % (ws['ws_id'], ' · host set' if ws['host'] else ' · host not set yet')
        rows.append('<tr><td>%s</td><td><code>%s.%s</code></td><td>%s</td></tr>' % (env.upper(), ws['catalog'].format(domain=dom), project, note))
    return '<table><tr><th>Environment</th><th>Catalog.schema</th><th>Workspace</th></tr>%s</table>' % ''.join(rows)


def _ctx(w):
    user, dom = whoami(w)
    return user, dom, (DOMAINS.get(dom) if dom else None)


def no_domain(cur):
    return page('<div class=card><h2>No domain</h2>You are not in a builder group (sbx-&lt;domain&gt;), so there is nothing to promote yet.</div>', cur=cur)


@app.route('/health')
def health():
    return {'status': 'ok'}


# ------------------------------------------------------------------ Projects (create, then see what is in each)
def _projects_card(w, user, dom, c):
    rows = ''
    in_repo = repo_projects(c['repo']) or []
    for p in list_projects(w, dom):
        kinds = {}
        for a in project_assets(w, dom, p):
            kinds[a['kind']] = kinds.get(a['kind'], 0) + 1
        summary = ', '.join('%d %s' % (n, k) for k, n in sorted(kinds.items())) or 'no assets yet'
        rows += '<tr><td>%s</td><td>%s</td><td>%s</td><td><a href="/promote?project=%s">Promote</a></td></tr>' % (
            p, summary, 'in repo' if p in in_repo else 'not promoted yet', p)
    return ('<div class=card><h2>Projects in %s</h2><table><tr><th>Project</th><th>Assets</th><th>State</th><th></th></tr>%s</table></div>'
            % (dom, rows or '<tr><td colspan=4>No projects yet. Create the first one above.</td></tr>'))


@app.route('/')
def provision():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/')
    body = ['<div class=card><h2>Create a project</h2>'
            '<p><small>A project is your working area: a shared folder for dashboards and pipelines, a schema for the tables '
            'they write, and a name prefix for apps and jobs. Everything you promote belongs to a project.</small></p>'
            '<form method=post action=/project><input name=project placeholder=project_name> <button class=btn>Create project</button></form></div>']
    name = request.args.get('project', '').strip()
    if name:
        s = slug(name)
        body.append('<div class=card><h2>Project: %s</h2><p>Folder <code>%s</code> · apps and jobs named <code>%s-&lt;name&gt;</code></p>%s</div>'
                    % (s, '/Workspace' + project_folder(dom, s), s, mapping_table(dom, s)))
    body.append(_projects_card(w, user, dom, c))
    return page(''.join(body), cur='/')


@app.route('/project', methods=['POST'])
def project_create():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/')
    name = slug(request.form.get('project') or '')
    if not name or len(name) > 40:
        return page('<div class=card><p class=fail>Give the project a short name (letters, numbers, hyphens).</p><a href=/>Back</a></div>', cur='/')
    done = create_project(w, dom, name, user)
    done += grant_space(w, dom, c, name)
    pth, gerr = create_git_folder(c['repo'], name, user)
    done.append(('Git folder', 'failed' if gerr else ('created' if pth else 'exists'),
                 gerr or 'dev/%s/ in %s' % (name, c['repo'])))
    if not gerr and project_members(c['repo'], name) is None:
        okm, em = write_project_members(c['repo'], name, user, [], [])
        done.append(('Members record', 'created' if okm else 'failed',
                     'dev/%s/members.yml (owner %s); add colleagues on the Members tab' % (name, user) if okm else em))
    rows_ok = ('created', 'exists', 'ready', 'granted', 'skipped')
    rows = ''.join('<tr><td>%s</td><td class=%s>%s</td><td>%s</td></tr>' % (
        what, 'pass' if st in rows_ok else 'fail', st, detail) for what, st, detail in done)
    return page('<div class=card><h2>Project %s</h2><table><tr><th></th><th>State</th><th>Where</th></tr>%s</table>'
                '<p><small>Save dashboards and pipelines in the folder. Name apps and jobs <code>%s-&lt;name&gt;</code>. '
                'Then open the Promote tab.</small></p><p><a href="/promote?project=%s">Go to Promote</a> · <a href=/>Projects</a></p></div>'
                % (name, rows, name, name), cur='/')


# ------------------------------------------------------------------ Promote (multi-asset)
def _intake(w, dom):
    me = display_name(w)
    owner = request.form.get('owner') or me
    backup = request.form.get('backup_other', '').strip() or request.form.get('backup', '').strip()
    tester = request.form.get('tester_other', '').strip() or request.form.get('tester', '').strip()
    return me, owner, backup, tester


def _selected_assets():
    chosen = []
    for v in request.form.getlist('asset'):
        kind, _, aid = v.partition(':')
        if kind in ('dashboard', 'app', 'job', 'pipeline', 'table') and aid:
            chosen.append((kind, aid))
    return chosen


def _promote_form(w, user, dom, c, action, project='', err=''):
    '''Pick a project (created in Provision), see all its assets together, promote them in one pull request.'''
    projects = list_projects(w, dom)
    opts = ''.join('<option%s>%s</option>' % (' selected' if p == project else '', p) for p in projects)
    card = ['<div class=card><h2>%s</h2>' % action]
    if err:
        card.append('<p class=fail>%s</p>' % err)
    card.append('<form method=get><p>Project <select name=project><option value="">choose a project</option>%s</select> '
                '<button class=btn>Show its assets</button> <small>New project? Create it on the Projects tab first.</small></p></form>' % opts)
    if project:
        s = slug(project)
        assets = project_assets(w, dom, s) if s in projects else []
        in_repo = (repo_projects(c['repo']) or [])
        note = ('<p class=warn><b>%s</b> is already in %s: this opens an update to it.</p>' % (s, c['repo'])) if s in in_repo else \
               ('<p class=pass><b>%s</b> is not in %s yet: this is its first promotion.</p>' % (s, c['repo']))
        cands = group_members(w, c['builders'], user)
        bopts = '<option value="">Choose a colleague</option>' + ''.join('<option>%s</option>' % x for x in cands)
        rows = ''.join('<tr><td>%s</td><td>%s</td><td><input type=checkbox name=asset value="%s:%s" checked></td></tr>'
                       % (a['kind'], a['name'], a['kind'], a['id']) for a in assets)
        card.append('<form method=post><input type=hidden name=project value="%s">%s' % (s, note))
        card.append('<p>Owner <input name=owner> Backup <select name=backup>%s</select> or <input name=backup_other placeholder=type_a_name></p>' % bopts)
        card.append('<p>Tester <select name=tester>%s</select> or <input name=tester_other placeholder=type_a_name> '
                    '<small>(required for apps, pipelines and jobs; not the owner. Tries it in staging and signs off.)</small></p>' % bopts)
        card.append('<table><tr><th>Type</th><th>Name</th><th>Promote</th></tr>%s</table>'
                    % (rows or '<tr><td colspan=3>This project has no promotable assets yet. Save dashboards and pipelines in %s, '
                               'and name apps and jobs %s-&lt;name&gt;.</td></tr>' % ('/Workspace' + project_folder(dom, s), s)))
        card.append('<p><button class=btn>Run checks and open the pull request</button></p></form>')
    loose = unassigned_assets(w, user, dom) if project else []
    if loose:
        card.append('<details><summary><small>%d of your assets are in no project and cannot be promoted</small></summary>'
                    '<table>%s</table><small>Move a dashboard or pipeline into the project folder, or name an app or job '
                    '&lt;project&gt;-&lt;name&gt;.</small></details>' % (
                        len(loose), ''.join('<tr><td>%s</td><td>%s</td></tr>' % (a['kind'], a['name']) for a in loose)))
    card.append('</div>')
    return ''.join(card)


def _do_promote(w, user, dom, c, project, chosen, cur):
    me, owner, backup, tester = _intake(w, dom)
    # a member promoting still records the project's original Owner
    memb = project_members(c['repo'], slug(project))
    owner_note = None
    if memb and memb['owner']:
        if (owner or '').lower() != memb['owner'].lower():
            owner_note = 'Owner stays %s (recorded in dev/%s/members.yml); this change was promoted by %s.' % (memb['owner'], slug(project), user)
        owner = memb['owner']
    name, files, notes = build_project_bundle(dom, project, chosen, owner, backup or 'pending', tester)
    if owner_note:
        notes.insert(0, owner_note)
    existing = project_files(c['repo'], name)
    if existing:
        kept = {p: b for p, (b, _) in existing.items() if not p.startswith('src/')}
        files = {**kept, **{p: b for p, b in files.items() if p.startswith('src/')}}
    results = adjudicate(run_checks(files, name), dom)
    errs = [r for r in results if not r['ok'] and r['level'] == 'error']
    head = '<div class=card><h2>Project %s (%s)</h2><small>One folder per project in %s: %s</small>' % (
        project, name, c['repo'], ', '.join(sorted(k for k in files if k.startswith('resources/'))))
    if notes:
        head += '<ul>%s</ul>' % ''.join('<li><small>%s</small></li>' % n for n in notes)
    head += '</div>'
    if errs:
        return page(head + '<div class=card><p class=fail>%d blocking finding(s). Fix them in the Sandbox and try again.</p>%s</div>' % (len(errs), results_table(results)), cur=cur)
    num, url = open_project_pr(c['repo'], name, files,
                               '%s: %s (%d assets)' % ('Update' if existing else 'Promote', project, len(chosen)),
                                'Opened by the Promote portal v2 (promoted by %s).\n\nProject: %s, domain %s. Assets: %s. Owner: %s. Backup: %s.\n'
                                'Layout: catalog staging_%s / prod_%s, schema %s (project name) in staging (ws %s) and prod (ws %s).\n'
                                'Pre-flight checks passed in the portal.' % (
                                    user, project, dom, ', '.join('%s %s' % (k, a) for k, a in chosen), owner, backup,
                                    dom, dom, name, WORKSPACES['staging']['ws_id'], WORKSPACES['prod']['ws_id']),
                               existing=existing)
    if url:
        who = 'As a domain lead you can approve and merge it on the Releases tab' if is_lead(user) else 'The domain leads (%s) approve and merge it on the Releases tab' % ', '.join(sorted(DOMAIN_LEADS))
        return page(head + '<div class=card><h2>Pull request #%s opened</h2><p><a href=%s>%s</a></p><small>%s. Then CI deploys staging and prod.</small></div>' % (num, url, url, who), cur=cur)
    return page(head + '<div class=card><h2>Ready, but not sent</h2><p>%s</p></div>' % url, cur=cur)


@app.route('/promote', methods=['GET'])
def promote_tab():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/promote')
    return page(_promote_form(w, user, dom, c, 'Promote a project', request.args.get('project', '')), cur='/promote')


@app.route('/promote', methods=['POST'])
def promote_submit():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/promote')
    project = slug(request.form.get('project') or '')
    chosen = _selected_assets()
    if not project or project not in list_projects(w, dom):
        return page(_promote_form(w, user, dom, c, 'Promote a project', '', err='Pick a project. Create a new one on the Projects tab.'), cur='/promote')
    members = {(a['kind'], a['id']) for a in project_assets(w, dom, project)}
    outside = [x for x in chosen if x not in members]
    chosen = [x for x in chosen if x in members]
    if outside or not chosen:
        err = ('%d selected asset(s) are not in project %s and were ignored.' % (len(outside), project)) if outside else 'Tick at least one asset.'
        return page(_promote_form(w, user, dom, c, 'Promote a project', project, err=err), cur='/promote')
    return _do_promote(w, user, dom, c, project, chosen, '/promote')



# ------------------------------------------------------------------ Promote a change
# A change is the same flow: pick the project, its assets are listed together, the portal opens an update PR
# when the project is already in the repo. The old tab redirects here.
@app.route('/change', methods=['GET'])
def change_tab():
    sel = request.args.get('project', '').strip()
    return redirect('/promote' + ('?project=' + slug(sel) if sel else ''))


@app.route('/change', methods=['POST'])
def change_submit():
    return promote_submit()


# ------------------------------------------------------------------ Members (project membership)
@app.route('/members', methods=['GET'])
def members_tab():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/members')
    projects = list_projects(w, dom)
    sel = request.args.get('project', '').strip()
    body = ['<div class=card><h2>Project members</h2>'
            '<form method=get><select name=project><option value="">choose project</option>%s</select> '
            '<button class=btn>Show</button></form>'
            '<p><small>The owner adds colleagues from the %s builder group. A member can read the project schema '
            '(write too, as a co-builder) and can promote any member&#39;s assets into the project; the bundle keeps '
            'the original Owner and domain leads still approve the pull request.</small></p></div>'
            % (''.join('<option%s>%s</option>' % (' selected' if p == sel else '', p) for p in projects), c['builders'])]
    if sel:
        s = slug(sel)
        memb = project_members(c['repo'], s)
        if memb is None:
            memb = dict(owner=user, members=[], writers=[])
            body.append('<div class=card><h2>%s</h2><p class=warn>No membership record in <code>dev/%s/members.yml</code> '
                        '- the first member you add makes you the recorded owner.</p></div>' % (sel, s))
        can = (user or '').lower() == (memb['owner'] or '').lower() or is_lead(user)
        body.append('<div class=card><h2>%s</h2><p>Owner: <b>%s</b>%s &middot; Members: %d</p>'
                    '<table><tr><th>Member</th><th>Schema grants</th><th></th></tr>' % (
                        sel, memb['owner'], ' (you)' if (user or '').lower() == (memb['owner'] or '').lower() else '',
                        len(memb['members'])))
        wri = {x.lower() for x in memb['writers']}
        for m in memb['members']:
            grants = 'USE_SCHEMA, SELECT, CREATE, MODIFY (co-builder)' if m.lower() in wri else 'USE_SCHEMA, SELECT (read)'
            rem = ('<form method=post action=/members_remove><input type=hidden name=project value="%s">'
                   '<input type=hidden name=member value="%s"><button class=btn>Remove</button></form>' % (s, m)) if can else ''
            body.append('<tr><td>%s</td><td><small>%s</small></td><td>%s</td></tr>' % (m, grants, rem))
        body.append('</table>')
        if can:
            taken = {(memb['owner'] or '').lower()} | {x.lower() for x in memb['members']}
            cands = [x for x in group_members(w, c['builders'], user) if x.lower() not in taken]
            body.append('<form method=post action=/members_add><input type=hidden name=project value="%s">'
                        '<p>Add member <select name=member>%s</select> '
                        '<label><input type=checkbox name=cobuilder value=1> co-builder (write)</label> '
                        '<button class=btn>Add member and grant</button></p></form>'
                        % (s, ''.join('<option>%s</option>' % x for x in cands) or '<option value="">no one left in %s</option>' % c['builders']))
        else:
            body.append('<p><small>Only the owner (%s) or a domain lead manages members.</small></p>' % memb['owner'])
        body.append('</div>')
    return page(''.join(body), cur='/members')


@app.route('/members_add', methods=['POST'])
def members_add():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/members')
    s = slug(request.form.get('project', ''))
    member = request.form.get('member', '').strip()
    co = request.form.get('cobuilder') == '1'
    memb = project_members(c['repo'], s) or dict(owner=user, members=[], writers=[])
    errs = []
    if not s or not member:
        errs.append('pick a project and a member')
    if member and member.lower() == (memb['owner'] or '').lower():
        errs.append('%s is already the owner' % member)
    if member and member.lower() not in {x.lower() for x in group_members(w, c['builders'], user)}:
        errs.append('%s is not in the %s builder group' % (member, c['builders']))
    if not errs and not ((user or '').lower() == (memb['owner'] or '').lower() or is_lead(user)):
        errs.append('only the owner or a domain lead manages members')
    if errs:
        return page('<div class=card><h2>Add member</h2><p class=fail>%s</p><p><a href=/members?project=%s>Back</a></p></div>'
                    % ('; '.join(errs), s), cur='/members')
    crew = sorted(set(memb['members'] + [member]), key=lambda x: x.lower())
    writers = [x for x in memb['writers'] if x.lower() != member.lower()] + ([member] if co else [])
    ok, why = write_project_members(c['repo'], s, memb['owner'], crew, writers)
    privs = ['USE_SCHEMA', 'SELECT'] + (['CREATE', 'MODIFY'] if co else [])
    gok, gwhy = uc_grant(w, 'schema', 'sandbox_%s.%s' % (dom, s), member, privs)
    state = ('<p class=pass>Membership saved to <code>dev/%s/members.yml</code> (owner %s).</p>' % (s, memb['owner'])
             if ok else '<p class=fail>Could not save the membership record: %s</p>' % why)
    state += (('<p class=pass>Granted %s on <code>sandbox_%s.%s</code> to %s.</p>' % (', '.join(privs), dom, s, member)) if gok
              else '<p class=warn>Grant failed - ask a domain lead to apply it: %s</p>' % gwhy)
    return page('<div class=card><h2>%s: member added</h2>%s<p><a href=/members?project=%s>Back to members</a> &middot; '
                '<a href=/promote?project=%s>Promote</a></p></div>' % (s, state, s, s), cur='/members')


@app.route('/members_remove', methods=['POST'])
def members_remove():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/members')
    s = slug(request.form.get('project', ''))
    member = request.form.get('member', '').strip()
    memb = project_members(c['repo'], s) or dict(owner=user, members=[], writers=[])
    if not ((user or '').lower() == (memb['owner'] or '').lower() or is_lead(user)):
        return page('<div class=card><p class=fail>Only the owner or a domain lead manages members.</p></div>', cur='/members')
    crew = [m for m in memb['members'] if m.lower() != member.lower()]
    writers = [x for x in memb['writers'] if x.lower() != member.lower()]
    ok, why = write_project_members(c['repo'], s, memb['owner'], crew, writers)
    rok, rwhy = uc_revoke(w, 'schema', 'sandbox_%s.%s' % (dom, s), member)
    state = ('<p class=pass>%s removed from the membership record.</p>' % member if ok
             else '<p class=fail>Could not update the record: %s</p>' % why)
    state += (('<p class=pass>Schema grants for %s revoked.</p>' % member) if rok
              else '<p class=warn>Revoke failed - grants may linger until a lead clears them: %s</p>' % rwhy)
    return page('<div class=card><h2>%s: member removed</h2>%s<p><a href=/members?project=%s>Back to members</a></p></div>'
                % (s, state, s), cur='/members')


# ------------------------------------------------------------------ Releases (lead approval)
@app.route('/releases')
def releases():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/releases')
    lead = is_lead(user)
    prs = list_prs(c['repo']) or []
    rows = ''
    for p in prs:
        checks = ' '.join('<span class=%s>%s: %s</span>' % ('pass' if cc[1] == 'success' else ('warn' if cc[1] in ('in_progress', 'queued', 'pending') else 'fail'), cc[0], cc[1]) for cc in p['checks'])
        act = ('<form method=post action=/merge><input type=hidden name=n value=%s><button class=btn>Approve and merge</button></form>' % p['number']) if lead else '<small>waiting for a domain lead</small>'
        rows += '<tr><td>#%s</td><td><a href=%s>%s</a></td><td>%s</td><td>%s</td><td>%s</td></tr>' % (p['number'], p['url'], p['title'], p['user'], checks or '<small>checks pending</small>', act)
    body = ['<div class=card><h2>Releases</h2><small>Repo: %s · you are %s domain lead</small>' % (c['repo'], 'a' if lead else 'NOT a')]
    body.append('<table><tr><th>PR</th><th>Title</th><th>By</th><th>Checks</th><th></th></tr>%s</table></div>' % (rows or '<tr><td colspan=5>No open pull requests.</td></tr>'))
    if lead:
        body.append('<div class=card><small>Approve and merge uses the portal service-principal token. After the merge, GitHub Actions deploys to staging and prod (prod is gated by the repo prod environment reviewer).</small></div>')
    return page(''.join(body), cur='/releases')


@app.route('/merge', methods=['POST'])
def merge():
    w = client()
    user, dom, c = _ctx(w)
    if not c or not is_lead(user):
        return page('<div class=card><p class=fail>Only domain leads can approve and merge.</p></div>', cur='/releases')
    ok, msg, mergeable = merge_pr(c['repo'], request.form['n'])
    state = '<p class=pass>Merged.</p>' if ok else '<p class=fail>Merge failed: %s (mergeable=%s)</p>' % (msg, mergeable)
    return page('<div class=card><h2>PR #%s</h2>%s<p><a href=/releases>Back to releases</a></p></div>' % (request.form['n'], state), cur='/releases')


# ------------------------------------------------------------------ Status
@app.route('/status')
def status():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/status')
    projects = repo_projects(c['repo']) or []
    open_heads = {p['head'].rsplit('/', 1)[-1]: p for p in (list_prs(c['repo']) or [])}
    rows = ''
    for p in projects:
        pr = open_heads.get(p)
        st = '<a href=%s>PR #%s (in review)</a>' % (pr['url'], pr['number']) if pr else 'merged / deployed'
        rows += '<tr><td>%s</td><td>%s</td><td><code>%s.%s</code> → <code>staging_%s.%s</code> → <code>prod_%s.%s</code></td></tr>' % (
            p, st, WORKSPACES['sandbox']['catalog'].format(domain=dom), p, dom, p, dom, p)
    return page('<div class=card><h2>Status</h2><small>Every project promotes the same layout: one catalog per workspace, schema = project name.</small>'
                '<table><tr><th>Project</th><th>Where it stands</th><th>Catalog.schema path</th></tr>%s</table></div>'
                % (rows or '<tr><td colspan=3>No projects in the repo yet.</td></tr>'), cur='/status')


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('DATABRICKS_APP_PORT', '8000')))
