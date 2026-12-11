'''Promote portal v2: project-based promotion of a builder Sandbox assets.

Pages:
  Home              hero + quick actions (Request a space, Request promotion)
                    and three cards: My spaces, My requests, Tracker snapshot.
  My spaces         the projects the signed-in user owns or belongs to, plus the
                    "Request a space" form: schema sandbox_<domain>.<project> with
                    grants (read on silver/gold, write inside the project schema
                    only) plus a dev/<project>/ folder in the domain repo.
  Members           the project owner adds colleagues from the same sbx-<domain>
                    builder group as members: schema grants (read, or write as a
                    co-builder) and the right to promote each other's assets.
  Request promotion pick the project and any number of Sandbox assets
                    (dashboards, apps, jobs, pipelines, tables) plus acceptance
                    criteria -> ONE pull request, recorded as a tracked request.
                    (Updating an existing project uses the same form.)
  My requests       every request with its status; each opens a status page:
                    automatic checks -> validation run -> agent review -> owner
                    decision (Promote / Return / Decline with reasons).
  Tracker           counters (spaces created, promoted, declined, ...) plus the
                    project table for the domain.

Identity: the signed-in builders token lists their own assets. GitHub uses the
portal service-principal token (the GITHUB_TOKEN app resource): every domain
promotes into ONE domain repo (v4c-kailashm/<domain>-assets). Builders are repo
collaborators, so there is no per-user PAT and no github_users.json mapping.

Layout: ONE folder per project in the domain repo. Catalogs: sandbox_<domain>
(this sandbox workspace) and prod_<domain> (prod workspace 7474655549345102).
The schema is the project name in both. STAGING WAS REMOVED: the pre-merge gate
is the validation run in a throwaway sandbox schema (smoke/run_sandbox_validation.py).

Requests: a small persistent store - the Lakebase Postgres project
promote-portal-store (table portal.requests; the app connects with its service
principal's Postgres role). Every request and status change is recorded there
and feeds the tracker counters; an in-memory fallback keeps the app usable
when the store is unreachable.

Checks: citizen-platform @ v4.
'''
import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import psycopg
import requests
import yaml
from flask import Flask, has_request_context, redirect, render_template_string, request
from psycopg.types.json import Jsonb
from databricks.sdk import WorkspaceClient
from databricks.sdk.core import Config
from databricks.sdk.service.workspace import ExportFormat

PLATFORM_ZIP = 'https://github.com/v4c-kailashm/citizen-platform/archive/refs/tags/v4.zip'
HOST = 'https://dbc-bf541c80-c370.cloud.databricks.com'
WAREHOUSES = {'prod': '8a837ab4a465d182'}   # prod SQL warehouse; staging removed - the validation run is the pre-merge gate
DOMAIN_LEADS = {'vaishnavi.s.borkar@v4c.ai', 'kailash.s.malani@v4c.ai'}

