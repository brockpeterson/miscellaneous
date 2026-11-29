#!/usr/bin/env python3
r"""
vcf_ops_dashboard_exporter.py
--------------------------
Export one or more VCF Operations (Aria Operations / vROps) dashboards together
with everything they depend on:

  * views              (View widgets, view-based scoreboards, etc.)
  * super metrics      (referenced by widgets, views, other super metrics, groups)
  * custom groups      (pinned groups, group-based widgets)
  * custom profiles    (capacity "VMs remaining" profiles, referenced as
                        Profiles|capacityRemainingProfile_<uuid>)
  * config files       (Text widget content, Resource Kind Metric configs,
                        Topology widget configs)
  * other dashboards   (dashboard-to-dashboard navigation / linked dashboards)

How it works
  1. Authenticates against /suite-api and acquires an OpsToken.
  2. Runs a Content Management export (POST /api/content/operations/export)
     for the relevant content types, polls until it finishes and downloads
     the ZIP (GET /api/content/operations/export/zip).
     The export API cannot filter by ID, so it pulls every object of each type.
  3. Indexes everything in the ZIP (including nested ZIPs), then walks the
     dependency graph starting from the requested dashboard(s), following every
     UUID / "sm_<uuid>" / config-file reference it finds, recursively.
  4. Any UUID still unresolved is looked up live: custom groups via
     /api/resources/groups/{id}, super metrics via /api/supermetrics/{id},
     everything else via /api/resources/{id} (reported as pinned objects,
     which are environment-specific and will not exist on another instance).
  5. Writes a bundle laid out the way the UI import screens expect:

     <out>/<dashboard-name>/
        dashboard.zip            -> Visualize > Dashboards > Import
        views.zip                -> Visualize > Views > Import
        supermetrics.json        -> Configure > Super Metrics > Import
        customgroups/*.json      -> Configure > Custom Groups > Import
        customprofiles/*.json    -> Configure > Custom Profiles (re-create; enable in policy)
        configfiles/...          -> Configure > Configuration Files
        raw/                     -> unzipped copies of all of the above
        import-bundle.zip        -> Content Management ZIP holding only these objects;
                                    used by --import-to / --import-zip
        manifest.json            -> every object, its source and who uses it
        full-export.zip          -> untouched Content Management export

Usage
  python3 vcf_ops_dashboard_exporter.py --host ops.example.com -u admin \
      --dashboard "vSAN Capacity Overview"

  # list dashboards found in the export
  python3 vcf_ops_dashboard_exporter.py --host ops.example.com -u admin --list

  # export from one instance and import into another in one go
  python3 vcf_ops_dashboard_exporter.py --host ops-a.example.com -u admin -k \
      -d "vSAN Capacity Overview" --import-to ops-b.example.com

  # ...and turn on its custom profiles in all active policies
  # (super metrics are listed for you; add --reimport-policies-for-supermetrics to enable them)
  python3 vcf_ops_dashboard_exporter.py --host ops-a.example.com -u admin -k \
      -d "vSAN Capacity Overview" --import-to ops-b.example.com --enable-in-policies

  # only enable (content already imported), preview first with --dry-run
  python3 vcf_ops_dashboard_exporter.py --import-zip ./vcfops-export/X/import-bundle.zip \
      --import-to ops-b.example.com -u admin -k --skip-import --enable-in-policies --dry-run

  # import a bundle built earlier
  python3 vcf_ops_dashboard_exporter.py --import-zip ./vcfops-export/X/import-bundle.zip \
      --import-to ops-b.example.com -u admin -k

  # re-run the dependency analysis against a ZIP you already have (no API)
  python3 vcf_ops_dashboard_exporter.py --from-zip export.zip --dashboard "My Dash"

Password: --password, the VCFOPS_PASSWORD environment variable, or a prompt.
Requires: Python 3.8+ (standard library only, no third-party packages).
"""

from __future__ import annotations

import argparse
import copy
import getpass
import io
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath


DEFAULT_CONTENT_TYPES = [
    "DASHBOARDS",
    "VIEW_DEFINITIONS",
    "SUPER_METRICS",
    "CUSTOM_GROUPS",
    "CONFIG_FILES",
    "CUSTOM_PROFILES",
]

TERMINAL_STATES = {"FINISHED", "FAILED", "COMPLETED", "SUCCESS", "SUCCEEDED",
                   "PARTIALLY_FINISHED", "ERROR", "ABORTED", "CANCELLED"}

UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
SM_RE = re.compile(r"sm_(" + UUID_RE.pattern + r")")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def safe_name(s: str) -> str:
    s = re.sub(r"[^\w\-. ]+", "_", s).strip()
    return s[:120] or "unnamed"


# --------------------------------------------------------------------------- #
#  API client
# --------------------------------------------------------------------------- #
class ApiError(Exception):
    """Raised for HTTP errors and connection failures."""

    def __init__(self, status: int | None, body: str, url: str):
        self.status, self.body, self.url = status, body, url
        super().__init__(f"HTTP {status} for {url}: {body[:300]}" if status
                         else f"Connection to {url} failed: {body}")


class Response:
    def __init__(self, status: int, data: bytes):
        self.status_code, self.content = status, data

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.content.decode("utf-8-sig"))


class OpsClient:
    """Minimal VCF Operations suite-api client using only the standard library."""

    def __init__(self, host: str, insecure: bool = False, ca_bundle: str | None = None,
                 timeout: int = 120):
        host = host.rstrip("/")
        if not host.startswith("http"):
            host = "https://" + host
        self.base = host + "/suite-api"
        if insecure:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        else:
            ctx = ssl.create_default_context(cafile=ca_bundle) if ca_bundle \
                else ssl.create_default_context()
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))
        self.headers = {"Accept": "application/json"}
        self.timeout = timeout
        self.token = None

    def _url(self, path: str, params: dict | None = None) -> str:
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return url

    def request(self, method: str, path: str, *, params=None, json_body=None,
                raw_body: bytes | None = None, headers=None, timeout=None) -> Response:
        """Send a request. Returns Response for any HTTP status; raises
        ApiError only when the server can't be reached."""
        url = self._url(path, params)
        hdrs = dict(self.headers)
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode()
            hdrs["Content-Type"] = "application/json"
        elif raw_body is not None:
            data = raw_body
        hdrs.update(headers or {})
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as r:
                return Response(r.status, r.read())
        except urllib.error.HTTPError as e:
            return Response(e.code, e.read() or b"")
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise ApiError(None, str(reason), url) from None

    def login(self, user: str, password: str, auth_source: str | None) -> None:
        body = {"username": user, "password": password}
        if auth_source:
            body["authSource"] = auth_source
        try:
            r = self.request("POST", "/api/auth/token/acquire", json_body=body)
        except ApiError as e:
            raise SystemExit(str(e) + "\nHint: check the host name, or use --ca-bundle "
                             "/ --insecure if the certificate is self-signed.")
        if r.status_code != 200:
            raise SystemExit(f"Login to {self.base[:-10]} as {user} failed ({r.status_code}): {r.text[:500]}")
        self.token = r.json()["token"]
        self.headers["Authorization"] = f"OpsToken {self.token}"
        log("Authenticated.")

    def logout(self) -> None:
        if not self.token:
            return
        try:
            self.request("POST", "/api/auth/token/release", timeout=30)
        except ApiError:
            pass

    def get_json(self, path: str, **params):
        r = self.request("GET", path, params=params or None)
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise ApiError(r.status_code, r.text, self._url(path))
        return r.json() if r.content else {}

    # ---- content management ------------------------------------------------
    def wait_for_operation(self, path: str, label: str, poll_secs: int = 5,
                           max_wait: int = 1800) -> dict:
        """Poll an export/import status endpoint until every part is terminal."""
        start = time.time()
        last_status = None
        seen_active = False
        polls = 0
        time.sleep(poll_secs)
        while True:
            polls += 1
            st = self.get_json(path) or {}
            summaries = st.get("operationSummaries") or []
            states = {(x.get("state") or "").upper() for x in summaries}
            overall = (st.get("state") or "").upper()
            # Only terminal states end the wait. INITIALIZED, RUNNING, NOT_STARTED,
            # QUEUED, UNKNOWN, ... mean keep waiting. Some builds drop
            # operationSummaries at the end and only return a top-level "state".
            done = (summaries and states <= TERMINAL_STATES) or \
                   (not summaries and overall in TERMINAL_STATES)
            status_line = ", ".join(f"{x.get('contentType')}={x.get('state')}"
                                    for x in summaries) or f"{{'{overall or '?'}'}}"
            if status_line != last_status:
                log(f"  {label} status: {status_line}")
                last_status = status_line
            if not done:
                seen_active = True
            # A terminal state on the very first polls may still be the *previous*
            # operation's result, so give the new one a few polls to show up.
            elif seen_active or polls >= 3:
                return st
            if time.time() - start > max_wait:
                raise SystemExit(f"Timed out waiting for the {label} to finish.")
            time.sleep(poll_secs)

    def import_content(self, zip_bytes: bytes, force: bool, enc_password: str | None,
                       poll_secs: int = 5, max_wait: int = 1800) -> dict:
        boundary = "----vcfops" + uuid.uuid4().hex
        crlf = b"\r\n"
        body = b"".join([
            b"--", boundary.encode(), crlf,
            b'Content-Disposition: form-data; name="contentFile"; filename="content.zip"',
            crlf, b"Content-Type: application/zip", crlf, crlf,
            zip_bytes, crlf, b"--", boundary.encode(), b"--", crlf,
        ])
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if enc_password:
            headers["EncryptionPassword"] = enc_password
        log(f"Uploading content ({len(zip_bytes) / 1024:.0f} KiB, "
            f"overwrite={'yes' if force else 'no'})...")
        r = self.request("POST", "/api/content/operations/import",
                         params={"force": "true" if force else "false"},
                         raw_body=body, headers=headers, timeout=max(self.timeout, 600))
        if r.status_code not in (200, 202):
            raise SystemExit(
                f"Import request rejected ({r.status_code}): {r.text[:800]}\n"
                "Hint: another import/export may be running, or the user may lack "
                "the 'Content Management' permission on the target.")
        return self.wait_for_operation("/api/content/operations/import", "import",
                                       poll_secs, max_wait)

    def export_content(self, content_types, scope: str, enc_password: str | None,
                       poll_secs: int = 5, max_wait: int = 1800) -> bytes:
        headers = {}
        if enc_password:
            headers["EncryptionPassword"] = enc_password
        body = {"scope": scope, "contentTypes": list(content_types)}
        log(f"Starting content export: scope={scope} types={','.join(content_types)}")
        r = self.request("POST", "/api/content/operations/export", json_body=body,
                         headers=headers)
        if r.status_code not in (200, 202) and "CUSTOM_PROFILES" in body["contentTypes"] \
                and r.status_code in (400, 404, 422):
            # older builds don't know CUSTOM_PROFILES; profiles are then fetched
            # individually via /api/resources/profiles/{id} during live lookup
            log(f"  export rejected with CUSTOM_PROFILES ({r.status_code}); "
                "retrying without it")
            body["contentTypes"] = [t for t in body["contentTypes"] if t != "CUSTOM_PROFILES"]
            r = self.request("POST", "/api/content/operations/export", json_body=body,
                             headers=headers)
        if r.status_code not in (200, 202):
            raise SystemExit(
                f"Export request rejected ({r.status_code}): {r.text[:800]}\n"
                "Hint: another import/export may be running, the user may lack the "
                "'Content Management' permission, or a content type is not valid on "
                "this version (override with --content-types)."
            )

        start = time.time()
        st = self.wait_for_operation("/api/content/operations/export", "export",
                                     poll_secs, max_wait)
        summaries = st.get("operationSummaries") or []
        failed = [x for x in summaries if (x.get("state") or "").upper() == "FAILED"]
        if failed or st.get("errorMessages"):
            log(f"WARNING: export reported problems: failed={failed} "
                f"errors={st.get('errorMessages')}")

        # The status endpoint can report completion a moment before the ZIP is
        # ready; the server then answers 400 / error 1517 "... RUNNING state".
        while True:
            r = self.request("GET", "/api/content/operations/export/zip",
                             params={"_no_links": "true"},
                             headers={"Accept": "application/octet-stream, */*"},
                             timeout=max(self.timeout, 600))
            still_running = r.status_code == 400 and (
                "1517" in r.text or "RUNNING" in r.text.upper())
            if not still_running:
                break
            if time.time() - start > max_wait:
                raise SystemExit("Timed out waiting for the export ZIP to be ready.")
            log("  export ZIP not ready yet, waiting...")
            time.sleep(poll_secs)
        if r.status_code >= 400:
            raise SystemExit(f"Download failed ({r.status_code}): {r.text[:500]}")
        data = r.content
        if not data.startswith(b"PK"):
            raise SystemExit(f"Download did not return a ZIP: {data[:300]!r}")
        log(f"Downloaded export ZIP ({len(data) / 1024:.0f} KiB).")
        return data


