#!/usr/bin/env python3
"""
vcf_operations_tag_converter.py

Harvest vSphere tags from VCF Operations VMs (Properties > Summary > vSphere Tag,
property key "summary|tagJson" by default; "summary|tag" also works), then for
every distinct tag:

  1. create (or update) a dynamic Custom Group whose membership rule is
     "VirtualMachine where summary|tagJson CONTAINS {"category":"x","name":"y"}"
  2. add a Custom Group Property (wizard step 4) so every member gets
     a custom property  <category> = <value>

Example: a VM with tag category "environment", tag name "PRODUCTION" ends up in
group "vSphere Tag (environment-PRODUCTION) VMs", and that group sets custom property
Environment = PRODUCTION on all its members.

Tested against the VCF Operations 9.x Suite API data structures
(custom-group-property: name / type STRING|NUMERIC / inclusionValue / exclusionValue).

Usage (you will be prompted for the --user password):
  python3 vcf_operations_tag_converter.py --host vcfops.lab.local --user admin --dry-run
  python3 vcf_operations_tag_converter.py --host vcfops.lab.local --user admin

Requires: Python 3.8+ (standard library only)
"""

import argparse
import csv
import getpass
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict

TAG_RE = re.compile(r"<([^<>]+)>")


# --------------------------------------------------------------------------- #
# REST client (standard library only)
# --------------------------------------------------------------------------- #
class OpsClient:
    def __init__(self, host, user, password, auth_source=None,
                 insecure=False, ca_bundle=None, timeout=60):
        self.base = os.environ.get("VCFOPS_BASE_URL") or f"https://{host}/suite-api"
        if insecure:
            self.ctx = ssl._create_unverified_context()
        else:
            self.ctx = ssl.create_default_context(cafile=ca_bundle)
        self.timeout = timeout
        self.headers = {"Accept": "application/json",
                        "Content-Type": "application/json"}
        self._login(user, password, auth_source)

    def _request(self, method, path, body=None, params=None, what=None):
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=self.headers)
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:1000]
            raise RuntimeError(f"{what or method + ' ' + path} failed: HTTP {e.code}: {detail}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"{what or method + ' ' + path} failed: {e.reason}")
        return json.loads(raw) if raw.strip() else {}

    def _login(self, user, password, auth_source):
        body = {"username": user, "password": password}
        if auth_source:
            body["authSource"] = auth_source
        data = self._request("POST", "/api/auth/token/acquire", body, what="acquire token")
        self.headers["Authorization"] = f"OpsToken {data['token']}"

    def logout(self):
        try:
            self._request("POST", "/api/auth/token/release", {})
        except RuntimeError:
            pass

    def get(self, path, **params):
        return self._request("GET", path, params=params)

    def post(self, path, body, what=None):
        return self._request("POST", path, body, what=what)

    def put(self, path, body, what=None):
        return self._request("PUT", path, body, what=what)

    def delete(self, path, what=None):
        self._request("DELETE", path, what=what)

    # ---- resources -------------------------------------------------------- #
    def list_vms(self, page_size=1000):
        vms, page = [], 0
        while True:
            data = self.get("/api/resources", adapterKind="VMWARE",
                            resourceKind="VirtualMachine", page=page, pageSize=page_size)
            batch = data.get("resourceList", [])
            vms.extend(batch)
            total = data.get("pageInfo", {}).get("totalCount", len(vms))
            if not batch or len(vms) >= total:
                break
            page += 1
        return vms

    def get_properties(self, resource_ids, property_key, batch=500):
        """Returns {resourceId: latest string value of property_key}"""
        out = {}
        for i in range(0, len(resource_ids), batch):
            chunk = resource_ids[i:i + batch]
            data = self.post("/api/resources/properties/latest/query",
                             {"resourceIds": chunk, "propertyKeys": [property_key]},
                             what="bulk get properties")
            for v in data.get("values", []):
                for pc in v.get("property-contents", {}).get("property-content", []):
                    if pc.get("statKey") == property_key:
                        vals = pc.get("values") or [str(x) for x in pc.get("data", [])]
                        if vals:
                            out[v["resourceId"]] = vals[-1]
        return out

    def push_property(self, resource_id, key, value):
        body = {"property-content": [{
            "statKey": key,
            "timestamps": [int(time.time() * 1000)],
            "values": [value],
        }]}
        self.post(f"/api/resources/{resource_id}/properties", body,
                  what=f"add property {key} on {resource_id}")

    # ---- custom groups ---------------------------------------------------- #
    def list_group_types(self):
        data = self.get("/api/resources/groups/types")
        # response shape differs slightly between versions; be tolerant
        types = data.get("groupTypes") or data.get("groupType") or data.get("types") or []
        return types

    def list_group_type_names(self):
        return sorted({t.get("name") or t.get("key") for t in self.list_group_types()
                       if t.get("name") or t.get("key")})

    def ensure_group_type(self, name, dry_run=False, log=print):
        """Returns the resourceKindKey to use for groups of this type."""
        for t in self.list_group_types():
            if name in (t.get("name"), t.get("key")):
                return t.get("key") or t.get("name")
        if dry_run:
            log(f"[dry-run] would create custom group type '{name}'")
            return name
        log(f"Creating custom group type '{name}'")
        self.post("/api/resources/groups/types", {"name": name}, what="create group type")
        for t in self.list_group_types():
            if name in (t.get("name"), t.get("key")):
                return t.get("key") or t.get("name")
        return name

    def list_groups(self, page_size=1000):
        groups, page = [], 0
        while True:
            data = self.get("/api/resources/groups", page=page, pageSize=page_size)
            batch = data.get("groups", [])
            groups.extend(batch)
            total = data.get("pageInfo", {}).get("totalCount", len(groups))
            if not batch or len(groups) >= total:
                break
            page += 1
        return groups


# --------------------------------------------------------------------------- #
# Tag parsing / payload building
# --------------------------------------------------------------------------- #
def parse_tags(raw, split="first"):
    """
    Accepts either format and returns [(category, value, match_literal), ...]

      summary|tagJson : '[{"category":"environment","name":"PRODUCTION"}, ...]'
          -> ('environment', 'PRODUCTION', '{"category":"environment","name":"PRODUCTION"}')
      summary|tag     : '[<environment-PRODUCTION>, ...]'
          -> ('environment', 'PRODUCTION', '<environment-PRODUCTION>')

    match_literal is the exact substring used in the group's CONTAINS rule.
    """
    if not raw:
        return []
    raw = str(raw).strip()
    tags = []

    if raw.startswith("[{") or raw.startswith("{"):
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            items = []
        if isinstance(items, dict):
            items = [items]
        for it in items:
            cat = str(it.get("category", "")).strip()
            val = str(it.get("name", "")).strip()
            if cat and val:
                # compact JSON, same key order/format VCF Operations stores
                lit = json.dumps({"category": it.get("category"), "name": it.get("name")},
                                 separators=(",", ":"), ensure_ascii=False)
                tags.append((cat, val, lit))
        return tags

    for token in TAG_RE.findall(raw):
        token = token.strip()
        if "-" not in token:
            continue
        if split == "last":
            cat, val = token.rsplit("-", 1)
        else:
            cat, val = token.split("-", 1)
        cat, val = cat.strip(), val.strip()
        if cat and val:
            tags.append((cat, val, f"<{token}>"))
    return tags


def format_prop_name(category, style):
    if style == "first":
        return category[:1].upper() + category[1:]
    if style == "title":
        return category.title()
    if style == "upper":
        return category.upper()
    if style == "lower":
        return category.lower()
    return category


def build_group(name, group_kind, property_key, tag_literal, category, value,
                exclusion_value, operator="CONTAINS"):
    cgp = {"name": category, "type": "STRING", "inclusionValue": value}
    if exclusion_value is not None:
        cgp["exclusionValue"] = exclusion_value
    return {
        "resourceKey": {
            "name": name,
            "adapterKindKey": "Container",
            "resourceKindKey": group_kind,
        },
        "autoResolveMembership": True,
        "membershipDefinition": {
            "includedResources": [],
            "excludedResources": [],
            "custom-group-properties": [cgp],
            "rules": [{
                "resourceKindKey": {"resourceKind": "VirtualMachine", "adapterKind": "VMWARE"},
                "statConditionRules": [],
                "propertyConditionRules": [{
                    "key": property_key,
                    # the full {"category":..,"name":..} object (or <cat-val>) makes
                    # CONTAINS an exact tag match: TEST won't also match TEST2
                    "stringValue": tag_literal,
                    "compareOperator": operator,
                }],
                "resourceNameConditionRules": [],
                "relationshipConditionRules": [],
                "resourceTagConditionRules": [],
            }],
        },
    }


# --------------------------------------------------------------------------- #
# Workflow functions (used by the CLI below and by vcf_operations_tag_converter_gui.py)
# --------------------------------------------------------------------------- #
DEFAULT_NAME_FORMAT = "vSphere Tag ({category}-{value}) VMs"


def harvest(ops, property_key, split="first", only=None, skip=(), log=print):
    """
    Returns (tag_members, rows, vm_names)
      tag_members: {(category, value, literal): [vm ids]}
      rows:        [[vm_name, vm_id, category, value], ...]
      vm_names:    {vm id: vm name}
    """
    log("Listing VMs ...")
    vms = ops.list_vms()
    names = {v["identifier"]: v["resourceKey"]["name"] for v in vms}
    log(f"  {len(vms)} VMs")
    log(f"Reading property '{property_key}' ...")
    props = ops.get_properties(list(names), property_key)

    tag_members = defaultdict(list)
    rows = []
    for vm_id, raw in props.items():
        for cat, val, lit in parse_tags(raw, split):
            if (only and cat not in only) or cat in skip:
                continue
            tag_members[(cat, val, lit)].append(vm_id)
            rows.append([names.get(vm_id, vm_id), vm_id, cat, val])
    log(f"  {len(tag_members)} distinct tags on {len({r[1] for r in rows})} VMs")
    return dict(tag_members), rows, names


def write_report(rows, path):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["vm_name", "vm_id", "category", "value"])
        w.writerows(sorted(rows))