# The three environments. Staging and prod are separate workspaces; CI deploys
# there with the domain service principals (DBX_STAGING_SP_CLIENT_ID / DBX_PROD_SP_CLIENT_ID).
# Set STAGING_HOST / PROD_HOST in the app env once the workspace hosts are known.
WORKSPACES = {
    'sandbox': dict(host=HOST, ws_id=None, catalog='sandbox_{domain}'),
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
    paths-ignore: ['dev/**']
permissions:
  contents: read
concurrency:
  group: promote-${{ github.event.pull_request.number || github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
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
    tok = request.headers.get('X-Forwarded-Access-Token') if has_request_context() else None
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


def unqualify_project_tables(body, dom, project):
    '''A builder reads the project's tables by their sandbox name (sandbox_<domain>.<project>.<table>). That catalog does not
    exist in staging or prod, so the promoted dashboard reads them unqualified: the bundle's dataset_catalog and
    dataset_schema point each target at its own staging_/prod_<domain>.<project>. Returns (new body, number of references).'''
    pat = re.compile(r"`?sandbox_%s`?\s*\.\s*`?%s`?\s*\." % (re.escape(dom), re.escape(project)), re.I)
    try:
        d = json.loads(body)
    except Exception:
        return body, 0
    n = 0
    for ds in d.get('datasets', []):
        if 'queryLines' in ds:
            new = []
            for line in ds['queryLines']:
                line, k = pat.subn('', line)
                n += k
                new.append(line)
            ds['queryLines'] = new
        elif isinstance(ds.get('query'), str):
            ds['query'], k = pat.subn('', ds['query'])
            n += k
    return (json.dumps(d, indent=2).encode() if n else body), n


def export_asset(w, kind, aid, key, scope=None):
    '''Export one asset. Returns (display, src_files, resource_yaml, warnings). scope = (domain, project) of the project.'''
    warns = []
    if kind == 'dashboard':
        display = aid.rsplit('/', 1)[-1].replace('.lvdash.json', '')
        body = _download(w, aid, source=True)
        if scope:
            body, n = unqualify_project_tables(body, scope[0], scope[1])
            if n:
                warns.append('%d reference(s) to sandbox_%s.%s.<table> were made unqualified; each target reads its own staging_/prod_ copy of the project schema' % (n, scope[0], scope[1]))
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
                if o.object_type and o.object_type.value == 'FILE' and o.path.endswith(('.py', '.sql')):
                    fname = o.path.rsplit('/', 1)[-1]
                    files['%s/%s' % (key, fname)] = _download(w, o.path)
                    libs.append('        - file:\n            path: ../src/%s/%s\n' % (key, fname))
            res = ('resources:\n  pipelines:\n    %s:\n      name: %s\n      catalog: ${var.citizen_catalog}\n      schema: ${var.citizen_schema}\n'
                   '      serverless: true\n      libraries:\n%s') % (key, display, ''.join(libs) or '        []\n')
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
               '      serverless: true\n      libraries:\n%s') % (key, display, ''.join(libs) or '        []\n')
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
        if kind == 'dashboard':
            base = slug(aid.rsplit('/', 1)[-1].split('.')[0])
        elif kind == 'pipeline' and '/' in str(aid):
            base = slug(str(aid).rstrip('/').rsplit('/', 1)[-1])      # a source folder: use its name, not the whole path
        elif kind == 'table':
            base = slug(aid.rsplit('.', 1)[-1])
        else:
            base = slug(aid)
        key = {'job': 'job_%s' % base, 'pipeline': 'pipeline_%s' % base, 'table': 'table_%s' % base}.get(kind, base)
        if key in [k for _kind, _aid, k in assets]:
            key = '%s_%s' % (key, kind)          # an app and a dashboard of the same name must not share a folder or a key
        display, src, res, warns = export_asset(w, kind, aid, key, scope=(dom, name))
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
    prod_ra = '' if has_app else '    run_as:\n      service_principal_name: "%s"\n' % c['prod_sp']
    tmpl = ('bundle:\n  name: @NAME@\ninclude:\n  - resources/*.yml\nvariables:\n'
            '  warehouse_id:\n    description: SQL warehouse for this target\n'
            '  citizen_catalog:\n    description: Domain catalog for this target\n'
            '  citizen_schema:\n    description: Schema for this project (the project name)\n@APPDEFS@'
            'targets:\n'
            '  prod:\n    mode: production\n@PROD_RA@'
            '    workspace:\n@PROD_HOST_LINE@      root_path: /Workspace/citizen/@DOM@/prod/${bundle.name}\n@PROD_PERMS@'
            '    variables:\n      warehouse_id: @WH_PROD@\n      citizen_catalog: prod_@DOM@\n      citizen_schema: @SCHEMA@\n@APPPRD@')
    # Emit workspace.host only when it is actually known. When omitted, the bundle CLI
    # signs into whatever DATABRICKS_HOST the caller sets - CI sets it for the prod
    # deploy. A hard-coded placeholder host (TODO-SET-...) would fail bundle validate.
    # Prod-only: the pre-merge gate is the validation run in a throwaway sandbox
    # schema, so the bundle has no staging target to deploy.
    prod_host = WORKSPACES['prod']['host']
    for a, b in {'@NAME@': name, '@DOM@': dom, '@SCHEMA@': name, '@WH_PROD@': WAREHOUSES['prod'],
                 '@PROD_RA@': prod_ra,
                 '@PROD_HOST_LINE@': ('      host: %s\n' % prod_host) if prod_host else '',
                 '@APPDEFS@': adefs, '@APPPRD@': aprd,
                 '@PROD_PERMS@': _target_perms(assets, c['consumers'])}.items():
        tmpl = tmpl.replace(a, b)
    files['databricks.yml'] = tmpl.encode()
    return name, files, notes


# ------------------------------------------------------------------ platform rules (pinned tag)
def load_platform():
    dest = Path(tempfile.gettempdir()) / 'citizen-platform-v4'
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
    # strip: a secret stored from a Windows shell can carry a trailing CR/LF, and requests then refuses the header and
    # prints the whole token in the error
    tok = (os.environ.get('GITHUB_TOKEN') or '').strip()
    return {'Authorization': 'Bearer ' + tok, 'Accept': 'application/vnd.github+json'} if tok else None


def repo_projects(repo):
    '''Existing project folders: work-in-progress spaces under dev/<project>/ plus
    promoted projects at the repo root.'''
    h = _gh_headers()
    if not h:
        return None
    r = requests.get('https://api.github.com/repos/%s/git/trees/main?recursive=1' % repo, headers=h, timeout=30)
    if r.status_code != 200:
        return None
    projects = set()
    for item in r.json().get('tree', []):
        if item['type'] in ('blob', 'tree') and '/' in item['path'] and not item['path'].startswith('.'):
            top, rest = item['path'].split('/', 1)
            if top == 'dev':
                projects.add(rest.split('/', 1)[0])   # project spaces live in dev/<project>/
            else:
                projects.add(top)                     # promoted projects at the repo root
    projects.discard('dev')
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


# Unity Catalog has no privilege called CREATE on a schema (it is CREATE_TABLE, CREATE_VOLUME, ...). A builder works freely
# inside the project schema, so the write grant is ALL_PRIVILEGES on that one schema (MANAGE is not part of it).
WRITE_PRIVS = ['ALL_PRIVILEGES']


def uc_grant(w, securable, full_name, principal, privileges):
    '''Grant privileges on a Unity Catalog securable: PATCH /permissions with changes[].add (the API has no PUT for
    permissions, which answers 404 ENDPOINT_NOT_FOUND). The builder token is tried first, then the portal service
    principal, because catalog-level rights often sit with the portal SP.'''
    detail = 'not attempted'
    for wc in (w, WorkspaceClient()):
        try:
            r = _uc_rest(wc, 'PATCH', '/permissions/%s/%s' % (securable, full_name),
                         {'changes': [{'principal': principal, 'add': list(privileges)}]})
            if r.status_code in (200, 201):
                return True, 'granted'
            detail = 'HTTP %s %s' % (r.status_code, r.text[:150])
        except Exception as e:
            detail = str(e)
    return False, detail


def uc_revoke(w, securable, full_name, principal):
    '''Remove every privilege a principal holds directly on a securable: read the current grants, then PATCH
    changes[].remove with them. Builder token first, then the portal service principal.'''
    detail = 'not attempted'
    for wc in (w, WorkspaceClient()):
        try:
            path = '/permissions/%s/%s' % (securable, full_name)
            cur = _uc_rest(wc, 'GET', path)
            if cur.status_code != 200:
                detail = 'HTTP %s %s' % (cur.status_code, cur.text[:150])
                continue
            held = [p for a in cur.json().get('privilege_assignments', [])
                    if (a.get('principal') or '').lower() == (principal or '').lower() for p in a.get('privileges', [])]
            if not held:
                return True, 'nothing to revoke'
            r = _uc_rest(wc, 'PATCH', path, {'changes': [{'principal': principal, 'remove': held}]})
            if r.status_code in (200, 201):
                return True, 'revoked'
            detail = 'HTTP %s %s' % (r.status_code, r.text[:150])
        except Exception as e:
            detail = str(e)
    return False, detail


def create_space(w, dom, c, user, project):
    '''Create the sandbox space for one project: the schema plus its grants. Returns (msgs, warns, errs).'''
    s = slug(project)
    cat = 'sandbox_%s' % dom
    msgs, warns, errs = [], [], []
    try:
        names = [x.name for x in w.schemas.list(catalog_name=cat)]
        if s in names:
            errs.append('schema <code>%s.%s</code> already exists - choose another project name' % (cat, s))
            return msgs, warns, errs
    except Exception as e:
        errs.append('cannot list schemas in <code>%s</code>: %s' % (cat, e))
        return msgs, warns, errs
    made, detail = None, ''
    # The portal service principal creates the schema first: the creator owns it and can therefore grant on it, so the
    # portal needs only USE CATALOG + CREATE SCHEMA on sandbox_<domain>, never MANAGE. The signed-in builder is the fallback.
    for wc in (WorkspaceClient(), w):
        try:
            wc.schemas.create(catalog_name=cat, name=s,
                              comment='project space for %s (owner %s)' % (project, user))
            made = wc
            break
        except Exception as e:
            detail = str(e)
    if made is None:
        errs.append('creating schema <code>%s.%s</code> failed (as the portal service principal and as you): %s' % (cat, s, detail))
        return msgs, warns, errs
    msgs.append('schema <code>%s.%s</code> created' % (cat, s))
    ok, why = uc_grant(made, 'schema', '%s.%s' % (cat, s), c['builders'], ['USE_SCHEMA', 'SELECT'])
    (msgs if ok else errs).append('read grants on <code>%s.%s</code> for <b>%s</b>: %s'
                                  % (cat, s, c['builders'], 'USE_SCHEMA, SELECT' if ok else why))
    ok, why = uc_grant(made, 'schema', '%s.%s' % (cat, s), user, WRITE_PRIVS)
    (msgs if ok else errs).append('write grants on <code>%s.%s</code> for the owner <b>%s</b>: %s'
                                  % (cat, s, user, 'ALL PRIVILEGES on the project schema' if ok else why))
    # Reading standard data (silver/gold.<domain>) is a standing grant for the builder group, set once per domain by an
    # administrator (portal/README.md); the portal cannot read grants it does not manage, so it does not check them here.
    return msgs, warns, errs


def create_project_folder(w, dom, c, project):
    '''The shared workspace folder /Projects/<domain>/<project> where the builders save dashboards and pipelines; the
    portal finds a project's assets there. Idempotent. Returns (message, error).
    The portal service principal creates it first (it needs CAN_MANAGE on /Workspace/Projects/<domain>, a one-time
    grant, see README): a builder has no rights on the parent folder. The signed-in user is the fallback.'''
    from databricks.sdk.service.iam import AccessControlRequest, PermissionLevel
    s = slug(project)
    folder = project_folder(dom, s)
    detail = ''
    for wc in (WorkspaceClient(), w):
        try:
            wc.workspace.mkdirs(folder)
            oid = wc.workspace.get_status(folder).object_id
            wc.permissions.update(request_object_type='directories', request_object_id=str(oid), access_control_list=[
                AccessControlRequest(group_name=c['builders'], permission_level=PermissionLevel.CAN_EDIT)])
            return 'workspace folder <code>/Workspace%s</code> ready (%s can edit)' % (folder, c['builders']), None
        except Exception as e:
            detail = str(e)
    return None, 'creating the project folder %s failed (as the portal and as you): %s' % (folder, detail[:200])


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
def dev_projects(repo):
    '''Project slugs that have a dev/<project>/ folder in the domain repo (created at space creation).'''
    h = _gh_headers()
    if not h:
        return []
    r = requests.get('https://api.github.com/repos/%s/git/trees/main?recursive=1' % repo, headers=h, timeout=30)
    if r.status_code != 200:
        return []
    return sorted({item['path'].split('/')[1] for item in r.json().get('tree', [])
                   if item['type'] in ('blob', 'tree') and item['path'].startswith('dev/') and item['path'].count('/') >= 2})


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


def my_projects_members(repo, user):
    '''Emails of everyone in any project this user owns or belongs to (owners included).'''
    u = (user or '').lower()
    people = set()
    for p in dev_projects(repo):
        m = project_members(repo, p)
        if not m:
            continue
        crew = {m['owner'].lower()} | {x.lower() for x in m['members']}
        if u in crew:
            people |= crew
    return people


# ------------------------------------------------------------------ request store (Lakebase Postgres)
STORE_MEM = {}   # in-memory fallback when the Postgres store is unreachable
STORE_NOTE = {}  # last store error per domain, shown on the tracker
STORE_WH = {}    # warehouse id for the smoke-validation env (auto-starts on use)

# The schema is created and owned by the app's own Postgres role. Configurable because a schema created by a person
# (for example while testing) cannot be used by the app role: set PORTAL_PG_SCHEMA to a fresh name instead of fighting grants.
PG_SCHEMA = os.environ.get('PORTAL_PG_SCHEMA') or 'portal'
PG_DDL = ('CREATE TABLE IF NOT EXISTS %s.requests (id TEXT PRIMARY KEY, num BIGSERIAL UNIQUE, '
          'domain TEXT, project TEXT, kind TEXT, status TEXT, title TEXT, description TEXT, '
          'criteria JSONB, sensitive TEXT, business_owner TEXT, pr_number TEXT, pr_url TEXT, '
          'assets JSONB, checks JSONB, validation JSONB, history JSONB, '
          'backup TEXT, created_by TEXT, created_at TEXT, updated_at TEXT)' % PG_SCHEMA)
PG_COLS = ['id', 'domain', 'project', 'kind', 'status', 'title', 'description', 'criteria',
           'sensitive', 'business_owner', 'pr_number', 'pr_url', 'assets', 'checks', 'validation',
           'history', 'backup', 'created_by', 'created_at', 'updated_at']
PG_JSON = ('criteria', 'assets', 'checks', 'validation', 'history')
_pg_client = None


def _now():
    return time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())


def _smoke_wh():
    '''Warehouse id for the smoke-validation env. Any state is fine: a serverless
    warehouse auto-starts on the first query.'''
    if not STORE_WH.get('id'):
        try:
            for x in WorkspaceClient().warehouses.list():
                STORE_WH['id'] = x.id
                break
        except Exception:
            pass
    return STORE_WH.get('id')


def _pg():
    '''Connection to the portal's Lakebase Postgres database (project
    promote-portal-store, role of the portal service principal). Connection env
    vars come from app.yaml; the OAuth credential is minted with the portal
    service principal and lives for an hour.'''
    global _pg_client
    if _pg_client is None:
        _pg_client = WorkspaceClient()
    tok = _pg_client.postgres.generate_database_credential(
        endpoint=os.environ.get('LAKEBASE_ENDPOINT', '')).token
    return psycopg.connect(host=os.environ['PGHOST'], port=int(os.environ.get('PGPORT', '5432')),
                           dbname=os.environ['PGDATABASE'], user=os.environ['PGUSER'], password=tok,
                           sslmode='require', autocommit=True, connect_timeout=15)


def _pg_rows(dom, sql, args=(), retry=True):
    '''SELECT helper: returns (rows, err); auto-creates the table on the first miss.'''
    try:
        with _pg() as c:
            cur = c.execute(sql, args)
            rows = cur.fetchall()
            cols = [d.name for d in cur.description] if cur.description else []
        STORE_NOTE.pop(dom, None)
        return [dict(zip(cols, r)) for r in rows], None
    except Exception as e:
        err = str(e)[:300]
        if retry and 'does not exist' in err and store_ensure(None, dom):
            return _pg_rows(dom, sql, args, retry=False)
        STORE_NOTE[dom] = err
        return None, err


def store_ensure(w, dom):
    '''Create the portal schema and requests table (owned by the app SP).'''
    try:
        with _pg() as c:
            c.execute('CREATE SCHEMA IF NOT EXISTS %s' % PG_SCHEMA)
            c.execute(PG_DDL)
            c.execute('ALTER TABLE %s.requests ADD COLUMN IF NOT EXISTS backup TEXT' % PG_SCHEMA)   # tables made before the column existed
        STORE_NOTE.pop(dom, None)
        return True
    except Exception as e:
        STORE_NOTE[dom] = str(e)[:300]
        return False


def store_list(w, dom):
    rows, _err = _pg_rows(dom, 'SELECT * FROM %s.requests WHERE domain = %%s ORDER BY num DESC LIMIT 500' % PG_SCHEMA, (dom,))
    if rows is None:
        return list(STORE_MEM.get(dom, []))
    return rows


def store_get(w, dom, rid):
    rows, _err = _pg_rows(dom, 'SELECT * FROM %s.requests WHERE domain = %%s AND id = %%s' % PG_SCHEMA, (dom, rid))
    if rows is None:
        return next((x for x in STORE_MEM.get(dom, []) if x.get('id') == rid), None)
    return rows[0] if rows else None


def store_add(w, dom, rec):
    now = _now()
    rec = dict(rec, domain=dom, created_at=now, updated_at=now)
    rec.setdefault('id', '%s-%d' % (slug(rec.get('project', 'x')), int(time.time() * 1000)))
    vals = [Jsonb(rec.get(col)) if (col in PG_JSON and rec.get(col) is not None) else rec.get(col) for col in PG_COLS]
    sql = 'INSERT INTO %s.requests (%s) VALUES (%s) RETURNING num' % (PG_SCHEMA, ', '.join(PG_COLS), ', '.join(['%s'] * len(PG_COLS)))
    try:
        with _pg() as c:
            rec['num'] = c.execute(sql, vals).fetchone()[0]
        STORE_NOTE.pop(dom, None)
    except Exception as e:
        if 'does not exist' in str(e) and store_ensure(None, dom):
            try:
                with _pg() as c:
                    rec['num'] = c.execute(sql, vals).fetchone()[0]
                STORE_NOTE.pop(dom, None)
                return rec['id']
            except Exception as e2:
                e = e2
        STORE_NOTE[dom] = 'store write failed, keeping the request in memory: %s' % str(e)[:300]
        STORE_MEM.setdefault(dom, []).insert(0, rec)
        rec['num'] = len(STORE_MEM[dom])
    return rec['id']


def store_update(w, dom, rid, **fields):
    now = _now()
    keys = list(fields) + ['updated_at']
    vals = [now if k == 'updated_at' else
            (Jsonb(fields[k]) if (k in PG_JSON and fields[k] is not None) else fields[k]) for k in keys]
    sql = 'UPDATE %s.requests SET %s WHERE domain = %%s AND id = %%s' % (PG_SCHEMA, ', '.join('%s = %%s' % k for k in keys))
    try:
        with _pg() as c:
            c.execute(sql, vals + [dom, rid])
        STORE_NOTE.pop(dom, None)
    except Exception as e:
        if 'does not exist' in str(e) and store_ensure(None, dom):
            try:
                with _pg() as c:
                    c.execute(sql, vals + [dom, rid])
                return
            except Exception as e2:
                e = e2
        for x in STORE_MEM.get(dom, []):
            if x.get('id') == rid:
                x.update(fields)
                x['updated_at'] = now
        STORE_NOTE[dom] = 'store update failed: %s' % str(e)[:300]


def tracker_counts(reqs):
    return dict(created=sum(1 for r in reqs if r.get('kind') == 'space'),
                promoted=sum(1 for r in reqs if r.get('status') == 'Promoted'),
                declined=sum(1 for r in reqs if r.get('status') == 'Declined'),
                returned=sum(1 for r in reqs if r.get('status') == 'Returned'),
                inreview=sum(1 for r in reqs if (r.get('status') or 'In review') == 'In review'))


# ------------------------------------------------------------------ pages
TABS = [('/', 'Home'), ('/spaces', 'My spaces'), ('/members', 'Members'), ('/requests', 'My requests'), ('/tracker', 'Tracker')]

PAGE = '''<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width"><title>Promotion portal</title>
<style>
body{font:15px/1.5 "Segoe UI",Arial,sans-serif;margin:0;background:#fff;color:#232a45}
a{color:#7c3aed;text-decoration:none}
header{background:#1e2a52;color:#fff;display:flex;align-items:center;padding:0 28px;height:58px}
.brand{font-size:19px;font-weight:700;margin-right:48px}
nav a{color:#c7cde8;font-size:15px;margin-right:34px;padding:19px 2px 16px;border-bottom:3px solid transparent;display:inline-block}
nav a.on{color:#fff;border-bottom-color:#8b5cf6;font-weight:600}
.who{margin-left:auto;display:flex;align-items:center;gap:8px;color:#dfe3f5;font-size:14px}
.avatar{width:28px;height:28px;border-radius:50%;background:#8b5cf6;color:#fff;display:inline-flex;align-items:center;justify-content:center;font-weight:700;font-size:13px}
main{max-width:1080px;margin:26px auto 40px;padding:0 24px}
h1{font-size:30px;margin:6px 0;color:#232a45}h2{font-size:19px;margin:0 0 12px;color:#232a45}
.hero p{color:#5b647d;margin:4px 0 0}
.hero-btns{float:right;display:flex;gap:14px;margin-top:10px}
.btn{background:#8b2fd6;color:#fff;border:2px solid #8b2fd6;border-radius:10px;padding:11px 22px;font-size:15px;font-weight:600;cursor:pointer;display:inline-block}
.btn.ghost{background:#fff;color:#8b2fd6}
.btn.small{padding:7px 14px;font-size:13px;border-radius:8px}
.grid3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:20px;margin-top:26px;clear:both}
.panel{background:#f6f6fa;border-radius:12px;padding:18px 20px;margin-bottom:18px}
.rowline{display:flex;align-items:center;justify-content:space-between;background:#fff;border:1px solid #e4e4ef;border-radius:10px;padding:10px 14px;margin:8px 0}
code,.mono{font-family:Consolas,Menlo,monospace}
.chip{display:inline-block;padding:4px 12px;border-radius:999px;font-size:12.5px;font-weight:600;white-space:nowrap}
.chip.ok{background:#d7f5e9;color:#0f8a4d}.chip.warn{background:#fdf0c9;color:#a06a00}.chip.bad{background:#fcdeda;color:#c82832}.chip.mute{background:#e7e7f2;color:#5b647d}
input[type=text],textarea,select{width:100%;box-sizing:border-box;padding:9px 11px;border:1px solid #c9c9dd;border-radius:8px;font:inherit;color:#232a45;margin:4px 0 12px;background:#fff}
label{font-size:13px;font-weight:600;color:#3c4560}
.half{display:flex;gap:16px}.half>div{flex:1}
.split{display:grid;grid-template-columns:1.4fr 1fr;gap:24px;align-items:start}
.check{display:flex;align-items:center;gap:8px;margin:8px 0;font-weight:400}
.check input{width:16px;height:16px;accent-color:#8b2fd6;flex:none}
ul.steps{list-style:none;padding:0;margin:0}
ul.steps li{display:flex;gap:12px;margin:14px 0}
.stepnum{width:30px;height:30px;border-radius:50%;background:#8b2fd6;color:#fff;display:inline-flex;align-items:center;justify-content:center;font-weight:700;flex:none}
.stepnum.done{background:#0f8a4d}.stepnum.bad{background:#c82832}.stepnum.idle{background:#c9c9dd;color:#3c4560}
table.data{border-collapse:collapse;width:100%;background:#fff}
table.data td,table.data th{padding:9px 10px;border-bottom:1px solid #e7e7f2;text-align:left;font-size:14px;vertical-align:top}
.kpi{background:#fff;border:1px solid #e4e4ef;border-radius:10px;text-align:center;padding:16px 8px;margin:0 6px;flex:1}
.kpi b{display:block;font-size:30px}
.pass{color:#0f8a4d}.fail{color:#c82832;font-weight:700}.warn{color:#b06a00}
</style></head><body>
<header><span class=brand>Promotion portal</span>
<nav>{% for u, t in tabs %}<a href="{{ u }}" class="{{ 'on' if u == cur or (u != '/' and cur.startswith(u)) else '' }}">{{ t }}</a>{% endfor %}</nav>
<span class=who><span class=avatar>{{ initial }}</span>{{ who }}</span></header>
<main>{{ body|safe }}</main></body></html>'''


def page(body, cur='/'):
    try:
        name = display_name(client())
    except Exception:
        name = ''
    return render_template_string(PAGE, body=body, tabs=TABS, cur=cur,
                                  initial=(name or 'U')[0].upper(), who=name or 'Citizen')


def chip(status):
    cls = {'Created': 'ok', 'Active': 'ok', 'Promoted': 'ok', 'Met': 'ok', 'Passed': 'ok',
           'In review': 'warn', 'Unclear': 'warn', 'Running': 'warn',
           'Not met': 'bad', 'Returned': 'bad', 'Declined': 'bad', 'Failed': 'bad'}.get(status or '', 'mute')
    return '<span class="chip %s">%s</span>' % (cls, status or '')


def results_table(rows):
    out = ['<table class=data><tr><th>Check</th><th>Result</th><th>Detail</th></tr>']
    for r in rows:
        cls = 'pass' if r['ok'] else ('fail' if r['level'] == 'error' else 'warn')
        txt = 'PASS' if r['ok'] else ('FAIL' if r['level'] == 'error' else 'WARN')
        extra = '<br><small>Found: %s<br>Fix: %s</small>' % (r['detail'], r['fix']) if not r['ok'] else ''
        out.append('<tr><td>%s</td><td class=%s>%s</td><td>%s%s</td></tr>' % (r['id'], cls, txt, r['name'], extra))
    return ''.join(out) + '</table>'


def mapping_table(dom, project):
    ws = WORKSPACES['prod']
    note = 'workspace %s%s' % (ws['ws_id'], ' · host set' if ws['host'] else ' · host not set yet')
    return ('<table class=data><tr><th>Environment</th><th>Catalog.schema</th><th>Workspace</th></tr>'
            '<tr><td>SANDBOX</td><td><code>%s.%s</code></td><td>this workspace</td></tr>'
            '<tr><td>PROD</td><td><code>%s.%s</code></td><td>%s</td></tr></table>'
            % (WORKSPACES['sandbox']['catalog'].format(domain=dom), project,
               ws['catalog'].format(domain=dom), project, note))


def _ctx(w):
    user, dom = whoami(w)
    return user, dom, (DOMAINS.get(dom) if dom else None)


def no_domain(cur):
    return page('<div class=card><h2>No domain</h2>You are not in a builder group (sbx-&lt;domain&gt;), so there is nothing to promote yet.</div>', cur=cur)


@app.route('/health')
def health():
    return {'status': 'ok',
            'store': 'ok' if store_ensure(None, 'accounting') else STORE_NOTE.get('accounting')}


# ------------------------------------------------------------------ Home
def _my_space_list(repo, user):
    '''Projects in the domain repo whose membership record lists this user (owner or member).'''
    u = (user or '').lower()
    out = []
    for p in dev_projects(repo):
        m = project_members(repo, p)
        if m and u in {m['owner'].lower()} | {x.lower() for x in m['members']}:
            out.append((p, m['owner']))
    return out


@app.route('/')
def home():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/')
    spaces = _my_space_list(c['repo'], user)
    allreqs = store_list(w, dom)
    mine = [r for r in allreqs if (r.get('created_by') or '').lower() == user.lower()
            or (r.get('business_owner') or '').lower() == user.lower()]
    k = tracker_counts(allreqs)
    space_rows = ''.join('<div class=rowline><span class=mono>%s</span>%s</div>' % (p, chip('Active')) for p, _o in spaces[:3])
    more = '<small>+ %d more</small>' % (len(spaces) - 3) if len(spaces) > 3 else ''
    req_rows = ''.join('<div class=rowline><div><b>%s</b><br><small>%s</small></div>%s</div>'
                       % (r.get('project', ''), 'Promotion' if r.get('kind') == 'promotion' else 'New space',
                          chip(r.get('status') or 'In review')) for r in mine[:3])
    body = ('<div class=hero><div class=hero-btns><a class=btn href=/space/request>Request a space</a>'
            '<a class="btn ghost" href=/promote>Request promotion</a></div>'
            '<h1>Build in your space. Promote when it is ready.</h1>'
            '<p>Request a space, build in it, then request promotion. Every step is tracked.</p></div>'
            '<div class=grid3>'
            '<div class=panel><h2>My spaces</h2>%s%s<div style="margin-top:12px"><a href=/spaces>All my spaces</a></div></div>'
            '<div class=panel><h2>My requests</h2>%s<div style="margin-top:12px"><a href=/requests>Open my requests</a></div></div>'
            '<div class=panel><h2>Tracker snapshot</h2><div style=display:flex>'
            '<div class=kpi><b>%d</b><small>Spaces created</small></div>'
            '<div class=kpi><b style="color:#0f8a4d">%d</b><small>Promoted</small></div>'
            '<div class=kpi><b style="color:#c82832">%d</b><small>Declined</small></div></div>'
            '<div style="margin-top:12px"><a href=/tracker>Open the tracker</a></div></div></div>'
            % (space_rows or '<small>No spaces yet - request one below.</small>', more,
               req_rows or '<small>No requests yet.</small>', k['created'], k['promoted'], k['declined']))
    return page(body, cur='/')


def project_folder_url(dom, project):
    '''Link to the project's workspace folder: the place a builder saves dashboards and pipelines.'''
    try:
        oid = WorkspaceClient().workspace.get_status(project_folder(dom, project)).object_id
        return '%s/browse/folders/%s' % (HOST.rstrip('/'), oid)
    except Exception:
        return '%s/browse' % HOST.rstrip('/')


def build_panel(dom, c, project):
    '''Where to work once the space exists: the folder, the schema, the naming rule, the Git folder, the next step.'''
    s = slug(project)
    return ('<div class=panel><h2>Start building</h2><ol>'
            '<li><b>Workspace folder</b>: <a href="%s" target=_blank>open /Workspace%s</a>. Save your dashboards and pipelines here.</li>'
            '<li><b>Tables</b>: write them to the schema <code>sandbox_%s.%s</code> (use it as the target schema of your pipelines).</li>'
            '<li><b>Apps and jobs</b>: name them <code>%s-&lt;name&gt;</code>, so the portal can tell they belong to this project.</li>'
            '<li><b>Code</b>: shared code goes in <a href="https://github.com/%s/tree/main/dev/%s" target=_blank>dev/%s/</a> of the domain repo.</li>'
            '<li><b>When it works</b>: come back here, choose <a href="/promote?project=%s">Request promotion</a>, pick this project '
            'and its assets are listed for you.</li></ol></div>'
            % (project_folder_url(dom, s), project_folder(dom, s), dom, s, s, c['repo'], s, s, s))


# ------------------------------------------------------------------ My spaces
@app.route('/spaces')
def spaces_page():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/spaces')
    spaces = _my_space_list(c['repo'], user)
    rows = ''.join('<tr><td class=mono>%s</td><td><small>owner %s</small></td><td>%s</td><td><code>sandbox_%s.%s</code></td>'
                   '<td><a class="btn ghost small" href="%s" target=_blank>Open folder</a> '
                   '<a class="btn ghost small" href="/promote?project=%s">Request promotion</a> '
                   '<a class="btn ghost small" href="/members?project=%s">Members</a></td></tr>'
                   % (p, o, chip('Active'), dom, p, project_folder_url(dom, p), p, p) for p, o in spaces)
    body = ('<h1>My spaces</h1><p>One schema per project in <code>sandbox_%s</code>, one folder per project in <code>%s</code>.</p>'
            '<div class=panel><table class=data><tr><th>Project</th><th></th><th>Status</th><th>Schema</th><th></th></tr>%s</table></div>'
            '<p><a class=btn href=/space/request>Request a space</a></p>'
            % (dom, c['repo'], rows or '<tr><td colspan=5>No spaces yet - request one below.</td></tr>'))
    return page(body, cur='/spaces')


# ------------------------------------------------------------------ Request a space
@app.route('/space/request', methods=['GET'])
def space_request_form():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/space/request')
    s = slug(request.args.get('project', '')) or 'project_a'
    body = ('<div class=split><div><h1>Request a space</h1><form method=post>'
            '<label>Team (AD security group)</label><input type=text name=team value="%s">'
            '<label>Project name</label><input type=text id=pn name=project placeholder="project_a" required oninput="pv()">'
            '<label>What will you build?</label><textarea name=description rows=3 placeholder="A monthly view of revenue by customer"></textarea>'
            '<label>Owner</label><input type=text name=owner value="%s" readonly>'
            '<p><button class=btn>Create space</button> <small>Ready in minutes. You get an email.</small></p></form></div>'
            '<div class=panel><h2>What will be created</h2>'
            '<label>Schema</label><div class=rowline><span class=mono id=ps>sandbox_%s . %s</span></div>'
            '<label>Git folder</label><div class=rowline><span class=mono id=pg>dev / %s</span></div>'
            '<label>Access</label><div class=rowline>%s Read-only on standard data</div></div></div>'
            '<script>function pv(){var v=document.getElementById("pn").value.toLowerCase().replace(/[^a-z0-9]+/g,"-").replace(/^-+|-+$/g,"")||"project_a";'
            'document.getElementById("ps").textContent="sandbox_%s . "+v;document.getElementById("pg").textContent="dev / "+v;}</script>'
            % (c['builders'], display_name(w), dom, s, s, chip('Active'), dom))
    return page(body, cur='/spaces')


@app.route('/space/request', methods=['POST'])
def space_request_submit():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/space/request')
    project = request.form.get('project', '').strip()
    if not project:
        return redirect('/space/request')
    s = slug(project)
    msgs, warns, errs = create_space(w, dom, c, user, project)
    pth, gerr = create_git_folder(c['repo'], project, user)
    if gerr:
        errs.append(gerr)
    elif pth:
        msgs.append('git folder <code>dev/%s/</code> created in %s (placeholder README on main)' % (s, c['repo']))
    else:
        msgs.append('git folder <code>dev/%s/</code> already existed in %s' % (s, c['repo']))
    fmsg, ferr = create_project_folder(w, dom, c, s)
    (errs if ferr else msgs).append(ferr or fmsg)
    if not gerr and project_members(c['repo'], s) is not None:
        msgs.append('membership record <code>dev/%s/members.yml</code> already exists, left as it is' % s)
    elif not gerr:
        okm, em = write_project_members(c['repo'], s, user, [], [])
        if okm:
            msgs.append('membership record <code>dev/%s/members.yml</code> seeded (owner %s, no members yet)' % (s, user))
        else:
            warns.append('seeding the membership record failed: %s' % em)
    # Record the request even when creation partly failed, so the tracker reflects it.
    rid = None
    store_ensure(w, dom)
    rid = store_add(w, dom, dict(project=s, kind='space',
                                 status='Created' if not errs else 'Blocked',
                                 title='New space: %s' % project,
                                 description=(request.form.get('description') or '').strip(),
                                 business_owner=user, created_by=user,
                                 history=[dict(at=_now(), by=user,
                                               action='Created' if not errs
                                               else 'Creation hit problems: %s' % '; '.join(errs))]))

    def ul(items):
        return ''.join('<li>%s</li>' % x for x in items)

    body = ['<h1>Request a space: %s</h1>' % s]
    if errs:
        body.append('<div class=panel><p class=fail>%d problem(s):</p><ul>%s</ul></div>' % (len(errs), ul(errs)))
    if msgs:
        body.append('<div class=panel><p class=pass>Created:</p><ul>%s</ul></div>' % ul(msgs))
    if warns:
        body.append('<div class=panel><p class=warn>Notes:</p><ul>%s</ul></div>' % ul(warns))
    if not errs:
        body.append(build_panel(dom, c, s))
    body.append('<div class=panel><p>The project now maps to:</p>%s</div>' % mapping_table(dom, s))
    links = '<p><a class="btn ghost" href="/promote?project=%s">Request promotion</a> <a class="btn ghost" href=/spaces>Back to my spaces</a>' % s
    if rid:
        links += ' <a class=btn href="/requests/%s">Open the tracked request</a>' % rid
    body.append(links + '</p>')
    return page(''.join(body), cur='/spaces')



# (the old /create_space POST route became POST /space/request above)


# ------------------------------------------------------------------ Request promotion (multi-asset)
DEFAULT_CRITERIA = ['Runs without errors end to end', 'Uses only approved data sources', 'No sensitive data without approval']


def _selected_assets():
    chosen = []
    for v in request.form.getlist('asset'):
        kind, _, aid = v.partition(':')
        if kind in ('dashboard', 'app', 'job', 'pipeline', 'table') and aid:
            chosen.append((kind, aid))
    return chosen


def _my_projects(w, user, dom, c):
    '''The projects this user may promote from: the spaces they own or belong to (membership record in the domain
    repo) that also exist as a workspace project. A domain lead sees every project of the domain.'''
    in_ws = set(list_projects(w, dom))
    if is_lead(user):
        return sorted(in_ws)
    return sorted(p for p, _o in _my_space_list(c['repo'], user) if p in in_ws)


def _promotion_form(w, user, dom, c, project='', err=''):
    mine = _my_projects(w, user, dom, c)
    slug_p = slug(project)
    opts = ''.join('<option%s>%s</option>' % (' selected' if p == slug_p else '', p) for p in mine)
    if not slug_p or slug_p not in mine:
        # Nothing is listed until a project is chosen: assets are promoted through their project, never loose.
        picker = ("<select name=project onchange=\"if(this.value)location.href='/promote?project='+this.value\">"
                  "<option value=''>choose a project</option>%s</select>" % opts)
        msg = ('<p class=fail>%s is not one of your spaces.</p>' % slug_p) if slug_p else ''
        none = '' if mine else '<p>You have no spaces yet. <a href=/space/request>Request a space</a>, build in it, then come back here.</p>'
        return ('<div class=split><div><h1>Request promotion</h1>%s%s%s<label>Project</label>%s'
                '<p><small>Choose the project to promote. Its assets are listed after you choose: the dashboards and pipelines in the '
                'project folder, and the apps and jobs named after the project. Assets outside a project cannot be promoted.</small></p></div></div>'
                % ('<p class=fail>%s</p>' % err if err else '', msg, none, picker))
    assets = project_assets(w, dom, slug_p)
    rows = ''.join('<tr><td>%s</td><td>%s</td><td><small>%s</small></td>'
                   '<td><input type=checkbox name=asset value="%s:%s" checked style="width:16px;height:16px;accent-color:#8b2fd6"></td></tr>'
                   % (a['kind'], a['name'], a.get('creator') or user, a['kind'], a['id']) for a in assets)
    if not assets:
        rows = ('<tr><td colspan=4>No assets in <b>%s</b> yet. Save dashboards and pipelines in <code>/Workspace%s</code>, '
                'name apps and jobs <code>%s-&lt;name&gt;</code>, then come back.</td></tr>' % (slug_p, project_folder(dom, slug_p), slug_p))
    project = slug_p
    crit =''.join('<label class=check><input type=checkbox name=crit value="%s" checked> %s</label>' % (x, x) for x in DEFAULT_CRITERIA)
    out = ['<div class=split><div><h1>Request promotion</h1>']
    if err:
        out.append('<p class=fail>%s</p>' % err)
    out.append(('<form method=post>'
                '<div class=half><div><label>Project</label>'
                '<select name=project onchange="if(this.value)location.href=\'/promote?project=\'+this.value">'
                '<option value="">choose existing</option>%s</select></div>'
                '<div><label>Pull request (leave empty and the portal opens one)</label>'
                '<input type=text name=pr_url placeholder="github.com/company/finance/pull/42"></div></div>'
                '<label>What does it do?</label>'
                '<textarea name=description rows=2 placeholder="Builds one row per customer per month with revenue and status."></textarea>'
                '<label>Acceptance criteria</label>%s'
                '<input type=text name=crit_new placeholder="+ Add your own criterion">'
                '<div class=half><div><label>Business owner (confirms the promotion)</label><input type=text name=business_owner placeholder=Name></div>'
                '<div><label>Backup contact (supports it when you are away)</label><input type=email name=backup placeholder=colleague@company.com required></div></div>'
                '<div class=half>'
                '<div><label>Sensitive data?</label>'
                '<label class=check><input type=radio name=sensitive value=no checked> No</label>'
                '<label class=check><input type=radio name=sensitive value=yes> Yes</label></div></div>'
                '<h2 style="margin-top:18px">Assets to promote</h2>'
                '<table class=data><tr><th>Type</th><th>Name</th><th>By</th><th>Promote</th></tr>%s</table>'
                '<p><button class=btn>Submit</button> <small>You can follow every step on the status page.</small></p>'
                '</form></div>') % (opts, crit, rows))
    out.append('<div class=panel><h2>What happens next</h2><ul class=steps>'
               '<li><span class=stepnum>1</span><div><b>Automatic checks</b><br><small>citizen-platform rules run on your bundle.</small></div></li>'
               '<li><span class=stepnum>2</span><div><b>Validation run in a throwaway schema</b><br><small>the bundle deploys to a temporary sandbox schema and the smoke suite runs against it.</small></div></li>'
               '<li><span class=stepnum>3</span><div><b>Agent review against your criteria</b><br><small>every check is marked met, not met or unclear.</small></div></li>'
               '<li><span class=stepnum>4</span><div><b>Owner confirms</b><br><small>a domain lead promotes, returns or declines on the status page.</small></div></li>'
               '</ul></div></div>')
    return ''.join(out)


def _do_promote(w, user, dom, c, project, chosen, form):
    # a member promoting still records the project's original Owner
    memb = project_members(c['repo'], slug(project))
    owner = (memb or {}).get('owner') or user
    bo = (form.get('business_owner') or '').strip()
    backup = (form.get('backup') or '').strip()
    person = lambda x: (x or '').strip().lower().split('@')[0]
    if '@' not in backup or person(backup) == person(owner):
        return page(_promotion_form(w, user, dom, c, project, err='Name a backup contact: a colleague (email address) other than the owner, who supports the asset when the owner is away.'), cur='/promote')
    name, files, notes = build_project_bundle(dom, project, chosen, owner, backup)
    existing = project_files(c['repo'], name)
    if existing:
        kept = {p: b for p, (b, _) in existing.items() if not p.startswith('src/')}
        files = {**kept, **{p: b for p, b in files.items() if p.startswith('src/')}}
    results = adjudicate(run_checks(files, name), dom)
    errs = [r for r in results if not r['ok'] and r['level'] == 'error']
    if errs:
        return page('<h1>Request promotion - checks blocked it</h1>'
                    '<div class=panel><p class=fail>%d blocking finding(s). Fix the findings below (each one says how) and submit again.</p>%s</div>'
                    '<p><a href=/promote>Back to the form</a></p>' % (len(errs), results_table(results)), cur='/promote')
    pr_url = (form.get('pr_url') or '').strip()
    m = re.search(r'/pull(?:s)?/(\d+)', pr_url)
    if pr_url and m:
        num, url = m.group(1), pr_url
    elif pr_url:
        num, url = '', pr_url
    else:
        num, url = open_project_pr(c['repo'], name, files,
                                   '%s: %s (%d assets)' % ('Update' if existing else 'Promote', project, len(chosen)),
                                   'Opened by the Promotion portal (requested by %s).\n\nProject: %s, domain %s. Assets: %s.\n'
                                   'Acceptance criteria: %s. Sensitive data: %s. Business owner: %s. Owner: %s. Backup: %s.\n'
                                   'Layout: catalog prod_%s, schema %s (project name) in prod (ws %s); the sandbox schema is sandbox_%s.%s.\n'
                                   'Pre-flight checks passed in the portal; the validation run is tracked on the request status page.' % (
                                       user, project, dom, ', '.join('%s %s' % (k, a) for k, a in chosen),
                                       '; '.join(form.getlist('crit') + ([form.get('crit_new').strip()] if (form.get('crit_new') or '').strip() else [])) or 'none',
                                       form.get('sensitive', 'no'), bo or 'n/a', owner, backup,
                                       dom, name, WORKSPACES['prod']['ws_id'], dom, name),
                                   existing=existing)
        if not url:
            return page('<h1>Ready, but not sent</h1><div class=panel><p>%s</p><p><a href=/promote>Back</a></p></div>' % url, cur='/promote')
    store_ensure(w, dom)
    rid = store_add(w, dom, dict(project=slug(project), kind='promotion', status='In review',
                                 title='%s promotion' % project,
                                 description=(form.get('description') or '').strip(),
                                 criteria=form.getlist('crit') + ([form.get('crit_new').strip()] if (form.get('crit_new') or '').strip() else []),
                                 sensitive=form.get('sensitive', 'no'), business_owner=bo, backup=backup,
                                 pr_number=str(num or ''), pr_url=url or '',
                                 assets=[list(x) for x in chosen], checks=results,
                                 validation=dict(status='Not run yet'),
                                 history=[dict(at=_now(), by=user, action='Submitted')],
                                 created_by=user))
    return redirect('/requests/%s' % rid)


@app.route('/promote', methods=['GET'])
def promote_tab():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/promote')
    return page(_promotion_form(w, user, dom, c, request.args.get('project', '')), cur='/promote')


@app.route('/promote', methods=['POST'])
def promote_submit():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/promote')
    project = slug(request.form.get('project') or '')
    if not project or project not in _my_projects(w, user, dom, c):
        return page(_promotion_form(w, user, dom, c, '', err='Choose one of your projects.'), cur='/promote')
    # Only the project's own assets can be promoted, whatever the form says.
    allowed = {(a['kind'], a['id']) for a in project_assets(w, dom, project)}
    submitted = _selected_assets()
    chosen = [x for x in submitted if x in allowed]
    if not chosen:
        return page(_promotion_form(w, user, dom, c, project, err='Tick at least one asset of this project.'), cur='/promote')
    return _do_promote(w, user, dom, c, project, chosen, request.form)



# ("Promote a change" is merged into "Request promotion": pick the existing project
# on /promote and select the updated assets - the portal updates the same folder.)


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
                        '- a domain lead can create it by adding the first member (that lead is recorded as the owner).</p></div>' % (sel, s))
        can = (user or '').lower() == (memb['owner'] or '').lower() or is_lead(user)
        body.append('<div class=card><h2>%s</h2><p>Owner: <b>%s</b>%s &middot; Members: %d</p>'
                    '<table><tr><th>Member</th><th>Schema grants</th><th></th></tr>' % (
                        sel, memb['owner'], ' (you)' if (user or '').lower() == (memb['owner'] or '').lower() else '',
                        len(memb['members'])))
        wri = {x.lower() for x in memb['writers']}
        for m in memb['members']:
            grants = 'ALL PRIVILEGES on the project schema (co-builder)' if m.lower() in wri else 'USE_SCHEMA, SELECT (read)'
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
    rec = project_members(c['repo'], s)
    fresh = rec is None
    memb = rec or dict(owner=user, members=[], writers=[])
    errs = []
    if not s or not member:
        errs.append('pick a project and a member')
    if member and member.lower() == (memb['owner'] or '').lower():
        errs.append('%s is already the owner' % member)
    if member and member.lower() not in {x.lower() for x in group_members(w, c['builders'], user)}:
        errs.append('%s is not in the %s builder group' % (member, c['builders']))
    if not errs and not ((user or '').lower() == (memb['owner'] or '').lower() or is_lead(user)):
        errs.append('only the owner or a domain lead manages members')
    if not errs and fresh and not is_lead(user):
        errs.append('no membership record for %s yet - a domain lead must create it by adding the first member' % s)
    if errs:
        return page('<div class=card><h2>Add member</h2><p class=fail>%s</p><p><a href=/members?project=%s>Back</a></p></div>'
                    % ('; '.join(errs), s), cur='/members')
    crew = sorted(set(memb['members'] + [member]), key=lambda x: x.lower())
    writers = [x for x in memb['writers'] if x.lower() != member.lower()] + ([member] if co else [])
    ok, why = write_project_members(c['repo'], s, memb['owner'], crew, writers)
    privs = WRITE_PRIVS if co else ['USE_SCHEMA', 'SELECT']
    state = ('<p class=pass>Membership saved to <code>dev/%s/members.yml</code> (owner %s).</p>' % (s, memb['owner'])
             if ok else '<p class=fail>Could not save the membership record: %s</p>' % why)
    if ok:
        gok, gwhy = uc_grant(w, 'schema', 'sandbox_%s.%s' % (dom, s), member, privs)
        state += (('<p class=pass>Granted %s on <code>sandbox_%s.%s</code> to %s.</p>' % (', '.join(privs), dom, s, member)) if gok
                  else '<p class=warn>Grant failed - ask a domain lead to apply it: %s</p>' % gwhy)
    else:
        state += '<p class=warn>The schema grant was NOT applied, because the membership record could not be written.</p>'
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
    memb = project_members(c['repo'], s)
    if memb is None:
        return page('<div class=card><p class=fail>No membership record in <code>dev/%s/members.yml</code> - nothing to remove.</p></div>' % s, cur='/members')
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


