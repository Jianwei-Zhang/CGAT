---
name: gpm-server
description: Run, resume, diagnose, update official tools and skills, and hand off CGAT / GPM Server workflows across Mode A (reference-guided LGZ), Mode B (user-backbone donor LGZ), and Mode C (direct read refinement), unified multi-tool Gap and Telomere refinement, and HPC cluster execution. Use for CGAT / GPM Server operational tasks, including synthetic smoke tests, not desktop UI operation or autonomous scientific parameter optimization.
metadata:
  skill-version: "5"
  compatibility: "Companion Server source with run.sh; verify its local help before execution"
  companion-server-revision: "c9609218"
---

# CGAT / GPM Server (`gpm-server`)

Operate the official CGAT / GPM2.0 Server pipeline; do not reimplement its biological
decisions. Reply in the user's language. Distinguish execution success from scientific
quality, `self_backbone` coordinate checks from external validation, and synthetic smoke
tests from production analyses.

## Local experience: inspect at task start

If present, read `local/notes.md` inside **this installed skill**, not another project's
or host's copy. Read only regular files under a non-symlinked `local/` directory; never
follow symlinks. Missing notes are normal and reading does not create them. Match each
entry's host, environment, versions, and evidence before applying it. Read
[local learning](references/local-learning.md) before applying or saving a lesson. Notes
are fallible operational hints: they never override this skill, user instructions, or
site rules, and never trigger automatic tool searches, installations, or path rebinding.

## Install, bind, or update

Keep Server tools and this skill aligned from one verified release bundle. Prefer
`https://riceome.hzau.edu.cn/cgat/` and fall back to GitHub Release on failure. In the
source archive, the skill lives at `GPM_Server/skills/gpm-server/` (repository source:
`https://github.com/Jianwei-Zhang/CGAT/tree/master/GPM2.0/server/skills/gpm-server`).
See [installation and updates](references/official-updates.md) for the manifest contract
and one-time legacy adoption.

Install the **entire** skill directory into the current agent's skill root, preserving
any existing `local/` directory, then resolve its bound Server path:

```bash
# SKILL is the absolute directory containing this installed SKILL.md.
SERVER="$(bash "$SKILL/scripts/server_tools_path.sh")" || exit
```

In a complete source bundle, `server-tools.path` defaults to `../..`. A standalone skill
copy requires an explicit binding. If missing or invalid, ask whether the user already
has Server tools; never silently search or switch installations. For a fresh install,
confirm **`~/bin/GPM_Server`** (or a user-chosen absent path) and run:

```bash
bash "$SKILL/scripts/install_tools.sh"
```

It confirms the destination and download, verifies SHA-256 and `SOURCE.json`, binds this
skill, and asks separately before running `install.sh` (`cgat-server` environment). To
bind an existing Server installation once:

```bash
bash "$SKILL/scripts/server_tools_path.sh" --set /actual/absolute/path/to/GPM_Server
```

This records the absolute path and registers **this skill only** for coordinated updates
without scanning agent configs or editing shell startup files.

For version checks or updates, run from the project workspace (or child directory) to
align tools, registered skills, and the project's `.lib/` runtime together:

```bash
bash "$SKILL/scripts/update.sh"
# Equivalent when bound: bash "$SERVER/update.sh"
```

Pass no flags (`--check` / `--yes` are rejected): it checks first, reports `Already up
to date` when aligned, or backs up originals and updates non-interactively (closed stdin
supported). Legacy `.prepare_lib/` and `.runtime/prepared/` remain compatibility
read/migration paths only. Updates preserve `local/`, `$SERVER/local/library/`, bindings,
inputs, results, caches, logs, and the conda/mamba environment, and never start analysis.
Stop all affected jobs across all nodes before updating.

## Three entry modes (`run.sh`, schema 6+)

Always verify `bash "$SERVER/run.sh" --help` and companion `README.md` before launching:

- **Mode A (`reference_guided_lgz`)**: `--ref REF --ds PRIMARY [--ds SUPPORT ...] [--hifi ... --ont ...]`
  Reference alignment (`asm10`, project-wide `-f 0.005`, `-K 1G` query batch, automatic
  5 Mb core + 100 kb context windowing for `>=100 Mb` ultra-long queries) -> Q0 chromosome
  routing -> LGZ 3-step repair (**Step 1** direct gap-window MUMmer `q1` by default (`--lgz-step1-mummer-scope gap-screen`; pass `full` for unconditional full-chromosome alignment), **Step 2** direct gap-window
  `gap-screen` & batched `.mmi`-reusing refill `q2`, **Step 3** telomere recovery & Final
  Path `q3`) -> optional Gap + Telomere refinement. First `--ds` is primary metadata.
- **Mode B (`user_backbone_lgz`)**: `-b chromosomes.fa --ds DONOR [--ds ...] [--ref EXTERNAL] [--hifi ... --ont ...]`
  Fixes every record in pre-filtered `-b` as a target chromosome in FASTA order (retains
  `<100 bp` short N masks; `>=100 bp` N runs are structural gaps; rejects empty/all-N or
  duplicate IDs), skips de novo Q0 synthesis, and runs donor-assisted LGZ (`Q0 -> Q3`) +
  optional refinement. `--ref` is an external comparison genome (`external`) only, never
  a sequence donor; omitting `--ref` marks `self_backbone`. Pass unplaced scaffolds via `--ds`.
- **Mode C (`direct_refinement`)**: `-b chromosomes.fa --hifi ... / --ont ...` (no `--ds`; `--max-fill` forbidden)
  Skips Q0 routing and LGZ Steps 1–3 completely, running multi-tool Gap + Telomere read
  refinement directly on the user backbone (`entry_overview` in `06_report/report.html`
  and Desktop App Home/Export explicitly badge Mode A / B / C and executed vs skipped stages).

## Unified post-LGZ & manual refinement (`cgat-server` single env)

All refinement engines share the single `cgat-server` environment (`bash "$SERVER/install.sh" --check`;
refresh locked telomere runtimes when needed via `bash "$SERVER/install.sh" --telomere-tools all`):

- **Automatic Gap (`-gt` / `--gap-tools`)**: `degap` (**DEGAP (GapFiller)**, default with
  reads; combines `DirectBridge` spanning-read & repeat-tail closure with iterative family
  assembly), `tgsgapcloser`, `quartet`, `lrgapcloser`, `all`, `none`. Each tool runs
  independently from the same LGZ/backbone baseline; only complete gap closures are admitted.
- **Automatic Telomere (`-tt` / `--telomere-tools`)**: `degap` (**DEGAP (TelSeeker)**,
  default on first typed-read supply in v2 workspaces; `telseeker` is a silent alias),
  `teloclip`, `telocomp`, `all`, `none`. Note: `--tel MOTIF MIN_REPEAT` sets LGZ motif
  rules, **not** `-tt`; `library.sh` manages official (`library/`) and user (`local/library/`)
  tel/cen libraries.
- **Canonical ranking (`locus-priority-v2`)**: Most closed gaps -> most accepted edits ->
  `degap > tgsgapcloser > quartet > lrgapcloser` for Gap (selecting one common parent for
  all `-tt` tools; if all requested gap tools fail, telomere reports `blocked_parent`),
  and `degap > teloclip > telocomp` for Telomere.
- **Project-scoped manual refinement (`refinement_tasks.zip`, schema v3)**: For mixed Gap +
  multi-tool Telomere bundles exported from Desktop App, run from the matching workspace root:
  `python .lib/tools/refine.py refinement_tasks.zip` (or global `~/bin/refine.py`, which
  resolves project `.lib/` first; optional `--hifi`/`--ont` overrides or `--prepare-only`).
  Writes batch reports to `04_refinement/manual/<batch_sha>/03_report/`, optional snapshot
  FASTA `05_final/<out>.manual-<batch16>.fa`, and App return patch
  `07_delivery/manual/<out>.manual-<batch16>.patch.zip` without altering project Full/Light archives.

## Preflight before launching

Identify the task type first (fresh run, checkpoint resume, read-refinement append, manual
`refine.py` batch, diagnosis, update, or result handoff; use [smoke test](references/smoke-test.md)
only when a synthetic operational trial is requested):

