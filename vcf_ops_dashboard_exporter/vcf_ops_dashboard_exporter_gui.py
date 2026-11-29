#!/usr/bin/env python3
"""
vcf_ops_dashboard_exporter_gui.py - a browser GUI for vcf_ops_dashboard_exporter.py

Put this file in the same folder as vcf_ops_dashboard_exporter.py and run:

    python3 vcf_ops_dashboard_exporter_gui.py              # opens your browser
    python3 vcf_ops_dashboard_exporter_gui.py --port 8765  # fixed port
    python3 vcf_ops_dashboard_exporter_gui.py --no-browser

The GUI runs a small web server on 127.0.0.1 only (never on the network) and is
protected by a random per-launch token. Passwords are kept in memory for the
life of the process and are never written to disk. Standard library only.
"""

from __future__ import annotations

import argparse
import io
import json
import secrets
import sys
import threading
import time
import traceback
import webbrowser
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import vcf_ops_dashboard_exporter as core
except ImportError:
    sys.exit("vcf_ops_dashboard_exporter_gui.py must sit in the same folder as vcf_ops_dashboard_exporter.py")


# --------------------------------------------------------------------------- #
#  Activity log: everything the core script logs or prints ends up here
# --------------------------------------------------------------------------- #
class LogBuffer:
    def __init__(self):
        self.lines: list[str] = []
        self.lock = threading.Lock()
        self._partial = ""

    def add(self, text: str):
        with self.lock:
            for line in str(text).splitlines() or [""]:
                self.lines.append(line)

    def write(self, s: str):            # file-like, for redirect_stdout
        self._partial += s
        while "\n" in self._partial:
            line, self._partial = self._partial.split("\n", 1)
            self.add(line)
        return len(s)

    def flush(self):
        if self._partial:
            self.add(self._partial)
            self._partial = ""

    def since(self, n: int):
        with self.lock:
            return self.lines[n:], len(self.lines)


LOG = LogBuffer()
core.log = lambda msg: LOG.add(msg)    # route the core script's log() calls


# --------------------------------------------------------------------------- #
#  Session state (single user, single process)
# --------------------------------------------------------------------------- #
class State:
    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.conns: dict[str, dict | None] = {"source": None, "target": None}
        self.raw_zip: bytes | None = None
        self.idx = None
        self.origin = ""
        self.reset_resolution()
        self.job = {"name": None, "running": False, "error": None, "result": None,
                    "started": 0.0, "finished": 0.0}
        self.lock = threading.Lock()

    def reset_resolution(self):
        self.roots = []
        self.res = None
        self.info = {}
        self.bdir = None
        self.import_zip = None
        self.warnings = []
        self.only_keys = None
        self.report_path = None


S: State  # set in main()


def counts_of(idx) -> dict:
    return {"dashboard": len(idx.dashboards), "view": len(idx.views),
            "supermetric": len(idx.supermetrics), "customgroup": len(idx.customgroups),
            "customprofile": len(idx.customprofiles), "configfile": len(idx.configfiles)}


def fresh_client(role: str) -> "core.OpsClient":
    """A newly authenticated client, so long-idle sessions never hit an expired token."""
    c = S.conns.get(role)
    if not c:
        raise ValueError(f"Connect to the {role} instance first.")
    client = core.OpsClient(c["host"], insecure=c["insecure"])
    client.login(c["user"], c["password"], c["authSource"] or None)
    return client


# --------------------------------------------------------------------------- #
#  Background jobs (one at a time)
# --------------------------------------------------------------------------- #
def start_job(name: str, fn):
    with S.lock:
        if S.job["running"]:
            raise RuntimeError(f"'{S.job['name']}' is still running.")
        S.job = {"name": name, "running": True, "error": None, "result": None,
                 "started": time.time(), "finished": 0.0}

    def run():
        result, error = None, None
        try:
            with redirect_stdout(LOG):
                result = fn()
        except SystemExit as e:              # core script reports problems this way
            error = str(e)
        except Exception as e:               # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
            LOG.add(traceback.format_exc())
        finally:
            LOG.flush()
        if error:
            LOG.add(f"ERROR: {error}")
        with S.lock:
            S.job.update(running=False, error=error, result=result, finished=time.time())

    threading.Thread(target=run, daemon=True).start()


def load_zip(raw: bytes, origin: str) -> dict:
    if not raw.startswith(b"PK"):
        raise ValueError("That file is not a ZIP archive.")
    S.raw_zip = raw
    S.idx = core.index_export(core.flatten_zip(raw))
    S.origin = origin
    S.reset_resolution()
    c = counts_of(S.idx)
    LOG.add(f"Indexed {origin}: " + ", ".join(f"{v} {k}" for k, v in c.items()))
    return {"counts": c, "origin": origin}


def job_export(scope: str, types: list[str]):
    client = fresh_client("source")
    try:
        raw = client.export_content(types, scope, None)
    finally:
        client.logout()
    return load_zip(raw, f"export from {S.conns['source']['host']}")


def build_graph() -> dict:
    res, idx = S.res, S.idx
    nodes, edges, seen = [], [], set()
    for key, o in res.selected.items():
        in_bundle = not o.source.startswith("api:")
        ident = (PurePosixPath(o.source.split("!/")[-1]).as_posix()
                 if o.kind == "configfile" else o.id)
        nodes.append({"key": f"{o.kind}|{o.id}", "kind": o.kind, "id": ident,
                      "name": o.name, "inBundle": in_bundle,
                      "addedFromApi": o.source.startswith(core.API_ADDED),
                      "root": any(r.key() == key for r in S.roots),
                      "usedBy": sorted(res.used_by.get(key, [])),
                      "source": ("found through the API and added to the bundle"
                                 if o.source.startswith(core.API_ADDED) else
                                 o.source if in_bundle else "fetched through the API")})
        for t, _ref in core.find_refs(o, idx):
            if t is None or t.key() not in res.selected or t.key() == key:
                continue
            e = (f"{o.kind}|{o.id}", f"{t.kind}|{t.id}")
            if e not in seen:
                seen.add(e)
                edges.append(list(e))
    unresolved = [{"id": u, "referencedBy": sorted(refs),
                   "note": S.info.get(u, "not looked up")}
                  for u, refs in sorted(res.unresolved.items())]
    counts = {k: 0 for k in ("dashboard", "view", "supermetric", "customgroup",
                             "customprofile", "configfile")}
    for n in nodes:
        counts[n["kind"]] += 1
    return {"nodes": nodes, "edges": edges, "unresolved": unresolved,
            "warnings": S.warnings, "counts": counts,
            "bundleDir": str(S.bdir.resolve()) if S.bdir else ""}


def job_resolve(ids: list[str], follow: bool, live: bool):
    if S.idx is None:
        raise ValueError("Export or open a ZIP first.")
    roots = [S.idx.dashboards[i] for i in ids if i in S.idx.dashboards]
    if not roots:
        raise ValueError("Choose at least one dashboard.")
    S.reset_resolution()
    S.roots = roots
    LOG.add("Tracing dependencies for: " + ", ".join(r.name for r in roots))
    S.res = core.resolve(roots, S.idx, follow_dashboards=follow)
    client = None
    if live and S.conns.get("source"):
        client = fresh_client("source")
    try:
        S.info = core.enrich_unresolved(client, S.res, S.idx)
    finally:
        if client:
            client.logout()
    S.bdir, S.import_zip, S.warnings = core.build_bundle(
        S.out_dir, roots, S.res, S.idx, S.info, S.raw_zip)
    S.only_keys = {k for k, o in S.res.selected.items() if not o.source.startswith("api:")}
    LOG.add(f"Bundle written to {S.bdir.resolve()}")
    return build_graph()


def job_import(opts: dict):
    if S.import_zip is None:
        raise ValueError("Trace a dashboard's dependencies first.")
    t = fresh_client("target")
    host = S.conns["target"]["host"]
    args = SimpleNamespace(
        out=str(S.out_dir), dry_run=bool(opts.get("dryRun")), debug_policies=False,
        settings_type=None, skip_import=not opts.get("importContent", True),
        policy=list(opts.get("policies") or []), import_to=host, import_zip=None,
        reimport_policies_for_supermetrics=bool(opts.get("enableSuperMetrics")),
        profile_object_types=",".join(opts.get("profileKinds") or []) or
        core.DEFAULT_PROFILE_KINDS)
    groups = core.describe_bundle(S.import_zip, S.only_keys)
    states, content_result, ok = [], [], True
    try:
        if not args.skip_import and not args.dry_run:
            st = t.import_content(S.import_zip, force=bool(opts.get("overwrite", True)),
                                  enc_password=None)
            summaries = st.get("operationSummaries") or []
            errors = st.get("errorMessages") or []
            for x in summaries:
                content_result.append({"type": x.get("contentType", "?"),
                                       "state": x.get("state")})
                states.append(f"{x.get('contentType', '?'):18} {x.get('state')}")
            if not summaries:
                content_result.append({"type": "overall", "state": st.get("state", "unknown")})
            for e in errors:
                content_result.append({"type": "error", "state": str(e)})
            if errors or any((x.get("state") or "").upper() != "FINISHED" for x in summaries):
                ok = False
        policy_rows, policy_ok = [], True
        want_prof, want_sm = bool(opts.get("enableProfiles")), bool(opts.get("enableSuperMetrics"))
        if ok and (want_prof or want_sm):
            items = core.collect_enable_items(S.import_zip, S.only_keys)
            if not want_prof:
                items = [i for i in items if i.kind != "customprofile"]
            rc = core.enable_in_policies(t, args, items)
            policy_ok = rc == 0
            policy_rows = [{"policy": p, "change": w, "outcome": o}
                           for p, w, o in getattr(args, "_policy_report", []) or []]
        status = ("preview only" if args.dry_run else
                  "policy changes only" if args.skip_import else
                  "imported" if ok else "FAILED")
        if not policy_ok:
            status += " - some policy changes need attention"
        if not args.dry_run:
            S.report_path = core.write_import_report(args, groups, status, states)
    finally:
        t.logout()
    return {"ok": ok and policy_ok, "status": status, "content": content_result,
            "policies": policy_rows, "dryRun": args.dry_run,
            "report": bool(S.report_path) and not args.dry_run}