# --------------------------------------------------------------------------- #
#  Export-ZIP indexing
# --------------------------------------------------------------------------- #
def flatten_zip(data: bytes, prefix: str = "") -> dict[str, bytes]:
    """Return {path: bytes} for every file, descending into nested ZIPs."""
    out: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw = zf.read(info)
            path = prefix + info.filename
            if raw[:2] == b"PK" and zipfile.is_zipfile(io.BytesIO(raw)):
                out.update(flatten_zip(raw, path + "!/"))
            else:
                out[path] = raw
    return out


def _register_namespaces(raw: bytes) -> None:
    """Make ElementTree reuse the document's own namespace prefixes on output."""
    for _ev, (prefix, uri) in ET.iterparse(io.BytesIO(raw), events=("start-ns",)):
        if prefix and not re.fullmatch(r"ns\d+", prefix):
            ET.register_namespace(prefix, uri)


def try_json(raw: bytes):
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return json.loads(raw.decode(enc))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    return None


@dataclass
class Obj:
    kind: str                 # dashboard | view | supermetric | customgroup | customprofile | configfile
    id: str
    name: str
    source: str               # path in export ZIP (or "api:...")
    payload: object           # dict for JSON objects, ET.Element for views, bytes for files
    container: object = None  # original parsed container (for faithful rebuilds)
    text: str = ""            # serialized form used for reference scanning

    def key(self):
        return (self.kind, self.id)


@dataclass
class Index:
    dashboards: dict[str, Obj] = field(default_factory=dict)
    views: dict[str, Obj] = field(default_factory=dict)
    supermetrics: dict[str, Obj] = field(default_factory=dict)
    customgroups: dict[str, Obj] = field(default_factory=dict)
    customprofiles: dict[str, Obj] = field(default_factory=dict)
    configfiles: dict[str, Obj] = field(default_factory=dict)   # keyed by path
    files: dict[str, bytes] = field(default_factory=dict)
    # resources/*.properties (localisation) keyed by the directory they live in
    properties: dict[str, dict[str, bytes]] = field(default_factory=dict)
    by_uuid: dict[str, Obj] = field(default_factory=dict)
    # every occurrence of every object, including the same object found in
    # several files (e.g. a dashboard present in more than one user's file)
    all_objs: list = field(default_factory=list)

    def register(self, o: Obj, table: dict, *, keys=None):
        self.all_objs.append(o)
        table[o.id] = o
        for k in keys or [o.id]:
            if k and UUID_RE.fullmatch(k):
                self.by_uuid.setdefault(k.lower(), o)


def _first(d: dict, *names, default=None):
    for n in names:
        if n in d and d[n] not in (None, ""):
            return d[n]
    return default


def index_export(files: dict[str, bytes]) -> Index:
    idx = Index(files=files)

    for path, raw in files.items():
        lp = path.lower()
        pdir = str(PurePosixPath(path).parent)

        if lp.endswith(".properties"):
            # keep localisation bundles so rebuilt view/dashboard zips display names
            owner = str(PurePosixPath(pdir).parent) if pdir.endswith("resources") else pdir
            idx.properties.setdefault(owner, {})[PurePosixPath(path).name] = raw
            continue

        # ---- views: XML with <ViewDef id="..."> ----
        if lp.endswith(".xml") or (b"<ViewDef" in raw[:20000]):
            try:
                _register_namespaces(raw)   # keep prefixes when rewritten later
                root = ET.fromstring(raw)
            except ET.ParseError:
                root = None
            if root is not None:
                for vd in root.iter("ViewDef"):
                    vid = vd.get("id")
                    if not vid:
                        continue
                    title = (vd.findtext("Title") or vd.get("name") or vid).strip()
                    o = Obj("view", vid, title, path, vd, container=root,
                            text=ET.tostring(vd, encoding="unicode"))
                    idx.register(o, idx.views)
                if any(True for _ in root.iter("ViewDef")):
                    continue
                # ---- custom profiles stored as XML (customprofiles.xml) ----
                if "profile" in lp:
                    for pid, el in _extract_xml_profiles(root):
                        o = Obj("customprofile", pid, _xml_profile_name(el) or pid, path,
                                el, container=root, text=ET.tostring(el, encoding="unicode"))
                        idx.register(o, idx.customprofiles)
                    if any(o.source == path for o in idx.customprofiles.values()):
                        continue

        data = try_json(raw) if lp.endswith(".json") or raw[:1] in (b"{", b"[") else None

        # ---- config files (text widget / reskndmetric / topowidget) ----
        if any(k in lp for k in ("txtwidget", "reskndmetric", "topowidget", "solutionconfig",
                                 "configfile", "config_files", "configfiles")):
            name = PurePosixPath(path).stem
            o = Obj("configfile", path, name, path, raw,
                    text=raw.decode("utf-8", "replace"))
            idx.configfiles[path] = o
            continue

        if data is None:
            continue

        # ---- dashboards: {"dashboards":[{id,name,widgets...}]} ----
        if isinstance(data, dict) and isinstance(data.get("dashboards"), list):
            for d in data["dashboards"]:
                if isinstance(d, dict) and d.get("id"):
                    o = Obj("dashboard", d["id"], d.get("name", d["id"]), path, d,
                            container=data, text=json.dumps(d))
                    idx.register(o, idx.dashboards)
            continue

        # ---- super metrics ----
        sm_items = _extract_supermetrics(data)
        if sm_items and ("super" in lp or "sm" in PurePosixPath(lp).stem or
                         all("formula" in v for _, v in sm_items)):
            for sid, sm in sm_items:
                o = Obj("supermetric", sid, sm.get("name", sid), path, sm,
                        container=data, text=json.dumps(sm))
                idx.register(o, idx.supermetrics)
            continue

        # ---- custom profiles ----
        if "profile" in lp:
            profs = _extract_profiles(data)
            for pid, prof in profs:
                o = Obj("customprofile", pid, _profile_name(prof) or pid, path, prof,
                        container=data, text=json.dumps(prof))
                idx.register(o, idx.customprofiles)
            if profs:
                continue

        # ---- custom groups ----
        for g in _extract_groups(data, lp):
            gid = _group_id(g)
            name = _group_name(g) or gid
            o = Obj("customgroup", gid, name, path, g, container=data,
                    text=json.dumps(g))
            keys = {gid} | {u.lower() for u in [
                str(_first(g, "id", "identifier", "groupId", "resourceId", default=""))]}
            idx.register(o, idx.customgroups, keys=[k for k in keys if k])

    return idx


def _extract_supermetrics(data):
    """Accept {uuid:{name,formula}}, [{id,name,formula}], or {"superMetrics":[...]}."""
    items = []
    if isinstance(data, dict):
        if isinstance(data.get("superMetrics"), list):
            data = data["superMetrics"]
        elif isinstance(data.get("supermetrics"), list):
            data = data["supermetrics"]
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, dict) and "formula" in v and UUID_RE.fullmatch(str(k)):
                items.append((k, v))
    elif isinstance(data, list):
        for v in data:
            if isinstance(v, dict) and "formula" in v and v.get("id"):
                items.append((v["id"], v))
    return items


