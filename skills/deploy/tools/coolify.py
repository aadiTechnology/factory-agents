#!/usr/bin/env python3
"""Coolify API helper for the coolify-deployer agent.

Standard library only. Reads COOLIFY_URL and COOLIFY_TOKEN from the environment,
or from a .env file (--env-file, else ./.env or the nearest parent .env).

Safety built in:
  * Only the project PROJECT_NAME can ever be changed. Every change command
    checks that its target belongs to that project and refuses otherwise.
  * Every change command needs --prefix (for example "lms-") and only touches
    resources whose name starts with it.
  * Every change command supports --dry-run: it prints the request and sends nothing.
  * There is no delete, stop or restart command at all.
  * Secrets (token, passwords, private keys, DB URLs, env values) are never printed.

Run "python coolify.py --help" for the commands.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid as uuidlib

PROJECT_NAME = "Aadi SaaS Platform"  # the ONLY project this tool may change
CHUNK_SIZE = 10000000                 # same chunk size as the Coolify UI
MAX_IMPORT_SIZE = 10 * 1024 ** 3      # server-side limit (10 GiB)
SECRET_KEY_RE = re.compile(
    r"(password|secret|token|private_key|db_url|real_value|^value$|api_key|webhook)", re.I)
DB_KEY_RE = re.compile(r"^(DATABASE_URL|PG[A-Z_]*|DB_[A-Z_]*|POSTGRES_[A-Z_]*|MYSQL_[A-Z_]*)$")
PLACEHOLDER_RE = re.compile(r"(change[-_ ]?this|changeme|your[-_ ]?(password|secret|key)|replace[-_ ]?me|^xxx+$|<.*>)", re.I)
BUILD_PACKS = {"nixpacks": "nixpacks", "dockerfile": "dockerfile", "static": "static",
               "docker-compose": "dockercompose", "dockercompose": "dockercompose",
               "railpack": "railpack"}


class Fail(Exception):
    pass


# ---------------------------------------------------------------- config / http

def load_env_file(path):
    vals = {}
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if v:
                vals[k.strip()] = v
    return vals


def find_env_file():
    d = os.getcwd()
    while True:
        p = os.path.join(d, ".env")
        if os.path.isfile(p):
            return p
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def settings(args):
    url = os.environ.get("COOLIFY_URL")
    token = os.environ.get("COOLIFY_TOKEN")
    path = args.env_file or find_env_file()
    if (not url or not token) and path:
        vals = load_env_file(path)
        url = url or vals.get("COOLIFY_URL")
        token = token or vals.get("COOLIFY_TOKEN") or vals.get("COOLIFY_API_TOKEN")
    if not url or not token:
        raise Fail("COOLIFY_URL / COOLIFY_TOKEN not set (environment or .env).")
    return url.rstrip("/"), token


def redact(obj):
    if isinstance(obj, dict):
        return {k: ("***" if SECRET_KEY_RE.search(k) and v not in (None, "", [], {}) else redact(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    return obj


class Api:
    def __init__(self, base, token):
        self.base, self.token = base, token

    def call(self, method, path, body=None, query=None, raw=None, content_type=None, ok_404=False):
        url = self.base + "/api/v1" + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data, headers = None, {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        if raw is not None:
            data, headers["Content-Type"] = raw, content_type
        elif body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                text = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if ok_404 and e.code == 404:
                return None
            msg = e.read().decode("utf-8", "replace")[:500].replace(self.token, "***")
            raise Fail("%s %s -> HTTP %s: %s" % (method, path, e.code, msg))
        except urllib.error.URLError as e:
            raise Fail("Cannot reach Coolify at %s: %s" % (self.base, e.reason))
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except ValueError:
            return text

    def get(self, path, **kw):
        return self.call("GET", path, **kw)


def out(obj):
    print(json.dumps(redact(obj), indent=2, ensure_ascii=True))


def dry(method, path, body=None, query=None):
    print("[dry-run] would send %s /api/v1%s%s" % (
        method, path, ("?" + urllib.parse.urlencode(query)) if query else ""))
    if body is not None:
        print(json.dumps(redact(body), indent=2, ensure_ascii=True))


# ---------------------------------------------------------------- scope guards

def project(api):
    for p in api.get("/projects") or []:
        if (p.get("name") or "").strip().lower() == PROJECT_NAME.lower():
            return p
    raise Fail('Project "%s" not found. Nothing was changed.' % PROJECT_NAME)


def environments(api, proj):
    return api.get("/projects/%s/environments" % proj["uuid"]) or []


def env_ids(api, proj):
    return {e.get("id") for e in environments(api, proj)}


def check_prefix(name, prefix):
    if not prefix or not prefix.endswith("-") or len(prefix) < 3:
        raise Fail('--prefix must look like "<app>-", e.g. "lms-".')
    if not (name or "").lower().startswith(prefix.lower()):
        raise Fail('Refusing: "%s" does not start with prefix "%s".' % (name, prefix))


def find_in_project(api, proj, ref, kinds):
    """Find a resource of the project by name; returns its row or None."""
    for e in environments(api, proj):
        for r in env_resources(api, proj, e.get("name")) or []:
            if r["kind"] in kinds and (r.get("name") or "").lower() == ref.lower():
                return r
    return None


def resolve(api, proj, ref, path, kinds, label, dry_run):
    obj = api.get(path % ref, ok_404=True)
    if obj is None:
        row = find_in_project(api, proj, ref, kinds)
        if row:
            obj = api.get(path % row["uuid"])
    if obj is None:
        if dry_run:
            print('[dry-run] note: %s "%s" does not exist yet; it is created earlier in the plan.'
                  % (label, ref))
            return None
        raise Fail('%s "%s" not found in %s.' % (label, ref, PROJECT_NAME))
    if obj.get("environment_id") not in env_ids(api, proj):
        raise Fail("Refusing: %s %s is not in project %s." % (label, ref, PROJECT_NAME))
    return obj


def guard_app(api, proj, ref, prefix, dry_run=False):
    """ref may be the app uuid or its name. In dry-run, a missing app returns None."""
    if dry_run and not ref.lower().startswith(prefix.lower()) and len(ref) < 20:
        check_prefix(ref, prefix)
    app = resolve(api, proj, ref, "/applications/%s", ("application",), "application", dry_run)
    if app is None:
        check_prefix(ref, prefix)
        return None
    check_prefix(app.get("name"), prefix)
    return app


def guard_db(api, proj, ref, prefix, dry_run=False):
    """ref may be the database uuid or its name. In dry-run, a missing db returns None."""
    db = resolve(api, proj, ref, "/databases/%s", ("postgresql", "mysql"), "database", dry_run)
    if db is None:
        check_prefix(ref, prefix)
        return None
    check_prefix(db.get("name"), prefix)
    return db


def env_name_ok(api, proj, name, dry_run=False):
    names = [e.get("name") for e in environments(api, proj)]
    if name not in names:
        if dry_run:
            print('[dry-run] note: environment "%s" does not exist yet; ensure-env creates it first.' % name)
            return False
        raise Fail('Environment "%s" does not exist in %s (have: %s). Run ensure-env first.'
                   % (name, PROJECT_NAME, ", ".join(names) or "none"))


# ---------------------------------------------------------------- read commands

def cmd_version(api, a):
    print("Coolify version: %s" % api.get("/version"))


def cmd_project(api, a):
    p = project(api)
    out({"name": p["name"], "uuid": p["uuid"],
         "environments": [e.get("name") for e in environments(api, p)]})


def pick_server(api):
    counts = []
    for s in api.get("/servers") or []:
        res = api.get("/servers/%s/resources" % s["uuid"], ok_404=True) or []
        apps = sum(1 for r in res if "application" in (r.get("type") or "").lower())
        reach = (s.get("settings") or {}).get("is_reachable", True)
        usable = (s.get("settings") or {}).get("is_usable", True)
        counts.append({"name": s.get("name"), "uuid": s["uuid"], "applications": apps,
                       "resources": len(res), "reachable": reach, "usable": usable})
    counts.sort(key=lambda c: -c["applications"])
    if not counts:
        raise Fail("No servers found.")
    top = counts[0]
    tie = [c for c in counts if c["applications"] == top["applications"]]
    return counts, top, len(tie) > 1


def cmd_pick_server(api, a):
    counts, top, tie = pick_server(api)
    total = sum(c["applications"] for c in counts)
    for c in counts:
        print(" - %-30s %-26s apps=%-3s resources=%-3s reachable=%s usable=%s" % (
            c["name"], c["uuid"], c["applications"], c["resources"], c["reachable"], c["usable"]))
    if tie:
        print("TIE: several servers have %s applications. Ask the user to choose." % top["applications"])
        sys.exit(3)
    if not (top["reachable"] and top["usable"]):
        raise Fail('Server "%s" is not reachable/usable.' % top["name"])
    print('PICKED: %s (%s) - %s of %s apps' % (top["name"], top["uuid"], top["applications"], total))


def cmd_check(api, a):
    cmd_version(api, a)
    p = project(api)
    print('Project: %s (%s)' % (p["name"], p["uuid"]))
    cmd_pick_server(api, a)


def env_resources(api, proj, env):
    e = api.get("/projects/%s/%s" % (proj["uuid"], urllib.parse.quote(env)), ok_404=True)
    if not e:
        return None
    rows = []
    for app in e.get("applications") or []:
        rows.append({"kind": "application", "name": app.get("name"), "uuid": app.get("uuid"),
                     "status": app.get("status"), "branch": app.get("git_branch"),
                     "build_pack": app.get("build_pack"), "port": app.get("ports_exposes"),
                     "domains": app.get("fqdn")})
    for key in ("postgresqls", "mysqls", "mariadbs", "mongodbs", "redis", "keydbs",
                "dragonflies", "clickhouses"):
        for db in e.get(key) or []:
            rows.append({"kind": key.rstrip("s"), "name": db.get("name"), "uuid": db.get("uuid"),
                         "status": db.get("status"), "image": db.get("image")})
    for svc in e.get("services") or []:
        rows.append({"kind": "service", "name": svc.get("name"), "uuid": svc.get("uuid"),
                     "status": svc.get("status")})
    return rows


def cmd_list(api, a):
    p = project(api)
    envs = [a.env] if a.env else [e.get("name") for e in environments(api, p)]
    print("project: %s" % p["name"])
    for env in envs:
        rows = env_resources(api, p, env)
        if rows is None:
            print("[%s] environment does not exist" % env)
            continue
        print("[%s] %d resource(s)" % (env, len(rows)))
        for r in rows:
            extra = " ".join("%s=%s" % (k, r[k]) for k in ("branch", "build_pack", "port", "domains", "image")
                             if r.get(k))
            print("  %-11s %-28s %-26s %s %s" % (r["kind"], r.get("name"), r.get("uuid"),
                                               r.get("status") or "", extra))


def cmd_ports(api, a):
    """Most common ports_exposes among apps in the project (default port fallback)."""
    p = project(api)
    tally = {}
    for e in environments(api, p):
        for r in env_resources(api, p, e.get("name")) or []:
            if r["kind"] == "application" and r.get("port"):
                tally[r["port"]] = tally.get(r["port"], 0) + 1
    out({"ports": sorted(tally.items(), key=lambda x: -x[1])})


def cmd_github_apps(api, a):
    apps = api.get("/github-apps") or []
    rows = []
    want = None
    if a.repo:
        m = re.search(r"github\.com[/:]([^/]+)/([^/.]+)", a.repo) or re.match(r"^([^/]+)/([^/.]+)$", a.repo)
        want = ("%s/%s" % (m.group(1), m.group(2))).lower() if m else a.repo.lower()
    for g in apps:
        row = {"uuid": g.get("uuid"), "name": g.get("name"), "organization": g.get("organization"),
               "is_public": g.get("is_public")}
        if want:
            if g.get("is_public"):
                row["can_access"] = "public repos only"
            else:
                res = api.get("/github-apps/%s/repositories" % g.get("id"), ok_404=True)
                row["can_access"] = want in json.dumps(res or "").lower()
        rows.append(row)
    out(rows)


def cmd_keys(api, a):
    # never print the key material itself
    out([{"uuid": k.get("uuid"), "name": k.get("name"), "fingerprint": k.get("fingerprint"),
          "is_git_related": k.get("is_git_related")} for k in api.get("/security/keys") or []])


def cmd_get(api, a):
    if not a.path.startswith("/"):
        raise Fail("path must start with /, e.g. /servers")
    out(api.get(a.path))


def app_envs(api, app_uuid):
    rows = api.get("/applications/%s/envs" % app_uuid) or []
    return [r for r in rows if not r.get("is_preview")]


def cmd_env_status(api, a):
    p = project(api)
    app = guard_app(api, p, a.app, a.prefix)
    rows = app_envs(api, app["uuid"])
    status = {}
    for r in rows:
        v = r.get("value")
        status[r.get("key")] = "filled" if v not in (None, "") else "EMPTY"
    if a.require:
        for k in [x.strip() for x in a.require.split(",") if x.strip()]:
            status.setdefault(k, "MISSING")
    print(json.dumps(status, indent=2))
    if any(s != "filled" for s in status.values()):
        sys.exit(4)


def cmd_deployment(api, a):
    d = api.get("/deployments/%s" % a.uuid)
    out({k: d.get(k) for k in ("deployment_uuid", "status", "application_name", "server_name",
                               "commit", "created_at", "updated_at", "deployment_url")})


def cmd_wait_deploy(api, a):
    t0 = time.time()
    end = t0 + a.timeout
    last = None
    while True:
        d = api.get("/deployments/%s" % a.uuid)
        st = d.get("status")
        if st != last:
            print("deploy status: %s (%ds)" % (st, time.time() - t0))
            last = st
        if st in ("finished", "failed", "cancelled-by-user", "cancelled"):
            sys.exit(0 if st == "finished" else 5)
        if time.time() > end:
            raise Fail("Timed out waiting for deployment %s (last status %s)." % (a.uuid, st))
        time.sleep(10)


def cmd_http_check(api, a):
    url = a.url if a.url.startswith("http") else "https://" + a.url
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=30) as r:
            code, hdr, body = r.status, r.headers, r.read(400)
    except urllib.error.HTTPError as e:
        code, hdr, body = e.code, e.headers, e.read(400)
    except urllib.error.URLError as e:
        raise Fail("App not reachable at %s: %s" % (url, e.reason))
    server, powered = hdr.get("server") or "", hdr.get("x-powered-by") or ""
    title = re.search(rb"<title>(.*?)</title>", body or b"", re.I | re.S)
    print("HTTP %s from %s  server=%s powered-by=%s title=%s" % (
        code, url, server or "-", powered or "-", title.group(1).decode("utf-8", "replace").strip() if title else "-"))
    if code == 404 and "caddy" in server.lower():
        print("PROBLEM: a static file server (Caddy) answered 404. The app was probably built as a "
              "static site; set the build and start commands (for example npm run build / npm start) "
              "and redeploy.")
        sys.exit(7)
    if "azure" in (body or b"").decode("utf-8", "replace").lower() or "azurewebsites" in server.lower():
        print("PROBLEM: this domain is answered by Microsoft Azure, not Coolify: its DNS points elsewhere.")
        sys.exit(8)
    sys.exit(0 if code < 400 else 6)


def cmd_dns_check(api, a):
    import socket
    host = re.sub(r"^https?://", "", a.domain).split("/")[0].split(":")[0]
    p = project(api)
    server_ip = a.ip
    if not server_ip:
        counts, top, tie = pick_server(api)
        srv = api.get("/servers/%s" % (a.server or top["uuid"]))
        server_ip = srv.get("ip")
        if server_ip in (None, "", "host.docker.internal", "localhost", "127.0.0.1"):
            server_ip = urllib.parse.urlparse(api.base).hostname
    try:
        ips = sorted(set(socket.gethostbyname_ex(host)[2]))
    except socket.gaierror:
        ips = []
    ok = server_ip in ips
    print("%s -> %s (server %s): %s" % (host, ", ".join(ips) or "no address", server_ip,
                                       "OK" if ok else "POINTS ELSEWHERE"))
    if not ok:
        print("Add DNS: A record %s -> %s. Until then use https://<name>.%s.sslip.io" % (host, server_ip, server_ip))
    sys.exit(0 if ok else 9)


def cmd_import_status(api, a):
    p = project(api)
    db = guard_db(api, p, a.db, a.prefix)
    out(api.get("/databases/%s/imports/%s" % (db["uuid"], a.activity)))


# ---------------------------------------------------------------- change commands

def cmd_ensure_env(api, a):
    p = project(api)
    names = [e.get("name") for e in environments(api, p)]
    if a.name in names:
        print('REUSE: environment "%s" already exists.' % a.name)
        return
    path = "/projects/%s/environments" % p["uuid"]
    if a.dry_run:
        return dry("POST", path, {"name": a.name})
    api.call("POST", path, body={"name": a.name})
    print('CREATED: environment "%s" in %s.' % (a.name, PROJECT_NAME))


def find_by_name(rows, kind_pred, name):
    for r in rows or []:
        if kind_pred(r["kind"]) and (r.get("name") or "").lower() == name.lower():
            return r
    return None


def normalize_repo(repo, source):
    m = re.match(r"^(?:https?://github\.com/|git@github\.com:)([^/]+)/(.+?)(?:\.git)?/?$", repo.strip())
    if not m:
        return repo.strip()
    owner, name = m.group(1), m.group(2)
    if source == "github-app":
        return "%s/%s" % (owner, name)
    return "git@github.com:%s/%s.git" % (owner, name)


def default_server(api, a):
    if not getattr(a, "server", None):
        counts, top, tie = pick_server(api)
        if tie:
            raise Fail("Several servers tie for most apps; pass --server.")
        a.server = top["uuid"]
        print("server: %s (most apps)" % top["name"])


def cmd_create_app(api, a):
    check_prefix(a.name, a.prefix)
    if not a.auto_deploy:
        a.auto_deploy = "on" if a.env == "staging" else "off"
    p = project(api)
    default_server(api, a)
    exists = env_name_ok(api, p, a.env, a.dry_run) is not False
    existing = exists and find_by_name(env_resources(api, p, a.env), lambda k: k == "application", a.name)
    if existing:
        print('REUSE: application "%s" already exists (%s).' % (a.name, existing["uuid"]))
        return
    bp = BUILD_PACKS.get(a.build_pack)
    if not bp:
        raise Fail("Unknown build pack %s" % a.build_pack)
    body = {"project_uuid": p["uuid"], "server_uuid": a.server, "environment_name": a.env,
            "name": a.name, "git_repository": normalize_repo(a.repo, a.source),
            "git_branch": a.branch, "build_pack": bp,
            "is_auto_deploy_enabled": a.auto_deploy == "on", "instant_deploy": False}
    if a.port:
        body["ports_exposes"] = str(a.port)
    if a.build_command:
        body["build_command"] = a.build_command
    if a.start_command:
        body["start_command"] = a.start_command
    if a.install_command:
        body["install_command"] = a.install_command
    if a.domains:
        # Coolify needs the scheme; plain names get https:// so SSL is set up
        body["domains"] = ",".join(d if re.match(r"^https?://", d) else "https://" + d
                                   for d in (x.strip() for x in a.domains.split(",")) if d)
    else:
        body["autogenerate_domain"] = True
    if a.source == "github-app" and a.source_uuid:
        g = [x for x in (api.get("/github-apps") or []) if x.get("uuid") == a.source_uuid]
        if g and g[0].get("is_public"):
            print('NOTE: "%s" is the public GitHub source; using the public-repo route.' % g[0].get("name"))
            a.source = "public"
    if a.source == "github-app" and not a.source_uuid:
        raise Fail("--source-uuid is required for --source github-app")
    if a.source == "public":
        # public repo: Coolify's public route, full https URL, no app uuid
        m = re.match(r"^(?:https?://github\.com/|git@github\.com:)?([^/]+)/(.+?)(?:\.git)?/?$", a.repo.strip())
        body["git_repository"] = ("https://github.com/%s/%s" % (m.group(1), m.group(2))) if m else a.repo
        path = "/applications/public"
    elif a.source == "github-app":
        body["github_app_uuid"] = a.source_uuid
        path = "/applications/private-github-app"
    elif a.source == "deploy-key":
        body["private_key_uuid"] = a.source_uuid
        body["is_auto_deploy_enabled"] = False  # Coolify has no auto deploy for this source
        path = "/applications/private-deploy-key"
    else:
        raise Fail("--source must be github-app, deploy-key or public")
    if a.dry_run:
        return dry("POST", path, body)
    res = api.call("POST", path, body=body)
    print('CREATED: application "%s" uuid=%s' % (a.name, (res or {}).get("uuid")))
    if res and res.get("domains"):
        print("domains: %s" % res.get("domains"))


def cmd_create_db(api, a):
    check_prefix(a.name, a.prefix)
    p = project(api)
    default_server(api, a)
    exists = env_name_ok(api, p, a.env, a.dry_run) is not False
    kinds = {"postgresql": "postgresql", "mysql": "mysql"}
    if a.engine not in kinds:
        raise Fail("--engine must be postgresql or mysql")
    existing = exists and find_by_name(env_resources(api, p, a.env), lambda k: k in ("postgresql", "mysql"), a.name)
    if existing:
        if existing["kind"] != a.engine:
            raise Fail('"%s" exists but is %s, not %s. Stopping.' % (a.name, existing["kind"], a.engine))
        print('REUSE: database "%s" already exists (%s).' % (a.name, existing["uuid"]))
        return
    body = {"server_uuid": a.server, "project_uuid": p["uuid"], "environment_name": a.env,
            "name": a.name, "instant_deploy": True}
    if a.image:
        body["image"] = a.image
    path = "/databases/%s" % a.engine
    if a.dry_run:
        return dry("POST", path, body)
    res = api.call("POST", path, body=body)
    print('CREATED: %s database "%s" uuid=%s' % (a.engine, a.name, (res or {}).get("uuid")))


def upsert_env(api, app_uuid, key, value, existing_keys, overwrite):
    if key in existing_keys:
        if not overwrite:
            return "skip (exists)"
        api.call("PATCH", "/applications/%s/envs" % app_uuid, body={"key": key, "value": value})
        return "updated"
    api.call("POST", "/applications/%s/envs" % app_uuid,
             body={"key": key, "value": value, "is_preview": False})
    return "created"


def cmd_link_db(api, a):
    p = project(api)
    app = guard_app(api, p, a.app, a.prefix, a.dry_run)
    db = guard_db(api, p, a.db, a.prefix, a.dry_run)
    if app is None or db is None:
        return dry("POST/PATCH", "/applications/<%s>/envs" % a.app, {"key": a.var, "value": "***"})
    if app.get("environment_id") != db.get("environment_id"):
        raise Fail("Refusing: app and database are in different environments.")
    if a.dry_run:
        return dry("POST/PATCH", "/applications/%s/envs" % app["uuid"], {"key": a.var, "value": "***"})
    url = db.get("internal_db_url")
    if not url:
        raise Fail("Database %s has no internal_db_url (token may need read:sensitive)." % a.db)
    keys = {r.get("key") for r in app_envs(api, app["uuid"])}
    r = upsert_env(api, app["uuid"], a.var, url, keys, overwrite=True)
    print("%s: %s on %s -> %s" % (r.upper(), a.var, app.get("name"), db.get("name")))


def cmd_set_envs(api, a):
    p = project(api)
    app = guard_app(api, p, a.app, a.prefix, a.dry_run)
    app_name = app.get("name") if app else a.app
    pairs = []
    if a.from_file:
        skipped, placeholders = [], []
        if not os.path.isfile(a.from_file):
            raise Fail("Variables file not found: %s" % a.from_file)
        for k, v in load_env_file(a.from_file).items():
            # database settings come from this environment's own Coolify database (link-db)
            if DB_KEY_RE.match(k):
                skipped.append(k)
                continue
            if PLACEHOLDER_RE.search(v):
                placeholders.append(k)
            if k == "NODE_ENV" and v.lower() == "development":
                print("NOTE: NODE_ENV=development in the file; using production on the server.")
                v = "production"
            pairs.append((k, v))
        if skipped:
            print("skipped (set from the new database instead): %s" % ", ".join(skipped))
        if placeholders:
            print("WARNING: placeholder values (replace them with real ones before deploying): %s"
                  % ", ".join(placeholders))
    names = [x.strip() for x in ",".join(a.names or []).split(",") if x.strip()]
    have = {k for k, _ in pairs}
    pairs += [(n, "") for n in names if n not in have]
    if a.dry_run:
        for k, _ in pairs:
            print("[dry-run] would set %s on %s (value hidden)" % (k, app_name))
        return
    keys = {r.get("key") for r in app_envs(api, app["uuid"])}
    for k, v in pairs:
        # empty placeholders never overwrite an existing value
        r = upsert_env(api, app["uuid"], k, v, keys, overwrite=bool(a.from_file and v))
        print("%-28s %s" % (k, r))


def cmd_auto_deploy(api, a):
    p = project(api)
    state = a.state or a.state_opt
    if state not in ("on", "off"):
        raise Fail("auto-deploy needs on or off (e.g. auto-deploy --app lms-staging on).")
    app = guard_app(api, p, a.app, a.prefix, a.dry_run)
    body = {"is_auto_deploy_enabled": state == "on"}
    if a.dry_run:
        return dry("PATCH", "/applications/%s" % (app["uuid"] if app else "<%s>" % a.app), body)
    api.call("PATCH", "/applications/%s" % app["uuid"], body=body)
    print("auto deploy %s" % state)


def cmd_backup_now(api, a):
    p = project(api)
    db = guard_db(api, p, a.db, a.prefix, a.dry_run)
    body = {"frequency": "0 3 * * *", "enabled": False, "backup_now": True}
    if a.dry_run:
        return dry("POST", "/databases/%s/backups" % (db["uuid"] if db else "<%s>" % a.db), body)
    a.db = db["uuid"]
    path = "/databases/%s/backups" % a.db
    res = api.call("POST", path, body=body)
    sched = (res or {}).get("uuid")
    print("Backup started for %s (schedule %s, disabled, one-off)." % (db.get("name"), sched))
    end = time.time() + a.timeout
    while sched and time.time() < end:
        time.sleep(10)
        ex = (api.get("/databases/%s/backups/%s/executions" % (a.db, sched), ok_404=True) or {})
        rows = ex.get("executions") or []
        if rows:
            last = rows[0]
            print("backup status: %s file=%s size=%s" % (last.get("status"), last.get("filename"), last.get("size")))
            if last.get("status") in ("success", "failed"):
                sys.exit(0 if last.get("status") == "success" else 5)
    raise Fail("No finished backup seen yet. Check Database > Backups in Coolify before restoring.")


def detect_format(path):
    with open(path, "rb") as fh:
        head = fh.read(512)
    low = path.lower()
    if head.startswith(b"PGDMP"):
        return "postgres-custom"
    if head[:2] == b"\x1f\x8b":
        return "gzip (" + ("sql" if ".sql" in low else "unknown") + ")"
    if len(head) > 262 and head[257:262] == b"ustar":
        return "tar"
    if low.endswith(".sql"):
        return "sql"
    return "unknown"


def cmd_file_check(api, a):
    if not os.path.isfile(a.file):
        raise Fail("File not found: %s" % a.file)
    size = os.path.getsize(a.file)
    if size == 0:
        raise Fail("File is empty: %s" % a.file)
    fmt = detect_format(a.file)
    ok = {"postgresql": ("postgres-custom", "tar", "sql", "gzip (sql)"),
          "mysql": ("sql", "gzip (sql)")}
    print("Found %s, %.1f MB, format %s" % (os.path.basename(a.file), size / 1e6, fmt))
    if fmt == "postgres-custom":
        with open(a.file, "rb") as fh:
            strings = re.findall(rb"[ -~]{2,}", fh.read(400))
        vers = [x.decode() for x in strings if re.match(rb"^\d{1,2}\.\d+", x)]
        if len(strings) > 1:
            print("dump of database: %s" % strings[1].decode())
        if vers:
            major = vers[0].split(".")[0]
            print("made by PostgreSQL %s -> use image postgres:%s-alpine (or newer)" % (vers[0], major))
    if a.engine and fmt not in ok.get(a.engine, ()):
        raise Fail("Format %s does not match engine %s. Stopping." % (fmt, a.engine))
    if size > MAX_IMPORT_SIZE:
        raise Fail("File is larger than the 10 GiB import limit.")


def multipart(fields, filename, content):
    boundary = "----coolify" + uuidlib.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, k, v)).encode())
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
                  "Content-Type: application/octet-stream\r\n\r\n" % (boundary, filename)).encode())
    parts.append(content)
    parts.append(("\r\n--%s--\r\n" % boundary).encode())
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def cmd_import_db(api, a):
    p = project(api)
    db = guard_db(api, p, a.db, a.prefix, a.dry_run)
    cmd_file_check(api, argparse.Namespace(file=a.file, engine=None))
    if db:
        a.db = db["uuid"]
    size = os.path.getsize(a.file)
    chunks = (size + CHUNK_SIZE - 1) // CHUNK_SIZE
    start = {"source": "upload", "upload_id": "<after upload>",
             "replace_existing": bool(a.replace_existing), "keep_owners": False}
    if a.dry_run:
        print("[dry-run] would upload %s in %s chunk(s) to /databases/%s/imports/uploads"
              % (os.path.basename(a.file), chunks, a.db))
        return dry("POST", "/databases/%s/imports" % a.db, start)
    upload_id, name, res = str(uuidlib.uuid4()), os.path.basename(a.file), None
    with open(a.file, "rb") as fh:
        for i in range(chunks):
            fields = {"upload_id": upload_id, "dzuuid": upload_id, "dzchunkindex": i,
                      "dztotalchunkcount": chunks, "dztotalfilesize": size,
                      "dzchunksize": CHUNK_SIZE, "dzchunkbyteoffset": i * CHUNK_SIZE}
            body, ctype = multipart(fields, name, fh.read(CHUNK_SIZE))
            res = api.call("POST", "/databases/%s/imports/uploads" % a.db, raw=body, content_type=ctype)
            print("uploaded %s/%s chunks (%d%%)" % (i + 1, chunks, 100 * (i + 1) // chunks))
    if not res or not res.get("filename"):
        raise Fail("Upload did not complete (server did not assemble the file).")
    start["upload_id"] = res.get("upload_id", upload_id)
    started = api.call("POST", "/databases/%s/imports" % a.db, body=start)
    act = (started or {}).get("id")
    print("Import queued into %s (activity %s)." % (db.get("name"), act))
    t0 = time.time()
    end = t0 + a.timeout
    last = None
    while act and time.time() < end:
        time.sleep(10)
        st = api.get("/databases/%s/imports/%s" % (a.db, act)) or {}
        if st.get("status") != last:
            last = st.get("status")
            print("import status: %s (%ds)" % (last, time.time() - t0))
        if st.get("status") in ("finished", "error", "killed", "cancelled", "closed"):
            if st.get("status") == "finished" and st.get("exit_code") in (0, None):
                print("IMPORT OK")
                return
            tail = (st.get("output") or "")[-800:]
            raise Fail("Import ended with %s (exit %s). Output tail:\n%s"
                       % (st.get("status"), st.get("exit_code"), tail))
    raise Fail("Import still running after timeout; check it in Coolify (activity %s)." % act)


def cmd_deploy(api, a):
    p = project(api)
    app = guard_app(api, p, a.app, a.prefix, a.dry_run)
    q = {"uuid": app["uuid"] if app else "<%s>" % a.app, "force": "false"}
    if a.dry_run:
        return dry("POST", "/deploy", None, q)
    res = api.call("POST", "/deploy", query=q)
    for d in (res or {}).get("deployments") or []:
        print("DEPLOYING %s deployment_uuid=%s" % (app.get("name"), d.get("deployment_uuid")))


# ---------------------------------------------------------------- CLI

def build_parser():
    ap = argparse.ArgumentParser(
        prog="coolify.py",
        description="Coolify helper for the coolify-deployer agent. Only project '%s' can "
                    "be changed; no delete/stop/restart commands exist." % PROJECT_NAME)
    ap.add_argument("--env-file", help="path to a .env with COOLIFY_URL / COOLIFY_TOKEN")
    sub = ap.add_subparsers(dest="cmd", metavar="command")

    def add(name, fn, help_, change=False, prefix=False):
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        if change:
            sp.add_argument("--dry-run", action="store_true", help="print the request, send nothing")
        if prefix:
            sp.add_argument("--prefix", required=True, help='app name prefix, e.g. "lms-"')
        return sp

    add("version", cmd_version, "show Coolify version (proves URL + token)")
    add("check", cmd_check, "version + project + picked server")
    add("project", cmd_project, "show the fixed project and its environments")
    add("pick-server", cmd_pick_server, "count apps per server and pick the busiest")
    add("list", cmd_list, "list apps/databases in the project").add_argument("--env")
    add("ports", cmd_ports, "most common app ports in the project")
    add("github-apps", cmd_github_apps, "list GitHub Apps (with --repo: which can access it)").add_argument("--repo")
    add("keys", cmd_keys, "list private keys (names/fingerprints only)")
    add("get", cmd_get, "read-only GET of any API path (output redacted)").add_argument("path")
    sp = add("env-status", cmd_env_status, "which app variables are filled/empty", prefix=True)
    sp.add_argument("--app", required=True)
    sp.add_argument("--require", help="comma list of names that must be filled")
    add("deployment", cmd_deployment, "show a deployment").add_argument("uuid")
    sp = add("wait-deploy", cmd_wait_deploy, "wait until a deployment finishes")
    sp.add_argument("uuid")
    sp.add_argument("--timeout", type=int, default=1800)
    add("http-check", cmd_http_check, "GET the app URL (no token sent); flags Caddy 404 / Azure DNS").add_argument("url")
    sp = add("dns-check", cmd_dns_check, "does a domain point to the Coolify server?")
    sp.add_argument("domain")
    sp.add_argument("--ip", help="server IP (default: the picked server, else the Coolify URL host)")
    sp.add_argument("--server")
    sp = add("file-check", cmd_file_check, "check a backup file (exists, size, format)")
    sp.add_argument("file")
    sp.add_argument("--engine", choices=["postgresql", "mysql"])
    sp = add("import-status", cmd_import_status, "status of a database import", prefix=True)
    sp.add_argument("--db", required=True)
    sp.add_argument("--activity", required=True)

    add("ensure-env", cmd_ensure_env, "create environment in the project if missing",
        change=True).add_argument("name")
    sp = add("create-app", cmd_create_app, "create app if missing", change=True, prefix=True)
    sp.add_argument("--name", "--app", dest="name", required=True, help="app name, e.g. lms-staging")
    for f in ("--env", "--repo", "--branch"):
        sp.add_argument(f, required=True)
    sp.add_argument("--source-uuid", default="", help="GitHub App or deploy key uuid (not for --source public)")
    sp.add_argument("--server", help="default: the server running the most apps")
    sp.add_argument("--source", default="github-app", choices=["github-app", "deploy-key", "public"],
                    help="public = public repo via Coolify's public route (no app uuid needed)")
    sp.add_argument("--build-pack", required=True, choices=sorted(BUILD_PACKS))
    sp.add_argument("--port")
    sp.add_argument("--build-command")
    sp.add_argument("--start-command")
    sp.add_argument("--install-command")
    sp.add_argument("--domains", default="")
    sp.add_argument("--auto-deploy", choices=["on", "off"], help="default: on for staging, off otherwise")
    sp = add("create-db", cmd_create_db, "create database if missing", change=True, prefix=True)
    sp.add_argument("--name", "--db", dest="name", required=True, help="database name, e.g. lms-db-staging")
    sp.add_argument("--env", required=True)
    sp.add_argument("--server", help="default: the server running the most apps")
    sp.add_argument("--engine", default="postgresql", choices=["postgresql", "mysql"])
    sp.add_argument("--image")
    sp = add("link-db", cmd_link_db, "set app's DB URL variable to its own DB", change=True, prefix=True)
    sp.add_argument("--app", required=True)
    sp.add_argument("--db", required=True)
    sp.add_argument("--var", default="DATABASE_URL")
    sp = add("set-envs", cmd_set_envs, "create variables (names, or values from a file)",
             change=True, prefix=True)
    sp.add_argument("--app", required=True)
    sp.add_argument("--names", nargs="+", help="names, comma or space separated")
    sp.add_argument("--from-file")
    sp = add("auto-deploy", cmd_auto_deploy, "turn auto deploy on/off", change=True, prefix=True)
    sp.add_argument("--app", required=True)
    sp.add_argument("state", nargs="?", choices=["on", "off"])
    sp.add_argument("--state", dest="state_opt", choices=["on", "off"])
    sp = add("backup-now", cmd_backup_now, "one-off backup of a database", change=True, prefix=True)
    sp.add_argument("--db", required=True)
    sp.add_argument("--timeout", type=int, default=900)
    sp = add("import-db", cmd_import_db, "upload a backup file and restore it", change=True, prefix=True)
    sp.add_argument("--db", required=True)
    sp.add_argument("--file", required=True)
    sp.add_argument("--replace-existing", action="store_true")
    sp.add_argument("--timeout", type=int, default=3600)
    sp = add("deploy", cmd_deploy, "start a deployment", change=True, prefix=True)
    sp.add_argument("--app", required=True)
    return ap


def main(argv=None):
    try:
        sys.stdout.reconfigure(line_buffering=True)  # live output through tee / pipes
    except AttributeError:
        pass
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 0
    try:
        if a.cmd in ("file-check", "http-check"):
            a.fn(None, a)
        else:
            a.fn(Api(*settings(a)), a)
    except Fail as e:
        print("ERROR: %s" % e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