# ------------------------------------------------------------------ My requests
@app.route('/requests')
def requests_page():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/requests')
    reqs = store_list(w, dom)
    mine = [r for r in reqs if (r.get('created_by') or '').lower() == user.lower()
            or (r.get('business_owner') or '').lower() == user.lower()]
    show_all = is_lead(user) and request.args.get('all') == '1'
    src = reqs if show_all else mine
    rows = ''.join('<tr><td>%s</td><td><a href="/requests/%s">%s</a><br><small>%s</small></td><td>%s</td><td><small>%s</small></td><td><small>%s</small></td></tr>'
                   % (r.get('num') or '-', r['id'], r.get('project', ''), r.get('title') or '',
                      chip(r.get('status') or 'In review'), r.get('created_by') or '', r.get('updated_at') or '')
                   for r in src)
    toggle = ('<p><small><a href=/requests>show only mine</a></small></p>' if show_all
              else ('<p><small><a href="/requests?all=1">show all requests in the domain</a></small></p>' if is_lead(user) else ''))
    body = ('<h1>My requests</h1><p>Every request is tracked end to end: automatic checks, validation run, agent review and the owner decision.</p>'
            '<div class=panel><table class=data><tr><th>#</th><th>Request</th><th>Status</th><th>By</th><th>Updated</th></tr>%s</table></div>%s'
            '<p><a class="btn ghost" href=/promote>Request promotion</a> <a class="btn ghost" href=/space/request>Request a space</a></p>'
            % (rows or '<tr><td colspan=5>No requests yet.</td></tr>', toggle))
    return page(body, cur='/requests')