_PROFILE_ID_KEYS = ("id", "profileId", "identifier", "uuid", "key")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _xml_profile_id(el) -> str | None:
    """UUID id of an element, from an attribute or a direct child element."""
    wanted = {k.lower() for k in _PROFILE_ID_KEYS}
    for k, v in el.attrib.items():
        if _local(k) in wanted and UUID_RE.fullmatch(v.strip()):
            return v.strip()
    for c in el:
        if _local(c.tag) in wanted and c.text and UUID_RE.fullmatch(c.text.strip()):
            return c.text.strip()
    return None


def _xml_profile_name(el) -> str | None:
    wanted = {"name", "profilename", "displayname", "label", "title"}
    for k, v in el.attrib.items():
        if _local(k) in wanted and v.strip():
            return v.strip()
    for c in el:
        if _local(c.tag) in wanted and c.text and c.text.strip():
            return c.text.strip()
    return None


def _extract_xml_profiles(root):
    """Outermost elements that carry a UUID id (attribute or child) and a name."""
    found = []

    def walk(el):
        pid = _xml_profile_id(el)
        if pid and _xml_profile_name(el):
            found.append((pid, el))
            return
        for c in el:
            walk(c)

    walk(root)
    return found
_PROFILE_NAME_KEYS = ("name", "profileName", "displayName", "label")


def _profile_name(d) -> str | None:
    v = _first(d, *_PROFILE_NAME_KEYS)
    return str(v) if v else None


def _extract_profiles(data):
    """Find profile-like objects (UUID id + name) anywhere in a profiles file.
    Handles {uuid: {...}}, [{id,name,...}], and wrappers like {"profiles":[...]}."""
    found, seen = [], set()

    def walk(node, key_hint=None):
        if isinstance(node, dict):
            pid = next((str(node[k]) for k in _PROFILE_ID_KEYS
                        if isinstance(node.get(k), str) and UUID_RE.fullmatch(node[k])), None)
            if pid is None and key_hint and UUID_RE.fullmatch(key_hint) \
                    and _profile_name(node):
                pid = key_hint
            if pid and _profile_name(node):
                if pid.lower() not in seen:
                    seen.add(pid.lower())
                    found.append((pid, node))
                return  # don't descend into a profile's own metric entries
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return found


def _looks_like_group(d) -> bool:
    return isinstance(d, dict) and (
        "membershipDefinition" in d or "resourceKey" in d and "autoResolveMembership" in d
    )


def _extract_groups(data, lp):
    if isinstance(data, dict):
        for key in ("groups", "customGroups", "group", "resources"):
            if isinstance(data.get(key), list):
                return [g for g in data[key] if _looks_like_group(g)]
        if _looks_like_group(data):
            return [data]
    if isinstance(data, list):
        return [g for g in data if _looks_like_group(g)]
    return []


def _group_id(g) -> str:
    v = _first(g, "id", "identifier", "groupId", "resourceId")
    if v:
        return str(v)
    rk = g.get("resourceKey") or {}
    return f"{rk.get('resourceKindKey', 'group')}::{rk.get('name', 'unnamed')}"


def _group_name(g) -> str | None:
    rk = g.get("resourceKey") or {}
    return rk.get("name") or g.get("name")


# --------------------------------------------------------------------------- #
#  Dependency resolution
# --------------------------------------------------------------------------- #
@dataclass
class Resolution:
    selected: dict = field(default_factory=dict)              # key -> Obj
    used_by: dict = field(default_factory=lambda: defaultdict(set))
    unresolved: dict = field(default_factory=lambda: defaultdict(set))  # uuid -> {referrers}


def find_refs(o: Obj, idx: Index):
    """Yield (Obj, reason) for every object referenced from o."""
    text = o.text
    seen = set()

    for m in SM_RE.finditer(text):
        sid = m.group(1).lower()
        target = idx.by_uuid.get(sid)
        if target is None:
            yield None, sid
        elif target.key() not in seen:
            seen.add(target.key())
            yield target, sid

    for m in UUID_RE.finditer(text):
        u = m.group(0).lower()
        if u == o.id.lower():
            continue
        target = idx.by_uuid.get(u)
        if target is None:
            yield None, u
        elif target is not o and target.key() not in seen:
            seen.add(target.key())
            yield target, u

    # config files are referenced by file name rather than by UUID
    if o.kind in ("dashboard", "view"):
        for cf in idx.configfiles.values():
            stem = cf.name
            if len(stem) >= 3 and re.search(r"(?<![\w-])" + re.escape(stem) + r"(?![\w-])", text):
                if cf.key() not in seen:
                    seen.add(cf.key())
                    yield cf, stem


def resolve(roots: list[Obj], idx: Index, follow_dashboards: bool) -> Resolution:
    res = Resolution()
    q = deque(roots)
    for r in roots:
        res.selected[r.key()] = r
    own_ids = {r.id.lower() for r in roots}

    while q:
        o = q.popleft()
        for target, ref in find_refs(o, idx):
            if target is None:
                if ref not in own_ids:
                    res.unresolved[ref].add(f"{o.kind}:{o.name}")
                continue
            if target.kind == "dashboard" and not follow_dashboards:
                res.unresolved.pop(ref, None)
                res.used_by[target.key()].add(f"{o.kind}:{o.name} (linked, not followed)")
                continue
            res.used_by[target.key()].add(f"{o.kind}:{o.name}")
            if target.key() not in res.selected:
                res.selected[target.key()] = target
                q.append(target)
    return res


def enrich_unresolved(client: OpsClient | None, res: Resolution, idx: Index,
                      limit: int = 300) -> dict:
    """Look up still-unknown UUIDs live. Returns {uuid: description}."""
    info = {}
    if client is None:
        return info
    pending = list(res.unresolved.keys())[:limit]
    if pending:
        log(f"Looking up {len(pending)} unresolved reference(s) via the API...")
    for u in pending:
        referrers = res.unresolved[u]
        try:
            sm = client.get_json(f"/api/supermetrics/{u}")
            if sm and sm.get("formula") is not None:
                o = Obj("supermetric", u, sm.get("name", u), "api:/api/supermetrics",
                        sm, text=json.dumps(sm))
                idx.register(o, idx.supermetrics)
                res.selected[o.key()] = o
                res.used_by[o.key()].update(referrers)
                info[u] = f"super metric '{o.name}' (fetched via API)"
                continue
            prof = client.get_json(f"/api/resources/profiles/{u}")
            if prof:
                o = Obj("customprofile", u, _profile_name(prof) or u,
                        "api:/api/resources/profiles", prof, text=json.dumps(prof))
                idx.register(o, idx.customprofiles)
                res.selected[o.key()] = o
                res.used_by[o.key()].update(referrers)
                info[u] = f"custom profile '{o.name}' (fetched via API)"
                continue
            grp = client.get_json(f"/api/resources/groups/{u}")
            if grp:
                o = Obj("customgroup", u, _group_name(grp) or u,
                        "api:/api/resources/groups", grp, text=json.dumps(grp))
                idx.register(o, idx.customgroups)
                res.selected[o.key()] = o
                res.used_by[o.key()].update(referrers)
                info[u] = f"custom group '{o.name}' (fetched via API)"
                continue
            r = client.get_json(f"/api/resources/{u}")
            if r:
                rk = r.get("resourceKey", {})
                info[u] = (f"pinned object: {rk.get('name')} "
                           f"[{rk.get('adapterKindKey')}/{rk.get('resourceKindKey')}]"
                           " - environment-specific, re-pin after import")
                continue
        except ApiError as e:
            info[u] = f"lookup failed: {e}"
            continue
        info[u] = "unknown (likely an out-of-the-box object or internal widget ID)"

    # super metrics fetched via API may reference further super metrics
    for o in [o for o in res.selected.values() if o.source.startswith("api:")]:
        for target, ref in find_refs(o, idx):
            if target and target.key() not in res.selected:
                res.selected[target.key()] = target
                res.used_by[target.key()].add(f"{o.kind}:{o.name}")
    for u in info:
        if not info[u].startswith("unknown") and not info[u].startswith("pinned"):
            res.unresolved.pop(u, None)
    return info


# --------------------------------------------------------------------------- #
#  Output writers
# --------------------------------------------------------------------------- #
def write_zip(path: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)


def _props_for(idx: Index, source: str) -> dict[str, bytes]:
    p = PurePosixPath(source).parent
    for cand in (str(p), str(p.parent)):
        if cand in idx.properties:
            return idx.properties[cand]
    return {}