# --------------------------------------------------------------------------- #
#  HTTP layer
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "vcfops-gui"
    token = ""

    def log_message(self, *a):          # keep the terminal quiet
        pass

    # ---- helpers ----
    def _send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _err(self, code, msg):
        self._send(code, {"error": msg})

    def _host_ok(self) -> bool:          # blocks DNS-rebinding
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        return host in ("127.0.0.1", "localhost", "::1")

    def _auth_ok(self, q) -> bool:
        tok = self.headers.get("X-Token") or (q.get("token") or [""])[0]
        return secrets.compare_digest(tok, self.token)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _json(self) -> dict:
        try:
            return json.loads(self._body() or b"{}")
        except json.JSONDecodeError:
            return {}

    # ---- routing ----
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not self._host_ok():
            return self._err(403, "Bad host")
        if u.path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        if u.path in ("/", "/index.html"):
            if not self._auth_ok(q):
                return self._send(403, b"Open the link printed in the terminal.",
                                  "text/plain; charset=utf-8")
            page = PAGE.replace("__TOKEN__", self.token).encode()
            return self._send(200, page, "text/html; charset=utf-8",
                              {"Content-Security-Policy":
                               "default-src 'self'; style-src 'unsafe-inline'; "
                               "script-src 'unsafe-inline'; img-src 'self' data:"})
        if not self._auth_ok(q):
            return self._err(403, "Missing or wrong token")
        try:
            if u.path == "/api/state":
                return self._send(200, {
                    "conns": {r: ({"host": c["host"], "user": c["user"]} if c else None)
                              for r, c in S.conns.items()},
                    "loaded": S.idx is not None, "origin": S.origin,
                    "counts": counts_of(S.idx) if S.idx else None,
                    "outDir": str(S.out_dir.resolve())})
            if u.path == "/api/log":
                lines, total = LOG.since(int((q.get("since") or ["0"])[0]))
                return self._send(200, {"lines": lines, "next": total})
            if u.path == "/api/job":
                with S.lock:
                    return self._send(200, dict(S.job))
            if u.path == "/api/dashboards":
                if S.idx is None:
                    return self._send(200, {"dashboards": []})
                ds = [{"id": d.id, "name": d.name,
                       "widgets": len((d.payload or {}).get("widgets") or [])}
                      for d in S.idx.dashboards.values()]
                ds.sort(key=lambda d: d["name"].lower())
                return self._send(200, {"dashboards": ds})
            if u.path == "/api/graph":
                return self._send(200, build_graph() if S.res else {})
            if u.path == "/api/policies":
                t = fresh_client("target")
                try:
                    pols = core.PolicyEnabler(t, Path("."), [], True).active_policies([])
                finally:
                    t.logout()
                return self._send(200, {"policies": pols})
            if u.path == "/api/download":
                return self._download((q.get("file") or [""])[0])
        except SystemExit as e:
            return self._err(400, str(e))
        except (ValueError, core.ApiError) as e:
            return self._err(400, str(e))
        return self._err(404, "Not found")

    def _download(self, which):
        paths = {"bundle": S.bdir and S.bdir / "import-bundle.zip",
                 "manifest": S.bdir and S.bdir / "manifest.json",
                 "full": S.bdir and S.bdir / "full-export.zip",
                 "report": S.report_path}
        p = paths.get(which)
        if not p or not Path(p).exists():
            return self._err(404, "Nothing to download yet")
        p = Path(p)
        ctype = "application/json" if p.suffix == ".json" else \
            "text/plain; charset=utf-8" if p.suffix == ".txt" else "application/zip"
        self._send(200, p.read_bytes(), ctype,
                   {"Content-Disposition": f'attachment; filename="{p.name}"'})

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not self._host_ok():
            return self._err(403, "Bad host")
        if not self._auth_ok(q):
            return self._err(403, "Missing or wrong token")
        try:
            if u.path == "/api/connect":
                b = self._json()
                role = b.get("role")
                if role not in ("source", "target"):
                    return self._err(400, "role must be source or target")
                host = (b.get("host") or "").strip()
                if not host or not b.get("user") or not b.get("password"):
                    return self._err(400, "Enter a host, username and password.")
                c = {"host": host, "user": b["user"].strip(), "password": b["password"],
                     "authSource": (b.get("authSource") or "").strip(),
                     "insecure": bool(b.get("insecure"))}
                client = core.OpsClient(host, insecure=c["insecure"])
                try:
                    client.login(c["user"], c["password"], c["authSource"] or None)
                finally:
                    client.logout()
                S.conns[role] = c
                LOG.add(f"Connected to {role} {host} as {c['user']}")
                return self._send(200, {"ok": True})
            if u.path == "/api/disconnect":
                role = self._json().get("role")
                if role in S.conns:
                    S.conns[role] = None
                return self._send(200, {"ok": True})
            if u.path == "/api/export":
                b = self._json()
                scope = "ALL" if b.get("scope") == "ALL" else "CUSTOM"
                types = b.get("contentTypes") or core.DEFAULT_CONTENT_TYPES
                start_job("export", lambda: job_export(scope, types))
                return self._send(202, {"ok": True})
            if u.path == "/api/load-zip":
                raw = self._body()
                name = (q.get("name") or ["uploaded ZIP"])[0]
                return self._send(200, load_zip(raw, name))
            if u.path == "/api/resolve":
                b = self._json()
                start_job("trace", lambda: job_resolve(
                    list(b.get("dashboards") or []), bool(b.get("follow", True)),
                    bool(b.get("live", True))))
                return self._send(202, {"ok": True})
            if u.path == "/api/import":
                b = self._json()
                start_job("import", lambda: job_import(b))
                return self._send(202, {"ok": True})
        except SystemExit as e:
            return self._err(400, str(e))
        except (ValueError, RuntimeError, core.ApiError) as e:
            return self._err(409 if isinstance(e, RuntimeError) else 400, str(e))
        return self._err(404, "Not found")


def main(argv=None):
    global S
    ap = argparse.ArgumentParser(description="Browser GUI for vcf_ops_dashboard_exporter.py")
    ap.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: random)")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser")
    ap.add_argument("-o", "--out", default="./vcfops-export", help="output directory")
    args = ap.parse_args(argv)

    S = State(Path(args.out))
    Handler.token = secrets.token_urlsafe(24)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{srv.server_port}/?token={Handler.token}"
    print(f"Dashboard Mover for VCF Operations is running at:\n  {url}\n"
          "Keep this window open while you use it. Press Ctrl+C to stop.", flush=True)
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dashboard Mover · VCF Operations</title>
<style>
:root{
  color-scheme:dark;
  --bg:#0C1020; --panel:rgba(22,28,48,.72); --panel-solid:#161C30; --panel-2:#1C2340;
  --field:#0F1426; --ink:#E8EBF5; --muted:#8F98B2; --faint:#5F6884;
  --line:rgba(255,255,255,.08); --line-2:rgba(255,255,255,.16);
  --rail:#090D1A; --rail-ink:#E8EBF5; --rail-muted:#7C86A2;
  --a1:#8B7CFF; --a2:#22D3EE; --grad:linear-gradient(120deg,var(--a1),var(--a2));
  --ok:#34D399; --warn:#FBBF24; --bad:#F87171;
  --c-dashboard:#60A5FA; --c-view:#34D399; --c-supermetric:#FBBF24;
  --c-customprofile:#C084FC; --c-customgroup:#F87171; --c-configfile:#94A3B8;
  --font:"Avenir Next","Avenir","Segoe UI","Helvetica Neue",Arial,sans-serif;
  --mono:"SF Mono",Menlo,Consolas,"Liberation Mono",monospace;
  --r-s:6px; --r-m:12px;
}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;font-family:var(--font);font-size:15px;line-height:1.5;color:var(--ink);
  background:
    radial-gradient(900px 520px at 12% -8%,rgba(139,124,255,.20),transparent 60%),
    radial-gradient(800px 600px at 105% 10%,rgba(34,211,238,.12),transparent 60%),
    radial-gradient(700px 500px at 60% 120%,rgba(139,124,255,.10),transparent 60%),
    var(--bg);
  background-attachment:fixed;-webkit-font-smoothing:antialiased}
button,input,select{font:inherit;color:inherit}
:focus-visible{outline:2px solid var(--a2);outline-offset:2px}
::selection{background:rgba(139,124,255,.45)}
.app{display:grid;grid-template-columns:256px 1fr;min-height:100vh}

/* ---------- rail ---------- */
.rail{background:rgba(9,13,26,.86);border-right:1px solid var(--line);color:var(--rail-ink);
  padding:28px 18px;display:flex;flex-direction:column;gap:30px;position:sticky;top:0;height:100vh;
  backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px)}
.brand h1{font-size:22px;line-height:1.15;font-weight:600;margin:0;letter-spacing:-.01em;
  background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent}
.brand p{margin:4px 0 0;color:var(--rail-muted);font-size:13px}
.steps{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:4px}
.steps button{width:100%;display:grid;grid-template-columns:28px 1fr;align-items:center;
  gap:11px;background:none;border:1px solid transparent;border-radius:var(--r-s);padding:9px 10px;
  text-align:left;color:var(--rail-muted);cursor:pointer}
