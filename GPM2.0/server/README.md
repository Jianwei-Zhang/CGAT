# GPM2.0 Server

## Start from draft chromosomes (Server schema 6)

Pass a **pre-filtered, chromosome-only FASTA** with `-b` / `--backbone` (single flag; there are no `--backbone-chrs`, `--backbone-min-len`, or `--use-unplaced-lgz` flags). Every record becomes a target chromosome, in FASTA order. The first header token must be a unique, portable ID; empty and all-N chromosomes are rejected. No record is automatically reassigned.

- **Mode A** (reference-guided LGZ): keep the usual `--ref REF --ds DATA` launch for *de novo* scaffolding.
- **Mode B** (user backbone + donor LGZ): `-b chromosomes.fa` + `--ds` runs donor-assisted LGZ and optional Gap/Tel refinement on the user backbone.
- **Mode C** (direct backbone refinement, no LGZ): `-b chromosomes.fa` without `--ds` requires `--hifi` and/or `--ont` (forbids `--max-fill`), skips Q0 and LGZ completely, and runs direct Gap + Telomere refinement.

```bash
# Mode B: fixed chromosomes, assembly-assisted LGZ. Extra unplaced scaffolds are ordinary explicit donors.
bash run.sh -o draft-donors -b chromosomes.fa --ds unplaced scaffolds.fa --ds donor donor.fa --ref external.fa
# Mode C: direct read refinement; no --ds means Q0 and LGZ Steps 1–3 never run.
bash run.sh -o draft-reads -b chromosomes.fa --hifi reads.fq.gz -gt all -tt all
# Resume the saved job. Use another output for changed chromosome/science inputs.
bash run.sh -o draft-reads
```

Both Mode B and Mode C keep the original target axis. Optional `--ref` adds an **external comparison** (`external`), not replacement chromosomes or a donor. Without it, comparison is against the initial backbone (`self_backbone`); matching the input is not independent validation. See `REFINEMENT.md` and `REPORT.md`. These packages require schema-6/7-aware App readers; see the Desktop release notes before importing.

[中文](README_zh.md) | **English**

The automated assembly-repair engine is **LGZ** (**Linking Inter-assembly Units for Genome Zipping**).

