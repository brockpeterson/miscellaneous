# Dashboard Mover for VCF Operations

Copy a VCF Operations dashboard, with everything it depends on, from one instance to another.

Exporting a dashboard on its own leaves its views, super metrics, custom groups, custom profiles and config files behind, so it arrives broken. These tools trace those dependencies for you. They export only what the dashboard needs, import it into the target, and turn the custom profiles on in the target's policies.

There are two ways to use it:

- **Dashboard Mover**: a browser app that walks you through the migration step by step (`vcf_ops_dashboard_exporter_gui.py`).
- **Command line**: the same features as a script, for automation (`vcf_ops_dashboard_exporter.py`).

## Contents

- [Requirements](#requirements)
- [Quick start: browser app](#quick-start-browser-app)
- [Quick start: command line](#quick-start-command-line)
- [What gets copied](#what-gets-copied)
- [How it works](#how-it-works)
- [Output files](#output-files)
- [Command-line reference](#command-line-reference)
- [Enabling content in policies](#enabling-content-in-policies)
- [After importing](#after-importing)
- [Troubleshooting](#troubleshooting)
- [Security](#security)
- [Limitations](#limitations)

## Requirements

- **Python 3.8 or newer.** Both tools use only the standard library, so there's nothing to install. The Python that ships with macOS works.
- **Both files in the same folder.** The browser app uses `vcf_ops_dashboard_exporter.py` underneath.
- **A VCF Operations account on each instance** with these permissions:
  - Content Management (export and import)
  - Policy management (only needed to enable content in policies)
- **Network access** from your computer to both instances over HTTPS.

## Quick start: browser app

```sh
python3 vcf_ops_dashboard_exporter_gui.py
```

Your browser opens Dashboard Mover. Keep the Terminal window open while you use it, and press Ctrl+C there to stop it.

The app has five steps, shown in the left rail:

1. **Connect to source.** Sign in to the instance that has the dashboard. If you already have an export ZIP, you can open it instead and skip connecting.
2. **Choose dashboard.** Run the export, then search for and tick the dashboard you want. "Find dependencies and continue" traces everything it uses.
3. **Connect to target.** Sign in to the instance you're importing into. Choose "Skip for now" if you only want the bundle.
4. **Review dependencies.** A diagram shows the dashboard and everything it uses, joined by colour-coded cables.
   - Hover over an object to trace its cables.
   - Click an object to see its ID and what uses it.
   - Pinned objects you'll need to re-pin are listed below the diagram.
   - You can download the import bundle and manifest from here.
5. **Import.** The options come in separate sections:
   - **Content:** import the bundle, and whether to replace existing copies.
   - **Custom Profiles:** turn them on in policies (on by default), and choose the object types.
   - **Super Metrics:** enable them in policies (off by default, because it re-imports each policy). When off, they're listed in the results for you to turn on yourself.
   - **Apply to these active Policies:** the policies both sections apply to.

   Then:
   - **Preview policy changes** shows what would change, without changing anything.
   - **Import** asks you to confirm, then imports the content and updates policies.

   A results table and a downloadable report show the outcome of each step.

The progress bar at the bottom shows which step is running, a timer, and each content type moving from initialized to finished. **Show activity** opens the full log.

Each password field has an eye button to show what you typed.

Browser app options:

| Option | Description |
|---|---|
| `--port PORT` | Port to listen on (default: a random free port) |
| `--no-browser` | Don't open a browser; open the printed link yourself |
| `-o, --out DIR` | Where to save files (default: `./vcfops-export`) |

## Quick start: command line

Export a dashboard and its dependencies:

```sh
python3 vcf_ops_dashboard_exporter.py --host ops-a.example.com -u admin -k \
    -d "Cluster Capacity Details v8"
```

Export, import into another instance, and turn the custom profiles on in its active policies, all in one command:

```sh
python3 vcf_ops_dashboard_exporter.py --host ops-a.example.com -u admin -k \
    -d "Cluster Capacity Details v8" \
    --import-to ops-b.example.com --enable-in-policies
```

You're asked for both passwords at the start, and the target login is checked before the export begins. Before anything changes on the target, the script lists exactly what it will import and asks you to confirm.

Other common tasks:

```sh
# List the dashboards in an export
python3 vcf_ops_dashboard_exporter.py --host ops-a.example.com -u admin -k --list

# Import a bundle you exported earlier
python3 vcf_ops_dashboard_exporter.py \
    --import-zip "vcfops-export/Cluster Capacity Details v8/import-bundle.zip" \
    --import-to ops-b.example.com -u admin -k

# Preview the policy changes for content that's already imported
python3 vcf_ops_dashboard_exporter.py \
    --import-zip "vcfops-export/Cluster Capacity Details v8/import-bundle.zip" \
    --import-to ops-b.example.com -u admin -k \
    --skip-import --enable-in-policies --dry-run

# Show exactly what's in a bundle (no login needed)
python3 vcf_ops_dashboard_exporter.py \
    --show-bundle "vcfops-export/Cluster Capacity Details v8/import-bundle.zip"

# Re-run the dependency analysis on an export you already have (offline)
python3 vcf_ops_dashboard_exporter.py --from-zip export.zip -d "Cluster Capacity Details v8"
```

## What gets copied

Starting from the dashboard you choose, the tools follow every reference, including references between dependencies:

| Content | How it's found |
|---|---|
| **Views** | View widgets and view-based widgets on the dashboard |
| **Super metrics** | Used by widgets, by views, by custom groups, and by other super metrics' formulas |
| **Custom groups** | Pinned to or used by widgets |
| **Custom profiles** | Capacity "VMs remaining" metrics (`Profiles\|capacityRemainingProfile_<id>`) in widgets and views |
| **Config files** | Text widget content, resource kind metric configs, topology configs and solution configs |
| **Linked dashboards** | Dashboards opened from widgets or dashboard navigation. Turn this off with `--no-follow-dashboards`, or untick it in the app. |

Some references can't be copied, and the manifest lists each one with a note:

- **Pinned objects** such as specific clusters or VMs exist only in the source environment. You'll need to pin the matching objects on the target after importing.
- **Out-of-the-box content** isn't in a custom-only export. Use `--scope ALL`, or choose "Custom and built-in content" in the app, to include it.

## How it works

1. **Export.** The tool runs a Content Management export (`/api/content/operations/export`) for dashboards, views, super metrics, custom groups, config files and custom profiles. The export API can't filter by ID, so it exports every object of those types.
2. **Index.** It reads everything in the export ZIP, including nested ZIPs, and indexes each object by its ID.
3. **Trace.** Starting from your dashboard, it follows every ID and super metric reference it finds, and the config files used by name, recursively.
4. **Look up leftovers.** Any IDs still unknown are looked up on the source through the API, to identify pinned objects and anything missing from the export.
5. **Build the bundle.** It writes a copy of the original export that holds only this dashboard's content, keeping the exact structure the importer expects.
6. **Import.** It uploads the bundle (`/api/content/operations/import`) and waits for every content type to finish.
7. **Enable in policies.** Optionally, it turns the custom profiles on in the target's active policies and lists the super metrics for you to enable. See [Enabling content in policies](#enabling-content-in-policies).

## Output files

Everything is saved under `vcfops-export/<dashboard name>/`, or the folder you set with `-o`:

| File | What it's for |
|---|---|
| `import-bundle.zip` | Content Management ZIP holding only this dashboard's content. This is what gets imported. |
| `dashboard.zip` | The dashboard, for **Visualize > Dashboards > Import** |
| `views.zip` | The views, for **Visualize > Views > Import** |
| `supermetrics.json` | The super metrics, for **Configure > Super Metrics > Import** |
| `customgroups/*.json` | One file per custom group |
| `customprofiles/*` | One file per custom profile |
| `configfiles/` | Config files used by the dashboard |
| `manifest.json` | Every object, its ID, where it came from and what uses it, plus pinned objects and unresolved IDs |
| `full-export.zip` | The untouched export from the source |
| `raw/` | Unzipped copies of the dashboard and view files |

Two more kinds of file are saved directly in `vcfops-export/`:

| File | What it's for |
|---|---|
| `import-report-<date-time>.txt` | Written after every import: the target, the result for each content type, every item imported, and every policy change with its outcome |
| `policy-backups/` | A copy of each policy, or of each policy setting, taken before it was changed |

## Command-line reference

### Source

| Option | Description |
|---|---|
| `--host HOST` | Source instance name, IP or URL |
| `-u, --user USER` | Username. You're prompted if you leave it out. |
| `-p, --password PASSWORD` | Password. You can also set `VCFOPS_PASSWORD`, or leave both out to be prompted. |
| `--auth-source NAME` | Auth source for LDAP, vIDM or SSO users |
| `--ca-bundle FILE` | CA certificate bundle for the source |
| `-k, --insecure` | Skip certificate checks, for self-signed certificates in labs |
| `--from-zip FILE` | Analyse an existing export ZIP without connecting |

### What to export

| Option | Description |
|---|---|
| `-d, --dashboard NAME` | Dashboard name or ID. Repeat it for several dashboards. A partial name works if it matches only one dashboard. |
| `--list` | List the dashboards in the export and exit |
| `--scope CUSTOM\|ALL` | `CUSTOM` (default) exports your own content. `ALL` adds out-of-the-box content. |
| `--content-types LIST` | Override the content types to export (comma-separated) |
| `--no-follow-dashboards` | Don't include dashboards that are only linked to |
| `--no-live-lookup` | Don't look up unknown IDs on the source |
| `--encryption-password PW` | Only needed if you add sensitive content types |
| `-o, --out DIR` | Output folder (default: `./vcfops-export`) |
| `--dump-index` | Print every object found in the export, for troubleshooting |

### Import

| Option | Description |
|---|---|
| `--import-to HOST` | Target instance to import into |
| `--import-zip FILE` | Import an existing bundle without exporting (needs `--import-to`) |
| `--show-bundle FILE` | List everything in a bundle or export ZIP, then exit |
| `--import-user USER` | Target username (default: the same as `-u`) |
| `--import-password PW` | Target password. You can also set `VCFOPS_IMPORT_PASSWORD`, or leave both out to be prompted. |
| `--same-password` | Use the source password for the target too |
| `--import-auth-source NAME` | Target auth source |
| `--import-ca-bundle FILE` | CA certificate bundle for the target |
| `--import-insecure` | Skip certificate checks on the target (inherited from `-k` if not set) |
| `--no-overwrite` | Keep content that already exists on the target |
| `--import-full` | Upload the complete export instead of the filtered bundle |
| `--dry-run` | Build everything and test the target login, but change nothing |
| `-y, --yes` | Don't ask for confirmation, for scripts |

### Policies

| Option | Description |
|---|---|
| `--enable-in-policies` | Turn the bundle's custom profiles on in the target's active policies, and list its super metrics for you to enable |
| `--no-profiles` | Don't change custom profiles in policies. Use with `--reimport-policies-for-supermetrics` to change super metrics only. |
| `--reimport-policies-for-supermetrics` | Also enable the super metrics, by re-importing each policy. This re-saves and re-timestamps every super metric already enabled in those policies. |
| `--skip-import` | Only apply the policy changes, for content that's already on the target |
| `--policy NAME` | Limit changes to these active policies (name or ID; repeatable) |
| `--profile-object-types LIST` | Object types to enable custom profiles on (default: `VMWARE:ClusterComputeResource,VMWARE:Datastore,VMWARE:StoragePod`) |
| `--settings-type VALUE` | Override the policy settings type (normally discovered automatically) |
| `--debug-policies` | Print the raw policy settings requests and responses |

## Enabling content in policies

Imported super metrics and custom profiles collect no data until they're turned on in a policy. "Active policies" means the default policy plus every policy with a priority, which is what the API returns when asked for active policies only.

**Custom profiles** are enabled through the policy settings API (`/api/policies/{id}/settings`).

- For each object type, the tool reads the profiles already selected, adds yours to that list, saves it, and reads it back to confirm.
- Profiles that were already selected are kept.
- After the change, the policy sets its own profile list for that object type instead of inheriting it from its parent. That's the same as turning profiles on by hand in the policy editor.
- By default, profiles are enabled on clusters, datastores and datastore clusters. Data center, custom data center and vCenter totals are calculated from their clusters, so they pick the profiles up automatically.
- The policy settings type is `CAPACITY_CUSTOM_PROFILE`, confirmed on the instance this was tested against. If an instance rejects it, the tool reads the valid values from that instance's API documentation, or tries likely names until one works.

**Super metrics** are left for you to enable, by default. There's no API call for enabling a single super metric in a policy. The only automated route is to export the whole policy, add the super metrics, and import it back, and VCF Operations then re-saves every super metric enabled in that policy, giving them all a new last-modified time. So by default the tool doesn't touch your policies for super metrics. Instead, it lists each imported super metric with its object types, so you can enable it in the policy editor.

If you'd rather have the tool do it, and don't mind the re-saved timestamps, add `--reimport-policies-for-supermetrics`. In the browser app, tick **Enable Super Metrics in Policy/s** in the Super Metrics section. The tool then:

1. Exports the policy.
2. Adds the super metrics to it, for each object type they're assigned to.
3. Imports the policy back.
4. Exports it again to confirm the change.

If a policy's format isn't what the tool expects, it leaves that policy unchanged and tells you.

Every policy, or policy setting, is backed up to `vcfops-export/policy-backups/` before it changes. Run a preview first (`--dry-run`, or **Preview policy changes** in the app) to see exactly what will change.

## After importing

- **Re-pin pinned objects.** Pinned objects, such as specific clusters, are listed in `manifest.json` and on the app's review step. Pin the matching objects on the target.
- **Turn on the super metrics.** Unless you used the re-import option, enable each super metric listed in the results in the policy editor, for the object types shown.
- **Allow time for data.** Capacity numbers for new custom profiles appear after VCF Operations next recalculates capacity, which can take a collection cycle or two. New super metrics start collecting from the next cycle.
- **Check the report.** The import report in `vcfops-export/` records exactly what was imported and changed.

## Troubleshooting

| Problem | What to do |
|---|---|
| Login fails or the host can't be reached | Check the host name. For self-signed certificates, use `-k` or tick **Skip certificate check**. For LDAP, vIDM or SSO users, set the auth source. |
| "Export request rejected" | Another import or export may be running on that instance, so wait a minute and try again. Otherwise, check that the user has the Content Management permission. |
| Dashboard not found | Run with `--list` to see the exact names. If it's an out-of-the-box dashboard, use `--scope ALL`. |
| A content type shows 0 in the index | Run with `--dump-index` to see what was found in the export. The export's internal layout isn't documented, so a new version may store something differently. |
| Something shows as "fetched through the API, not in the bundle" | It wasn't in the content export, so the import won't create it. Re-create it on the target. |
| Profiles fail with "could not read settings" | Run with `--debug-policies`. If no settings type is accepted, look up the `type` values for **GET /api/policies/{id}/settings** under **Developer Center > API documentation**, and pass one with `--settings-type`. |
| Super metrics fail with "unexpected policy format" | Only happens with `--reimport-policies-for-supermetrics`. The policy was left unchanged, and a copy of its export was saved to `policy-backups/`. Enable the super metrics in the policy editor instead. |
| Every super metric shows a new last-modified time | A policy was re-imported to enable super metrics (`--reimport-policies-for-supermetrics`). Only the timestamps change. Leave the option off to avoid it. |
| The import is rejected | Try it on a lab instance first. If the filtered bundle is refused, `--import-full` uploads the complete, unmodified export. That also brings across every other custom dashboard and view. |

## Security

- **Passwords** are only kept in memory while the tool runs and are never written to disk. For scripts, prefer the `VCFOPS_PASSWORD` and `VCFOPS_IMPORT_PASSWORD` environment variables over passing passwords on the command line.
- **The browser app** listens on `127.0.0.1` only, so other computers can't reach it. Every launch gets a new random access code in its link, so other websites can't send it commands.
- **Certificate checks** are on by default. Only skip them (`-k`, or **Skip certificate check**) for self-signed certificates in a lab.
- **Before changing a target**, the tool asks you to confirm, unless you pass `--yes`. Policies are backed up before they change.

## Limitations

- The Content Management export API exports every object of a type, so a large instance produces a large export before it's filtered.
- The export ZIP's internal layout and the policy XML format aren't documented. The tools work from what's found in the files and stop safely when something doesn't match, but a new release of VCF Operations may need small adjustments.
- Pinned objects are environment-specific and can't be migrated. They're listed for you to re-pin.
- Built against the VCF Operations 9.0 API and tested on one environment. Run a `--dry-run` or a preview the first time you use it on a new instance.