.steps button:hover:not(:disabled){background:rgba(255,255,255,.04);color:var(--rail-ink)}
.steps button:disabled{cursor:not-allowed;opacity:.4}
.steps .num{width:26px;height:26px;border-radius:50%;border:1.5px solid currentColor;
  display:grid;place-items:center;font-size:12.5px;font-weight:600}
.steps .on{color:var(--rail-ink);background:rgba(139,124,255,.10);border-color:rgba(139,124,255,.28)}
.steps .on .num{background:var(--grad);color:#0B0F1E;border-color:transparent;
  box-shadow:0 0 14px rgba(139,124,255,.55)}
.steps .done .num{border-color:var(--ok);color:var(--ok)}
.steps .label{font-size:14.5px;font-weight:500}
.rail .foot{margin-top:auto;font-size:12.5px;color:var(--rail-muted);word-break:break-all}
.rail .foot strong{display:block;color:var(--rail-ink);font-weight:500;margin-bottom:2px}

/* ---------- top bar ---------- */
main{display:flex;flex-direction:column;min-width:0}
.top{display:flex;align-items:center;gap:14px;padding:14px 36px;border-bottom:1px solid var(--line);
  background:rgba(12,16,32,.6);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);
  flex-wrap:wrap;position:sticky;top:0;z-index:5}
.pill{display:flex;align-items:center;gap:8px;font-size:13.5px;color:var(--muted)}
.pill b{color:var(--ink);font-weight:600}
.light{width:9px;height:9px;border-radius:50%;background:#3A425C}
.light.on{background:var(--ok);box-shadow:0 0 0 3px rgba(52,211,153,.15),0 0 12px rgba(52,211,153,.7)}
.wire{flex:0 0 46px;height:2px;background:repeating-linear-gradient(90deg,var(--line-2) 0 6px,transparent 6px 10px)}
.wire.live{background:var(--grad);box-shadow:0 0 10px rgba(34,211,238,.5)}
.top .spacer{flex:1}
.spin{width:14px;height:14px;border-radius:50%;border:2px solid var(--line-2);border-top-color:var(--a2);
  animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}

/* ---------- content ---------- */
.content{padding:34px 36px 140px;max-width:1240px;width:100%}
.content h2{font-size:30px;line-height:1.2;font-weight:600;margin:0 0 6px;letter-spacing:-.02em}
.lede{color:var(--muted);margin:0 0 26px;max-width:66ch}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:20px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-m);padding:22px;
  backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.04)}
.panel.narrow{max-width:560px}
.panel h3{font-size:17px;font-weight:600;margin:0 0 2px}
.panel .sub{color:var(--muted);font-size:13.5px;margin:0 0 16px}
.field{display:flex;flex-direction:column;gap:5px;margin-bottom:12px}
.field label{font-size:13px;font-weight:500;color:var(--muted)}
.field input[type=text],.field input[type=password],input.search{
  border:1px solid var(--line-2);background:var(--field);border-radius:var(--r-s);padding:9px 11px;width:100%;
  transition:border-color .15s,box-shadow .15s}
.field input::placeholder,input.search::placeholder{color:var(--faint)}
.field input:focus,input.search:focus{border-color:var(--a2);outline:none;box-shadow:0 0 0 3px rgba(34,211,238,.18)}
.pw{position:relative}
.pw input{padding-right:46px !important}
.pw button{position:absolute;right:4px;top:50%;transform:translateY(-50%);width:36px;height:30px;
  display:grid;place-items:center;background:none;border:0;border-radius:var(--r-s);color:var(--muted);cursor:pointer}
.pw button:hover{color:var(--ink);background:rgba(255,255,255,.06)}
.pw button[aria-pressed=true]{color:var(--a2)}
.pw svg{width:19px;height:19px}
.check{display:flex;gap:9px;align-items:flex-start;font-size:14px;margin:8px 0;cursor:pointer}
.check input{margin-top:3px;accent-color:var(--a1)}
.check small{display:block;color:var(--muted);font-size:12.5px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.btn{border:0;background:var(--grad);color:#0A0E1C;border-radius:var(--r-s);
  padding:9px 18px;font-weight:600;cursor:pointer;box-shadow:0 4px 20px -6px rgba(139,124,255,.7);
  text-decoration:none;display:inline-block}
.btn:hover:not(:disabled){filter:brightness(1.08);box-shadow:0 6px 26px -6px rgba(34,211,238,.75)}
.btn.ghost{background:transparent;color:var(--ink);border:1px solid var(--line-2);box-shadow:none;font-weight:500}
.btn.ghost:hover:not(:disabled){border-color:var(--a2);filter:none;box-shadow:0 0 0 3px rgba(34,211,238,.12)}
.btn:disabled{opacity:.4;cursor:not-allowed;box-shadow:none}
.status{font-size:13.5px;color:var(--muted)}
.status.ok{color:var(--ok)} .status.bad{color:var(--bad)}
.err{background:rgba(248,113,113,.10);border:1px solid rgba(248,113,113,.35);color:#FCA5A5;border-radius:var(--r-s);
  padding:10px 12px;font-size:14px;margin:12px 0;white-space:pre-wrap}
.note{background:rgba(255,255,255,.03);border:1px solid var(--line);border-radius:var(--r-s);padding:11px 13px;font-size:13.5px;color:var(--muted)}
.mono{font-family:var(--mono);font-size:12.5px}
.linkbtn{background:none;border:0;padding:0;color:var(--a2);text-decoration:underline;
  text-underline-offset:3px;cursor:pointer}

/* ---------- export progress chips ---------- */
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}
.chip{font-size:12.5px;border:1px solid var(--line-2);border-radius:999px;padding:2px 10px;color:var(--muted)}
.chip.FINISHED{border-color:rgba(52,211,153,.5);color:var(--ok)}
.chip.RUNNING{border-color:var(--a2);color:var(--a2);box-shadow:0 0 10px rgba(34,211,238,.3)}
.chip.FAILED{border-color:var(--bad);color:var(--bad)}

/* ---------- dashboard list ---------- */
.dlist{border:1px solid var(--line);border-radius:var(--r-m);background:rgba(10,14,28,.55);max-height:420px;overflow:auto;margin-top:10px}
.ditem{display:grid;grid-template-columns:22px 1fr auto;gap:10px;align-items:center;padding:10px 14px;
  border-bottom:1px solid var(--line);cursor:pointer}
.ditem:last-child{border-bottom:0}
.ditem:hover{background:rgba(255,255,255,.035)}
.ditem.sel{background:linear-gradient(90deg,rgba(139,124,255,.16),rgba(34,211,238,.06));box-shadow:inset 3px 0 0 var(--a1)}
.ditem input{accent-color:var(--a1)}
.ditem .meta{font-size:12.5px;color:var(--muted)}
.empty{padding:28px;color:var(--muted)}
.summary{font-size:14.5px;margin:0}
.summary b{font-weight:600}

/* ---------- patch bay ---------- */
.baywrap{background:
  radial-gradient(circle at 1px 1px,rgba(255,255,255,.07) 1px,transparent 1.5px) 0 0/18px 18px,
  rgba(8,11,22,.7);
  border:1px solid var(--line);border-radius:var(--r-m);overflow-x:auto;
  box-shadow:inset 0 0 60px rgba(139,124,255,.06)}
.bay{position:relative;display:grid;grid-template-columns:repeat(4,minmax(190px,1fr));gap:64px;
  padding:22px 26px 26px;min-width:940px}
.bay svg{position:absolute;inset:0;pointer-events:none;overflow:visible}
.col h4{font-size:13px;font-weight:600;color:var(--muted);margin:0 0 10px;display:flex;justify-content:space-between}
.col .stack{display:flex;flex-direction:column;gap:10px}
.node{position:relative;z-index:1;text-align:left;background:#121831;border:1px solid var(--line-2);
  border-left:4px solid var(--k);border-radius:var(--r-s);padding:8px 10px 8px 11px;cursor:pointer;width:100%;
  transition:box-shadow .15s,border-color .15s}
.node:hover,.node:focus-visible{box-shadow:0 0 0 1px var(--k),0 0 22px -4px var(--k)}
.node .nm{font-size:13.5px;font-weight:500;line-height:1.3;display:-webkit-box;-webkit-line-clamp:2;
  -webkit-box-orient:vertical;overflow:hidden}
