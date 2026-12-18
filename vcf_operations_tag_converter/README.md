# vcf_operations_tag_converter

Turns the vSphere tags on your VMs in **VCF Operations** into **custom groups**. Each group gives its member VMs a matching **custom property**.

For example, a VM with the vSphere tag **category `environment`**, **name `PRODUCTION`** gets:

| What | Result |
|---|---|
| Custom group | `vSphere Tag (environment-PRODUCTION) VMs` |
| Group type | `vSphere Tags` (created if it doesn't exist) |
| Membership | Dynamic: Virtual Machines where `summary|tagJson` contains `{"category":"environment","name":"PRODUCTION"}` |
| Custom property (wizard step 4) | Property Name `Environment`, Type String, Value `PRODUCTION`, set on every member |

The script makes one group for each distinct tag. Membership is dynamic, so when a tag is added to or removed from a VM in vCenter, the VM joins or leaves the group, and gains or loses the property, automatically.

---

## Requirements

- Python 3.8 or later. It uses only the standard library, so there's nothing to `pip install`.
- A VCF Operations account that can read VM properties and create, edit and delete custom groups.
- Network access to the VCF Operations Suite API (`https://<host>/suite-api`).

---

## Quick start

```bash
# 1. Preview what would happen (no changes are made)
python3 vcf_operations_tag_converter.py --host 192.168.135.126 --user admin --insecure --dry-run

# 2. Make the changes
python3 vcf_operations_tag_converter.py --host 192.168.135.126 --user admin --insecure
```

You'll be prompted for the password. The password is never written to disk or shown on screen.

Dry-run output looks like this:

```
Listing VMs ...
  32 VMs
Reading property 'summary|tagJson' ...
  6 distinct tags on 12 VMs
  report: vsphere_tags_report.csv
    description = VCFA  (3 VMs)
    environment = PRODUCTION  (5 VMs)
    ...
[dry-run] create group 'vSphere Tag (description-VCFA) VMs'  -> Description=VCFA
[dry-run] create group 'vSphere Tag (environment-PRODUCTION) VMs'  -> Environment=PRODUCTION
...
[dry-run] Groups: 6 created, 0 updated, 0 deleted
```

The dry run also prints the full JSON payload for the first new group, so you can see exactly what will be sent to the API.

---

## How it works

1. **Logs in.** It gets an API token with `POST /api/auth/token/acquire` and releases it when finished.
2. **Lists VMs.** `GET /api/resources?adapterKind=VMWARE&resourceKind=VirtualMachine`, paged.
3. **Reads tags.** `POST /api/resources/properties/latest/query` for the tag property (default `summary|tagJson`), 500 VMs per request.
4. **Parses tags.** Each `{"category": "...", "name": "..."}` entry becomes one category/value pair.
5. **Writes a report.** `vsphere_tags_report.csv` has one row per VM and tag.
6. **Makes sure the group type exists.** It creates the custom group type (default `vSphere Tags`) if it's missing.
7. **Creates or updates groups.** For each tag:
   - if a group with that name already exists, it updates it with `PUT /api/resources/groups`
   - otherwise it creates one with `POST /api/resources/groups`
8. **Prunes stale groups (optional).** With `--prune`, it deletes groups that match the naming pattern but whose tag no longer exists on any VM.

### Running it again

You can safely rerun the script, for example on a schedule. Groups are matched by **exact name**, and existing groups are updated, not duplicated. You can get extra groups in these cases:

- **You change `--name-format`.** The new names won't match the old groups, so a new set is created. The old ones stay, and `--prune` won't touch them because they no longer match the pattern. Delete them yourself.
- **A tag is renamed in vCenter.** A new group is created, and the old one stays with no members unless you run with `--prune`.
- **A group with the same name already exists.** If you made it by hand, the script takes it over and overwrites it.

---

## Options

| Option | Default | Description |
|---|---|---|
| `--host` | *(required)* | VCF Operations FQDN or IP |
| `--user` | *(required)* | Username. You'll be prompted for the password. |
| `--auth-source` | local | Authentication source name for LDAP or vIDM accounts |
| `--insecure` | off | Skip TLS certificate checks (self-signed certificates) |
| `--ca-bundle` | system | Path to a CA bundle (PEM) for TLS checks |
| `--property-key` | `summary|tagJson` | VM property that holds the tags. `summary|tag` (`[<category-name>, ...]` format) also works. |
| `--group-type` | `vSphere Tags` | Custom group type for the groups. Created if missing. Use `Environment` for the built-in type. |
| `--name-format` | `vSphere Tag ({category}-{value}) VMs` | Group name pattern. You can use `{category}` and `{value}`. |
| `--prop-name-case` | `first` | Capitalization of the property name: `first` → `Environment`, `asis` → `environment`, `title` → `Cost-Center`, `upper` → `ENVIRONMENT`, `lower` |
| `--categories` | all | Comma list: only process these tag categories, such as `environment,owner` |
| `--exclude-categories` | none | Comma list: skip these tag categories |
| `--exclusion-value` | *(empty)* | Value the property is set to when a VM leaves a group. Pass `NONE` to omit it. |
| `--mode` | `groups` | `groups`: custom groups with step-4 group properties. `direct`: write the properties straight onto each VM, with no groups. `both`: do both. |
| `--prune` | off | Delete groups matching the name pattern whose tag no longer exists |
| `--report` | `vsphere_tags_report.csv` | Path for the VM/tag CSV report |
| `--dry-run` | off | Show what would change without changing anything |
| `--split` | `first` | For `summary|tag` only: split `<category-name>` on the first or last hyphen |
| `--password-stdin` | off | Read the password from standard input instead of prompting, for automation |

---

## Examples

**Only handle `environment` and `owner` tags:**
```bash
python3 vcf_operations_tag_converter.py --host ops.lab.local --user admin --categories environment,owner
```

**Use the built-in Environment group type and a different name pattern:**
```bash
python3 vcf_operations_tag_converter.py --host ops.lab.local --user admin \
  --group-type Environment --name-format "Tag: {category} = {value}"
```

**Keep property names exactly as written in vCenter (`environment`, not `Environment`):**
```bash
python3 vcf_operations_tag_converter.py --host ops.lab.local --user admin --prop-name-case asis
```

**Clean up groups for tags that no longer exist (preview first):**
```bash
python3 vcf_operations_tag_converter.py --host ops.lab.local --user admin --prune --dry-run
python3 vcf_operations_tag_converter.py --host ops.lab.local --user admin --prune
```

**LDAP account:**
```bash
python3 vcf_operations_tag_converter.py --host ops.lab.local --user brockp --auth-source "Corp AD"
```

**Unattended run (cron, CI) with the password from a protected file:**
```bash
python3 vcf_operations_tag_converter.py --host ops.lab.local --user svc-ops --password-stdin \
  < /secure/path/ops_password.txt
```
Keep the password file readable only by the account that runs the job (`chmod 600`).

---

## Known issues and caveats

- **The same property name is set by several groups.** Every `environment-*` group sets a property called `Environment`. Broadcom KBs [391845](https://knowledge.broadcom.com/external/article/391845) and [410595](https://knowledge.broadcom.com/external/article/410595/properties-inherited-from-custom-groups.html) describe values flipping or being applied late when several custom groups set the same property, especially as VMs move between groups. Check a few VMs after the first real run. If values are unreliable, `--mode direct` writes the properties straight onto the VMs instead.
- **Tag JSON format.** The membership rule matches the tag as compact JSON (`{"category":"x","name":"y"}`, no spaces, `category` first), which is how Operations normally stores `summary|tagJson`. Open one new group in the UI and check that its member preview shows the expected VMs.
- **Group type check.** If the script doesn't recognize the response listing existing group types, it may try to create `vSphere Tags` again on a later run, and the API may reject that. If the dry run says *"would create custom group type"* when the type already exists, use `--group-type Environment` instead.
- **Custom property definitions.** If group creation fails with an error about the property, define the property names first under **Operations → Configurations → Inventory Management → Add/Edit Custom Property**, then rerun.
- **Hyphens in `summary|tag`.** With the older `<category-name>` format, a category or tag name containing a hyphen can be split in the wrong place. `summary|tagJson` (the default) doesn't have this problem.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `certificate verify failed` | Add `--insecure`, or `--ca-bundle /path/to/ca.pem` |
| `acquire token failed: HTTP 401` | Wrong password, or the account needs `--auth-source` |
| `0 distinct tags` | The tag property key is different on your instance. In the Operations API, check the property name on a tagged VM and pass it with `--property-key`. |
| `create group ... failed: HTTP 400` | Read the error message. It's often the property definition or group type issue described above. |
| `HTTP 403` | The account lacks permission to create or edit custom groups |