def build_bundle(out: Path, roots: list[Obj], res: Resolution, idx: Index,
                 unresolved_info: dict, raw_zip: bytes | None) -> Path:
    label = safe_name(roots[0].name if len(roots) == 1 else f"{len(roots)}-dashboards")
    bdir = out / label
    (bdir / "raw").mkdir(parents=True, exist_ok=True)

    sel = list(res.selected.values())
    by_kind = defaultdict(list)
    for o in sel:
        by_kind[o.kind].append(o)

    # ---- dashboards ----
    dash = by_kind["dashboard"]
    if dash:
        container = copy.deepcopy(dash[0].container) if isinstance(dash[0].container, dict) else {}
        container["dashboards"] = [o.payload for o in dash]
        djson = json.dumps(container, indent=2).encode()
        members = {"dashboard/dashboard.json": djson}
        for pname, pdata in _props_for(idx, dash[0].source).items():
            members[f"dashboard/resources/{pname}"] = pdata
        write_zip(bdir / "dashboard.zip", members)
        (bdir / "raw" / "dashboard.json").write_bytes(djson)

    # ---- views ----
    views = by_kind["view"]
    if views:
        # group by originating content.xml so each rebuilt file keeps its own root
        by_src = defaultdict(list)
        for v in views:
            by_src[v.source].append(v)
        merged_root = None
        for src, vs in by_src.items():
            root = copy.deepcopy(vs[0].container)
            keep = {v.id for v in vs}
            for parent in root.iter():
                for child in list(parent):
                    if child.tag == "ViewDef" and child.get("id") not in keep:
                        parent.remove(child)
            if merged_root is None:
                merged_root = root
            else:
                # append this source's ViewDefs under the first root's ViewDef parent
                target_parent = next((p for p in merged_root.iter()
                                      if any(c.tag == "ViewDef" for c in p)), merged_root)
                for vd in root.iter("ViewDef"):
                    target_parent.append(vd)
        xml_bytes = ET.tostring(merged_root, encoding="utf-8", xml_declaration=True)
        members = {"content.xml": xml_bytes}
        for pname, pdata in _props_for(idx, views[0].source).items():
            members[f"resources/{pname}"] = pdata
        write_zip(bdir / "views.zip", members)
        (bdir / "raw" / "views-content.xml").write_bytes(xml_bytes)

    # ---- super metrics (UI import format: {uuid: {...}}) ----
    sms = by_kind["supermetric"]
    if sms:
        smjson = {o.id: o.payload for o in sms}
        (bdir / "supermetrics.json").write_text(json.dumps(smjson, indent=2))

    # ---- custom groups (one file each) ----
    groups = by_kind["customgroup"]
    if groups:
        gdir = bdir / "customgroups"
        gdir.mkdir(exist_ok=True)
        for g in groups:
            (gdir / f"{safe_name(g.name)}.json").write_text(json.dumps(g.payload, indent=2))

    # ---- custom profiles (one file each) ----
    profs = by_kind["customprofile"]
    if profs:
        pdir = bdir / "customprofiles"
        pdir.mkdir(exist_ok=True)
        for pr in profs:
            if isinstance(pr.payload, ET.Element):
                (pdir / f"{safe_name(pr.name)}.xml").write_bytes(
                    ET.tostring(pr.payload, encoding="utf-8"))
            else:
                (pdir / f"{safe_name(pr.name)}.json").write_text(
                    json.dumps(pr.payload, indent=2))

    # ---- config files ----
    cfs = by_kind["configfile"]
    if cfs:
        cdir = bdir / "configfiles"
        for c in cfs:
            rel = PurePosixPath(c.source.split("!/")[-1])
            dest = cdir / Path(*rel.parts[-2:])
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(c.payload)

    if raw_zip:
        (bdir / "full-export.zip").write_bytes(raw_zip)
    import_zip, import_warnings = build_import_zip(idx, res)
    (bdir / "import-bundle.zip").write_bytes(import_zip)

    manifest = {
        "rootDashboards": [{"id": r.id, "name": r.name} for r in roots],
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "counts": {k: len(v) for k, v in by_kind.items()},
        "objects": [
            {"kind": o.kind, "id": o.id, "name": o.name, "source": o.source,
             "usedBy": sorted(res.used_by.get(o.key(), []))}
            for o in sorted(sel, key=lambda x: (x.kind, x.name.lower()))
        ],
        "importBundleWarnings": import_warnings,
        "unresolvedReferences": [
            {"id": u, "referencedBy": sorted(refs),
             "note": unresolved_info.get(u, "not looked up (offline mode)")}
            for u, refs in sorted(res.unresolved.items())
        ],
    }
    (bdir / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return bdir, import_zip, import_warnings


# --------------------------------------------------------------------------- #
#  Filtered Content Management ZIP (for import into another instance)
# --------------------------------------------------------------------------- #
def _all_objects(idx: Index):
    """Every object occurrence, so a file is filtered even when all of its
    objects also appear in another file."""
    yield from (o for o in idx.all_objs if not o.source.startswith(("api:", API_ADDED)))
    yield from idx.configfiles.values()


def _prune_json(node, drop_ids: set):
    if isinstance(node, dict):
        for k in list(node):
            if id(node[k]) in drop_ids:
                del node[k]
            else:
                _prune_json(node[k], drop_ids)
    elif isinstance(node, list):
        node[:] = [x for x in node if id(x) not in drop_ids]
        for x in node:
            _prune_json(x, drop_ids)


def _rewrite_source(objs_in_file: list[Obj], keep: set) -> bytes | None:
    """Rebuild one export file keeping only the selected objects."""
    first = objs_in_file[0]
    if first.kind == "configfile":
        return first.payload
    if first.kind == "view":
        root = copy.deepcopy(first.container)
        for parent in root.iter():
            for child in list(parent):
                if child.tag == "ViewDef" and ("view", child.get("id")) not in keep:
                    parent.remove(child)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if first.kind == "customprofile" and isinstance(first.container, ET.Element):
        root = copy.deepcopy(first.container)
        drop = {o.id for o in objs_in_file if o.key() not in keep}

        def prune(el):
            for child in list(el):
                cid = _xml_profile_id(child)
                if cid and cid in drop:
                    el.remove(child)
                else:
                    prune(child)

        prune(root)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)
    container = first.container
    if not isinstance(container, (dict, list)):
        return None
    if all(o.payload is container for o in objs_in_file):
        return json.dumps(container).encode()      # single-object file
    memo: dict = {}
    c = copy.deepcopy(container, memo)
    drop_ids = {id(memo[id(o.payload)]) for o in objs_in_file
                if o.key() not in keep and id(o.payload) in memo}
    _prune_json(c, drop_ids)
    return json.dumps(c).encode()


def _build_zip(entries: dict[str, bytes]) -> bytes:
    """Inverse of flatten_zip: 'a.zip!/b.json' paths become nested ZIPs."""
    top: dict[str, bytes | dict] = {}
    for path, data in entries.items():
        if "!/" in path:
            head, rest = path.split("!/", 1)
            top.setdefault(head, {})[rest] = data
        else:
            top[path] = data
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in top.items():
            zf.writestr(name, _build_zip(data) if isinstance(data, dict) else data)
    return buf.getvalue()


API_ADDED = "api-added:"      # source prefix for API-only objects added to the bundle


def _api_sm_to_export(api: dict, template: dict) -> dict:
    """Shape an /api/supermetrics/{id} response like an entry of the export's
    supermetrics.json, using an exported super metric as the template."""
    entry = {k: api[k] for k in template if k in api and k not in ("id", "links")}
    entry.setdefault("name", api.get("name"))
    entry.setdefault("formula", api.get("formula"))
    if "resourceKinds" in template and "resourceKinds" not in entry:
        entry["resourceKinds"] = api.get("resourceKinds") or []
    return entry


def _add_api_supermetrics(data, api_sms: list, template: dict) -> set:
    """Insert API-only super metrics into an export supermetrics container
    ({uuid: {...}}, [{id,...}] or {"superMetrics": [...]}). Returns added IDs."""
    added = set()
    lst = None
    if isinstance(data, dict):
        lst = data.get("superMetrics") if isinstance(data.get("superMetrics"), list) else \
            data.get("supermetrics") if isinstance(data.get("supermetrics"), list) else None
    elif isinstance(data, list):
        lst = data
    for o in api_sms:
        entry = _api_sm_to_export(o.payload, template)
        if lst is not None:
            if not any(isinstance(x, dict) and x.get("id") == o.id for x in lst):
                lst.append({"id": o.id, **entry})
            added.add(o.id)
        elif isinstance(data, dict):
            data.setdefault(o.id, entry)
            added.add(o.id)
    return added


def build_import_zip(idx: Index, res: Resolution) -> tuple[bytes, list[str]]:
    """A copy of the original export containing only the selected objects,
    in the exact structure the Content Management import expects."""
    warnings = []
    keep = {k for k, o in res.selected.items() if not o.source.startswith("api:")}
    # super metrics that only the API returned are added to the bundle below
    api_sms = [o for o in res.selected.values()
               if o.kind == "supermetric" and o.source.startswith("api:")]
    sm_template = next((o for o in idx.supermetrics.values()
                        if not o.source.startswith(("api:", API_ADDED))), None)
    for o in res.selected.values():
        if o.source.startswith("api:") and not (o in api_sms and sm_template):
            warnings.append(f"{o.kind} '{o.name}' was fetched via the API, not the "
                            "content export, so it is NOT in the import bundle. Re-create "
                            "it on the target, or run with --dump-index to check how "
                            "the export stores it.")

    by_source = defaultdict(list)
    for o in _all_objects(idx):
        by_source[o.source].append(o)

    # nested containers (per-user dashboard zips etc.) that end up empty are dropped
    def prefixes(path):
        parts = path.split("!/")[:-1]
        return ["!/".join(parts[:i + 1]) + "!/" for i in range(len(parts))]

    had_objects, kept_objects = set(), set()
    for src, objs in by_source.items():
        for pre in prefixes(src):
            had_objects.add(pre)
            if any(o.key() in keep for o in objs):
                kept_objects.add(pre)
    dead_prefixes = had_objects - kept_objects

    out: dict[str, bytes] = {}
    for path, raw in idx.files.items():
        if any(path.startswith(pre) for pre in dead_prefixes):
            continue
        objs = by_source.get(path)
        if objs is None:
            out[path] = raw                         # metadata, .properties, ...
            continue
        if not any(o.key() in keep for o in objs):
            continue                                # nothing we need in this file
        new = _rewrite_source(objs, keep)
        if new is None:
            warnings.append(f"could not filter {path}; included it unchanged")
            new = raw
        out[path] = new
    # dashboardsharings/<user-id> belongs to dashboards/<user-id>; drop orphans
    for path in list(out):
        parts = path.split("/")
        if len(parts) == 2 and parts[0].lower() == "dashboardsharings":
            if not any(p.split("!/")[0] == f"dashboards/{parts[1]}" for p in out):
                del out[path]
    if api_sms and sm_template:
        src = sm_template.source
        if src in out:
            data = json.loads(out[src])
        else:   # no exported super metric was selected: start from an emptied copy
            data = json.loads(_rewrite_source(by_source[src], set()))
        added = _add_api_supermetrics(data, api_sms, sm_template.payload)
        out[src] = json.dumps(data).encode()
        for o in api_sms:
            if o.id in added:
                o.source = API_ADDED + src          # now part of the bundle
        if added:
            log(f"Added {len(added)} super metric(s) found only through the API to the "
                "import bundle: " + ", ".join(o.name for o in api_sms if o.id in added))
    return _build_zip(out), warnings


def _target_tls(args):
    insecure = args.import_insecure or (args.insecure and not args.import_ca_bundle)
    ca = args.import_ca_bundle or (None if args.import_insecure else args.ca_bundle)
    return insecure, ca