.node .id{font-family:var(--mono);font-size:11px;color:var(--faint);margin-top:2px}
.node.root{box-shadow:0 0 0 1px var(--k),0 0 18px -6px var(--k)}
.node.api{border-style:dashed;border-left-style:solid;background:#1E1A16}
.node .tag{font-size:11.5px;color:var(--warn);margin-top:3px}
.node .tag.added{color:var(--a2)}
.node.picked{outline:2px solid var(--a2);outline-offset:2px}
.bay.focus .node{opacity:.28}
.bay.focus .node.lit{opacity:1}
.cable{fill:none;stroke-width:2.4;stroke-linecap:round;opacity:.95}
.plug{stroke:#0C1020;stroke-width:1.5}
.cable.far,.plug.far{opacity:.28}
.bay.focus .cable,.bay.focus .plug{opacity:.08}
.bay.focus .cable.lit,.bay.focus .plug.lit{opacity:1}
.bay.focus .cable.lit{stroke-width:3.2}
.colempty{font-size:13px;color:var(--faint);padding:8px 2px}
@media (prefers-reduced-motion:no-preference){
  .bay.draw .cable{stroke-dasharray:var(--len);stroke-dashoffset:var(--len);
    animation:draw .9s cubic-bezier(.3,.6,.2,1) forwards;animation-delay:var(--d)}
  .bay.draw .plug{opacity:0;animation:pop .2s ease forwards;animation-delay:calc(var(--d) + .75s)}
}
@keyframes draw{to{stroke-dashoffset:0}}
@keyframes pop{to{opacity:1}}

.reviewgrid{display:grid;grid-template-columns:1fr 300px;gap:20px;margin-top:20px}
.detail dl{margin:0;display:grid;grid-template-columns:auto 1fr;gap:6px 12px;font-size:13.5px}
.detail dt{color:var(--muted)}
.detail dd{margin:0;word-break:break-word}
.detail ul{margin:4px 0 0;padding-left:18px}
table.t{width:100%;border-collapse:collapse;font-size:13.5px}
.t th{text-align:left;font-weight:600;color:var(--muted);font-size:12.5px;padding:6px 8px;border-bottom:1px solid var(--line-2)}
.t td{padding:9px 8px;border-bottom:1px solid var(--line);vertical-align:top}
.t tr:last-child td{border-bottom:0}
.panel h3.bad{color:var(--bad)}
.panel .sub.bad{color:#FCA5A5}
.panel.problem{border-color:rgba(248,113,113,.4);box-shadow:0 0 30px -14px rgba(248,113,113,.6)}
.outcome.ok{color:var(--ok)} .outcome.bad{color:var(--bad)} .outcome.info{color:var(--a2)}
.kindbar{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:18px}
.kindbar div{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-s);
  padding:8px 13px;display:flex;gap:10px;align-items:baseline;position:relative;overflow:hidden}
.kindbar div::before{content:"";position:absolute;left:0;right:0;top:0;height:2px;background:var(--k);
  box-shadow:0 0 12px var(--k)}
.kindbar b{font-size:20px;font-weight:600}
.kindbar span{font-size:13px;color:var(--muted)}

/* ---------- import ---------- */
.confirm{border:1px solid rgba(34,211,238,.45);background:rgba(34,211,238,.06);border-radius:var(--r-m);
  padding:16px 18px;margin-top:16px;box-shadow:0 0 30px -10px rgba(34,211,238,.5)}
.confirm p{margin:0 0 12px}
.plist{display:flex;flex-direction:column;gap:2px;margin:6px 0 4px}
.part{border-top:1px solid var(--line);padding:16px 0 4px;margin-top:14px}
.part:first-of-type{border-top:0;margin-top:4px;padding-top:6px}
.part h4{font-size:14.5px;font-weight:600;margin:0 0 4px;display:flex;align-items:baseline;gap:10px}
.part h4 .count{font-size:12.5px;font-weight:500;color:var(--muted)}
.check.off{opacity:.5;cursor:not-allowed}
.indent{padding-left:28px}

/* ---------- progress dock ---------- */
.drawer{position:fixed;left:256px;right:0;bottom:0;background:rgba(7,10,20,.95);color:var(--rail-ink);
  border-top:1px solid var(--line-2);z-index:10;backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px)}
.drawer.busy{border-top-color:transparent;box-shadow:0 -10px 40px -18px rgba(34,211,238,.55)}
.pbar{height:4px;background:rgba(255,255,255,.06);position:relative;overflow:hidden}
.pbar i{position:absolute;left:0;top:0;bottom:0;width:0;background:var(--grad);
  box-shadow:0 0 14px rgba(34,211,238,.8);transition:width .5s ease}
.pbar.indet i{width:32%;animation:slide 1.4s ease-in-out infinite}
@keyframes slide{0%{left:-32%}100%{left:100%}}
@media (prefers-reduced-motion:reduce){.pbar.indet i{animation:none;left:0;width:100%;opacity:.6}}
.dock{display:grid;grid-template-columns:auto 1fr auto;align-items:center;gap:18px;padding:12px 22px}
.dock .state{display:flex;align-items:center;gap:12px;min-width:0}
.dock .state .spin{width:20px;height:20px;border-width:2.5px}
.dock .idle{width:10px;height:10px;border-radius:50%;background:var(--ok);box-shadow:0 0 10px rgba(52,211,153,.6)}
.dock .idle.dot-bad{background:var(--bad);box-shadow:0 0 10px rgba(248,113,113,.6)}
.dock .title{font-size:16px;font-weight:600;white-space:nowrap}
.dock .title.bad{color:var(--bad)}
.dock .elapsed{font-family:var(--mono);font-size:13px;color:var(--a2);min-width:3.5em}
.dock .pct{font-size:13px;color:var(--muted);white-space:nowrap}
.dock .last{font-family:var(--mono);font-size:13px;color:#C7CEE0;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;min-width:0}
.dock .toggle{background:none;border:1px solid var(--line-2);border-radius:var(--r-s);color:var(--rail-ink);
  cursor:pointer;font-weight:500;padding:6px 12px;font-size:13.5px;white-space:nowrap}
.dock .toggle:hover{border-color:var(--a2)}
.dchips{display:flex;flex-wrap:wrap;gap:6px;padding:0 22px 12px}
.dchips:empty{display:none}
.dchips .chip{font-size:12.5px}
.drawer pre{margin:0;padding:10px 22px 16px;max-height:280px;overflow:auto;font-family:var(--mono);
  font-size:12.5px;line-height:1.6;color:#C7CEE0;white-space:pre-wrap;word-break:break-word;
  border-top:1px solid var(--line)}
.drawer pre .e{color:#FCA5A5}
.drawer.closed pre{display:none}
.content{padding-bottom:170px}
body.logopen .content{padding-bottom:440px}

@media (max-width:900px){
  .app{grid-template-columns:1fr}
  .rail{position:static;height:auto;flex-direction:row;flex-wrap:wrap;align-items:center;padding:16px 18px;border-right:0;border-bottom:1px solid var(--line)}
  .steps{flex-direction:row;flex-wrap:wrap}
  .steps button{grid-template-columns:26px auto}
  .rail .foot{display:none}
  .grid2,.reviewgrid{grid-template-columns:1fr}
  .content,.top{padding-left:18px;padding-right:18px}
  .drawer{left:0}
  .dock{grid-template-columns:1fr auto}
  .dock .last{grid-column:1/-1;order:3}
  .wire{display:none}
  .drawer pre{max-height:40vh}
}
@media (prefers-reduced-transparency:reduce){
  .panel,.rail,.top,.drawer{backdrop-filter:none;-webkit-backdrop-filter:none;background:var(--panel-solid)}
}
</style>
</head>
<body>
<div class="app">
  <nav class="rail" aria-label="Steps">
    <div class="brand"><h1>Dashboard Mover</h1><p>VCF Operations</p></div>
    <ol class="steps" id="steps"></ol>
    <div class="foot"><strong>Files are saved to</strong><span id="outdir"></span></div>
  </nav>
  <main>
    <div class="top" role="status">
      <div class="pill"><span class="light" id="l-source"></span>Source <b id="h-source">not connected</b></div>
      <div class="wire" id="wire" aria-hidden="true"></div>
      <div class="pill"><span class="light" id="l-target"></span>Target <b id="h-target">not connected</b></div>
      <div class="spacer"></div>
    </div>
    <div class="content" id="view"></div>
  </main>
</div>
<section class="drawer closed" id="drawer" aria-label="Progress and activity">
  <div class="pbar" id="pbar" aria-hidden="true"><i id="pfill"></i></div>
  <div class="dock">
    <div class="state" role="status" aria-live="polite">
      <span class="idle" id="pdot"></span>
      <span class="title" id="ptitle">Ready</span>
      <span class="elapsed" id="pelapsed"></span>
      <span class="pct" id="ppct"></span>
    </div>
    <span class="last" id="lastline"></span>
    <button class="toggle" id="drawerbtn" aria-expanded="false">Show activity</button>
  </div>
  <div class="dchips" id="pchips"></div>
  <pre id="logpre"></pre>
</section>

<script>
"use strict";
const TOKEN = "__TOKEN__";
const KINDS = [
  ["dashboard","Dashboards","Dashboard"],["view","Views","View"],
  ["supermetric","Super metrics","Super metric"],["customgroup","Custom groups","Custom group"],
  ["customprofile","Custom profiles","Custom profile"],["configfile","Config files","Config file"]];
const KLABEL = Object.fromEntries(KINDS.map(k=>[k[0],k[1]]));
const KONE = Object.fromEntries(KINDS.map(k=>[k[0],k[2]]));
const COLUMN = {dashboard:0, view:1, supermetric:2, customgroup:3, customprofile:3, configfile:3};
const PROFILE_KINDS = [
  ["VMWARE:ClusterComputeResource","Clusters"],["VMWARE:Datastore","Datastores"],
  ["VMWARE:StoragePod","Datastore clusters"]];

const st = {step:0, conns:{source:null,target:null}, loaded:false, origin:"", counts:null,
  dashboards:[], picked:new Set(), filter:"", follow:true, live:true, scope:"CUSTOM",
  graph:null, focus:null, policies:null, policySel:new Set(), opts:{importContent:true,
  overwrite:true, enableProfiles:true, enableSuperMetrics:false, profileKinds:new Set(PROFILE_KINDS.map(p=>p[0]))},
  result:null, confirm:false, busy:false, errors:{}, exportChips:null, outDir:""};

/* ---------- tiny DOM helper (text only: never innerHTML with data) ---------- */
function h(tag, attrs, ...kids){
  const el = document.createElement(tag);
  for (const [k,v] of Object.entries(attrs||{})){
    if (v===false || v==null) continue;
    if (k==="class") el.className=v;
    else if (k==="style") el.style.cssText=v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k==="text") el.textContent=v;
    else el.setAttribute(k, v===true ? "" : v);
  }
  for (const c of kids.flat()){ if (c==null||c===false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c))); }
  return el;
}
const $ = id => document.getElementById(id);
const sleep = ms => new Promise(r=>setTimeout(r,ms));