def _jloads(rec, key, default):
    v = rec.get(key)
    if isinstance(v, (list, dict)):
        return v
    try:
        v = json.loads(v or '')
        return v if v is not None else default
    except Exception:
        return default


@app.route('/requests/<rid>')
def request_status(rid):
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/requests')
    rec = store_get(w, dom, rid)
    if not rec:
        return page('<h1>Request not found</h1><div class=panel><p>No request <code>%s</code> in this domain.</p>'
                    '<p><a href=/requests>Back to my requests</a></p></div>' % rid, cur='/requests')
    checks = _jloads(rec, 'checks', []) or []
    validation = _jloads(rec, 'validation', None) or {}
    criteria = _jloads(rec, 'criteria', []) or []
    total = len(checks)
    met = sum(1 for r in checks if r.get('ok'))
    notmet = sum(1 for r in checks if not r.get('ok') and r.get('level') == 'error')
    unclear = total - met - notmet
    status = rec.get('status') or 'In review'
    vstat = validation.get('status') or 'Not run yet'

    def sn(cls, n, title, sub):
        return '<li><span class="stepnum %s">%d</span><div><b>%s</b><br><small>%s</small></div></li>' % (cls, n, title, sub)

    steps = (sn('done' if total and met == total else ('bad' if notmet else 'idle'), 1, 'Automatic checks',
                ('Passed: %d of %d' % (met, total)) if total else 'Pending')
             + sn('done' if vstat.startswith('Passed') else ('bad' if vstat == 'Failed' else 'idle'), 2, 'Validation run', vstat)
             + sn('done' if total and not notmet and not unclear else 'idle', 3, 'Agent review',
                  ('%d met, %d not met, %d unclear' % (met, notmet, unclear)) if total else 'Pending')
             + sn('done' if status == 'Promoted' else ('bad' if status in ('Returned', 'Declined') else 'idle'),
                  4, 'Owner decision', 'Waiting' if status == 'In review' else status))
    kind_lbl = 'Promotion' if rec.get('kind') == 'promotion' else 'Space'
    left = ['<h1>%s | %s request %s</h1> %s' % (rec.get('project', ''), kind_lbl, rec.get('num') or rec['id'], chip(status))]
    left.append('<div class=panel style="margin-top:14px"><ul class=steps>%s</ul></div>' % steps)
    if rec.get('pr_url'):
        left.append('<p style="margin-top:12px">Pull request: <a href="%s">%s</a></p>' % (rec['pr_url'], rec['pr_url']))
    if rec.get('description'):
        left.append('<p><small>What does it do? %s</small></p>' % rec['description'])
    if criteria:
        left.append('<p style="margin-top:8px"><label>Acceptance criteria</label></p>'
                    + ''.join('<div class=rowline><span>%s</span><span class="chip mute">awaiting agent review</span></div>' % x for x in criteria))
    if rec.get('kind') == 'promotion' and vstat in ('Not run yet', 'Failed'):
        left.append('<form method=post action="/requests/%s/validate" style="margin-top:12px">'
                    '<button class="btn ghost small">Run validation now</button> '
                    '<small>Deploys the bundle to a throwaway schema, runs the full smoke suite, then deletes the schema.</small></form>' % rid)
    if vstat == 'Running':
        left.append('<script>setTimeout(function(){location.reload()},10000)</script>')
    if validation.get('detail'):
        left.append('<p><small><b>Validation log:</b> <code>%s</code></small></p>' % str(validation.get('detail'))[:600])

    rows = ''.join('<tr><td>%s</td><td>%s</td><td><small>%s</small></td></tr>'
                   % (r.get('name'), chip('Met' if r.get('ok') else ('Not met' if r.get('level') == 'error' else 'Unclear')),
                      r.get('detail') or '') for r in checks)
    risks = ''.join('<p class=fail><small>Risk: %s - %s</small></p>' % (r.get('name'), r.get('detail') or '')
                    for r in checks if not r.get('ok') and r.get('level') == 'error')
    agent = '<div class=panel><h2>Agent report</h2>'
    agent += ('<table class=data><tr><th>Check</th><th>Result</th><th>Found</th></tr>%s</table>' % rows) if rows else '<p><small>No checks recorded yet.</small></p>'
    agent += risks + '</div>'

    if is_lead(user) and rec.get('kind') == 'promotion' and status == 'In review':
        decision = ('<div class=panel><h2>Owner decision</h2>'
                    '<form method=post action="/requests/%s/decision">'
                    '<label>Reason</label><input type=text name=reason value="Acceptance criteria not met">'
                    '<button class=btn name=action value=promote style="width:100%%">Promote</button>'
                    '<button class="btn ghost" name=action value=return style="width:100%%;margin-top:8px">Return with reasons</button>'
                    '<button class="btn ghost" name=action value=decline style="width:100%%;margin-top:8px;color:#c82832;border-color:#c82832">Decline with reasons</button>'
                    '<p style="margin-top:10px"><small>The agent advises. You decide.</small></p></form></div>') % rid
    else:
        decision = '<div class=panel><h2>Owner decision</h2><p>%s</p>' % chip(status)
        hist = _jloads(rec, 'history', []) or []
        for h in hist[-5:]:
            decision += '<p><small>%s - %s by %s%s</small></p>' % (h.get('at'), h.get('action'), h.get('by'), (': ' + h['reason']) if h.get('reason') else '')
        decision += '</div>'
    body = ''.join(left) + '<div class="split" style="margin-top:20px">' + agent + decision + '</div>'
    return page(body, cur='/requests')