def get_target_credentials(args) -> tuple[str, str]:
    """Ask for the target credentials once, with a clearly labelled prompt."""
    if getattr(args, "_target_creds", None):
        return args._target_creds
    user = args.import_user or args.user or input(f"Target ({args.import_to}) username: ")
    pw = args.import_password or os.environ.get("VCFOPS_IMPORT_PASSWORD") \
        or getpass.getpass(f"Target password for {user}@{args.import_to}: ")
    args._target_creds = (user, pw)
    return args._target_creds


def check_target_login(args) -> None:
    """Fail fast on a wrong target password, before a long export runs."""
    user, pw = get_target_credentials(args)
    insecure, ca = _target_tls(args)
    t = OpsClient(args.import_to, insecure=insecure, ca_bundle=ca)
    t.login(user, pw, args.import_auth_source or args.auth_source)
    t.logout()
    log(f"Target login OK ({user}@{args.import_to}).")


# --------------------------------------------------------------------------- #
#  Policy enablement (super metrics + custom profiles) on the target
# --------------------------------------------------------------------------- #
DEFAULT_PROFILE_KINDS = "VMWARE:ClusterComputeResource,VMWARE:Datastore,VMWARE:StoragePod"
# Fallback guesses for GET /api/policies/{id}/settings?type=... when the instance's
# own API spec can't be read. Only profile/capacity-wide types are accepted, so a
# narrower type (e.g. allocation only) can never be mistaken for "no profiles set".
SETTINGS_TYPE_CANDIDATES = (
    "CAPACITY_CUSTOM_PROFILE",          # confirmed on VCF Operations 9.x
    "CUSTOM_PROFILE", "CUSTOM_PROFILES",
    "CAPACITY_CUSTOM_PROFILES", "CUSTOM_PROFILE_SETTINGS", "CUSTOMPROFILE",
    "customProfile", "customProfiles", "customProfileSettings", "custom_profile",
    "CAPACITY", "capacity", "CAPACITY_SETTINGS", "capacitySettings",
)
SPEC_PATHS = ("/doc/swagger.json", "/doc/openapi.json", "/api-docs", "/v3/api-docs",
              "/v2/api-docs", "/doc/api-docs", "/docs/swagger.json", "/doc/swagger.yaml")


def _acceptable_type(value: str) -> bool:
    v = value.lower().replace("_", "")
    return "profile" in v or v in ("capacity", "capacitysettings")


def discover_settings_types(t: OpsClient, debug: bool) -> list[str]:
    """Read the instance's OpenAPI/Swagger spec and return the enum values of the
    'type' parameter of GET /api/policies/{id}/settings (profile-related first)."""
    for path in SPEC_PATHS:
        try:
            r = t.request("GET", path)
        except ApiError:
            continue
        if r.status_code != 200:
            continue
        try:
            spec = r.json()
        except ValueError:
            continue
        values = []
        for pth, ops in (spec.get("paths") or {}).items():
            if not re.search(r"/policies/\{[^}]+\}/settings$", pth):
                continue
            for prm in (ops.get("get") or {}).get("parameters") or []:
                if isinstance(prm, dict) and prm.get("name") == "type":
                    sch = prm.get("schema") or prm
                    items = sch.get("items") or {}
                    values = items.get("enum") or sch.get("enum") or []
        if debug:
            log(f"[debug] API spec found at {path}; settings type values: {values}")
        if values:
            return sorted(values, key=lambda v: (not _acceptable_type(v), v))
    if debug:
        log("[debug] could not read the API spec; falling back to guessed type values")
    return []


@dataclass
class EnableItem:
    kind: str                     # supermetric | customprofile
    id: str
    name: str
    resource_kinds: list = field(default_factory=list)   # [(adapterKind, resourceKind)]


def _sm_resource_kinds(payload) -> list:
    """Object types a super metric is assigned to, from export or API JSON."""
    out = []
    if not isinstance(payload, dict):
        return out
    for rk in payload.get("resourceKinds") or payload.get("resourceKindKeys") or []:
        if isinstance(rk, dict):
            a = rk.get("adapterKindKey") or rk.get("adapterKind")
            r = rk.get("resourceKindKey") or rk.get("resourceKind")
            if a and r:
                out.append((a, r))
    return out


def collect_enable_items(zip_bytes: bytes, only_keys: set | None) -> list[EnableItem]:
    idx = index_export(flatten_zip(zip_bytes))
    items = []
    for o in idx.supermetrics.values():
        if only_keys is None or o.key() in only_keys:
            items.append(EnableItem("supermetric", o.id, o.name, _sm_resource_kinds(o.payload)))
    for o in idx.customprofiles.values():
        if only_keys is None or o.key() in only_keys:
            items.append(EnableItem("customprofile", o.id, o.name))
    return items


def _resolve_on_target(t: OpsClient, it: EnableItem) -> str | None:
    """Return the item's ID on the target (normally unchanged by import)."""
    if it.kind == "supermetric":
        sm = t.get_json(f"/api/supermetrics/{it.id}")
        if not sm:
            lst = t.get_json("/api/supermetrics", name=it.name) or {}
            sm = next((x for x in lst.get("superMetrics", []) if x.get("name") == it.name), None)
        if not sm:
            return None
        if not it.resource_kinds:
            it.resource_kinds = _sm_resource_kinds(sm)
        return sm.get("id") or it.id
    prof = t.get_json(f"/api/resources/profiles/{it.id}")
    if prof:
        return it.id
    for pid, pr in _extract_profiles(t.get_json("/api/resources/profiles") or {}):
        if _profile_name(pr) == it.name:
            return pid
    return None


def _http_ok(r: Response) -> bool:
    return 200 <= r.status_code < 300