def group_name(name_format, category, value):
    return name_format.format(category=category, value=value)


def sync_groups(ops, tag_members, property_key, group_type="vSphere Tags",
                name_format=DEFAULT_NAME_FORMAT, prop_name_case="first",
                exclusion_value="", prune=False, dry_run=True,
                selected=None, log=print, show_payload=True):
    """
    Create/update one custom group per tag.
      selected: optional set of (category, value, literal) keys to act on;
                None = all. Pruning always compares against ALL harvested tags,
                so unselected tags are never deleted.
    Returns dict(created=, updated=, deleted=)
    """
    kind = ops.ensure_group_type(group_type, dry_run, log=log)
    existing = {g["resourceKey"]["name"]: g for g in ops.list_groups()}
    all_names = {group_name(name_format, c, v) for (c, v, _) in tag_members}
    stats = {"created": 0, "updated": 0, "deleted": 0}
    tag = "[dry-run] " if dry_run else ""

    for key in sorted(tag_members):
        if selected is not None and key not in selected:
            continue
        cat, val, lit = key
        name = group_name(name_format, cat, val)
        prop = format_prop_name(cat, prop_name_case)
        body = build_group(name, kind, property_key, lit, prop, val, exclusion_value)
        if name in existing:
            body["id"] = existing[name]["id"]
            if not dry_run:
                ops.put("/api/resources/groups", body, what=f"update group {name}")
            log(f"{tag}{'update' if dry_run else 'Updated'} group '{name}'  -> {prop}={val}")
            stats["updated"] += 1
        else:
            if not dry_run:
                ops.post("/api/resources/groups", body, what=f"create group {name}")
            log(f"{tag}{'create' if dry_run else 'Created'} group '{name}'  -> {prop}={val}")
            if dry_run and show_payload and stats["created"] == 0:
                log(json.dumps(body, indent=2))
            stats["created"] += 1

    if prune:
        prefix = name_format.split("{")[0]
        for name, g in existing.items():
            if (g["resourceKey"].get("resourceKindKey") == kind
                    and prefix and name.startswith(prefix) and name not in all_names):
                if not dry_run:
                    ops.delete(f"/api/resources/groups/{g['id']}", what=f"delete group {name}")
                log(f"{tag}{'delete' if dry_run else 'Deleted'} stale group '{name}'")
                stats["deleted"] += 1

    log(f"{tag}Groups: {stats['created']} created, {stats['updated']} updated, "
        f"{stats['deleted']} deleted")
    return stats


