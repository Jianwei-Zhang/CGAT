# GPM2.0

**English** | [中文](README_zh.md)

The automated assembly-repair engine is **LGZ** (**Linking Inter-assembly Units for Genome Zipping**).

Server implementation and new script names use `lgz_*`. Existing `grt_*` Python imports, generated shell entry points and `--grt-*` CLI options remain supported aliases; these naming aliases preserve persisted LGZ stage IDs. The separate numbered-layout and refinement-package changes are described below. This migration applies to the current source checkout; use the legacy names with Server archives published before the corresponding source-asset refresh. See [Server naming compatibility](docs/lgz-server-implementation.md).

GPM2.0 combines reference-anchored results from multiple de novo assemblies in one workflow for import, inspection, lightweight editing, and Final Path export.

For unified Gap + Telomere automatic/manual refinement (`gpm_grt_app_project_v2`, `locus-priority-v2`), user-backbone entry (`-b` / `--backbone`), numbered outputs, and legacy workspace migration, see the [refinement guide](server/REFINEMENT.md) and [Server README](server/README.md).

## Architecture

| Component | Platform | Role |
| --- | --- | --- |
| **GPM2.0 Server** | Linux | Supports reference-guided LGZ (`--ref` + `--ds`) and user-supplied backbone entry (`-b` / `--backbone`, with or without `--ds`), optional automatic Gap + Telomere refinement (`-gt` / `-tt`), direct FASTAs in `05_final/`, HTML reporting (`06_report/report.html`), and unified Full / Light + `.auto.patch.zip` archives in `07_delivery/`. |
| **GPM2.0 Desktop** | Windows / macOS | Imports delivery archives, surfaces delivery/entry/refinement badges and dataset roles (`Initial backbone` for user-backbone packages), provides chromosome **Preview**, **Assembly** & **Subview** collinearity with telomere/centromere markers, unified Gap + Telomere **Refinement** selection and manual queues (`refinement_tasks.zip`), **Final Path** editing, and export. |

