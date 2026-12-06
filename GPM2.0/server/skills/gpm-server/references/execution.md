# Execution and recovery

## Preflight

Resolve `SERVER` via `bash "$SKILL/scripts/server_tools_path.sh"` (reads the saved
binding without searching) and set `WORK` to the agreed absolute workspace path. Keep
Server tools, raw inputs, scheduler scripts/logs, and workspaces separate; avoid spaces
or shell metacharacters in workspace/environment paths because upstream refinement wrappers
invoke shell drivers. Read companion `README.md` (or `README_zh.md`) and
`bash "$SERVER/run.sh" --help` first, and record `SOURCE.json` revision plus
`metadata.skill-version`.

For an installer-managed environment, `bash "$SERVER/install.sh" --check` is read-only
and verifies both external binaries and Python/refinement modules inside `cgat-server`
(which unifies LGZ, pinned DEGAP2.0, `tgsgapcloser`, `quartet`, `lrgapcloser`, `teloclip`,
and `telocomp`—never create a separate `degap_env`). When locked telomere tool receipts
change after an update, refresh them explicitly with `bash "$SERVER/install.sh" --telomere-tools all`
after stopping jobs. Activate `cgat-server` in batch scripts using the installer's actual
printed command; disclose and obtain approval before first-time micromamba bootstrap
because that bootstrap initializes shell startup files (`server_tools_path.sh` itself
never edits `.bashrc`/`.zshrc`).

For site-managed cluster modules, load architecture-matched modules (`x86_64` vs
`aarch64`) in the job script and test real execution rather than `command -v` alone:

```bash
python3 --version
for tool in bash python3 samtools minimap2 nucmer delta-filter show-coords zip gzip pigz; do
  command -v "$tool" || exit 1
done
minimap2 --version
samtools --version
nucmer --help
delta-filter -h 2>&1 || true
show-coords -h 2>&1 || true
```

Use Python 3.11+ matching the companion spec, minimap2 `2.31-r1302` for native `>=100 Mb`
ultra-long query windowing, and MUMmer4 supporting `nucmer --batch` and `-t/--threads`,
`delta-filter -l`, and `show-coords -r`/`-l`. Default `tar.gz` delivery requires `pigz`
and `zip` (`--archive-format zip` skips `pigz`).

Validate input readability, non-empty FASTA/FASTQ records, gzip integrity, unique header
first tokens, free disk space, and scheduler per-user CPU **and** RAM limits before
submitting. For `-b` / `--backbone` (Mode B/C), verify the FASTA contains pre-filtered
chromosomes only (no empty or all-N records; unplaced scaffolds belong in `--ds` for
Mode B, never inside `-b`).

New numbered v2 workspaces store their copied runtime in `.lib/` (legacy `.prepare_lib/`
and `.runtime/prepared/` are compatibility read/migration paths only) and metadata under
`.runtime/metadata/`. Fresh LGZ workspaces default to:
- `lgz_execution_profile=optimized`
- **Step 1** (`run_lgz_step1.sh` -> `q1`): direct gap-window `--lgz-step1-mummer-scope gap-screen` by default (pass `full` for unconditional full-chromosome reference alignment);
- **Step 2** (`run_lgz_step2.sh` -> `q2`): direct gap-window `gap-screen` MUMmer scope with
  content/preset-validated batched flank refill and `.mmi` reuse (`--max-fill` default `1000000`);
- **Step 3** (`run_lgz_step3.sh` -> `q3`): telomere recovery and Final Path;
- Project-wide minimap2 seed filter `-f 0.005` (`--minimap-filter`), initial-reference
  query batch `-K 1G` (`--minimap-batch`, not a RAM cap), automatic 5 Mb windowing for
  initial-reference `asm10` queries `>=100,000,000 bp`, and self-alignment whole-record
  batching (`m200/n100`).

## First run: Mode A, Mode B, and Mode C

Choose the entry mode matching the user's inputs and authorized plan:

```bash
# Mode A: reference-guided de novo LGZ + optional automatic Gap & Telomere refinement
bash "$SERVER/run.sh" \
  --ref reference /abs/inputs/reference.fa \
  --ds primary /abs/inputs/primary.fa \
  --ds support /abs/inputs/support.fa \
  --hifi /abs/reads/hifi.fq.gz \
  -t 32 -o "$WORK"

# Mode B: fixed user chromosome backbone + explicit donor LGZ (+ optional external --ref)
bash "$SERVER/run.sh" \
  -b /abs/inputs/chromosomes.fa \
  --ds donor /abs/inputs/donor_or_unplaced.fa \
  --ref external /abs/inputs/external_ref.fa \
  --hifi /abs/reads/hifi.fq.gz \
  -t 32 -o "$WORK"

# Mode C: direct Gap + Telomere read refinement on user backbone (no --ds; skips Q0 & LGZ)
bash "$SERVER/run.sh" \
  -b /abs/inputs/chromosomes.fa \
  --hifi /abs/reads/hifi.fq.gz --ont /abs/reads/ont.fq.gz \
  -gt all -tt all \
  -t 32 -o "$WORK"
```

Key execution semantics:
- In **Mode A**, the first `--ds` is primary project metadata; without `--hifi`/`--ont`,
  the run is LGZ-only.
- In **Mode B** and **Mode C**, `-b` fixes chromosome names, order, and orientation as
  the working axis (`<100 bp` N runs stay short masks; `>=100 bp` N runs are structural
  gaps). Optional `--ref` adds an independent comparison axis (`external`), never donor
  bases; omitting `--ref` records `self_backbone`. Mode C forbids `--max-fill` and
  requires `--hifi` and/or `--ont`.