async function api(path, {method="GET", json, body, headers}={}){
  const opt = {method, headers:{"X-Token":TOKEN, ...(headers||{})}};
  if (json!==undefined){ opt.headers["Content-Type"]="application/json"; opt.body=JSON.stringify(json); }
  else if (body!==undefined) opt.body=body;
  const r = await fetch(path, opt);
  let data = {}; try { data = await r.json(); } catch(_){}
  if (!r.ok) throw new Error(data.error || `Request failed (${r.status})`);
  return data;
}
async function waitJob(label){
  st.busy = true; showJob(label);
  let failed = true;
  try{
    for(;;){
      const j = await api("/api/job");
      if (!j.running){ if (j.error) throw new Error(j.error); failed=false; return j.result; }
      await sleep(700);
    }
  } finally { st.busy=false; showJob(null, failed); }
}
let jobTimer=null, jobStart=0;
const fmt = sec => `${Math.floor(sec/60)}:${String(Math.floor(sec%60)).padStart(2,"0")}`;
function showJob(label, failed){
  const d=$("drawer"), dot=$("pdot"), bar=$("pbar");
  clearInterval(jobTimer);
  if (label){
    jobStart=Date.now(); st.progress=null; renderProgress();
    d.classList.add("busy"); bar.classList.add("indet");
    dot.replaceWith(Object.assign(h("span",{class:"spin",id:"pdot"})));
    $("ptitle").textContent=label; $("ptitle").classList.remove("bad");
    const tick=()=>{ $("pelapsed").textContent=fmt((Date.now()-jobStart)/1000); };
    tick(); jobTimer=setInterval(tick,1000);
  } else {
    d.classList.remove("busy"); bar.classList.remove("indet");
    $("pfill").style.width = failed ? "0" : (jobStart ? "100%" : "0");
    if (!failed && st.progress){
      st.progress.parts = st.progress.parts.map(([k])=>[k,"FINISHED"]); renderProgress();
      $("ppct").textContent=""; }
    $("pdot").replaceWith(h("span",{class:"idle"+(failed?" dot-bad":""),id:"pdot"}));
    const secs = jobStart ? (Date.now()-jobStart)/1000 : 0;
    const took = secs >= 1 ? ` in ${fmt(secs)}` : "";
    $("ptitle").textContent = failed ? "Stopped with an error" : (jobStart ? `Finished${took}` : "Ready");
    $("ptitle").classList.toggle("bad", !!failed);
    $("pelapsed").textContent=""; $("ppct").textContent="";
    setTimeout(()=>{ if(!st.busy){ $("pfill").style.width="0"; } }, 2500);
  }
}
function markDockProblem(){
  $("pdot").replaceWith(h("span",{class:"idle dot-bad",id:"pdot"}));
  const t=$("ptitle"); t.textContent="Finished with problems"; t.classList.add("bad");
}
function renderProgress(){
  const box=$("pchips"), p=st.progress;
  if (!p || !p.parts.length){ box.replaceChildren(); $("ppct").textContent=""; return; }
  box.replaceChildren(...p.parts.map(([k,v])=>h("span",{class:`chip ${v}`},
    `${k.replace(/_/g," ").toLowerCase()}: ${String(v).toLowerCase()}`)));
  const done=p.parts.filter(([,v])=>/^(FINISHED|FAILED|COMPLETED|SUCCESS)$/.test(v)).length;
  $("ppct").textContent=`${done} of ${p.parts.length} ${p.phase} parts done`;
  $("pbar").classList.toggle("indet", done===0);
  $("pfill").style.width = done ? `${Math.round(done/p.parts.length*100)}%` : "";
}

/* ---------- activity log ---------- */
let logNext=0;
async function pollLog(){
  try{
    const d = await api(`/api/log?since=${logNext}`);
    if (d.lines.length){
      const pre=$("logpre"), atEnd = pre.scrollTop+pre.clientHeight >= pre.scrollHeight-8;
      for (const line of d.lines){
        const span = h("span", {class: /^ERROR|Traceback|failed/i.test(line) ? "e" : null}, line+"\n");
        pre.append(span);
        const m = line.match(/(export|import) status:\s*(.+)$/);
        if (m && m[2].includes("=")){
          const parts = m[2].split(",").map(s=>s.trim().split("="));
          if (m[1]==="export"){ st.exportChips=parts; const box=$("exportchips"); if (box) renderChips(box); }
          if (st.busy){ st.progress={phase:m[1], parts}; renderProgress(); }
        } else if (m && st.busy && /FINISHED/i.test(m[2])){
          if (st.progress) st.progress.parts = st.progress.parts.map(([k])=>[k,"FINISHED"]);
          renderProgress();
        }
      }
      if (atEnd) pre.scrollTop=pre.scrollHeight;
      $("lastline").textContent = d.lines[d.lines.length-1];
    }
    logNext = d.next;
  }catch(_){}
  setTimeout(pollLog, st.busy ? 600 : 1500);
}
function toggleDrawer(){
  const d=$("drawer"), open=d.classList.toggle("closed")===false;
  document.body.classList.toggle("logopen", open);
  $("drawerbtn").textContent = open ? "Hide activity" : "Show activity";
  $("drawerbtn").setAttribute("aria-expanded", open);
  if (open){ const p=$("logpre"); p.scrollTop=p.scrollHeight; }
}
$("drawerbtn").addEventListener("click", toggleDrawer);

/* ---------- chrome ---------- */
const STEPS = ["Connect to Source","Choose Dashboard","Connect to Target","Review Dependencies","Import"];
const S_SOURCE=0, S_CHOOSE=1, S_TARGET=2, S_REVIEW=3, S_IMPORT=4;
function stepAllowed(i){
  if (i===S_SOURCE) return true;
  if (i===S_CHOOSE) return !!st.conns.source || st.loaded;
  return !!st.graph;               // target, review and import follow a traced dashboard
}
function stepDone(i){
  return [!!st.conns.source||st.loaded, !!st.graph, !!st.conns.target,
          !!st.graph && st.step>S_REVIEW, !!(st.result && !st.result.dryRun && st.result.ok)][i];
}
function renderChrome(){
  const ol=$("steps"); ol.replaceChildren();
  STEPS.forEach((name,i)=>{
    const cls = [i===st.step?"on":"", stepDone(i)&&i!==st.step?"done":""].join(" ");
    ol.append(h("li",{}, h("button",{class:cls, disabled:!stepAllowed(i)||st.busy,
      "aria-current": i===st.step?"step":null, onclick:()=>go(i)},
      h("span",{class:"num"}, stepDone(i)&&i!==st.step ? "✓" : String(i+1)),
      h("span",{class:"label"}, name))));
  });
  for (const r of ["source","target"]){
    const c=st.conns[r];
    $("l-"+r).classList.toggle("on", !!c);
    $("h-"+r).textContent = c ? `${c.user}@${c.host}` : "not connected";
  }
  $("wire").classList.toggle("live", !!(st.conns.source && st.conns.target));
  $("outdir").textContent = st.outDir;
}
function go(i){ if (!stepAllowed(i)) return; st.step=i; st.confirm=false; render();
  if (i===S_IMPORT && st.conns.target && !st.policies) loadPolicies(); window.scrollTo(0,0); }
function render(){
  renderChrome();
  const v=$("view"); v.replaceChildren(...[viewConnect,viewChoose,viewTarget,viewReview,viewImport][st.step]().flat().filter(x=>x!=null&&x!==false));
  if (st.step===S_REVIEW) requestAnimationFrame(()=>drawCables(true));
}
function errBox(key){ return st.errors[key] ? h("div",{class:"err",role:"alert"}, st.errors[key]) : null; }
async function guarded(key, fn){
  st.errors[key]=null;
  try { await fn(); } catch(e){ st.errors[key]=e.message; }
  render();
}