class PolicyEnabler:
    def __init__(self, t: OpsClient, backup_dir: Path, profile_kinds: list, dry_run: bool,
                 debug: bool = False):
        self.t, self.backup_dir, self.profile_kinds, self.dry = t, backup_dir, profile_kinds, dry_run
        self.debug = debug
        self.type_override = None
        self.applied_keys: set = set()      # policies re-imported in this run
        self.applied_names: set = set()
        self._candidates = None
        self.no_valid_type = False
        self.settings_type = None
        self.report: list[tuple[str, str, str]] = []     # (policy, what, outcome)
        self.failures = 0

    def note(self, policy, what, outcome, failed=False):
        self.report.append((policy, what, outcome))
        self.failures += failed

    def active_policies(self, only_names: list[str]) -> list[dict]:
        pol = (self.t.get_json("/api/policies", activesOnly="true") or {}).get("policySummaries", [])
        if only_names:
            wanted = {n.lower() for n in only_names}
            pol = [p for p in pol if p.get("name", "").lower() in wanted or p.get("id") in only_names]
        return pol

    # ---- custom profiles: documented policy settings API -------------------
    def _type_candidates(self) -> list[str]:
        if self.settings_type:
            return [self.settings_type]
        if self.type_override:
            return [self.type_override]
        if self._candidates is None:
            found = [v for v in discover_settings_types(self.t, self.debug)
                     if _acceptable_type(v)]
            self._candidates = found + [c for c in SETTINGS_TYPE_CANDIDATES if c not in found]
        return self._candidates

    def _get_capacity(self, pid, adapter, kind):
        if self.no_valid_type:
            raise ApiError(400, "no accepted settings type", "/api/policies/{id}/settings")
        last = None
        for ty in list(self._type_candidates()):
            r = self.t.request("GET", f"/api/policies/{pid}/settings",
                               params={"type": ty, "includeInherited": "true",
                                       "adapterKind": adapter, "resourceKind": kind})
            if self.debug:
                log(f"[debug] GET settings policy={pid} type={ty} {adapter}/{kind} -> "
                    f"{r.status_code}\n[debug]   {r.text[:3000]}")
            if r.status_code == 200:
                self.settings_type = ty
                return r.json()
            last = r
            if "Cannot convert" in r.text and self._candidates and ty in self._candidates:
                self._candidates.remove(ty)          # invalid enum value: never retry it
            elif not self.settings_type:
                # value accepted but this request failed for another reason
                # (e.g. unsupported object type): keep it, report, move on
                self.settings_type = ty if "Cannot convert" not in r.text else None
                break
        if not self.settings_type and not self.type_override and not self._candidates:
            self.no_valid_type = True
        raise ApiError(last.status_code, last.text, f"/api/policies/{pid}/settings")

    @staticmethod
    def _profile_ids(settings, adapter, kind) -> tuple[list, bool]:
        """(current profile IDs, found_entry) for one object type."""
        cap = ((settings or {}).get("capacitySettings") or {}).get("capacity") or {}
        for e in cap.get("customProfileSettings") or []:
            rk = e.get("resourceKindKey") or {}
            if (rk.get("adapterKind"), rk.get("resourceKind")) in ((adapter, kind), (None, None)):
                return list((e.get("capacityCustomProfile") or {}).get("customProfileIds") or []), True
        return [], False

    def enable_profiles(self, pol: dict, prof_ids: dict[str, str]):
        pid, pname = pol["id"], pol.get("name", pol["id"])
        for adapter, kind in self.profile_kinds:
            label = f"custom profiles on {kind}"
            try:
                cur = self._get_capacity(pid, adapter, kind)
            except ApiError as e:
                why = ("this build accepts none of the known settings types; "
                       "see --settings-type" if self.no_valid_type
                       else f"could not read settings ({e.status})")
                self.note(pname, label, f"{why}; skipped", True)
                continue
            existing, _ = self._profile_ids(cur, adapter, kind)
            missing = [i for i in prof_ids if i not in existing]
            if not missing:
                self.note(pname, label, "already enabled")
                continue
            names = ", ".join(prof_ids[i] for i in missing)
            if self.dry:
                self.note(pname, label, f"would enable: {names}")
                continue
            self._backup(f"{pname}-settings-{kind}.json", json.dumps(cur, indent=2).encode())
            # policyId / inherited are read-only: the server rejects them unless null.
            # Sending explicit IDs makes the policy override its parent for this type.
            body = {"capacitySettings": {"capacity": {"customProfileSettings": [{
                "resourceKindKey": {"adapterKind": adapter, "resourceKind": kind},
                "capacityCustomProfile": {"customProfileIds": existing + missing}}]}}}
            r = self.t.request("PATCH", f"/api/policies/{pid}/settings", json_body=body)
            if self.debug:
                log(f"[debug] PATCH settings policy={pid} body={json.dumps(body)}\n"
                    f"[debug]   -> {r.status_code} {r.text[:1000]}")
            if not _http_ok(r):
                self.note(pname, label, f"update failed ({r.status_code}): {r.text[:200]}", True)
                continue
            after, _ = self._profile_ids(self._get_capacity(pid, adapter, kind), adapter, kind)
            if all(i in after for i in missing):
                self.note(pname, label, f"enabled: {names}")
            else:
                self.note(pname, label, "update accepted but not visible on re-read", True)

    # ---- super metrics: policy export -> edit XML -> policy import ----------
    def _backup(self, name, data: bytes):
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        base = f"{time.strftime('%Y%m%d-%H%M%S')}-{safe_name(name)}"
        path, n = self.backup_dir / base, 2
        stem, dot, ext = base.rpartition(".") if "." in base else (base, "", "")
        while path.exists():                     # never overwrite an earlier backup
            path = self.backup_dir / f"{stem}-{n}{dot}{ext}"
            n += 1
        path.write_bytes(data)

    def _export_policy(self, pid) -> bytes:
        r = self.t.request("GET", "/api/policies/export", params={"id": pid},
                           headers={"Accept": "application/zip, application/octet-stream, */*"})
        if r.status_code != 200 or not r.content.startswith(b"PK"):
            raise ApiError(r.status_code, r.text[:300], "/api/policies/export")
        return r.content

    @staticmethod
    def _find_policy_el(root, pid):
        pols = [e for e in root.iter() if _local(e.tag) == "policy"]
        for e in pols:
            if pid in (e.get("key"), e.get("id"), e.get("policyId")):
                return e
        return pols[0] if len(pols) == 1 else None

    @staticmethod
    def _sm_attr_names(pol_els) -> tuple[str, str]:
        """Attribute names used on <SuperMetrics> (mimics the file's own)."""
        for pol_el in pol_els:
            for g in pol_el.iter():
                if _local(g.tag) == "supermetrics" and g.attrib:
                    keys = list(g.attrib)
                    return (next((k for k in keys if "adapter" in k.lower()), "adapterKind"),
                            next((k for k in keys if "resource" in k.lower()), "resourceKind"))
        return "adapterKind", "resourceKind"

    @staticmethod
    def _sm_state(pol_el, sm_id, adapter, kind, a_attr, r_attr):
        """True / False if the policy itself enables / disables the super metric
        for that object type, None if it has no entry (so it inherits)."""
        for pkg in (c for c in pol_el if _local(c.tag) == "packagesettings"):
            for g in pkg:
                if _local(g.tag) != "supermetrics":
                    continue
                if g.get(a_attr) not in (adapter, None) or g.get(r_attr) != kind:
                    continue
                for c in g:
                    if _local(c.tag) == "supermetric" and c.get("id") == sm_id:
                        return c.get("enabled", "").lower() == "true"
        return None

    @classmethod
    def _parents(cls, root, pol_el):
        """Parent policies of pol_el that are included in the same export file."""
        by_key = {e.get("key"): e for e in root.iter()
                  if _local(e.tag) == "policy" and e.get("key")}
        seen, cur = set(), pol_el
        while cur is not None and cur.get("parentPolicy") and cur.get("parentPolicy") not in seen:
            seen.add(cur.get("parentPolicy"))
            cur = by_key.get(cur.get("parentPolicy"))
            if cur is not None:
                yield cur

    @classmethod
    def _apply_supermetrics(cls, root, pol_el, sms: list[EnableItem]):
        """Enable super metrics in pol_el. Returns (changed, explicit, inherited):
        changed   - "name on kind" entries added or switched on
        explicit  - (sm, kind) pairs the policy itself now enables
        inherited - {sm name: (parent name, parent key)} enabled through a parent"""
        parents = list(cls._parents(root, pol_el))
        a_attr, r_attr = cls._sm_attr_names([pol_el] + parents)
        ns = pol_el.tag[:-len(_local(pol_el.tag))] if "}" in pol_el.tag else ""
        changed, explicit, inherited = [], [], {}
        pkg = next((c for c in pol_el if _local(c.tag) == "packagesettings"), None)
        for sm in sms:
            for adapter, kind in sm.resource_kinds:
                state = cls._sm_state(pol_el, sm.id, adapter, kind, a_attr, r_attr)
                if state is None:
                    src = next(((p, st) for p in parents
                                for st in [cls._sm_state(p, sm.id, adapter, kind, a_attr, r_attr)]
                                if st is not None), None)
                    if src and src[1]:
                        inherited[sm.name] = (src[0].get("name") or src[0].get("key"),
                                              src[0].get("key"))
                        continue
                if state is True:
                    explicit.append((sm, kind))
                    continue
                # needs a local entry: create <PackageSettings> if the policy has none,
                # after any <PolicySettings> elements (the order VCF Operations exports)
                if pkg is None:
                    pkg = ET.Element(ns + "PackageSettings")
                    kids = list(pol_el)
                    last_ps = max((i for i, c in enumerate(kids)
                                   if _local(c.tag) == "policysettings"), default=len(kids) - 1)
                    pol_el.insert(last_ps + 1, pkg)
                grp = next((g for g in pkg if _local(g.tag) == "supermetrics"
                            and g.get(a_attr) == adapter and g.get(r_attr) == kind), None)
                if grp is None:
                    grp = ET.SubElement(pkg, ns + "SuperMetrics", {a_attr: adapter, r_attr: kind})
                el = next((c for c in grp if _local(c.tag) == "supermetric"
                           and c.get("id") == sm.id), None)
                if el is None:
                    ET.SubElement(grp, ns + "SuperMetric", {"enabled": "true", "id": sm.id})
                else:
                    el.set("enabled", "true")
                changed.append(f"{sm.name} on {kind}")
                explicit.append((sm, kind))
        return changed, explicit, inherited

    @staticmethod
    def _sm_enabled_in(zip_bytes, pid, pairs) -> bool:
        """Re-export check: the policy itself enables each (sm, kind) pair."""
        for name, raw in flatten_zip(zip_bytes).items():
            if not name.lower().endswith(".xml"):
                continue
            try:
                root = ET.fromstring(raw)
            except ET.ParseError:
                continue
            pol = PolicyEnabler._find_policy_el(root, pid)
            if pol is None:
                continue
            a_attr, r_attr = PolicyEnabler._sm_attr_names([pol])
            return all(PolicyEnabler._sm_state(pol, sm.id, a, kind, a_attr, r_attr) is True
                       for sm, kind in pairs
                       for a in [next(ad for ad, k in sm.resource_kinds if k == kind)])
        return False

    def enable_supermetrics(self, pol: dict, sms: list[EnableItem]):
        pid, pname = pol["id"], pol.get("name", pol["id"])
        label = "super metrics"
        try:
            original = self._export_policy(pid)
        except ApiError as e:
            self.note(pname, label, f"policy export failed ({e.status}); skipped", True)
            return
        files = flatten_zip(original)
        target_file, pol_el = None, None
        changed, explicit, inherited = [], [], {}
        for name, raw in files.items():
            if not name.lower().endswith(".xml"):
                continue
            try:
                _register_namespaces(raw)
                root = ET.fromstring(raw)
            except ET.ParseError:
                continue
            pol_el = self._find_policy_el(root, pid)
            if pol_el is None:
                continue
            changed, explicit, inherited = self._apply_supermetrics(root, pol_el, sms)
            target_file = (name, root)
            break
        if target_file is None:
            self._backup(f"{pname}-UNCHANGED.zip", original)
            self.note(pname, label, "policy not found in its own export; left unchanged", True)
            return
        changed_names = {c.rsplit(" on ", 1)[0] for c in changed}
        # Already listed in this policy: still applied, because re-importing (replacing)
        # a super metric drops it from VCF Operations' in-memory policy cache while the
        # stored policy still says enabled (Broadcom KB 313016).
        listed = sorted({sm.name for sm, _k in explicit if sm.name not in changed_names})
        inh_txt = "; ".join(f"{n} (from {pn})" for n, (pn, _k) in sorted(inherited.items()))
        parents_applied = all(k in self.applied_keys for _pn, k in inherited.values())

        def outcome(prefix_enable, prefix_listed, prefix_inh):
            parts = []
            if changed:
                parts.append(prefix_enable + "; ".join(changed))
            if listed:
                parts.append(prefix_listed + "; ".join(listed))
            if inherited:
                parts.append(prefix_inh + inh_txt)
            return " | ".join(parts)

        # Everything inherited from a parent this run already applied: nothing to do.
        if not explicit and inherited and parents_applied:
            self.note(pname, label, "inherited from its parent policy, which was applied "
                      "above; left unchanged: " + inh_txt)
            return
        if self.dry:
            self.note(pname, label, outcome("would enable: ",
                                            "would re-apply (already listed in the policy): ",
                                            "inherited: "))
            return
        self._backup(f"{pname}-before.zip", original)
        name, root = target_file
        files[name] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        new_zip = _build_zip(files)
        boundary = "----vcfops" + uuid.uuid4().hex
        body = b"".join([b"--", boundary.encode(), b"\r\n",
                         b'Content-Disposition: form-data; name="policy"; filename="policy.zip"\r\n',
                         b"Content-Type: application/zip\r\n\r\n", new_zip, b"\r\n",
                         b"--", boundary.encode(), b"--\r\n"])
        r = self.t.request("POST", "/api/policies/import", params={"forceImport": "true"},
                           raw_body=body,
                           headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        if not _http_ok(r):
            self.note(pname, label, f"policy import failed ({r.status_code}): {r.text[:200]}; "
                      f"original saved in {self.backup_dir}", True)
            return
        self.applied_keys.add(pid)
        self.applied_names.add(pname)
        try:
            ok = (not explicit) or self._sm_enabled_in(self._export_policy(pid), pid, explicit)
        except ApiError:
            ok = False
        if ok:
            self.note(pname, label, outcome("enabled: ",
                                            "re-applied (were already listed in the policy): ",
                                            "inherited: "))
        else:
            self.note(pname, label, "import accepted but change not visible on re-export; "
                      f"original saved in {self.backup_dir}", True)


def enable_in_policies(t: OpsClient, args, items: list[EnableItem]) -> int:
    kinds = []
    for pair in args.profile_object_types.split(","):
        if ":" in pair:
            a, k = pair.strip().split(":", 1)
            kinds.append((a, k))
    pe = PolicyEnabler(t, Path(args.out) / "policy-backups", kinds, args.dry_run,
                       debug=args.debug_policies)
    pe.type_override = args.settings_type

    sms, prof_ids, missing = [], {}, []
    for it in items:
        if args.dry_run and not args.skip_import:
            tid = it.id                     # content not imported yet in a dry run
        else:
            try:
                tid = _resolve_on_target(t, it)
            except ApiError:
                tid = None
        if tid is None:
            missing.append(it)
            continue
        it.id = tid
        if it.kind == "supermetric":
            if it.resource_kinds:
                sms.append(it)
            else:
                pe.note("-", f"super metric '{it.name}'",
                        "has no object types assigned; nothing to enable", True)
        else:
            prof_ids[tid] = it.name
    for it in missing:
        pe.note("-", f"{it.kind} '{it.name}'", "not found on the target; skipped", True)

    policies = pe.active_policies(args.policy)
    if not policies:
        print("No matching active policies found on the target.")
        return 1
    print(f"\nPolicy changes ({'dry run' if args.dry_run else 'applying'}) in "
          f"{len(policies)} active polic{'y' if len(policies) == 1 else 'ies'}:")
    reimport = getattr(args, "reimport_policies_for_supermetrics", False)
    policies = sorted(policies, key=lambda p: not p.get("defaultPolicy"))   # parents first
    for pol in policies:
        if sms and reimport:
            pe.enable_supermetrics(pol, sms)
        if prof_ids:
            pe.enable_profiles(pol, prof_ids)
    if sms and not reimport:
        # No API enables a single super metric in a policy; the only automated route
        # re-imports the whole policy, which re-saves every super metric in it.
        # By default leave policies alone and tell the user what to enable.
        for sm in sms:
            kinds = ", ".join(k for _a, k in sm.resource_kinds)
            pe.note("-", f"super metric '{sm.name}'",
                    f"left unchanged: enable it in the policy editor ({kinds})")
    width = max((len(p) for p, _, _ in pe.report), default=6)
    for pol, what, outcome in pe.report:
        print(f"  {pol:{width}}  {what:42} {outcome}")
    args._policy_report = pe.report
    if pe.no_valid_type:
        print("\nThe policy settings API rejected every 'type' value tried. In the target's UI "
              "open Developer Center > API documentation, find GET /api/policies/{id}/settings, "
              "and re-run with --settings-type <value from the 'type' list>.")
    if pe.failures:
        print(f"{pe.failures} policy change(s) need attention (see above). "
              f"Backups of anything changed are in {pe.backup_dir}")
        return 1
    return 0


CONTENT_LABELS = [("dashboard", "Dashboards"), ("view", "Views"),
                  ("supermetric", "Super metrics"), ("customgroup", "Custom groups"),
                  ("customprofile", "Custom profiles"), ("configfile", "Config files")]


def describe_bundle(zip_bytes: bytes, only_keys: set | None = None) -> dict[str, list[Obj]]:
    """Every object in an import bundle (or a full export), grouped by kind."""
    idx = index_export(flatten_zip(zip_bytes))
    groups = {k: [] for k, _ in CONTENT_LABELS}
    for table in (idx.dashboards, idx.views, idx.supermetrics, idx.customgroups,
                  idx.customprofiles, idx.configfiles):
        for o in table.values():
            if only_keys is None or o.key() in only_keys:
                groups[o.kind].append(o)
    for v in groups.values():
        v.sort(key=lambda o: o.name.lower())
    return groups


def format_contents(groups: dict[str, list[Obj]], indent: str = "  ") -> list[str]:
    lines = []
    for kind, label in CONTENT_LABELS:
        objs = groups.get(kind, [])
        lines.append(f"{indent}{label} ({len(objs)})")
        if not objs:
            lines.append(f"{indent}    (none)")
        for o in objs:
            ident = (PurePosixPath(o.source.split("!/")[-1]).as_posix()
                     if kind == "configfile" else o.id)
            lines.append(f"{indent}    {o.name}   [{ident}]")
    return lines


def write_import_report(args, groups, status: str, import_states: list[str]) -> Path:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"import-report-{time.strftime('%Y%m%d-%H%M%S')}.txt"
    lines = [f"VCF Operations import report - {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
             f"Target:  {args.import_to}",
             f"Bundle:  {args.import_zip or '(built in this run)'}",
             f"Result:  {status}", ""]
    if import_states:
        lines += ["Content import status:"] + [f"  {x}" for x in import_states] + [""]
    heading = ("Content in bundle (not imported in this run - --skip-import):"
               if args.skip_import else "Imported content:")
    lines += [heading] + format_contents(groups) + [""]
    report = getattr(args, "_policy_report", None)
    if report:
        lines.append("Policy changes:")
        width = max(len(p) for p, _, _ in report)
        lines += [f"  {p:{width}}  {w:42} {o}" for p, w, o in report]
    path.write_text("\n".join(lines) + "\n")
    return path



def run_import(args, zip_bytes: bytes, summary: list[str],
               only_keys: set | None = None) -> int:
    insecure, ca = _target_tls(args)
    print(f"\nTarget: {args.import_to}")
    for line in summary:
        print(f"  {line}")
    if not args.skip_import:
        print(f"  overwrite existing content: {'no' if args.no_overwrite else 'yes'}")
    groups = describe_bundle(zip_bytes, only_keys)
    print("\nContent in this bundle:")
    print("\n".join(format_contents(groups)))
    import_states: list[str] = []

    items = collect_enable_items(zip_bytes, only_keys) if args.enable_in_policies else []
    if getattr(args, "no_profiles", False):
        items = [i for i in items if i.kind != "customprofile"]
    user, pw = get_target_credentials(args)
    target = OpsClient(args.import_to, insecure=insecure, ca_bundle=ca)
    rc = 0
    try:
        target.login(user, pw, args.import_auth_source or args.auth_source)
        if args.enable_in_policies:
            pols = PolicyEnabler(target, Path("."), [], True).active_policies(args.policy)
            n_sm = sum(i.kind == "supermetric" for i in items)
            n_pr = sum(i.kind == "customprofile" for i in items)
            reimp = getattr(args, "reimport_policies_for_supermetrics", False)
            what = (f"{n_sm} super metric(s), {n_pr} custom profile(s)" if reimp
                    else f"{n_pr} custom profile(s)")
            print(f"  enable in policies: {what} in "
                  f"{len(pols)} active polic{'y' if len(pols) == 1 else 'ies'}: "
                  + ", ".join(p.get("name", "?") for p in pols))
            if n_sm and not reimp:
                print(f"    super metrics: {n_sm} listed for you to enable; policies are not "
                      "re-imported (see --reimport-policies-for-supermetrics)")
            elif n_sm:
                print("    WARNING: each policy is re-imported, which re-saves every super "
                      "metric already enabled in it")
            if n_pr:
                print(f"    profile object types: {args.profile_object_types}")
        if args.dry_run:
            print("Dry run: nothing will be changed.")
            if args.enable_in_policies:
                return enable_in_policies(target, args, items)
            return 0
        if not args.yes:
            if not sys.stdin.isatty():
                raise SystemExit("Refusing to make changes without confirmation; pass --yes.")
            if input("Proceed? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Cancelled.")
                return 1

        if not args.skip_import:
            st = target.import_content(zip_bytes, force=not args.no_overwrite,
                                       enc_password=args.encryption_password)
            summaries = st.get("operationSummaries") or []
            failed = [x for x in summaries if (x.get("state") or "").upper() != "FINISHED"]
            errors = st.get("errorMessages") or []
            print("\nImport result:")
            for x in summaries:
                print(f"  {x.get('contentType', '?'):18} {x.get('state')}")
                import_states.append(f"{x.get('contentType', '?'):18} {x.get('state')}")
            if not summaries:
                print(f"  overall: {st.get('state', 'unknown')}")
            for e in errors:
                print(f"  ERROR: {e}")
            if failed or errors:
                print("Import finished with problems (see above); policy changes skipped.")
                rp = write_import_report(args, groups, "FAILED - see content import status",
                                         import_states + [f"ERROR: {e}" for e in errors])
                print(f"Report written to {rp}")
                return 1
            print("Import completed.")

        if args.enable_in_policies:
            rc = enable_in_policies(target, args, items)
        else:
            print("Tip: add --enable-in-policies to switch the super metrics and custom "
                  "profiles on in the target's active policies.")
        status = ("policy changes only" if args.skip_import else "imported") + \
                 ("" if rc == 0 else " - some policy changes need attention")
        rp = write_import_report(args, groups, status, import_states)
        print(f"\nReport written to {rp}")
        print("Re-pin any environment-specific objects listed in manifest.json.")
        return rc
    finally:
        target.logout()


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #
def pick_dashboards(idx: Index, wanted: list[str]) -> list[Obj]:
    found = []
    for w in wanted:
        wl = w.lower()
        exact = [d for d in idx.dashboards.values()
                 if d.id.lower() == wl or d.name.lower() == wl]
        if not exact:
            partial = [d for d in idx.dashboards.values() if wl in d.name.lower()]
            if len(partial) == 1:
                exact = partial
            elif partial:
                names = "\n  ".join(sorted(f"{d.name}  ({d.id})" for d in partial))
                raise SystemExit(f"'{w}' matches several dashboards:\n  {names}\n"
                                 "Use the exact name or the ID.")
        if not exact:
            raise SystemExit(f"Dashboard '{w}' not found in the export. "
                             "Run with --list to see what is available, or try "
                             "--scope ALL if it is an out-of-the-box dashboard.")
        if len(exact) > 1:
            names = "\n  ".join(f"{d.name}  ({d.id}) from {d.source}" for d in exact)
            raise SystemExit(f"'{w}' is ambiguous (same name, different owners?):\n"
                             f"  {names}\nUse the dashboard ID instead.")
        found.append(exact[0])
    return found


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Export VCF Operations dashboards with all their dependencies.",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("Usage")[1])
    src = ap.add_argument_group("source")
    src.add_argument("--host", help="VCF Operations FQDN or URL")
    src.add_argument("-u", "--user")
    src.add_argument("-p", "--password", help="or set VCFOPS_PASSWORD")
    src.add_argument("--auth-source", help="auth source name for LDAP/vIDM/SSO users")
    src.add_argument("--from-zip", help="skip the API and analyse an existing export ZIP")
    tls = src.add_mutually_exclusive_group()
    tls.add_argument("--ca-bundle", help="CA bundle for the VCF Operations certificate")
    tls.add_argument("-k", "--insecure", action="store_true",
                     help="skip TLS verification (lab use only)")

    what = ap.add_argument_group("what to export")
    what.add_argument("-d", "--dashboard", action="append", default=[],
                      help="dashboard name or ID (repeatable)")
    what.add_argument("--list", action="store_true", help="list dashboards and exit")
    what.add_argument("--scope", choices=["CUSTOM", "ALL"], default="CUSTOM",
                      help="CUSTOM (default) or ALL to include out-of-the-box content")
    what.add_argument("--content-types", default=",".join(DEFAULT_CONTENT_TYPES),
                      help="comma-separated content types to export")
    what.add_argument("--no-follow-dashboards", action="store_true",
                      help="don't pull in dashboards that are only linked/navigated to")
    what.add_argument("--no-live-lookup", action="store_true",
                      help="don't query the API for unresolved IDs")
    what.add_argument("--encryption-password",
                      help="only needed if you add sensitive content types")

    imp = ap.add_argument_group("import into another instance")
    imp.add_argument("--import-to", metavar="HOST",
                     help="after exporting, import the bundle into this instance")
    imp.add_argument("--show-bundle", metavar="FILE",
                     help="list everything in an import bundle (or export ZIP) and exit")
    imp.add_argument("--import-zip", metavar="FILE",
                     help="import an existing bundle (e.g. import-bundle.zip) without "
                          "exporting; needs --import-to")
    imp.add_argument("--import-user", help="target username (default: same as -u)")
    imp.add_argument("--same-password", action="store_true",
                     help="use the source password for the target too (no second prompt)")
    imp.add_argument("--import-password", help="or set VCFOPS_IMPORT_PASSWORD")
    imp.add_argument("--import-auth-source", help="target auth source")
    itls = imp.add_mutually_exclusive_group()
    itls.add_argument("--import-ca-bundle", help="CA bundle for the target certificate")
    itls.add_argument("--import-insecure", action="store_true",
                      help="skip TLS verification on the target "
                           "(inherited from -k if not set)")
    imp.add_argument("--import-full", action="store_true",
                     help="upload the complete export instead of the filtered bundle")
    imp.add_argument("--no-overwrite", action="store_true",
                     help="keep existing content on the target (force=false)")
    imp.add_argument("--dry-run", action="store_true",
                     help="build the bundle and test the target login, but don't upload")
    imp.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")

    pol = ap.add_argument_group("enable in target policies")
    pol.add_argument("--enable-in-policies", action="store_true",
                     help="after import, enable the bundle's custom profiles in the target's "
                          "active policies, and list its super metrics for you to enable")
    pol.add_argument("--skip-import", action="store_true",
                     help="don't import content; only apply --enable-in-policies "
                          "(for content that is already on the target)")
    pol.add_argument("--no-profiles", action="store_true",
                     help="don't change custom profiles in policies (use with "
                          "--reimport-policies-for-supermetrics to do super metrics only)")
    pol.add_argument("--reimport-policies-for-supermetrics", action="store_true",
                     help="also enable the imported super metrics by exporting, editing and "
                          "re-importing each policy. This re-saves (and re-timestamps) every "
                          "super metric already enabled in those policies. Off by default.")
    pol.add_argument("--settings-type", metavar="VALUE",
                     help="value for the 'type' parameter of GET /api/policies/{id}/settings "
                          "(shown in Developer Center > API documentation on the instance); "
                          "normally discovered automatically")
    pol.add_argument("--debug-policies", action="store_true",
                     help="print the raw policy-settings API requests and responses")
    pol.add_argument("--policy", action="append", default=[], metavar="NAME",
                     help="limit to these active policies (name or ID, repeatable)")
    pol.add_argument("--profile-object-types", default=DEFAULT_PROFILE_KINDS,
                     metavar="ADAPTER:KIND,...",
                     help=f"object types to enable custom profiles on "
                          f"(default: {DEFAULT_PROFILE_KINDS})")

    ap.add_argument("-o", "--out", default="./vcfops-export", help="output directory")
    ap.add_argument("--dump-index", action="store_true",
                    help="print every object found in the export (debugging)")
    args = ap.parse_args(argv)

    if args.show_bundle:
        data = Path(args.show_bundle).read_bytes()
        print(f"Contents of {args.show_bundle}:")
        print("\n".join(format_contents(describe_bundle(data))))
        return 0

    if args.import_zip:
        if not args.import_to:
            ap.error("--import-zip needs --import-to HOST")
        data = Path(args.import_zip).read_bytes()
        if not data.startswith(b"PK"):
            ap.error(f"{args.import_zip} is not a ZIP file")
        if args.skip_import and not args.enable_in_policies:
            ap.error("--skip-import only makes sense with --enable-in-policies")
        return run_import(args, data, [f"bundle: {args.import_zip}"])

    if not args.from_zip and not args.host:
        ap.error("--host is required unless --from-zip or --import-zip is used")
    if not (args.dashboard or args.list or args.dump_index):
        ap.error("give --dashboard NAME, or --list")
    if args.import_to and not args.dashboard and not args.import_full:
        ap.error("--import-to needs --dashboard (or --import-full)")

    client = None
    raw_zip = None
    try:
        if args.from_zip:
            raw_zip = Path(args.from_zip).read_bytes()
            if args.import_to:
                check_target_login(args)
        else:
            user = args.user or input(f"Source ({args.host}) username: ")
            pw = args.password or os.environ.get("VCFOPS_PASSWORD") \
                or getpass.getpass(f"Source password for {user}@{args.host}: ")
            client = OpsClient(args.host, insecure=args.insecure, ca_bundle=args.ca_bundle)
            client.login(user, pw, args.auth_source)
            if args.import_to and args.same_password and not args.import_password:
                args.import_password = pw
            if args.import_to:
                check_target_login(args)
            types = [t.strip().upper() for t in args.content_types.split(",") if t.strip()]
            raw_zip = client.export_content(types, args.scope, args.encryption_password)

        files = flatten_zip(raw_zip)
        idx = index_export(files)
        log(f"Indexed: {len(idx.dashboards)} dashboards, {len(idx.views)} views, "
            f"{len(idx.supermetrics)} super metrics, {len(idx.customgroups)} custom groups, "
            f"{len(idx.customprofiles)} custom profiles, "
            f"{len(idx.configfiles)} config files.")

        if args.dump_index:
            for kind, table in (("dashboard", idx.dashboards), ("view", idx.views),
                                ("supermetric", idx.supermetrics),
                                ("customgroup", idx.customgroups),
                                ("customprofile", idx.customprofiles),
                                ("configfile", idx.configfiles)):
                for o in sorted(table.values(), key=lambda x: x.name.lower()):
                    print(f"{kind:12} {o.id:40} {o.name}   [{o.source}]")
            if not args.dashboard:
                return 0

        if args.list:
            for d in sorted(idx.dashboards.values(), key=lambda x: x.name.lower()):
                print(f"{d.id}  {d.name}")
            if not args.dashboard:
                return 0

        roots = pick_dashboards(idx, args.dashboard)
        res = resolve(roots, idx, follow_dashboards=not args.no_follow_dashboards)
        info = {} if args.no_live_lookup else enrich_unresolved(client, res, idx)

        bdir, import_zip, import_warnings = build_bundle(
            Path(args.out), roots, res, idx, info, raw_zip)

        counts = defaultdict(int)
        for o in res.selected.values():
            counts[o.kind] += 1
        print(f"\nExported to {bdir.resolve()}")
        for kind in ("dashboard", "view", "supermetric", "customgroup", "customprofile",
                     "configfile"):
            print(f"  {kind + 's':14} {counts.get(kind, 0)}")
        pinned = [u for u, n in info.items() if n.startswith("pinned")]
        unknown = [u for u in res.unresolved if u not in pinned]
        if pinned:
            print(f"  pinned objects {len(pinned)} (environment-specific; see manifest.json)")
        if unknown:
            print(f"  unresolved     {len(unknown)} ID(s) - see manifest.json "
                  "(often OOTB content; re-run with --scope ALL to capture it)")
        for w in import_warnings:
            print(f"  WARNING: {w}")

        if args.import_to:
            if client:          # release the source token before touching the target
                client.logout()
                client = None
            payload = raw_zip if args.import_full else import_zip
            in_bundle, missing = defaultdict(int), defaultdict(int)
            for o in res.selected.values():
                (missing if o.source.startswith("api:") else in_bundle)[o.kind] += 1
            kinds = ("dashboard", "view", "supermetric", "customgroup",
                     "customprofile", "configfile")
            summary = [f"{in_bundle[k]:3} {k}s" for k in kinds if in_bundle[k]]
            summary += [f"{missing[k]:3} {k}s NOT included (see warnings above)"
                        for k in kinds if missing[k]]
            if args.import_full:
                summary = ["the COMPLETE export (all exported content types)"]
            if pinned:
                summary.append(f"{len(pinned)} pinned object(s) will need re-pinning")
            only = None if args.import_full else {
                k for k, o in res.selected.items() if not o.source.startswith("api:")}
            return run_import(args, payload, summary, only)
        return 0
    finally:
        if client:
            client.logout()


if __name__ == "__main__":
    sys.exit(main())