- Supplying typed reads on a new run—or appending reads for the first time onto an
  `lgz-only` v2 workspace without `--gap-tools` (`-gt`) / `--telomere-tools` (`-tt`)—enables
  **both** `-gt degap` (**DEGAP (GapFiller)**) and `-tt degap` (**DEGAP (TelSeeker)**) by
  default. Pass `-tt none` or `-gt none` to skip either stage. Multi-tool runs follow
  canonical `locus-priority-v2` ranking (`degap > tgsgapcloser > quartet > lrgapcloser` for
  Gap; `degap > teloclip > telocomp` for Telomere; if all requested Gap tools fail,
  telomere refinement reports `blocked_parent`). `--tel MOTIF MIN_REPEAT` configures LGZ
  motif rules (merged with official `library/` + user `local/library/`), not `-tt`.
- On HPC clusters, always pair `--threads` with an explicit scheduler memory request.
  LGZ's adaptive MUMmer pool (`GPM_MUMMER_GATE_MODE=auto`, using verified cgroup/scheduler/proc
  headroom `JobProcSample`) gates `nucmer` concurrency from verified job RAM rather than
  whole-node free memory. For giant polyploid genomes when explicitly authorized by the
  user, `python3 "$SERVER/tools/lgz_mummer_prewarm.py" --workspace "$WORK" --cache-out <raw_mummer_v1_dir> --shard i/N`
  can prewarm Step 1 raw MUMmer caches across multi-node jobs before resuming. To warm default gap-window keys, add `--scope gap-screen` and use a separate `raw_mummer_screen/v1` output; pass it to the owner via `--extra-screen-cache` or `GPM_LGZ_EXTRA_RAW_MUMMER_SCREEN_CACHE`.
- Use `set -euo pipefail` when piping to `tee`, submit once, record the scheduler job ID,
  and monitor read-only via `python3 "$SERVER/tools/view_run_log.py" --server-dir "$WORK" --follow`
  or `tail -F "$WORK/.runtime/logs/progress.log"`.

## Resume and in-place refinement append

```bash
# Standard checkpoint resume
bash "$SERVER/run.sh" -o "$WORK"

# Adjust thread budget, initial-ref batch, or Mode A/B Step2 refill limit after stopping
bash "$SERVER/run.sh" -o "$WORK" --threads 64 -K 500M --max-fill 2000000

# Append typed reads / multi-tool refinement to a completed numbered v2 workspace
bash "$SERVER/run.sh" -o "$WORK" --hifi /abs/reads/hifi.fq.gz -gt all -tt all
```

Resume reuses verified checkpoints without re-running valid LGZ/alignment stages. Note
that supplying `--hifi` or `--ont` on a subsequent run replaces the saved read set as a
whole (pass both `--hifi` and `--ont` together if keeping mixed reads). Changing FASTA
inputs or `-f` requires a new `-o` workspace. Legacy `--reads`, `--reads-type`, and
`--reads-qc` are accepted only when resuming historical workspaces that saved them.
Before touching `.runtime/run_all/lock/` (or legacy `.run_all/lock/`), verify scheduler
and process liveness across nodes; never delete a potentially live lock.

## Project-scoped manual refinement (`refine.py`)

For `refinement_tasks.zip` (schema v3, supporting mixed Gap + multi-tool Telomere loci)
exported from Desktop App, run from the matching Server workspace root:

```bash
python .lib/tools/refine.py /abs/path/to/refinement_tasks.zip
# Optional read overrides; --prepare-only validates/stages without running native tools:
python .lib/tools/refine.py /abs/path/to/refinement_tasks.zip --hifi /abs/reads/hifi.fq.gz
```

Global `~/bin/refine.py` is also supported and resolves the current workspace's `.lib/`
runtime first (falling back to `.prepare_lib/` or `.runtime/prepared/` only for legacy
compatibility). Outputs land in:
- `04_refinement/manual/<batch_sha>/03_report/` (`summary.json`, `report.html`),
- `05_final/<out>.manual-<batch16>.fa` (when the task bundle carries a project snapshot),
- `07_delivery/manual/<out>.manual-<batch16>.patch.zip` (import into the original App
  project via **Refinement**; project Full/Light archives are unchanged),
- refreshed `06_report/report.html`.

## Completion gates

Verify all four before declaring completion:
1. **Exit & scheduler state**: Zero process exit code (and terminal `COMPLETED`/equivalent
   scheduler state). Note that an individual refinement tool failure keeps other published
   variants intact in `05_final/results.tsv` while returning nonzero overall.
2. **Workspace logs & status**: `.runtime/logs/status.tsv`, `.runtime/logs/progress.log`,
   `.runtime/logs/run_all.log`, and `.runtime/run_all/plan.tsv` (or legacy `logs/` and
   `.run_all/` in unmigrated workspaces).
3. **Publications & reports**: `05_final/results.tsv` (`<out>.lgz.fa`, `<out>.<gap_tool>.fa`,
   `<out>.tel-<parent>-<tel_tool>.fa`, `<out>.manual-<batch16>.fa`) and `06_report/report.html`
   (confirming Mode A/B/C `entry_overview`, committed status rather than failed/incomplete
   banner, and `02_refinement/` or `04_telomere/` subreports when reads were used).
4. **Delivery archives & digests**: Inspect `07_delivery/<out>.full.tar.gz` and
   `07_delivery/<out>.light.tar.gz` (or `.zip` when `--archive-format zip`), plus
   `07_delivery/<out>.auto.patch.zip` when automatic refinement published edits. Verify
   archive integrity (`tar -tzf` / `unzip -t`), safe member paths under `<out>/`, embedded
   `report/`, Full (with FASTA) vs Light (without FASTA) distinction, and `sha256sum`
   against the runner's `Final delivery packages` log output.