/* ---------- step 1: connect ---------- */
function connectPanel(role){
  const c=st.conns[role];
  const title = role==="source" ? "Source" : "Target";
  const sub = role==="source" ? "The instance that has the dashboard."
                              : "The instance you're importing into.";
  if (c){
    return h("section",{class:"panel"}, h("h3",{},title), h("p",{class:"sub"},sub),
      h("p",{class:"status ok"}, `Connected to ${c.host} as ${c.user}.`),
      h("div",{class:"row"}, h("button",{class:"btn ghost", onclick:()=>guarded(role, async()=>{
        await api("/api/disconnect",{method:"POST",json:{role}}); st.conns[role]=null;
        if (role==="target"){ st.policies=null; } })}, "Disconnect")));
  }
  const f = {};
  const field=(k,label,type="text",ph="")=>{
    f[k]=h("input",{id:`${role}-${k}`,type,placeholder:ph,autocomplete:type==="password"?"current-password":"off",
      value: k==="user" ? "admin" : ""});
    return h("div",{class:"field"}, h("label",{for:`${role}-${k}`},label),
      type==="password" ? h("div",{class:"pw"}, f[k], revealButton(f[k])) : f[k]);
  };
  const ins = h("input",{type:"checkbox",checked:true});
  const submit = async ev=>{
    ev.preventDefault();
    await guarded(role, async()=>{
      const btn=ev.target.querySelector("button[type=submit]"); if(btn){btn.disabled=true;btn.textContent="Connecting…";}
      const body={role, host:f.host.value, user:f.user.value, password:f.password.value,
        authSource:f.auth.value, insecure:ins.checked};
      await api("/api/connect",{method:"POST",json:body});
      st.conns[role]={host:body.host.trim(), user:body.user.trim()};
      if (role==="target"){ st.policies=null; }
    });
  };
  return h("form",{class:"panel", onsubmit:submit},
    h("h3",{},title), h("p",{class:"sub"},sub),
    field("host","Host name or IP","text","ops.example.com"),
    field("user","Username"), field("password","Password","password"),
    field("auth","Auth source (only for LDAP, vIDM or SSO users)","text","Local users"),
    h("label",{class:"check"}, ins, h("span",{},"Skip certificate check",
      h("small",{},"For self-signed certificates, such as in a lab."))),
    errBox(role),
    h("div",{class:"row"}, h("button",{class:"btn",type:"submit"}, `Connect to ${role}`)));
}
const EYE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>';
const EYE_OFF = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 3l18 18"/><path d="M10.6 5.1A10.4 10.4 0 0 1 12 5c6.4 0 10 7 10 7a17.6 17.6 0 0 1-3.2 4.1"/><path d="M6.6 6.6C3.8 8.4 2 12 2 12s3.6 7 10 7a9.9 9.9 0 0 0 5.4-1.6"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2"/></svg>';
function revealButton(input){
  const btn = h("button",{type:"button","aria-label":"Show password","aria-pressed":"false",title:"Show password"});
  btn.innerHTML = EYE;                       // static icon markup, no user data
  btn.addEventListener("click", ()=>{
    const show = input.type==="password";
    input.type = show ? "text" : "password";
    btn.innerHTML = show ? EYE_OFF : EYE;
    btn.setAttribute("aria-pressed", String(show));
    btn.setAttribute("aria-label", show ? "Hide password" : "Show password");
    btn.title = show ? "Hide password" : "Show password";
    input.focus();
  });
  return btn;
}
function viewConnect(){
  const file = h("input",{type:"file",accept:".zip",style:"display:none",
    onchange: e=>openZip(e.target.files[0])});
  return [h("h2",{},"Connect to Source"),
    h("p",{class:"lede"},"Sign in to the VCF Operations instance that has the Dashboard you want to copy. Passwords stay in memory on this computer and are forgotten when you stop the app."),
    h("div",{class:"panel-wrap",style:"max-width:560px"}, connectPanel("source")),
    h("p",{class:"note",style:"margin-top:20px"},"Already have an export? ",
      h("button",{class:"linkbtn",onclick:()=>file.click()},"Open an export ZIP"), file,
      " to choose a dashboard without connecting to the source."),
    errBox("zip"),
    h("div",{class:"row",style:"margin-top:22px"},
      h("button",{class:"btn",disabled:!stepAllowed(S_CHOOSE),onclick:()=>go(S_CHOOSE)},"Next: choose a dashboard"))];
}
async function openZip(fileObj){
  if (!fileObj) return;
  await guarded("zip", async()=>{
    const d = await api(`/api/load-zip?name=${encodeURIComponent(fileObj.name)}`,
      {method:"POST", body: await fileObj.arrayBuffer(), headers:{"Content-Type":"application/zip"}});
    st.loaded=true; st.origin=d.origin; st.counts=d.counts; st.graph=null; st.result=null;
    await loadDashboards(); st.step=S_CHOOSE;
  });
}

/* ---------- step 3: connect to target ---------- */
function viewTarget(){
  const names = st.graph ? st.graph.nodes.filter(n=>n.root).map(n=>n.name).join(", ") : "";
  return [h("h2",{},"Connect to a Target"),
    h("p",{class:"lede"}, `Sign in to the VCF Operations instance you're importing ${names ? `"${names}"` : "the dashboard"} into. You can skip this if you only want the import bundle.`),
    h("div",{style:"max-width:560px"}, connectPanel("target")),
    h("div",{class:"row",style:"margin-top:22px"},
      st.conns.target
        ? h("button",{class:"btn",onclick:()=>go(S_REVIEW)},"Next: review dependencies")
        : [h("button",{class:"btn ghost",onclick:()=>go(S_REVIEW)},"Skip for now"),
           h("span",{class:"status"},"You can still review and download the bundle, and connect before importing.")])];
}

/* ---------- step 2: choose dashboard ---------- */
async function loadDashboards(){ st.dashboards=(await api("/api/dashboards")).dashboards;
  st.picked = new Set([...st.picked].filter(id=>st.dashboards.some(d=>d.id===id))); }
function renderChips(box){
  box.replaceChildren(...(st.exportChips||[]).map(([k,v])=>h("span",{class:`chip ${v}`}, `${k.replace(/_/g," ").toLowerCase()}: ${String(v).toLowerCase()}`)));
}
function countSentence(c){
  const parts = KINDS.map(([k,plural,one])=>`${c[k]} ${(c[k]===1?one:plural).toLowerCase()}`);
  return parts.slice(0,-1).join(", ")+" and "+parts.slice(-1);
}
function viewChoose(){
  const out=[h("h2",{},"Choose a Dashboard"),
    h("p",{class:"lede"},"Export your content from the source, then pick the Dashboard to move. Everything it depends on is found for you in the next step.")];
  if (st.conns.source){
    const scopeSel = h("div",{},
      ...[["CUSTOM","Custom content only","Your own dashboards, views and metrics. Recommended."],
          ["ALL","Custom and built-in content","Also includes VMware's out-of-the-box content."]]
      .map(([v,l,s])=>h("label",{class:"check"}, h("input",{type:"radio",name:"scope",value:v,
        checked:st.scope===v, onchange:()=>{st.scope=v;}}), h("span",{},l,h("small",{},s)))));
    out.push(h("section",{class:"panel"},
      h("h3",{},`Export from ${st.conns.source.host}`),
      h("p",{class:"sub"}, st.loaded ? `Loaded: ${st.origin}. Export again to pick up recent changes.` : "This takes a minute or two on most instances."),
      scopeSel, errBox("export"),
      h("div",{class:"row",style:"margin-top:12px"},
        h("button",{class:"btn",disabled:st.busy,onclick:runExport}, st.loaded?"Export again":"Run export"))));
  }
  if (!st.loaded){
    if (!st.conns.source) out.push(h("p",{class:"note"},"Connect to a source or open an export ZIP first."));
    return out;
  }
  const q=st.filter.toLowerCase();
  const list = st.dashboards.filter(d=>!q || d.name.toLowerCase().includes(q) || d.id.includes(q));
  const listEl = h("div",{class:"dlist",role:"listbox","aria-multiselectable":"true","aria-label":"Dashboards"},
    list.length ? list.map(d=>{
      const on=st.picked.has(d.id);
      const toggle=()=>{ on?st.picked.delete(d.id):st.picked.add(d.id); render(); };
      return h("label",{class:"ditem"+(on?" sel":"")},
        h("input",{type:"checkbox",checked:on,onchange:toggle}),
        h("span",{}, d.name, h("div",{class:"meta mono"}, d.id)),
        h("span",{class:"meta"}, `${d.widgets} widget${d.widgets===1?"":"s"}`));
    }) : h("div",{class:"empty"}, q ? `No dashboards match "${st.filter}".` : "This export has no dashboards."));
  const search = h("input",{class:"search",type:"search",placeholder:"Search by name or ID",value:st.filter,
    "aria-label":"Search dashboards", oninput:e=>{st.filter=e.target.value; const p=e.target.selectionStart;
      render(); const s=document.querySelector("input.search"); s.focus(); s.setSelectionRange(p,p);}});
  out.push(h("section",{class:"panel",style:"margin-top:20px"},
    h("p",{class:"summary"}, h("b",{},"Found "), countSentence(st.counts), "."),
    h("div",{style:"margin-top:14px"}, search), listEl,
    h("label",{class:"check",style:"margin-top:14px"}, h("input",{type:"checkbox",checked:st.follow,
      onchange:e=>st.follow=e.target.checked}), h("span",{},"Include dashboards this one links to",
      h("small",{},"Dashboards opened from widgets or navigation are copied too."))),
    st.conns.source ? h("label",{class:"check"}, h("input",{type:"checkbox",checked:st.live,
      onchange:e=>st.live=e.target.checked}), h("span",{},"Look up unknown IDs on the source",
      h("small",{},"Identifies pinned objects and anything missing from the export."))) : null,
    errBox("trace"),
    h("div",{class:"row",style:"margin-top:12px"},
      h("button",{class:"btn",disabled:!st.picked.size||st.busy,onclick:runTrace},
        st.picked.size>1 ? `Find dependencies for ${st.picked.size} dashboards` : "Find dependencies and continue"),
      h("span",{class:"status"}, st.picked.size ? `${st.picked.size} selected` : "Select a dashboard"))));
  return out;
}
async function runExport(){
  await guarded("export", async()=>{
    st.exportChips=null;
    await api("/api/export",{method:"POST",json:{scope:st.scope}});
    render();
    const r = await waitJob("Exporting content…");
    st.loaded=true; st.origin=r.origin; st.counts=r.counts; st.graph=null; st.result=null;
    await loadDashboards();
  });
}
async function runTrace(){
  await guarded("trace", async()=>{
    await api("/api/resolve",{method:"POST",json:{dashboards:[...st.picked],follow:st.follow,live:st.live}});
    render();
    st.graph = await waitJob("Finding dependencies…");
    st.focus=null; st.result=null; st.step=S_TARGET; drawnOnce=false;
  });
}