def close_pr(repo, number):
    h = _gh_headers()
    if not h:
        return False, 'no GITHUB_TOKEN on the portal app'
    r = requests.patch('https://api.github.com/repos/%s/pulls/%s' % (repo, number), headers=h,
                       json={'state': 'closed'}, timeout=30)
    return (r.status_code == 200), 'HTTP %s %s' % (r.status_code, r.text[:200])


@app.route('/requests/<rid>/decision', methods=['POST'])
def request_decision(rid):
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/requests')
    rec = store_get(w, dom, rid)
    if not rec:
        return page('<div class=panel>Request not found.</div>', cur='/requests')
    action = request.form.get('action', '')
    reason = (request.form.get('reason') or '').strip()
    status = rec.get('status') or 'In review'
    note = ''
    if action not in ('promote', 'return', 'decline'):
        return redirect('/requests/%s' % rid)
    if not is_lead(user):
        return page('<div class=panel><p class=fail>Only domain leads can decide a request (promote, return or decline).</p><p><a href="/requests/%s">Back</a></p></div>' % rid, cur='/requests')
    if action == 'promote':
        ok, msg, mergeable = merge_pr(c['repo'], rec.get('pr_number') or '')
        if ok:
            status = 'Promoted'
        else:
            note = 'merge failed: %s (mergeable=%s)' % (msg, mergeable)
    elif action in ('return', 'decline'):
        if rec.get('pr_number'):
            ok, msg = close_pr(c['repo'], rec['pr_number'])
            if not ok:
                note = 'closing the pull request failed: %s' % msg
        status = 'Returned' if action == 'return' else 'Declined'
    hist = (_jloads(rec, 'history', []) or []) + [dict(at=_now(), by=user, action=status, reason=reason, note=note)]
    store_update(w, dom, rid, status=status, history=hist)
    return redirect('/requests/%s' % rid)