def push_direct(ops, tag_members, prop_name_case="first", dry_run=True,
                selected=None, log=print):
    n = 0
    for key, members in tag_members.items():
        if selected is not None and key not in selected:
            continue
        cat, val, _ = key
        for vm_id in members:
            if not dry_run:
                ops.push_property(vm_id, format_prop_name(cat, prop_name_case), val)
            n += 1
    log(f"{'[dry-run] would push' if dry_run else 'Pushed'} {n} VM properties")
    return n


def existing_group_names(ops):
    return {g["resourceKey"]["name"] for g in ops.list_groups()}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", required=True, help="VCF Operations FQDN/IP")
    ap.add_argument("--user", required=True)
    ap.add_argument("--auth-source", help="e.g. an LDAP/vIDM source name; omit for local")
    ap.add_argument("--insecure", action="store_true", help="skip TLS verification")
    ap.add_argument("--ca-bundle", help="path to CA bundle for TLS verification")
    ap.add_argument("--property-key", default="summary|tagJson",
                    help="property holding vSphere tags (default: summary|tagJson; "
                         "summary|tag also supported)")
    ap.add_argument("--group-type", default="vSphere Tags",
                    help="custom group type to put groups in; created if missing "
                         "(use 'Environment' to use the built-in type)")
    ap.add_argument("--name-format", default=DEFAULT_NAME_FORMAT,
                    help="group name template (fields: {category}, {value})")
    ap.add_argument("--categories", help="comma list: only process these tag categories")
    ap.add_argument("--exclude-categories", help="comma list: skip these tag categories")
    ap.add_argument("--split", choices=["first", "last"], default="first",
                    help="summary|tag only: split category/value on first or last '-'")
    ap.add_argument("--prop-name-case", choices=["first", "asis", "title", "upper", "lower"],
                    default="first",
                    help="case of the custom property name built from the tag category: "
                         "first = Environment (default), asis = environment, "
                         "title = Cost-Center, upper = ENVIRONMENT, lower")
    ap.add_argument("--exclusion-value", default="",
                    help="value set on the property when a VM leaves the group "
                         "(default empty string; pass 'NONE' to omit)")
    ap.add_argument("--mode", choices=["groups", "direct", "both"], default="groups",
                    help="groups = custom groups with group properties (default); "
                         "direct = push custom properties straight onto each VM; both")
    ap.add_argument("--prune", action="store_true",
                    help="delete groups of this naming pattern whose tag no longer exists")
    ap.add_argument("--report", default="vsphere_tags_report.csv",
                    help="CSV of VM/tag pairs found")
    ap.add_argument("--dry-run", action="store_true", help="show what would change")
    ap.add_argument("--password-stdin", action="store_true",
                    help="read the password from stdin instead of prompting (used by the GUI)")
    args = ap.parse_args()

    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass(f"Password for {args.user}@{args.host}: ")
    excl = None if args.exclusion_value == "NONE" else args.exclusion_value
    only = {c.strip() for c in args.categories.split(",")} if args.categories else None
    skip = {c.strip() for c in args.exclude_categories.split(",")} if args.exclude_categories else set()

    ops = OpsClient(args.host, args.user, password, args.auth_source,
                    insecure=args.insecure, ca_bundle=args.ca_bundle)
    try:
        tag_members, rows, _ = harvest(ops, args.property_key, args.split, only, skip)
        write_report(rows, args.report)
        print(f"  report: {args.report}")
        for (cat, val, _), members in sorted(tag_members.items()):
            print(f"    {cat} = {val}  ({len(members)} VMs)")
        if args.mode in ("groups", "both"):
            sync_groups(ops, tag_members, args.property_key, args.group_type,
                        args.name_format, args.prop_name_case, excl,
                        args.prune, args.dry_run)
        if args.mode in ("direct", "both"):
            push_direct(ops, tag_members, args.prop_name_case, args.dry_run)
    finally:
        ops.logout()


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