Implementation and new script names use `lgz_*`. Existing `grt_*` Python imports, generated shell entry points and `--grt-*` CLI options remain supported aliases; these naming aliases preserve persisted LGZ stage IDs. The separate numbered-layout and refinement-package changes are described below. This migration applies to the current source checkout; use the legacy names with Server archives published before the corresponding source-asset refresh. See [Server naming compatibility](https://github.com/Jianwei-Zhang/CGAT/blob/master/GPM2.0/docs/lgz-server-implementation.md).

For unified Gap + Telomere automatic/manual refinement (`gpm_grt_app_project_v2`, `locus-priority-v2`), numbered outputs, and legacy workspace migration, see the [refinement guide](REFINEMENT.md).

## Quick start

On your Linux server, download the GPM Server tools (source package) from [Release v2.0.26](https://github.com/Jianwei-Zhang/CGAT/releases/tag/v2.0.26), or the [official docs](https://riceome.hzau.edu.cn/cgat/downloads), then verify, extract into the default or custom directory, and install:

```bash
# 1. Download into the tools directory; keep your project working directory
SERVER="$HOME/bin/GPM_Server"  # Custom paths are supported; do not overwrite an existing installation
(
  set -euo pipefail
  mkdir -p "$(dirname "$SERVER")"
  mkdir "$SERVER"
  cd "$SERVER"
  archive=GPM_Server_2.0.26_source.tar.gz
  curl -fL --connect-timeout 8 --max-time 60 -o "$archive" \
    "https://riceome.hzau.edu.cn/cgat/downloads/v2.0.26/$archive" ||
    curl -fL --connect-timeout 8 --max-time 60 -o "$archive" \
      "https://github.com/Jianwei-Zhang/CGAT/releases/download/v2.0.26/$archive"
  curl -fL --connect-timeout 8 --max-time 30 -o SHA256SUMS \
    https://riceome.hzau.edu.cn/cgat/downloads/v2.0.26/SHA256SUMS ||
    curl -fL --connect-timeout 8 --max-time 30 \
      https://api.github.com/repos/Jianwei-Zhang/CGAT/releases/tags/v2.0.26 |
      python3 -c 'import json,sys; r=json.load(sys.stdin); print("\n".join(a["digest"].removeprefix("sha256:")+"  "+a["name"] for a in r["assets"] if a["name"].endswith("_source.tar.gz")))' > SHA256SUMS
  grep "  $archive$" SHA256SUMS | sha256sum -c -
  tar -xzf "$archive" --strip-components=1
  # 2. Install and verify the isolated environment
  bash ./install.sh
)
```

Continue only after installation succeeds. Run analysis from your project working directory, not the tools directory.

```bash

# 3. Activate it with the command printed by the installer, for example
mamba activate cgat-server

# 4. Prepare, compute, and create the delivery archives
bash "$SERVER/run.sh" \
  --ref /path/to/reference.fa \
  --ds /path/to/assembly.fa \
  -o ./gpm_server
```

For new jobs, find the FASTAs and publication index in `05_final/` and the project Full / Light archives in `07_delivery/`. Open `06_report/report.html` to inspect the delivered paths and their evidence. Existing jobs retain their original layout.

Report tables embed up to 200 preview rows with exact full counts and source paths;
full audit details remain in the Server workspace. This keeps HTML and App report
snapshots compact instead of repeatedly embedding the evidence registry.


The default is parallel `tar.gz` compression with pigz. Use `--archive-format zip` for ZIP; the App accepts both formats.

`--ref` and repeatable `--ds` accept either `<name> <fasta>` or just `<fasta>`.
When the name is omitted, it comes from the FASTA basename: `.gz` and one
`.fa`, `.fasta`, or `.fna` suffix are removed case-insensitively. Runs outside
letters, numbers, dot, underscore, and hyphen are replaced with `_`. Use the
explicit form when you want another name:

```bash
bash "$SERVER/run.sh" \
  --ref reference /path/to/reference.fa \
  --ds assembly /path/to/assembly.fa \
  -o ./gpm_server
```

A successful installation ends with `GPM Server installation: READY`. Check it later without changing the environment:

```bash
bash "$SERVER/install.sh" --check
```

The installer searches for `mamba`, `micromamba`, then `conda`. Select one explicitly when needed:

```bash
bash "$SERVER/install.sh" --manager conda
```

### ARM64 and cluster environments

On Linux ARM64 (`aarch64`/`arm64`), the installer selects a separate dependency
specification. Both Linux ARM64 and x86_64 use `meryl=1.4.2`, avoiding a reproduced multithreaded Meryl 1.4.1
crash on ARM64 while keeping the Meryl version consistent.
Deploy the complete `server/` directory, including both specification files.

When using cluster modules, load tools and runtime libraries for the execution
node's architecture and set `MERQURY` as required by that Merqury installation.
Finding a command on `PATH` does not prove it can run: `GLIBCXX_* not found`
indicates an incompatible C++ runtime. Load the matching GCC runtime or use the
isolated environment created by the installer. Keep the same environment active
for `run.sh`.

When an external QC command fails, the Server log includes bounded stdout/stderr
tails so the underlying error remains available after temporary QC cleanup.

`run.sh -t 32` sets the total compute-thread budget. Newly prepared workspaces
automatically share it across independent alignment tasks.

### Historical workspace provenance fixes (old stage numbering)

The error `cannot map filtered Step3 gap back to q2` can occur when a run of
`N` bases lies inside a source contig or spans multiple path segments. Step3 now
preserves those gap origins through filtering, including merged gaps.
The finalization error `accepted event disappeared before q4 without one exact q3 segment`
can also result from a partially trimmed Step2 patch; the retained-source fix
preserves its exact surviving fragments and original replay history.

Use the updater below, then rerun or resubmit `run_all.sh` in the same environment
when you are ready. Required stage results are regenerated while compatible raw
MUMmer caches can be reused. The updater itself never starts analysis.

### Update tools, skill, and project runtime

Use the same command to check or update:

```bash
bash ~/bin/GPM_Server/update.sh
```

This entrypoint requires a source package containing `update.sh`. If an older package lacks it, follow the Server/skill one-time adoption instructions rather than overwriting the installation.

For custom installations use the actual path. Run it from the project root or a
child directory to align that project's `.lib/` runtime (legacy `.prepare_lib/`
and older numbered-workspace `.runtime/prepared/` remain compatibility read/migration paths only) with tools. Outside a
project, other projects are not scanned. Checks/downloads prefer the
[official docs](https://riceome.hzau.edu.cn/cgat/downloads), falling back to
[GitHub Release](https://github.com/Jianwei-Zhang/CGAT/releases/latest) on failure.
Size, SHA-256 and the source file manifest are verified. Tools and skill come from
one release bundle; refreshed same-version assets are detected too.

- All scoped files match: reports already up to date.
- New files or an outdated runtime: lists changes, backs up originals, and updates without a Y/N prompt.
- Works with closed stdin and batch jobs. No `--check`/`--yes` flags are needed.
- Preserves the whole skill `local/`, valid bindings, inputs, results, logs, caches,
  custom generated scripts and dependency environment. Byte-recognized old `run_all.sh` launchers are upgraded with a rollback backup.
- Separately installed skills registered with `server_tools_path.sh --set` are
  updated too; agent configuration is not scanned.

Stop all affected jobs, including other nodes, before updating. Active jobs,
conflicting paths, known custom edits, dependency-spec changes and unsupported
legacy plans stop the update; it never reinstalls dependencies or reruns analysis.
An explicit update lists legacy files without a baseline and backs them up before replacement; known modified official files remain protected. Backups live under the project's
`.run_all/server-update-*`, or under tools when no project is selected. Failed
writes attempt rollback; a successful update prints an advanced rollback command.
Reload the agent session after a skill update. For older tools without `update.sh`,
follow the [one-time adoption procedure](skills/gpm-server/references/official-updates.md),
not an overwrite/reinstall. Docs can work without GitHub; a stale mirror cannot
downgrade a newer installed version/build. Network or integrity failure never
means “already latest”.

### Independent LGZ stage controls and execution profiles

On a fresh Q0, the chromosome selector penalizes material off-chromosome sequence. It does not cut a source merely because it disagrees with the reference. See [reviewed breakpoints](Q0_BREAKPOINTS.md) for the optional certificate, coordinate conventions and freeze behavior.

New workspaces use **package schema 4** and continuous stage/output numbering:

| Stage | Script | Output |
| --- | --- | --- |
| Evidence-guided initial path | `prepare_lgz_inputs.sh` | q0 |
| Patch validation and repair branches | `run_lgz_step1.sh` | q1 |
| Structural correction and optimized refill | `run_lgz_step2.sh` | q2 |
| Telomere recovery and Final Path | `run_lgz_step3.sh` | q3 |

Run these in order, normally through `run_all.sh`. Each real stage has its own
checkpoint; the removed identity stages produce no q0r1/q0f files. Step2 verifies
its Step1 dependency before starting. Repair code changes invalidate decisions,
while content-compatible raw MUMmer alignment caches remain reusable.

Historical schema-2/3 packages remain readable with their original numbering.
They are not relabeled or migrated in place to this execution chain: prepare a
new schema-4 workspace and keep the old results. The historical recovery notes
above refer to their original matching runtime, not to a numbering migration.

Newly prepared workflows enable the validated optimization route by default:

- `--lgz-execution-profile optimized`: uses a shared CPU/memory-bounded `nucmer` pool, largest-target-first scheduling, verified partition FASTA reuse, exact anchor indexes, and coordinate-parse cache reuse while preserving deterministic output and tie-breaking order.
- Verified guideless dovetails are closed before Step 1 MUMmer by default (`GPM_LGZ_STAGE0_DOVETAIL=1` or unset). Set `GPM_LGZ_STAGE0_DOVETAIL=0` before running Step 1 to retain the original gap queries and defer these cuts to Step 2. Switching modes changes the Step 1 decision checkpoint, not frozen Q0 or the raw MUMmer cache format.
- `--lgz-step1-mummer-scope gap-screen` and `--lgz-step2-mummer-scope gap-screen` (both enabled by default): align local gap-flank windows directly and project coordinates back to whole-chromosome space, with boundary-clip guards and source-specific full-chromosome resolution for fenced donor contigs. Pass `full` to run unconditional whole-chromosome alignment for reference audits.
- Optimized Step2 refill batches same-round flank queries and reuses content-verified `.mmi` indexes.

To fall back to the unscreened baseline profile when preparing a **new** workspace, pass:

```bash
--lgz-execution-profile baseline --lgz-step1-mummer-scope full --lgz-step2-mummer-scope full
```

New `run.sh` and generated `run_all.sh` launchers check for a code-only update before analysis and before acquiring the run lock. They reload code after updating, without user configuration. Before a network check, a stopped prepared runtime can also be aligned from the verified local installation, so older updaters that omitted nested modules do not require a second download on an offline compute node. If the check fails before any mutation, an integrity-verified installed runtime can still run offline; a write/rollback failure stops startup. Git/development packages and help-only calls do not contact the update service. An explicit `update.sh` also upgrades byte-recognized old `run_all.sh` launchers with a rollback backup; customized scripts are not overwritten.

For a Step2 `missing its output gap interval` failure, update both tools and the affected workspace runtime before resuming. Structural edits now register absorbed GAPs on both sides; partial or ambiguous origin mappings fail explicitly. Preserve logs, results, and raw-alignment caches; dependency reinstallation is not required.

## Optional AI agent skill

The Server package bundles the official [`gpm-server` skill](skills/gpm-server/SKILL.md) (v5) to guide supported AI coding agents through operational Server workflows without replacing direct CLI usage.

### 1. What it does

- **Environment & preflight checks**: Verifies the unified `cgat-server` environment (`install.sh --check`), Linux `x86_64` / `aarch64` compatibility, and input FASTA/FASTQ roles.
- **Mode A / B / C & multi-tool refinement**: Launches reference-guided LGZ (**Mode A**), user-backbone + donor LGZ (**Mode B**), or direct read refinement (**Mode C**, `-b` without `--ds`), plus unified Gap (`-gt`) + Telomere (`-tt`) refinement and `refine.py` manual task batches.
- **HPC cluster submission & recovery**: Pairs `--threads` with scheduler RAM grants, monitors `.runtime/logs/`, resumes safely from validated checkpoints, and diagnoses failures from workspace evidence first.
- **Coordinated updates & SHA-256 handoff**: Synchronizes tools, registered skills, and project `.lib/` via `update.sh`, and verifies `05_final/results.tsv`, `06_report/report.html`, and `07_delivery/` archive digests.

### 2. 1-step install & path binding

Paste this prompt into your AI agent to install and bind the skill:

```text
Install the official gpm-server skill for this AI agent:
https://github.com/Jianwei-Zhang/CGAT/tree/master/GPM2.0/server/skills/gpm-server
Prefer the Server source package from https://riceome.hzau.edu.cn/cgat/ and fall back to
GitHub Release on failure. Install the complete skills/gpm-server/ directory from that package.
If Server tools are already installed, ask me for their path; otherwise offer ~/bin/GPM_Server
or a custom path. After confirmation, bind the path and preserve any existing local/ notes.
```

If you copied `skills/gpm-server/` manually into an agent skill directory, bind it once to your Server installation:

```bash
bash /actual/skill/scripts/server_tools_path.sh --set /actual/GPM_Server
```

### 3. Copy-paste task prompts

- **Mode A — Reference-guided LGZ + read refinement**:
  > Use `$gpm-server`. Check `cgat-server`, then submit a Mode A job to `-o /work/runs/sample_a` with `--ref /data/ref.fa`, primary `--ds /data/hifiasm.fa`, support `--ds /data/verkko.fa`, `--hifi /data/hifi.fq.gz`, and `-t 32`. Follow this cluster's scheduler rules and report verified `05_final/` and `07_delivery/` SHA-256 outputs.
- **Mode B / Mode C — User chromosome backbone (`-b`)**:
  > Use `$gpm-server`. Run on pre-filtered backbone `-b /data/chr_backbone.fa` in `-o /work/runs/sample_bc` with `--hifi /data/hifi.fq.gz -gt all -tt all -t 32` (add `--ds /data/donor.fa` for Mode B donor LGZ, or omit `--ds` for Mode C direct read refinement; optional `--ref /data/ext.fa` for external comparison).
- **Cluster checkpoint resume or synthetic smoke test**:
  > Use `$gpm-server` to inspect why `/work/runs/sample_a` stopped, verify scheduler resources, and resume safely without altering inputs or deleting caches (or run the [synthetic smoke test](skills/gpm-server/references/smoke-test.md) in a fresh throwaway directory to verify the cluster setup).

### 4. Updates & safety boundaries

- **One-command sync**: Run `bash ~/bin/GPM_Server/update.sh` (from a project directory when aligning its `.lib/` runtime) to non-interactively update Server tools and registered skills together; see [official updates](skills/gpm-server/references/official-updates.md).
- **Automatic local memory**: Verified host/cluster troubleshooting lessons are automatically deduplicated into `local/notes.md` and preserved across updates; see [local learning](skills/gpm-server/references/local-learning.md).
- **Strict operational guardrails**: Never runs pipelines on login nodes, never alters scientific parameters or dataset order to force a pass, and never overwrites existing results or removes live locks.

## Progress logs and terminal colors

The prepared `run_all.sh` uses a compact console view by default. Stage boundaries,
validated reuse, rate-limited MUMmer chromosome counts, warnings and errors remain
visible. Per-chromosome copy/parse timings and cache hashes stay in the detailed log.
A quiet running unit emits a heartbeat after 60 seconds; progress is append-only,
not a terminal animation. Unknown child output is retained rather than guessed away.

- `.runtime/logs/progress.log`: compact, plain-text progress; appended across invocations.
- `.runtime/logs/run_all.log`: full timestamp/run-ID/event diagnostics, including performance metrics.
- `06_report/01_lgz/report.html`: unchanged report schema and data source. Original events and
  child output reach reporting/cache detection before presentation filtering. The
  existing bounded report output tail is retained; the full log remains authoritative.

From the Server tools directory:

```bash
# Read-only viewer; Ctrl+C stops viewing, not the analysis job.
python3 "$SERVER/tools/view_run_log.py" --server-dir ./gpm_server --follow
# Read full diagnostics instead.
python3 "$SERVER/tools/view_run_log.py" --server-dir ./gpm_server --detailed --follow
# Plain-text viewing works without the viewer.
tail -F ./gpm_server/.runtime/logs/progress.log
```

Colors apply only to displayed status labels. Auto mode colors interactive terminals,
not Slurm `.out` files or pipes, and respects `NO_COLOR` and `TERM=dumb`.
Both the viewer and generated runner accept `--color auto|always|never`; an explicit
`always` overrides auto detection/`NO_COLOR`. Persistent logs and report data never
receive presentation color codes. To retain the old verbose console format on a
**subsequent** invocation, use `bash ./gpm_server/run_all.sh --log-style detailed`.
These flags belong to `run_all.sh`, not `run.sh`/`prepare.sh`.

Old prepared workspaces retain their embedded runtime until explicitly updated.
Do not replace tools/runtime while a job is running. This presentation change does
not require deleting caches, repreparing inputs, or changing the dependency environment.

## Minimap2 CIGAR assertion diagnostics

Each run records minimap2 path/version/SHA-256 and existing input-index length
summaries in `.run_all/diagnostics/<run-id>/minimap2_runtime.json`. A long record
is a risk indicator, not proof of a CIGAR overflow; the snapshot neither changes
parameters nor replaces the actual per-command logs or FASTA validation.

`MINIMAP2_CIGAR_ASSERTION` identifies an observed `mm_update_extra`/`mm_fix_cigar`
span assertion. Preserve `command.sh`/`command.txt`/`command.json`, `stderr.log`,
`tool_version.txt`, partial outputs and Slurm accounting. Failed work remains
failed, downstream work does not proceed, and separate LGZ failed attempts are
retained under `grt/failed/` rather than overwriting an earlier attempt.

Do not remove `-c`, filter out long queries, or silently change assembly presets
as a workaround. The tested minimap2 2.31 tuning flags did not fix a reproducible
270 Mb single-operation failure; `--max-qlen` only hid it by omitting the query.
See the [parameter audit](validation/minimap2-long-cigar-20261029.md).
The installed minimap2 binary and CGAT's alignment defaults are unchanged.

## File roles

| File | Purpose | When to run it |
| --- | --- | --- |
| `install.sh` | Create, update, and verify the `cgat-server` environment | First installation or dependency updates |
| `update.sh` | Check and update Server tools, bound skills, and project `.lib/` runtime (legacy `.prepare_lib/` and `.runtime/prepared/` supported for compatibility/migration) | Routine maintenance and workspace runtime alignment |
| `env.sh` | Compatibility entry for `install.sh` | Only for existing commands |
| `run.sh` | Prepare and execute the full workflow, or resume an existing workspace | First run or recovery |
| `prepare.sh` | Compatibility entry for preparation only | When separate script generation is needed |
| `export_final_path_fasta.sh` | Rebuild FASTA from a Final Path TSV exported by the App | Optional late-stage task, not installation |

`--from-stage` (alias `--resume-from`) starts at a unit in the **saved plan**. For example,
`bash "$SERVER/run.sh" -o ./gpm_server --from-stage evidence` skips earlier units without validating them.
The log records `SKIP_BREAKPOINT`, not success, for skipped work. Other aliases are `prepare`/`q0`,
`step1`, `step2`, `step3`, `gap`/`refine`, `tel`/`telomere`, and `package`. Use an unchanged workspace:
ordinary fast resume trusts successful receipts and recorded sizes, so it cannot detect same-size edits.
`--skip-upstream-checks` names this default explicitly. For a deep audit use `--strict-verify` or
`CGAT_STRICT_VERIFY=1` without a breakpoint. A stage with no usable receipt may need to run again.

Rerun the same `run.sh` command, or use `bash "$SERVER/run.sh" -o ./gpm_server` to resume with validated results reused. The generated `run_all.sh` remains directly executable. After stopping the previous job, change the thread budget with `bash "$SERVER/run.sh" -o ./gpm_server --threads 64`; `--lgz-qc-memory-gb` may also be adjusted. Omitted budgets retain their last values, including when using `run_all.sh` directly. Request matching scheduler resources first; this does not resize a live job. Resource changes do not alter analysis settings or invalidate otherwise valid completed work.

With `asm10`, Q0 regional supplementary mapping applies regardless of reference size. A partially placed segment is searched in windows. If a window has no localized target, only that window searches the remaining original candidate targets; its siblings keep their localized searches. A verified complete native result is reused first. This routing does not by itself select a reduced evidence scope or change minimap2 filtering.

In the subsequent candidate-chromosome search, a target without reference placement does not invalidate a query’s anchored windows. On a complete-matrix cache miss, only those query windows are mapped against that target’s full sequence. Local targets keep their existing search. These results are regional evidence, not a complete whole-segment matrix. A query without usable windows retains the existing cache-only fallback.

Q0 does not construct a chromosome path for the unplaced reference labels `Un` and `chrUn` (case-insensitive, exact names). Their evidence and source records are retained. The automatic 2 GiB base-PAF gate still selects the initial search scope. After at most two local proof repairs, unresolved placements or overlap cuts are withdrawn rather than triggering a full search. If no supported chromosome path survives, eligible records of the primary de novo assembly are carried forward separately in their original orientation and length, including original gaps. They are explicitly reported as unlocalized scaffolds, not chromosome assignments. Invalid inputs or damaged evidence are not a fallback condition.

For non-regional Q0 candidate-chromosome alignments, `--threads N` is a shared budget: independent minimap2 jobs can overlap, while identical requests share a verified PAF. Discovery rounds still run in dependency order. Concurrency also requires a known job memory budget; otherwise mapping stays serial. On Donau, request memory as well as CPUs in the scheduler job (not a new CGAT flag). A small memory reservation is not treated as the node's free RAM.

On compute nodes where update sources are unreachable, startup verifies the local installation and aligns `.lib/` (or legacy `.prepare_lib/` / `.runtime/prepared/` compatibility runtimes) without downloading. Detailed failed checks are saved in `.runtime/run_all/update-check.log`; offline startup does not imply that the local version is the latest.

`--max-fill <bp>` sets the length limit for both Step2 optimized refill rounds (default: `1000000`). Change it with `bash "$SERVER/run.sh" -o ./gpm_server --max-fill 2000000`; use a new output directory when changing inputs or other preparation settings.


See the parent repository's `README.md` for the complete options and desktop workflow.

### Initial-reference mapping speed and memory

Initial reference mappings run one assembly at a time in `--ds` order. Each gets the full
`-t` thread budget, capped by the CPUs available to the process. This avoids overlapping
memory peaks across assemblies; it does not guarantee full CPU utilization. Resume skips
validated reference mappings. Q0 and later LGZ stages keep their existing scheduling.

New workspaces default to `-K 1G` (query batch size, **not a RAM limit**).
If memory is insufficient, try `-K 500M`; this does not guarantee the task will fit.
New projects use a single minimap2 seed filter across CGAT mappings: `-f 0.005`.
Override it at creation, e.g. `-f 0.001` (long form `--minimap-filter`). The same
value applies to initial reference (including long-query windows), cross-assembly,
self and Q0 supplemental mapping, and to minimap2 calls in subsequent LGZ and managed refinement stages. Other aligners are unchanged. Window projection inherits the effective occurrence
threshold from the original index. There is no species/size gate or filter pilot for
new projects. Filtering may change alignments, including secondary hits. Existing
workspaces retain their prepared policy; change scientific settings in a new output
directory, not by resuming a partially mapped workspace. `-K`/`--minimap-batch`
remains an initial-reference resource option, independent of `-f`.

Each newly published reference PAF has an output-hash-bound
`result.alignment.json` companion recording the policy and actual source options.
Full and no-FASTA delivery packages retain these records in
`metadata/alignment_provenance.json`, without copying private logs or caches.
Legacy results without a companion remain supported; no policy is invented for them.

Large PAF audits use exact disk-backed statistics rather than a blanket 64-MiB
result limit. Provide sufficient temporary space; an audit error preserves
completed native work for a later resume. Pilot/review execution budgets remain
finite, and no rows are sampled away to make an audit fit.

For a stopped workspace, `bash "$SERVER/run.sh" -o ./gpm_server -K 500M`
changes the batch size for unfinished work without rerunning valid completed alignments.
Existing workspaces retain their prepared defaults; changing `-f` requires a new output directory.
Newly added datasets inherit the prepared filter and saved batch setting.

### Ultra-long initial-reference alignments

For initial-reference `asm10` mapping, the Server keeps queries shorter than **100,000,000 bp** whole.
At or above that length it uses 5 Mb window cores with 100 kb of context, regardless of reference size.
It projects the alignments back onto the original query coordinates and keeps the whole-record review
for ambiguous results. This is a performance threshold, separate from the 268,435,455-base packed-CIGAR
operation limit. It does not change self, assembly-to-assembly or Q0 supplementary mapping or require a new option.

Long-query handling requires minimap2 `2.31-r1302`;
this route supports Linux ARM64 without the x86 companion. The legacy confidence
reconstruction route still requires the bundled companion for the host architecture (Linux x86_64 or ARM64, glibc 2.17).
Ordinary mapping does not require that companion. Unsupported recovery fails explicitly
without publishing partial output or inventing MAPQ. Resume reuses only verified
completed groups and explicitly reviewed runtime migrations.

Keep original inputs and failed-job evidence. Resume a stopped supported workspace
with the same `run.sh` command or its `run_all.sh`; only source-checked unfinished
reference commands are migrated, with a rollback journal. A compatible completed
reference checkpoint stays intact. Local synthetic validation is not a claim that
a customer's unavailable whole wheat assembly has been biologically validated.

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
`03_lgz/06_annotations/tel/`, `03_lgz/06_annotations/cen/` and `.runtime/metadata/annotation_library_snapshot.json`. Resume uses only
those verified project inputs. Updating installed tools/libraries does not opt an
existing project into a new library; explicitly prepare again, preferably into a
new output directory, to adopt it. Full delivery includes the frozen annotation
FASTA; Light omits all FASTA and retains the provenance snapshot/hashes. The v2.0.20 App retains this
provenance and migrates workspace schema 7 (or earlier) to 8 to store Local View tasks; back up workspaces before upgrading. Older Apps cannot be assumed to
open a migrated workspace. Source review and automated tests have passed; this is
not a claim of genome-wide biological or native-window acceptance. See `library/SOURCES.md`
for source records and evidence limits.

## DEGAP2.0 in the shared Server environment

The manual App `DEGAP-JOBS` workflow below describes the released legacy-layout
protocol. The source collector now isolates numbered-workspace candidates under
`04_refinement/automatic/degap/06_manual/01_catalog/` instead of mutating the original LGZ
metadata. Matching source builds now resolve the actual Server runtime and bind
seed sources by identity/content rather than guessing portable App paths. A
controlled App export/Server collection/original-App import has passed without
changing the manually edited Final Path; this is not real native-tool acceptance.
Original migration-bound manual caches can be adopted without rerunning their jobs/alignments; unknown prior result ZIPs remain protected. Final acceptance remains pending. This is separate
from automatic post-LGZ refinement and importing its new App delivery package. For the current source's project-scoped manual refinement tasks (`refinement_tasks.zip`), use the `refine.py` entrypoint below.

GPM v2.0.20 includes the pinned DEGAP2.0 Server runtime and the matching App
task-card workflow described below. Update both Server and App to use this workflow.

A Server package built from this source includes the runtime. `bash server/install.sh`
(from `GPM2.0/` in a repository checkout), or `bash install.sh` (from an extracted Server package),
installs GPM and DEGAP dependencies together into **cgat-server**. Do not create a
second `degap_env`. The installer updates an existing CGAT-managed environment;
`--check` verifies both external commands and the required Python modules.
Stop affected jobs before updating an existing environment. For an older Server
installation, run the new package's installer first, then update installed tools
and the project runtime (`.lib/` in new workspaces; legacy `.prepare_lib/` and older numbered-workspace `.runtime/prepared/` remain compatibility read/migration paths only); keep the existing project and its results.
If the old updater still rejects the changed dependency specification, run the
**new package's** updater against the old installation from the existing project:
`python /path/to/new/GPM_Server/tools/update_server.py /path/to/installed/GPM_Server`.
This uses the new dependency verifier and preserves the installation binding.
The code-only updater does not install dependencies on your behalf.

In App, leave **Custom DEGAP path** empty to use the project runtime. Keep the
Server project directory and HiFi/ONT read paths set to their actual remote paths.
A custom DEGAP installation remains available under the advanced settings.

1. Export **DEGAP-JOBS** from the desired Final Path chromosome. Transfer the
   **whole export directory**, including `jobs.tsv`, `degap_jobs/*.json`, scripts
   and `prepare_degap_shared.sh`, to the Server. Keep the original App workspace:
   its export receipts are required to associate returned candidates safely.
2. Activate `cgat-server`, enter that directory and run `bash run_degap_jobs.sh`.
   It prepares shared reads, runs the exported jobs sequentially, then collects
   completed candidates. For scheduler-submitted jobs, run the shared prepare
   once, submit the per-job scripts, and finally run `bash collect_degap_results.sh`.
3. The collector builds alignments, adds derived candidates to Server metadata,
   keeps rollback backups under `.run_all/degap-publish-*`, and produces
   `degap_results.zip`. It reuses immutable input FASTA files while staging changed
   data; it does not copy the complete workspace for every candidate. Do not run
   other project mutations while collecting. Failed/uncompleted jobs are listed
   in the package manifest, not represented as successful repairs.
4. In the original App project, click **Import DEGAP results** on the DEGAP task
   card and select `degap_results.zip`. Targets are recovered from the export
   receipts; there is no need to choose a FASTA, chromosome or track manually.
   Imported contigs remain **candidates**. Review the alignment before adopting
   them; import does not replace or edit Final Path.

The importer rejects foreign/stale receipts, changed source objects, altered
package hashes and changed previously imported results. A later collection can
include earlier imports: unchanged entries are skipped and only new candidates
are added. A package containing only previously imported tasks is rejected.
A batch failure or cancellation rolls back new candidates from that batch. Re-export after changing inputs/settings;
use a fresh output directory when the prior one belongs to different inputs.
Legacy individually exported jobs can still use a custom DEGAP path, but result
packaging/automatic association requires a new export with receipts.

Maintainers: `python3 GPM2.0/scripts/sync-degap-runtime.py` regenerates
`server/tools/degap_core` from the parent repository's pinned `DEGAP2.0` gitlink;
`--check` verifies the snapshot. Do not edit the generated runtime directly.
Its `SOURCE.json` records the upstream revision and per-file SHA-256 hashes.

Pinned-runtime limitation: GapFiller requires a maximum round count of at least 1 (or unset); zero-round TelSeeker is supported. The wrapper rejects zero-round GapFiller explicitly instead of silently changing its parameters.

### Automatic post-LGZ refinement (current source)

With `--hifi` and/or `--ont`, the default gap tool is `degap`; a project-output v2 workspace also enables DEGAP TelSeeker on first supplying reads without tool flags. With no reads, a new run is LGZ only. A completed numbered LGZ-only workspace can append reads in place without rerunning valid LGZ/reference work.

```bash
bash ./gpm_server/run_all.sh --hifi /reads/hifi.fq.gz --ont /reads/ont.fq.gz
bash ./gpm_server/run_all.sh --gap-tools degap,tgsgapcloser,quartet,lrgapcloser
```

The four engines run sequentially and independently from the same LGZ baseline. `--gap-tools none` disables only this invocation; no `--final-tool` is needed. See the [full guide](REFINEMENT.md) for read allocation, exact pins/disclosed patches, saved-setting replacement and recovery boundaries. Unnumbered old workspaces need explicit migration first; do not re-prepare them or delete valid results.

On a new job, `05_final/results.tsv` lists the direct LGZ/backbone baseline (`<out>.lgz.fa`), automatic Gap tool variants (`<out>.<gap_tool>.fa`), automatic Telomere tool variants (`<out>.tel-<parent>-<tel_tool>.fa`), and snapshot-backed manual-batch FASTAs (`<out>.manual-<batch16>.fa`); details are in `06_report/report.html`. `07_delivery/` publishes one project Full/Light pair (`gpm_grt_app_project_v2`) and a single cumulative automatic patch (`<out>.auto.patch.zip`, schema v2) covering both Gap and Telomere automatic refinement (retiring separate public `.telomere.<batch>.zip` archives for new runs; legacy v1 compatibility is preserved). Adding automatic results updates the pair and unified patch; project import does not require picking a single tool version upfront.

### Project-scoped manual refinement (current source)

For project-scoped manual refinement tasks (`refinement_tasks.zip`, schema v3 supporting mixed Gap and multi-tool Telomere tasks) exported from the matching App, run from the corresponding Server workspace root:

```bash
python .lib/tools/refine.py refinement_tasks.zip
# Optional repeatable read overrides; default validates, prepares, and executes directly.
python .lib/tools/refine.py refinement_tasks.zip --hifi /reads/hifi.fq.gz --ont /reads/ont.fq.gz
# Advanced option: validate and prepare local inputs without running native tools.
python .lib/tools/refine.py refinement_tasks.zip --prepare-only
```

New workspaces expose their public runtime at `.lib/`; legacy `.prepare_lib/` and older numbered-workspace `.runtime/prepared/` are compatibility read/migration paths only. `~/bin/refine.py` may also be used as a global entrypoint; it resolves the current project's runtime first (`.lib/`, falling back only for compatibility to `.prepare_lib/` or `.runtime/prepared/`) without mixing versions across projects.

Manual batch reports are under `04_refinement/manual/<full-batch-digest>/03_report/`. With a snapshot-backed task bundle, use `05_final/<out>.manual-<batch16>.fa` directly and import the single manual batch v3 patch `07_delivery/manual/<out>.manual-<batch16>.patch.zip` into the original App project via **Refinement**. The project Full/Light pair is unchanged. Legacy tasks without snapshots return only local patches. Under canonical policy `locus-priority-v2`, both Gap loci (`degap`, `tgsgapcloser`, `quartet`, `lrgapcloser`) and Telomere loci (`degap`, `teloclip`, `telocomp`) support multi-tool execution in the same batch: complete closures / verified extensions take precedence, with ties resolved by `degap > tgsgapcloser > quartet > lrgapcloser` for Gap and `degap > teloclip > telocomp` for Telomere.

### Terminal refinement (Unified Gap + Telomere)

On a new project or when adding HiFi or ONT reads for the first time to an existing LGZ-only project-output v2 workspace (`bash run.sh -o JOB --hifi reads.fq.gz`), omitting both tool flags runs DEGAP GapFiller, then DEGAP TelSeeker. Use `-tt none` to skip telomere refinement. If you opted out before adding reads, use `-tt degap` to opt in. A plain `-o JOB` resume enables nothing new; a workspace already configured for gap refinement alone stays gap-only even if you supply its reads again. Use `--gap-tools` / `-gt` (alias `--gapfill-tools`) and `--telomere-tools` / `-tt` (alias `--tel-tools`); each accepts `all`, `none` or a comma-separated subset. Both flags default to `degap` with reads: `-gt degap` selects GapFiller and `-tt degap` selects TelSeeker. `-tt telseeker` remains a silent compatibility alias for `degap`. Explicit gap selection alone remains gap-only on a job not previously enrolled. `--tel MOTIF MIN_REPEAT` configures LGZ motif rules, **not** tool selection.

```bash
bash run.sh -o JOB --hifi hifi.fq.gz -gt all -tt degap,teloclip,telocomp
bash run.sh -o JOB -gt none -tt degap  # telomeres from LGZ only
bash install.sh --telomere-tools all      # install or refresh the locked telomere runtimes
```

All selected tel tools use the **same parent**: among the current successful gap publications choose most closed gaps, then most accepted edits, then `locus-priority-v2` order (`degap > tgsgapcloser > quartet > lrgapcloser`). If no gap tool was requested or no gaps remain, use LGZ. If every requested gap tool failed, report `blocked_parent`. No unique supported canonical motif means a verified skip, not a measured zero. Only additions that independently score positive at the intended end are delivered; the parent sequence is never replaced. For `DEGAP TelSeeker` in `assembled_telomere` mode, admission binds and certifies the winning-round `used_reads` from SHA-256-verified family receipt artifacts. A positive signal is not a T2T claim.

New Server results use `tel-<parent>-degap`, for example `tel-lgz-degap` or `tel-degap-degap`. Published `tel-<parent>-telseeker` files keep their names and remain verifiable. After updating Server, refresh the managed telomere runtime receipts with the installer above if the lock changed.

Find each genome in `05_final/results.tsv` and end-by-end comparisons in `06_report/04_telomere/<batch>/`. In project-output v2 (`gpm_grt_app_project_v2`), automatic telomere versions use reversible anchor-relative composition and are delivered together with Gap results inside the unified project Full/Light pair and single `07_delivery/<prefix>.auto.patch.zip` (schema v2). Separate public `07_delivery/<prefix>.telomere.<batch>.zip` archives are retired for new runs (legacy v1 artifacts remain compatible). For reproducible standalone runs: `python3 tools/post_lgz_telomere_refinement.py --server-dir JOB --baseline gap:degap -tt degap`. Public launchers choose the parent automatically.