# ------------------------------------------------------------------ validation run (throwaway schema)
def _fetch_smoke_scripts(dest):
    '''Pull the smoke gate scripts from citizen-platform main (the portal pins checks to tag v4,
    but the validation gate lives on main).'''
    h = _gh_headers()
    if not h:
        return None, 'no GITHUB_TOKEN on the portal app, so the smoke scripts cannot be fetched'
    for name in ('run_smoke.py', 'run_sandbox_validation.py'):
        r = requests.get('https://api.github.com/repos/v4c-kailashm/citizen-platform/contents/smoke/%s' % name,
                         headers=h, params={'ref': 'main'}, timeout=30)
        if r.status_code != 200:
            return None, 'cannot fetch smoke/%s: HTTP %s' % (name, r.status_code)
        (dest / name).write_bytes(base64.b64decode(r.json()['content']))
    return dest / 'run_sandbox_validation.py', None


def _validation_from_ci(repo, pr_number):
    '''Status of the CI validation run on the request's pull request: (status, detail).
    The v4 workflow job "validate" deploys the bundle to a throwaway sandbox schema and smoke-tests it.'''
    h = _gh_headers()
    if not h or not pr_number:
        return 'Not started', 'no GITHUB_TOKEN on the portal or no pull request on this request'
    api = 'https://api.github.com/repos/%s' % repo
    pr = requests.get('%s/pulls/%s' % (api, pr_number), headers=h, timeout=30)
    if pr.status_code != 200:
        return 'Not started', 'cannot read pull request %s: HTTP %s' % (pr_number, pr.status_code)
    sha = pr.json()['head']['sha']
    runs = requests.get('%s/commits/%s/check-runs' % (api, sha), headers=h, timeout=30).json().get('check_runs', [])
    val = next((r for r in runs if 'validate' in (r.get('name') or '').lower()), None)
    if not val:
        return 'Waiting', 'CI has not started the validation job for this pull request yet'
    if val.get('status') != 'completed':
        return 'Running', val.get('html_url') or ''
    ok = val.get('conclusion') == 'success'
    secs = 0
    try:
        t = '%Y-%m-%dT%H:%M:%SZ'
        secs = int((time.mktime(time.strptime(val['completed_at'], t)) - time.mktime(time.strptime(val['started_at'], t))))
    except Exception:
        pass
    label = ('Passed in %d min %02d s' % (secs // 60, secs % 60)) if ok else 'Failed'
    return label, val.get('html_url') or ''


def _validation_worker(dom, repo, rid, project, chosen, owner, backup):
    wc = WorkspaceClient()   # the portal service principal does the heavy lifting
    t0 = time.time()

    def fail(msg):
        store_update(wc, dom, rid, validation=dict(status='Failed', detail=str(msg)[:800], seconds=round(time.time() - t0)))

    try:
        if not shutil.which('databricks'):
            # The app container has no Databricks CLI, so the validation run cannot start here. The same gate runs in CI
            # on the pull request (job "validate" of the v4 workflow): report that result.
            rec = store_get(wc, dom, rid) or {}
            status, detail = _validation_from_ci(repo, rec.get('pr_number'))
            store_update(wc, dom, rid, validation=dict(status=status, detail=detail, seconds=round(time.time() - t0)))
            return
        store_update(wc, dom, rid, validation=dict(status='Running'))
        name, files, notes = build_project_bundle(dom, project, [tuple(x) for x in chosen], owner, backup or 'pending')
        tmp = Path(tempfile.mkdtemp()) / name
        for p, b in files.items():
            f = tmp / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b)
        script, err = _fetch_smoke_scripts(tmp.parent)
        if err:
            fail(err)
            return
        env = dict(os.environ, SMOKE_CHECK_DETERMINISM='1')
        if _smoke_wh():
            env['SMOKE_WAREHOUSE_ID'] = STORE_WH['id']
        rc = subprocess.run([sys.executable, str(script), str(tmp)], env=env, capture_output=True, text=True, timeout=3600)
        secs = round(time.time() - t0)
        if rc.returncode == 0:
            store_update(wc, dom, rid, validation=dict(status='Passed in %d min %02d s' % (secs // 60, secs % 60), seconds=secs))
        else:
            tail = ((rc.stdout or '') + (rc.stderr or ''))[-800:]
            store_update(wc, dom, rid, validation=dict(status='Failed', detail=tail, seconds=secs))
    except Exception as e:
        fail(e)


@app.route('/requests/<rid>/validate', methods=['POST'])
def request_validate(rid):
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/requests')
    rec = store_get(w, dom, rid)
    if not rec or rec.get('kind') != 'promotion':
        return redirect('/requests')
    backup = rec.get('backup') or 'pending'
    hist = (_jloads(rec, 'history', []) or []) + [dict(at=_now(), by=user, action='Validation started')]
    store_update(w, dom, rid, validation=dict(status='Running'), history=hist)
    threading.Thread(target=_validation_worker,
                     args=(dom, c['repo'], rid, rec.get('project', ''), _jloads(rec, 'assets', []) or [],
                           rec.get('created_by') or user, backup), daemon=True).start()
    return redirect('/requests/%s' % rid)


# ------------------------------------------------------------------ Tracker
@app.route('/tracker')
def tracker_page():
    w = client()
    user, dom, c = _ctx(w)
    if not c:
        return no_domain('/tracker')
    reqs = store_list(w, dom)
    k = tracker_counts(reqs)
    rows = ''.join('<tr><td>%s</td><td><a href="/requests/%s">%s</a></td><td>%s</td><td>%s</td><td><small>%s</small></td><td><small>%s</small></td></tr>'
                   % (r.get('num') or '-', r['id'], r.get('project', ''), r.get('title') or '',
                      chip(r.get('status') or 'In review'), r.get('created_by') or '', r.get('updated_at') or '')
                   for r in reqs)
    open_heads = {p['head'].rsplit('/', 1)[-1]: p for p in (list_prs(c['repo']) or [])}
    prows = ''
    for p in (repo_projects(c['repo']) or []):
        pr = open_heads.get(p)
        st = '<a href="%s">PR #%s (in review)</a>' % (pr['url'], pr['number']) if pr else 'merged / deployed'
        prows += '<tr><td class=mono>%s</td><td>%s</td><td><code>%s.%s</code> → <code>prod_%s.%s</code></td></tr>' % (
            p, st, WORKSPACES['sandbox']['catalog'].format(domain=dom), p, dom, p)
    note = ('<p class=warn><small>Store note: %s</small></p>' % STORE_NOTE[dom]) if dom in STORE_NOTE else ''
    body = ('<h1>Tracker</h1><p>Every space and promotion request in <code>%s</code>, with the outcomes.</p>%s'
            '<div class=panel style=display:flex>'
            '<div class=kpi><b>%d</b><small>Spaces created</small></div>'
            '<div class=kpi><b style="color:#0f8a4d">%d</b><small>Promoted</small></div>'
            '<div class=kpi><b style="color:#b06a00">%d</b><small>Returned</small></div>'
            '<div class=kpi><b style="color:#c82832">%d</b><small>Declined</small></div>'
            '<div class=kpi><b style="color:#8b2fd6">%d</b><small>In review</small></div></div>'
            '<div class=panel style="margin-top:20px"><h2>Requests</h2><table class=data><tr><th>#</th><th>Project</th><th>Title</th><th>Status</th><th>By</th><th>Updated</th></tr>%s</table></div>'
            '<div class=panel><h2>Projects in the repo</h2><table class=data><tr><th>Project</th><th>Where it stands</th><th>Catalog.schema path</th></tr>%s</table></div>'
            % (c['repo'], note, k['created'], k['promoted'], k['returned'], k['declined'], k['inreview'],
               rows or '<tr><td colspan=6>Nothing tracked yet.</td></tr>',
               prows or '<tr><td colspan=3>No projects in the repo yet.</td></tr>'))
    return page(body, cur='/tracker')


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('DATABRICKS_APP_PORT', '8000')))