Installers for `win-x86`, `win-arm64`, `mac-x86`, and `mac-arm64` are available on [CGAT Downloads](https://riceome.hzau.edu.cn/cgat/downloads) (direct mirror) and [GitHub Releases](https://github.com/Jianwei-Zhang/CGAT/releases). Development and release checks are documented in [Quality gates](QUALITY.md).

## Server Workflow

![GPM server-side workflow](app/readme-assets/serve_pipeline_en.png)

### 1. Download the tools and create the environment

On your Linux server, download the Server tools (source package) from [Release v2.0.25](https://github.com/Jianwei-Zhang/CGAT/releases/tag/v2.0.25), or the [official docs](https://riceome.hzau.edu.cn/cgat/downloads), then verify, extract into the default or custom directory, and install:

New installations default to `~/bin/GPM_Server`; existing installations keep their actual paths. The subshell below does not change your working directory, so project outputs stay outside the tools directory. Without AI, use the commands below; the [Server README](server/README.md#installation-prompt-for-your-ai-agent) also provides an agent installation prompt.

```bash
SERVER="$HOME/bin/GPM_Server"  # Custom paths are supported; do not overwrite an existing installation
(
  set -euo pipefail
  mkdir -p "$(dirname "$SERVER")"
  mkdir "$SERVER"
  cd "$SERVER"
  archive=GPM_Server_2.0.25_source.tar.gz
  curl -fL --connect-timeout 8 --max-time 60 -o "$archive" \
    "https://riceome.hzau.edu.cn/cgat/downloads/v2.0.25/$archive" ||
    curl -fL --connect-timeout 8 --max-time 60 -o "$archive" \
      "https://github.com/Jianwei-Zhang/CGAT/releases/download/v2.0.25/$archive"
  curl -fL --connect-timeout 8 --max-time 30 -o SHA256SUMS \
    https://riceome.hzau.edu.cn/cgat/downloads/v2.0.25/SHA256SUMS ||
    curl -fL --connect-timeout 8 --max-time 30 \
      https://api.github.com/repos/Jianwei-Zhang/CGAT/releases/tags/v2.0.25 |
      python3 -c 'import json,sys; r=json.load(sys.stdin); print("\n".join(a["digest"].removeprefix("sha256:")+"  "+a["name"] for a in r["assets"] if a["name"].endswith("_source.tar.gz")))' > SHA256SUMS
  grep "  $archive$" SHA256SUMS | sha256sum -c -
  tar -xzf "$archive" --strip-components=1
  bash ./install.sh
)
```

The script reuses `mamba`, `micromamba`, or `conda`. If none is available, it installs micromamba for the current user without `sudo`. Use `--manager conda|mamba|micromamba` to select one explicitly. After the installer prints `GPM Server installation: READY`, activate the environment with the command it provides, for example:

```bash
micromamba activate cgat-server
```

Check the installation later without changing it:

```bash
bash "$SERVER/install.sh" --check
```

Re-running `install.sh` validates the managed environment and updates it only when the dependency specification changes. The previous `env.sh` entry remains compatible. `SERVER` records the actual tools path. Run analysis from your project directory, not inside `~/bin/`. For a repository checkout, set `SERVER` to the absolute `GPM2.0/server/` path. See the [server quick start](server/README.md) for details.

| Purpose | Commands installed or required |
| --- | --- |
| Core workflow | `python3`, `samtools`, `zip`, `gzip` |
| LGZ Final Path | `minimap2`, `nucmer`, `delta-filter`, `show-coords` |
| Optional post-LGZ Gap + Telomere refinement | Bundled DEGAP2.0 plus locked gap (`tgsgapcloser`, `quartet`, `lrgapcloser`) and telomere (`teloclip`, `telocomp`) runtimes in the shared Server environment; enable with `--hifi` and/or `--ont` |
| Legacy workspace reads QC | Saved QC recipes still use `meryl`, `merqury.sh` (and CRAQ for full QC) |

Keep this environment active for `run.sh`.

#### Update tools, skill, and the current project runtime

Run the same entrypoint from the project directory or a child directory (use the actual path for custom installations):

```bash
bash ~/bin/GPM_Server/update.sh
```

This entrypoint requires a source package containing `update.sh`. If an older package lacks it, follow the Server/skill one-time adoption instructions rather than overwriting the installation.

Checks and downloads use the [official docs](https://riceome.hzau.edu.cn/cgat/downloads) first, falling back to GitHub Release on failure.
Tools and skill come from the same release bundle. If everything matches, it reports
already up to date; otherwise it lists changes, backs up originals, and updates
without a Y/N prompt, including with closed stdin. There are no extra flags.
An older installed updater may still prompt once while upgrading itself.
New `run.sh` and generated `run_all.sh` check updates before analysis; a stopped
prepared runtime can also be synchronized from verified local tools while offline.
Inside a project it also aligns `.prepare_lib/`; outside a project it does not scan other projects.
Preserves skill `local/`, actual paths, logs, results, caches, and the environment; never starts analysis.
Stop all affected jobs, including other nodes, before updating. Backups support rollback.
For a Step2 `missing its output gap interval` failure, update both tools and the affected workspace runtime before resuming; preserve logs, results, and raw-alignment caches.
See [Server update details](server/README.md#update-tools-skill-and-project-runtime) for legacy adoption and limits.

### 2. Run the full workflow

GPM2.0 Server supports three entry modes:

- **Mode A (Reference-guided LGZ)**: `--ref` + `--ds` builds chromosomes from *de novo* assemblies against a reference genome, with optional post-LGZ Gap + Telomere refinement when `--hifi` / `--ont` are supplied.
- **Mode B (User backbone + donor LGZ)**: `-b` / `--backbone <chr.fa>` + `--ds` runs donor-assisted LGZ and optional Gap + Telomere refinement on a pre-filtered chromosome FASTA (`self_backbone`, or pass optional `--ref` as an external comparison genome).
- **Mode C (Direct backbone refinement, no LGZ)**: `-b` / `--backbone <chr.fa>` without `--ds` (requires `--hifi` and/or `--ont`; forbids `--max-fill`) skips Q0 and LGZ completely and runs direct Gap + Telomere refinement on the user backbone.

Minimal Mode A example with an explicit output directory:

```bash
bash "$SERVER/run.sh" \
  --ref /path/to/rice_IRGSP_1_0.fa \
  --ds /path/to/hifiasm.fa \
  --ds /path/to/flye.fa \
  --ds /path/to/canu2.fa \
  -o ./gpm_server \
  -t 10
```

User-backbone Mode B / Mode C examples:

```bash
# Mode B: pre-filtered chromosome FASTA + explicit donor assemblies (+ optional external comparison --ref)
bash "$SERVER/run.sh" -o ./draft_donors -b /path/to/chromosomes.fa --ds /path/to/donor.fa --ref /path/to/external.fa -t 10

# Mode C: direct Gap + Telomere refinement on pre-filtered chromosomes (no --ds; skips Q0 & LGZ)
bash "$SERVER/run.sh" -o ./draft_reads -b /path/to/chromosomes.fa --hifi /path/to/hifi.fq.gz -gt all -tt all -t 10
```

`--ref` and `--ds` accept either `<name> <fasta>` or just `<fasta>`. When the name is omitted, it is inferred from the FASTA filename: `.gz` and one `.fa`, `.fasta`, or `.fna` suffix are removed case-insensitively, and runs outside letters, numbers, dot, underscore, and hyphen are replaced with `_`. For example, `/data/primary assembly.fa.gz` becomes `primary_assembly`. Use the explicit form whenever a different name is required.

When preparing a Mode A workspace, the first `--ds` becomes the primary dataset and the remaining entries become auxiliary datasets; these roles remain fixed throughout LGZ processing. With `-b` / `--backbone <chr.fa>`, every FASTA record becomes a target chromosome in input order (no `--backbone-chrs`, `--backbone-min-len`, or `--use-unplaced-lgz` flags), and explicit `--ds` entries serve only as donor assemblies. Plain or gzip-compressed `.fa`, `.fasta`, and `.fna` inputs are accepted. The generated `add_dataset.sh` supports the same optional-name `--ds` forms.

#### Common options

| Option | Required / default | Description |
| --- | --- | --- |
| `--ref [<name>] <fasta>` | Required for Mode A; optional for Mode B/C | Reference FASTA (working chromosome axis in Mode A; external comparison genome only in Mode B/C). |
| `--ds [<name>] <fasta>` | Required for Mode A; optional donor(s) for Mode B | Assembly dataset; omit the name to infer it from the filename. First is primary in Mode A; explicit donors only in Mode B; omitted in Mode C. |
| `-b, --backbone <chr.fa>` | Mode B/C only (once) | Pre-filtered chromosome-only FASTA for user-supplied backbone entry (with `--ds` for Mode B, or without `--ds` + reads for Mode C). |
| `-o, --out <dir>` | `./gpm_server` | Server workspace and generated scripts. |
| `-s, --score <0-100>` | `60` | Minimum chromosome-assignment coverage percentage. |
| `-t, --threads <n>` | `10` | Shared total thread budget for alignment and optional post-LGZ refinement engines; legacy QC also follows this budget. |
| `--skip-self` | Off | Skip same-dataset self alignment; same-dataset Subview becomes unavailable. |
| `--tel <motif> <count>` | Additive, repeatable | Add one-run tel rules to the automatic official + local libraries (does not select telomere refinement tools). |
| `--cen <fasta>` | Additive | Add one-run centromere-related repeats; FASTA names do not bind chromosomes. |
| `--cen-min-len <bp>` | `10000` | Minimum merged centromere-candidate covered bases (gaps excluded). |
| `--cen-min-identity <pct>` | `80` | Minimum individual centromere-repeat hit identity percentage. |
| `--hifi <files...>` | Optional, repeatable | HiFi reads for automatic Gap + Telomere refinement (not legacy pre-LGZ QC); keeps an independent LGZ baseline. |
| `--ont <files...>` | Optional, repeatable | ONT reads for the same stage; use alone or together with `--hifi`. |
| `-gt, --gap-tools <list>` | `degap` with reads | Gap refinement tools (alias `--gapfill-tools`): `degap`, `tgsgapcloser`, `quartet`, `lrgapcloser`, `all`, or `none`. |
| `-tt, --telomere-tools <list>` | `degap` with first typed reads | Telomere refinement tools (alias `--tel-tools`): `degap`, `teloclip`, `telocomp`, `all`, or `none` (`telseeker` is a silent compatibility alias for `degap`). Omitting `-gt`/`-tt` on a new run or first typed-read append to an LGZ-only project-output v2 workspace enables both Gap + Telomere (`degap`). |
| `--lgz-qc-memory-gb <n>` | `80` | Memory limit for legacy workspace reads QC. |
| `--lgz-kmer-size <n>` | `21` | Legacy reads-QC k-mer size; not used by new DEGAP tasks. |
| `--max-fill <bp>` | `1000000` | Length limit for both Step2 optimized refill rounds; can be changed on resume (Mode A/B only; forbidden in Mode C). |

### Telomere / centromere libraries

The v2.0.20 Server package includes the annotation libraries. Older archives are
not changed retroactively. The workflow automatically
uses **official library + local library + this run's `--tel` / `--cen` inputs**.
Explicit flags add to the libraries; they do not replace them or save local entries.

```bash
bash "$SERVER/library.sh" list                 # official + local, including notes
bash "$SERVER/library.sh" list cen
bash "$SERVER/library.sh" add-tel TTTTAGGG 5 --note "Evidence: my publication"
bash "$SERVER/library.sh" add-cen ./my_repeats.fa --note "Evidence: accession or DOI"
bash "$SERVER/library.sh" remove <local_id>   # list shows the generated ID
```

`--note` may be omitted or empty. To edit a local entry, remove it and add it again.
Official entries cannot be removed/disabled in v1. Official data are under
`$SERVER/library/`; user data are under `$SERVER/local/library/`, which updates
never replace. Common tel motifs are TTTAGGG, TTAGGG and TTAGG (both strands).
The initial cen families are Arabidopsis CEN180, rice CentO, maize CentC and human
alpha-satellite; these are representative sequences, not universal species coverage.

`--cen` accepts arbitrary FASTA names, including old `<chr>_centromere` names;
they no longer bind a repeat to one reference chromosome. Every repeat is searched
against every chromosome's assemblies. The output is a **centromere candidate
region**, not a confirmed functional centromere or chromosome assignment.
`--cen-min-identity` filters individual MUMmer hits; `--cen-min-len` filters the
union of hit-covered bases in merged regions (overlaps counted once, gaps excluded).
The internal v1 merge gap is provisionally 200 bp, pending real-data acceptance.
A missing signal is not evidence that the assembly has no centromere.

Prepare freezes sequences, thresholds, all source IDs, SHA-256 and notes into
`tel/`, `cen/` and `metadata/annotation_library_snapshot.json`. Resume uses only
those verified project inputs. Updating installed tools/libraries does not opt an
existing project into a new library; explicitly prepare again, preferably into a
new output directory, to adopt it. Full delivery includes the frozen annotation
FASTA; Light omits all FASTA and retains the provenance snapshot/hashes. The v2.0.20 App retains this
provenance and migrates workspace schema 7 (or earlier) to 8 to store Local View tasks; back up workspaces before upgrading. Older Apps cannot be assumed to
open a migrated workspace. Source review and automated tests have passed; this is
not a claim of genome-wide biological or native-window acceptance. See `server/library/SOURCES.md`
for source records and evidence limits.

#### Aligner-specific options

| Aligner | Option | Allowed values / default |
| --- | --- | --- |
| `minimap2` | `--minimap-preset` | `asm10` or `asm5`; default `asm10` |
| `minimap2` | `-K, --minimap-batch <bases>` | Initial-reference query batch: default `1G`; try `500M` if memory is insufficient. Not a RAM cap. |
| `minimap2` | `-f, --minimap-filter <fraction>` | Project-wide default `0.005` for new projects (no automatic calibration); overriding may change alignments and secondary hits. |

GPM Server uses Minimap2 for genome/pairwise alignment and MUMmer4 for cen-repeat scans. BLASTN and Winnowmap are not available because whole-genome runs could not meet the workflow's runtime and memory requirements. LGZ processing resolves `minimap2` and the MUMmer4 commands from `PATH`.

### 3. Resume and monitor

```bash
bash "$SERVER/run.sh" -o ./gpm_server
```

The current source executes the plan serially and validates checkpoints before reuse. An ordinary scientific-stage failure stops subsequent analysis. Refinement tools are failure-isolated: other successful tools and the LGZ baseline can still be delivered, but the overall exit code is nonzero. Numbered results and archives remain inside `--out`:

| Result / delivery | Path and use |
| --- | --- |
| LGZ / backbone baseline | `05_final/<out>.lgz.fa`; later refinements do not replace it. |
| Gap & telomere FASTAs | `05_final/<out>.<gap_tool>.fa`, `05_final/<out>.tel-<parent>-<tel_tool>.fa`, and `05_final/<out>.manual-<batch16>.fa`; see `05_final/results.tsv` for all published FASTAs. |
| Full / Light & auto patch | One project archive pair (`<out>.full.<fmt>`, `<out>.light.<fmt>`) and one unified Gap + Telomere automatic patch (`<out>.auto.patch.zip`, schema v2 / `gpm_grt_app_project_v2`) in `07_delivery/`. Separate public `.telomere.<batch>.zip` archives are retired for new runs (legacy v1 packages remain readable). Manual batches publish `07_delivery/manual/<out>.manual-<batch16>.patch.zip` (v3). |
| Report entry | `06_report/report.html` overview → `01_lgz` process report, `02_refinement/<tool>/report.html`, `04_telomere/<batch>/`, job diagnostics, and `03_comparison/<batch>/`. |

Earlier numbered jobs keep their per-tool directories. Parallel pigz `tar.gz` is the default; `--archive-format zip` selects ZIP. New archives are not scattered beside the workspace and never recursively include `07_delivery`. An LGZ-only run or bare tool directory is not a successful refinement receipt.

The LGZ process report retains failures, interruptions, unexecuted stages and explicit cache records; its history is `.runtime/history/reports/`, and full diagnostics are `.runtime/logs/run_all.log`. Copy its whole report directory to regenerate offline with `python3 /path/to/report/render_report.py`; see [report format and scope](server/REPORT.md). Refinement reports use every original gap as their own denominator, not the LGZ process report's ≥100-N threshold. Open `06_report/report.html` for refinement status, failure reasons and diagnostics. The pinned DEGAP interactive reports were verified offline in the workspace and in extracted Full and Light archives. The [refinement guide](server/REFINEMENT.md) covers saved-setting replacement, exact pins, consumed reads, genuine final paths and migration commands.

The first `run.sh` invocation prepares and runs the full workflow automatically. Resume with the same command or just `-o`. The existing `prepare.sh` and generated `run_all.sh` remain compatible. After the previous job has stopped, use `bash "$SERVER/run.sh" -o ./gpm_server --threads 64` to change the thread budget; `--lgz-qc-memory-gb` may also be adjusted. Validated completed work is reused, and omitted resource budgets retain their last values. Request matching scheduler resources before resuming; these options do not resize a live job. The generated `run_all.sh` inherits saved budgets but accepts no new resource flags. `--from`, `--until`, and `--stage` overrides remain unsupported.

```bash
tail -F ./gpm_server/.runtime/logs/progress.log
```

The runner now prints compact progress by default; `.runtime/logs/progress.log` contains the
same plain-text view. `.runtime/logs/run_all.log` retains full diagnostics. Terminal colors
are automatic only on interactive outputs, so Slurm logs stay plain. Use the
read-only viewer for colored monitoring, or add `--detailed` for the full log:

```bash
python3 "$SERVER/tools/view_run_log.py" --server-dir ./gpm_server --follow
```

`report/report.html` still receives original events and diagnostic output, not the
filtered display. See [logging controls and compatibility](server/README.md#progress-logs-and-terminal-colors).
Do not update a running job's tools or embedded runtime.

Current unit states are written to `gpm_server/logs/status.tsv`. Only one runner may own a workspace at a time.

### 4. Add data and re-package

Append one dataset and create an add package for an existing desktop workspace/project:

```bash
bash ./gpm_server/add_dataset.sh \
  --ds ds4_name /path/to/ds4.fa \
  -o ./gpm_server/add_ds4_name.zip
```

The new dataset is merged into the server workspace but is not included in the completed LGZ processing and does not rewrite the precomputed Final Path. Its contigs remain available for manual editing in the App.

The initial `run_all.sh` already builds both delivery archives. Re-run the standalone packagers only after later changes such as `add_dataset.sh` or `add_ctg.sh`:

```bash
bash ./gpm_server/package_full_zip.sh
bash ./gpm_server/package_light_zip.sh
```

Use a rebuilt full package for a new desktop workspace or a complete re-import. Add packages are only for an existing workspace/project.

## Desktop App

### Install and import

Download the installer for the client architecture from [GitHub Releases](https://github.com/Jianwei-Zhang/CGAT/releases), then import either delivery archive.

The macOS app is ad-hoc signed and is not Apple-notarized. Drag `GPM2.0.app` to `/Applications` before opening it. If macOS blocks the first launch, open **System Settings -> Privacy & Security** and choose **Open Anyway**. If that control is unavailable, run the following command only for an app downloaded from this project's official GitHub Release:

```bash
xattr -dr com.apple.quarantine /Applications/GPM2.0.app
```

The package preserves the primary and auxiliary dataset roles established during LGZ processing and loads the Server-precomputed Final Path. Project-level paths remain editable and can continue into DEGAP or export.

### Core desktop workflow

| Workspace View | Purpose |
| --- | --- |
| **1. Project, Datasets & Unified Refinement** | Import Full/Light archives or `1_MH63.light.tar.gz`; inspect Home right-side delivery/entry/refinement badges (`Full` / `Light`, `Reference-guided · LGZ` / `User backbone · LGZ` / `Direct backbone (no LGZ)`, `LGZ-only` / `Auto refinement · Gap + Tel`, `Hydration needed`, `Reads QC`), dataset catalog (`Initial backbone` role for user-backbone packages, counts, lengths, N50, N90), backbone comparison view, and the unified **Refinement** panel (Gap + Tel toggles, preview & commit, slot pin/undo/priority, and patch import). |
| **2. Preview** | Inspect chromosome-level Final Path source contributions, remaining gaps, and telomere/centromere markers at a glance before entering a chromosome workspace. |
| **3. Assembly & Subview** | Examine chromosome-wide collinearity ribbons with telomere & centromere markers, filter alignments, manipulate contig cards, and zoom in on local pairwise evidence in Subview (Local View). |
| **4. Final Path & Export** | Reorder, flip, or insert contig slices and gaps (with telomere/centromere markers, per-chromosome baseline restore, and Final Path Log contribution summary), queue and export **Refinement Tasks** (`refinement_tasks.zip` v3 supporting mixed Gap + multi-tool Telomere tasks in a unified `1 row = 1 (locus × tool)` queue paired with `refine.py`) or **Legacy DEGAP-JOBS (scripts)**, or export PNG, TSV, LOG, AGP, and FASTA files. |

**Layout export:** With source sequences available, Home and Assembly write `<name>.agp` and `<name>.components.fa` together. Match AGP column 6 to the first word of each FASTA header (`originalContigID__datasetName`). Each referenced component is included once, full-length and forward; AGP supplies its slice and strand. Escaped names retain their originals in the FASTA description. **Sequence** exports the assembled chromosomes instead. Light projects offer **AGP only**, using the original component IDs and rejecting ambiguous names. A path consisting entirely of gaps has no component FASTA.

### In-app updates (updater-enabled builds)

The following workflow applies to a signed, updater-enabled build. Users of older builds without an updater must manually install the first updater-enabled version once.

- Open **App settings → App updates** at the bottom of the settings panel to see the current version and **Check for updates**. The App will also check in the background and notify you when a newer version is available.
- Update metadata, release notes and packages use the **docs download source first**, falling back to **GitHub Releases** on failure. A valid but not-yet-synchronized docs manifest does not trigger an additional GitHub check.
- The update dialog follows the App's current language, theme and typography. It loads release notes only for the selected language. **Do not remind me for 24 hours** suppresses automatic reminders across restarts; manual checks remain available.
- Choose **Download update**, then **Install and restart** inside the App. There is no need to open a download webpage or locate and launch an installer manually; the operating system may still request installation permission.
- Installation requires a verified update package and successful project-state saving. Wait for active tasks to finish; a failed save stops installation. This updates only the desktop App, not remote Server tools or workspaces.

### Project dataset tables & delivery badges

The project Home right-side header displays compact package identity badges: delivery payload (`Full` / `Light`), entry mode (`Reference-guided · LGZ`, `User backbone · LGZ`, `Direct backbone (no LGZ)`, or `Local assembly`), automatic refinement coverage (`LGZ-only`, `Auto refinement · Gap + Tel`, `Auto refinement · Gap`, or `Auto refinement · Tel`), sequence-hydration alerts for Light packages (`Hydration needed (n)`), and legacy `Reads QC · Enabled` when applicable.

The project dataset table summarizes sequence count, total length, N50, and N90 for the reference (labeled **Initial backbone** for user-backbone packages), primary, auxiliary, and derived datasets. Statistics include all sequences without splitting at Ns and are unaffected by moving or hiding contigs in assembly views. Light packages support the same statistics.

Display names and notes are editable; original identifiers, filenames, and sequence names remain unchanged.

### Export Final Path FASTA from a Light package

Export Final Path TSV from the App, copy it back to the server that retains the original FASTA files, and run:

```bash
bash "$SERVER/export_final_path_fasta.sh" \
  --tsv /path/to/project_Chr01_path.tsv \
  --gpm_server ./gpm_server \
  -o /path/to/project_Chr01_path.fa
```

The helper generated inside `gpm_server/` detects that workspace automatically:

```bash
bash ./gpm_server/export_final_path_fasta.sh \
  --tsv /path/to/project_Chr01_path.tsv \
  -o /path/to/project_Chr01_path.fa
```

GPM v2.0.20 bundles the pinned DEGAP2.0 runtime with Server in the shared `cgat-server` environment and includes the matching App task-card workflow. In App, leave the custom DEGAP path empty. Export jobs, run `bash run_degap_jobs.sh` on Server, then use **Import DEGAP results** to import `degap_results.zip` as candidates without changing Final Path. See the Server guide for scheduler use, updates and provenance checks.

In the current `master` source, GPM2.0 unifies automatic and manual Gap + Telomere refinement under `gpm_grt_app_project_v2` and policy `locus-priority-v2` (Gap priority `degap > tgsgapcloser > quartet > lrgapcloser`; Telomere priority `degap > teloclip > telocomp`, with reversible anchor-relative telomere composition):

- **Project → Refinement**: Toggle automatic Gap and Telomere tools with a live diff preview (**Apply selection** / **Pin** / **Undo slot** / **Resume priority**), inspect backbone comparisons for user-backbone packages, and import unified `<prefix>.auto.patch.zip` (v2, including Light sequence hydration) or manual `<prefix>.manual-<batch16>.patch.zip` (v3) patches.
- **Assembly → Refinement Tasks**: Unified `1 row = 1 (locus × tool)` queue with left `Gap` / `Left Tel` / `Right Tel` badges, symmetrical UI tool labels (`DEGAP GapFiller` vs `DEGAP TelSeeker`, while Server CLI flags remain `-gt degap` / `-tt degap`), multi-tool selection for both Gap (`DEGAP GapFiller`, `TGS-GapCloser`, `quarTeT`, `LR_Gapcloser`) and Telomere (`DEGAP TelSeeker`, `Teloclip`, `TeloComp`), and a single shared top-level Telomere Motif input displaying the project's default motif from SQLite `telomere_rule`.
- **Server manual run**: Run `python .lib/tools/refine.py refinement_tasks.zip` in the matching workspace (reports under `04_refinement/manual/<batch_sha256>/03_report/` and `06_report/report.html`, omitting private Server read paths in HTML; direct whole-genome FASTA at `05_final/<prefix>.manual-<batch16>.fa` and single v3 patch at `07_delivery/manual/<prefix>.manual-<batch16>.patch.zip`). See [server/REFINEMENT.md](server/REFINEMENT.md).