/* ---------- step 3: review (patch bay) ---------- */
let drawnOnce=false;
function nodeEl(n){
  const el = h("button",{class:`node${n.root?" root":""}${n.inBundle?"":" api"}${st.focus===n.key?" picked":""}`,
    style:`--k:var(--c-${n.kind})`, "data-key":n.key,
    "aria-label":`${KONE[n.kind]}: ${n.name}`,
    onmouseenter:()=>lightUp(n.key), onmouseleave:()=>lightUp(null),
    onfocus:()=>lightUp(n.key), onblur:()=>lightUp(null),
    onclick:()=>{ st.focus = st.focus===n.key?null:n.key; render(); }},
    h("div",{class:"nm"}, n.name),
    h("div",{class:"id"}, n.kind==="configfile" ? n.id : n.id.slice(0,8)),
    n.inBundle ? (n.addedFromApi ? h("div",{class:"tag added"},"Added from the API") : null)
               : h("div",{class:"tag"},"Not in the bundle"));
  return el;
}
function svgEl(){
  const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
  svg.id="cables"; svg.setAttribute("aria-hidden","true"); return svg;
}
function glowDefs(NS){
  const defs=document.createElementNS(NS,"defs");
  defs.innerHTML='<filter id="glow" x="-20%" y="-20%" width="140%" height="140%">'+
    '<feGaussianBlur stdDeviation="2.6" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>';
  return defs;
}
function viewReview(){
  const g=st.graph; if (!g) return [h("p",{},"Nothing traced yet.")];
  const cols=[["dashboard"],["view"],["supermetric"],["customgroup","customprofile","configfile"]];
  const colNames=["Dashboards","Views","Super metrics","Groups, profiles and files"];
  const bay = h("div",{class:"bay"+(drawnOnce?"":" draw"),id:"bay"},
    svgEl(),
    ...cols.map((kinds,i)=>{
      const ns=g.nodes.filter(n=>kinds.includes(n.kind))
        .sort((a,b)=>(b.root-a.root)||kinds.indexOf(a.kind)-kinds.indexOf(b.kind)||a.name.localeCompare(b.name));
      return h("div",{class:"col"}, h("h4",{},h("span",{},colNames[i]),h("span",{},String(ns.length))),
        h("div",{class:"stack"}, ns.length? ns.map(nodeEl) : h("div",{class:"colempty"},"None used")));
    }));
  const kindbar = h("div",{class:"kindbar"}, KINDS.map(([k,l,one])=>h("div",{style:`--k:var(--c-${k})`},
    h("b",{},String(g.counts[k])), h("span",{}, g.counts[k]===1?one:l))));
  const focusNode = g.nodes.find(n=>n.key===st.focus);
  const detail = h("aside",{class:"panel detail"}, focusNode ? [
      h("h3",{}, focusNode.name), h("p",{class:"sub"}, KONE[focusNode.kind]),
      h("dl",{}, h("dt",{},focusNode.kind==="configfile"?"File":"ID"), h("dd",{class:"mono"},focusNode.id),
        h("dt",{},"In bundle"), h("dd",{}, focusNode.addedFromApi ? "Yes. It wasn't in the content export, so it was added from the API."
          : focusNode.inBundle?"Yes":"No, fetched through the API"),
        h("dt",{},"Used by"), h("dd",{}, focusNode.usedBy.length ? h("ul",{},focusNode.usedBy.map(u=>h("li",{},u.replace(/^[a-z]+:/,""))))
          : (focusNode.root ? "This is the dashboard you chose." : "—")))]
    : [h("h3",{},"Inspect an object"), h("p",{class:"sub"},"Select any box in the diagram to see its ID and what uses it. Hover to trace its cables.")]);
  const pinned = g.unresolved.filter(u=>/^pinned/.test(u.note));
  const unknown = g.unresolved.filter(u=>!/^pinned/.test(u.note));
  const dl = f=>h("a",{class:"btn ghost",href:`/api/download?file=${f}&token=${encodeURIComponent(TOKEN)}`,download:""},
    {bundle:"Download import bundle",manifest:"Download manifest"}[f]);
  return [h("h2",{},"Review Dependencies"),
    h("p",{class:"lede"},"Everything below goes into the import bundle. Lines show what uses what, colored by the type of object being used."),
    kindbar, h("div",{class:"baywrap"}, bay),
    h("div",{class:"reviewgrid"},
      h("div",{},
        g.warnings.length ? h("section",{class:"panel",style:"margin-bottom:20px"},
          h("h3",{},"Not in the bundle"), h("p",{class:"sub"},"These were found through the API, so the import won't create them. Re-create them on the target."),
          h("ul",{style:"margin:0;padding-left:18px"}, g.warnings.map(w=>h("li",{},w)))) : null,
        h("section",{class:"panel"},
          h("h3",{},"Pinned objects and unknown IDs"),
          pinned.length||unknown.length ? [
            h("p",{class:"sub"},"Pinned objects exist only on the source. Pin the matching objects again after importing."),
            h("table",{class:"t"}, h("thead",{},h("tr",{},h("th",{},"Object"),h("th",{},"Used by"))),
              h("tbody",{}, [...pinned,...unknown].map(u=>h("tr",{},
                h("td",{}, u.note.replace(/ - environment-specific.*$/,""), h("div",{class:"mono",style:"color:var(--muted)"},u.id)),
                h("td",{}, u.referencedBy.map(r=>r.replace(/^[a-z]+:/,"")).join(", "))))))]
          : h("p",{class:"sub",style:"margin:0"},"None. Nothing needs re-pinning."))),
      detail),
    h("div",{class:"row",style:"margin-top:22px"},
      h("button",{class:"btn",onclick:()=>go(S_IMPORT)},"Next: import"), dl("bundle"), dl("manifest"),
      h("span",{class:"status"}, g.bundleDir))];
}
function edgeSets(key){
  const g=st.graph, nodes=new Set([key]), edges=new Set();
  g.edges.forEach(([a,b],i)=>{ if(a===key||b===key){ edges.add(i); nodes.add(a); nodes.add(b);} });
  return {nodes,edges};
}
function lightUp(key){
  const bay=$("bay"); if(!bay) return;
  bay.classList.toggle("focus", !!key);
  const s = key ? edgeSets(key) : {nodes:new Set(),edges:new Set()};
  bay.querySelectorAll(".node").forEach(n=>n.classList.toggle("lit", s.nodes.has(n.dataset.key)));
  bay.querySelectorAll("[data-edge]").forEach(p=>p.classList.toggle("lit", s.edges.has(+p.dataset.edge)));
}
function drawCables(animate){
  const bay=$("bay"), svg=$("cables"); if(!bay||!svg||!st.graph) return;
  const NS="http://www.w3.org/2000/svg", box=bay.getBoundingClientRect();
  svg.setAttribute("width", bay.scrollWidth); svg.setAttribute("height", bay.scrollHeight);
  svg.replaceChildren(glowDefs(NS));
  const pos={};
  bay.querySelectorAll(".node").forEach(n=>{ const r=n.getBoundingClientRect();
    pos[n.dataset.key]={l:r.left-box.left, r:r.right-box.left, y:r.top-box.top+r.height/2}; });
  const kindOf = k=>k.split("|")[0];
  st.graph.edges.forEach(([a,b],i)=>{
    const A=pos[a], B=pos[b]; if(!A||!B) return;
    const ca=COLUMN[kindOf(a)], cb=COLUMN[kindOf(b)], color=`var(--c-${kindOf(b)})`;
    let d, p1, p2;
    if (cb>ca){ const dx=Math.max(40,(B.l-A.r)*.5); p1=[A.r,A.y]; p2=[B.l,B.y];
      d=`M${p1} C${A.r+dx},${A.y} ${B.l-dx},${B.y} ${p2}`; }
    else if (cb<ca){ const dx=Math.max(40,(A.l-B.r)*.5); p1=[A.l,A.y]; p2=[B.r,B.y];
      d=`M${p1} C${A.l-dx},${A.y} ${B.r+dx},${B.y} ${p2}`; }
    else { const x=Math.max(A.r,B.r), bulge=26+Math.min(60,Math.abs(A.y-B.y)*.2); p1=[A.r,A.y]; p2=[B.r,B.y];
      d=`M${p1} C${x+bulge},${A.y} ${x+bulge},${B.y} ${p2}`; }
    const path=document.createElementNS(NS,"path");
    const far = Math.abs(cb-ca)>1 ? " far" : "";
    path.setAttribute("d",d); path.setAttribute("class","cable"+far); path.style.stroke=color;
    path.dataset.edge=i; path.setAttribute("filter","url(#glow)"); svg.append(path);
    const len=path.getTotalLength(); path.style.setProperty("--len",len);
    path.style.setProperty("--d",`${Math.min(i*0.035,0.8)}s`);
    for (const p of [p1,p2]){ const c=document.createElementNS(NS,"circle");
      c.setAttribute("cx",p[0]); c.setAttribute("cy",p[1]); c.setAttribute("r",4.2);
      c.setAttribute("class","plug"+far); c.style.fill=color; c.dataset.edge=i;
      c.style.setProperty("--d",`${Math.min(i*0.035,0.8)}s`); svg.append(c); }
  });
  if (animate && !drawnOnce){ drawnOnce=true; setTimeout(()=>bay.classList.remove("draw"), 2200); }
  else bay.classList.remove("draw");
  if (st.focus) lightUp(st.focus);
}
new ResizeObserver(()=>{ if(st.step===S_REVIEW) drawCables(false); }).observe(document.body);