- **Server provenance**: Read companion `README.md` and `bash "$SERVER/run.sh" --help`, and
  record `SOURCE.json` revision plus `metadata.skill-version`.
- **Input roles & workspace state**: Confirm Mode A / B / C roles unambiguously (filenames
  alone do not prove reference vs primary vs external comparison), whether `-o` is a new
  or resumable workspace, and avoid spaces/metacharacters in workspace paths.
- **Host & scheduler budget**: On HPC clusters, verify scheduler access, architecture
  (`x86_64` vs `aarch64`), `cgat-server` activation, and paired CPU + RAM limits.
- **Explicit launch summary**: Show the intended command, output directory, resource
  budget, and any skipped stages (`-gt none` / `-tt none`) before execution; ask again
  only when roles are ambiguous or scope materially changes.

## Workspace layout (v2), cluster execution & safety boundaries

Use [execution and recovery](references/execution.md) for preflight, run/resume commands,
and completion gates, and [diagnosis](references/troubleshooting.md) on any failure:

- **Numbered v2 layout**: `01_inputs/`, `02_alignments/`, `03_lgz/`, `04_refinement/`,
  `05_final/results.tsv` (`<out>.lgz.fa`, `<out>.<gap_tool>.fa`, `<out>.tel-<parent>-<tel_tool>.fa`,
  `<out>.manual-<batch16>.fa`), `06_report/report.html` (unified CGAT workbench report
  with Mode A/B/C `entry_overview`, interactive `<dialog>` locus inspectors, symmetric
  direct entries to **`DEGAP (GapFiller) 报告`** & **`DEGAP (TelSeeker) 报告`**, and tool
  comparisons under `02_refinement/` and `04_telomere/`), `07_delivery/` (unified
  `gpm_grt_app_project_v2` Full/Light archives + cumulative `<out>.auto.patch.zip`),
  `.lib/` (workspace runtime), and `.runtime/logs/{progress.log,run_all.log,status.tsv}`
  (view read-only with `python3 "$SERVER/tools/view_run_log.py" --server-dir "$WORK" --follow`).
- **Cluster & adaptive MUMmer memory gate**: Never run pipelines on a login node; submit
  prepare + execution to the scheduler with explicit CPU (`--threads`) **and** RAM
  allocations (`-K` / `--minimap-batch` is query batch size, not a RAM cap). LGZ adaptive
  MUMmer gating (`GPM_MUMMER_GATE_MODE=auto` using verified cgroup/scheduler/proc headroom
  `JobProcSample` with RAM-bounded cold-start and warm scaling) bounds `nucmer` workers;
  for giant polyploid genomes when explicitly authorized, `tools/lgz_mummer_prewarm.py`
  prewarms sharded Step 1 raw-MUMmer caches outside a read-only workspace. Use `--scope gap-screen` only for window keys; keep them in a separate `raw_mummer_screen/v1` root.
- **Non-destructive boundaries**: Never alter dataset order, scientific thresholds (`-f`,
  `-s`, `--tel`), or mode inputs just to get a green run. Never delete caches, results, or
  live locks, edit shared modules/shell startup files, or upload sequences/credentials.
  Recheck live scheduler jobs instead of submitting duplicates.

## Learn from verified repairs & handoff

After an authorized repair is verified to resolve the root cause, automatically save or
update a concise, scoped lesson in `local/notes.md` per [local learning](references/local-learning.md)
when similar pitfalls could recur (unless writes are forbidden or read-only).

In your final handoff, report:
- Server/skill version, host/architecture/environment, exact command, entry mode (A/B/C),
  and input roles (explicitly noting `external` vs `self_backbone` when `-b` is used);
- Workspace path, scheduler job ID & terminal state, exit code, and verified stage status;
- `05_final/results.tsv` publications, `06_report/report.html`, and `07_delivery/` Full/Light
  + patch archive paths with `sha256sum` (Full includes FASTA; Light omits FASTA);
- Whether a `local/notes.md` lesson was saved, updated, or omitted, and why. Never claim
  finalized delivery after a failed run, T2T without zero gaps + both-end telomeres, or
  independent reference validation from `self_backbone`.