/* ---------- step 4: import ---------- */
async function loadPolicies(){
  await guarded("policies", async()=>{
    st.policies=(await api("/api/policies")).policies;
    st.policySel=new Set(st.policies.map(p=>p.id));
  });
}
function bundleSentence(){
  const c=st.graph.counts, parts=[];
  for (const [k,pl,one] of KINDS) if (c[k]) parts.push(`${c[k]} ${(c[k]===1?one:pl).toLowerCase()}`);
  return parts.length>1 ? parts.slice(0,-1).join(", ")+" and "+parts.slice(-1) : parts[0]||"nothing";
}
function viewImport(){
  const out=[h("h2",{},"Import into the Target"),
    h("p",{class:"lede"},"Copy the bundle to the target instance, then choose what to enable in the target's Active Policies")];
  if (!st.conns.target){
    out.push(h("section",{class:"panel"}, h("h3",{},"Connect to the target first"),
      h("p",{class:"sub"},"The import needs a signed-in target instance."),
      h("button",{class:"btn",onclick:()=>go(S_TARGET)},"Connect to target")));
    return out;
  }
  const o=st.opts, c=st.graph.counts;
  const nProf=c.customprofile, nSm=c.supermetric;
  const profOn = o.enableProfiles && nProf>0, smOn = o.enableSuperMetrics && nSm>0;
  const anyPolicy = profOn || smOn;
  const set=(key,v)=>{o[key]=v; st.confirm=false; render();};
  const chk=(key,label,small,disabled)=>h("label",{class:"check"+(disabled?" off":"")},
    h("input",{type:"checkbox",checked:o[key]&&!disabled,disabled:!!disabled,onchange:e=>set(key,e.target.checked)}),
    h("span",{},label, small?h("small",{},small):null));
  const plural=(n,one,many)=>`${n} ${n===1?one:many}`;

  const importPart = h("section",{class:"part"},
    h("h4",{},"Content"),
    chk("importContent","Import the bundle's content","Turn off if the content is already on the target and you only want the policy changes."),
    o.importContent ? h("div",{class:"indent"}, chk("overwrite","Replace content that already exists on the target","Turn off to keep the target's existing copies.")) : null);

  const profPart = h("section",{class:"part"},
    h("h4",{},"Custom Profiles", h("span",{class:"count"}, nProf ? plural(nProf,"in the bundle","in the bundle") : "")),
    nProf ? [
      chk("enableProfiles","Turn on custom profiles in policies","Adds them to each policy's existing profile selection. Nothing else in the policy changes."),
      profOn ? h("div",{class:"indent"},
        h("p",{class:"sub",style:"margin:6px 0 2px"},"Turn them on for"),
        h("div",{class:"plist"}, PROFILE_KINDS.map(([v,l])=>h("label",{class:"check",style:"margin:3px 0"},
          h("input",{type:"checkbox",checked:o.profileKinds.has(v),onchange:e=>{e.target.checked?o.profileKinds.add(v):o.profileKinds.delete(v); st.confirm=false;}}),
          h("span",{},l))))) : null]
    : h("p",{class:"sub",style:"margin:4px 0 0"},"None in this bundle."));

  const smPart = h("section",{class:"part"},
    h("h4",{},"Super Metrics", h("span",{class:"count"}, nSm ? `${nSm} in the bundle` : "")),
    nSm ? [
      chk("enableSuperMetrics","Enable Super Metrics in Policy/s",
        "Re-imports each Policy selected which re-saves each Super Metric, so you will get a new Last Modified time for every Super Metric. When off, the Super Metrics are listed in the results for you to enable in the Policy editor.")]
    : h("p",{class:"sub",style:"margin:4px 0 0"},"None in this bundle."));

  const polPart = anyPolicy ? h("section",{class:"part"},
    h("h4",{},"Apply to these active Policies"),
    errBox("policies"),
    st.policies==null ? h("p",{class:"status"},"Loading policies…") :
    st.policies.length ? h("div",{class:"plist"}, st.policies.map(p=>h("label",{class:"check",style:"margin:3px 0"},
      h("input",{type:"checkbox",checked:st.policySel.has(p.id),onchange:e=>{e.target.checked?st.policySel.add(p.id):st.policySel.delete(p.id); st.confirm=false; render();}}),
      h("span",{}, p.name, p.defaultPolicy?h("small",{},"Default policy"):null)))) :
      h("p",{class:"status bad"},"The target has no active policies.")) : null;

  const canRun = (o.importContent || anyPolicy) && (!anyPolicy || st.policySel.size) && !st.busy;
  const primaryLabel = o.importContent ? "Import" : "Apply policy changes";
  const turnOn = [profOn?"custom profiles":null, smOn?"super metrics":null].filter(Boolean).join(" and ");
  out.push(h("section",{class:"panel"},
    h("h3",{},`Into ${st.conns.target.host}`),
    h("p",{class:"sub"},`The bundle holds ${bundleSentence()}.`),
    importPart, profPart, smPart, polPart,
    errBox("import"),
    st.confirm ? h("div",{class:"confirm",role:"alertdialog","aria-label":"Confirm import"},
      h("p",{}, o.importContent ? `Import ${bundleSentence()} into ${st.conns.target.host}` : `Change policies on ${st.conns.target.host}`,
        anyPolicy ? `, and turn on ${turnOn} in ${st.policySel.size} polic${st.policySel.size===1?"y":"ies"}` : "", "? ",
        o.importContent && o.overwrite ? "Existing copies will be replaced. " : "",
        anyPolicy ? "Policies are backed up before they change." : ""),
      h("div",{class:"row"}, h("button",{class:"btn",onclick:()=>runImport(false)}, o.importContent?"Import now":"Apply now"),
        h("button",{class:"btn ghost",onclick:()=>{st.confirm=false; render();}},"Cancel")))
    : h("div",{class:"row",style:"margin-top:18px"},
        h("button",{class:"btn",disabled:!canRun,onclick:()=>{st.confirm=true; render();}}, primaryLabel),
        anyPolicy ? h("button",{class:"btn ghost",disabled:!canRun,onclick:()=>runImport(true)},"Preview policy changes") : null,
        anyPolicy ? h("span",{class:"status"},"Previewing changes nothing.") : null)));
  if (st.result) out.push(resultPanel(st.result));
  return out;
}
async function runImport(dry){
  st.confirm=false;
  await guarded("import", async()=>{
    const o=st.opts;
    const c=st.graph.counts;
    await api("/api/import",{method:"POST",json:{dryRun:dry, importContent:o.importContent,
      overwrite:o.overwrite, enableProfiles:o.enableProfiles && c.customprofile>0,
      enableSuperMetrics:o.enableSuperMetrics && c.supermetric>0, policies:[...st.policySel],
      profileKinds:[...o.profileKinds]}});
    st.result=null; render();
    st.result = await waitJob(dry ? "Previewing policy changes…" : (o.importContent ? "Importing…" : "Changing policies…"));
    if (st.result && !st.result.dryRun && !st.result.ok) markDockProblem();
  });
}
const FRIENDLY = {ClusterComputeResource:"clusters", Datastore:"datastores", StoragePod:"datastore clusters"};
function friendly(t){
  return String(t).replace(/\b(ClusterComputeResource|StoragePod|Datastore)\b/g, m=>FRIENDLY[m])
    .replace(/\bsupermetric\b/g,"super metric").replace(/\bcustomprofile\b/g,"custom profile")
    .replace(/\bcustomgroup\b/g,"custom group");
}
function outcomeClass(t){
  if (/^left unchanged/i.test(t)) return "info";
  if (/failed|could not|unexpected|not found|not visible|need|rejected|skipped|no object types/i.test(t)) return "bad";
  if (/^would/i.test(t)) return "info";
  return "ok";
}
function resultPanel(r){
  const head = r.dryRun ? "Preview" : (r.ok ? "Done" : "Finished with problems");
  const bad = !r.dryRun && !r.ok;
  return h("section",{class:"panel"+(bad?" problem":""),style:"margin-top:20px"},
    h("h3",{class:bad?"bad":null}, head),
    h("p",{class:"sub"+(bad?" bad":"")}, r.dryRun ? "Nothing was changed. This is what applying would do." :
      r.ok ? "Everything completed. Capacity numbers for new profiles appear after the next recalculation." :
      "Some steps need attention. See the outcomes below and the activity log."),
    r.content.length ? [h("table",{class:"t",style:"margin-bottom:16px"},
      h("thead",{},h("tr",{},h("th",{},"Content"),h("th",{},"Import status"))),
      h("tbody",{}, r.content.map(c=>h("tr",{}, h("td",{}, c.type.replace(/_/g," ").toLowerCase()),
        h("td",{class:"outcome "+(c.state==="FINISHED"?"ok":"bad")}, String(c.state).toLowerCase())))))] : null,
    r.policies.length ? h("table",{class:"t"},
      h("thead",{},h("tr",{},h("th",{},"Policy"),h("th",{},"Change"),h("th",{},"Outcome"))),
      h("tbody",{}, r.policies.map(p=>h("tr",{}, h("td",{},p.policy==="-"?"All policies":p.policy),
        h("td",{},friendly(p.change)),
        h("td",{class:"outcome "+outcomeClass(p.outcome)}, friendly(p.outcome)))))) : null,
    r.report ? h("div",{class:"row",style:"margin-top:16px"},
      h("a",{class:"btn ghost",href:`/api/download?file=report&token=${encodeURIComponent(TOKEN)}`,download:""},"Download report")) : null);
}

/* ---------- boot ---------- */
(async function boot(){
  try{
    const s = await api("/api/state");
    st.conns=s.conns; st.loaded=s.loaded; st.origin=s.origin; st.counts=s.counts; st.outDir=s.outDir;
    if (st.loaded) await loadDashboards();
    try { const g = await api("/api/graph"); if (g && g.nodes) st.graph=g; } catch(_){}
  }catch(e){ st.errors.source = e.message; }
  render(); pollLog();
})();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    sys.exit(main())
