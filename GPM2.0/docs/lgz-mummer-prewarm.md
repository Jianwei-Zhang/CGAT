# Prewarming Step 1 MUMmer alignments (Linux, experimental)

Use this when independent nodes have spare capacity but one process must remain the sole owner of an LGZ workspace. A warmer consumes a published Q0/D0 freeze, skips chromosomes without `N{100,}` gaps, and by default builds **numerical full-query partitions only**. It does not perform repair decisions, Step 2 screening, Step 3, or publication of stage checkpoints. Tool **resolved paths**, binary hashes, versions, parameters, and canonical FASTA bytes must match the owner. Do not change mapping parameters to manufacture a cache hit.

Example for one of six slots, using shell paths chosen by the operator:

```sh
python3 "$TOOLS/lgz_mummer_prewarm.py" --workspace "$WS" \
  --cache-out "$SCRATCH/shard-1/raw_mummer/v1" --shard 1/6 --plan-only
python3 "$TOOLS/lgz_mummer_prewarm.py" --workspace "$WS" \
  --cache-out "$SCRATCH/shard-1/raw_mummer/v1" --shard 1/6 \
  --work-dir "$SCRATCH/work-1" --threads 16 --memory-limit-gib 80
```

`--cache-out` and `--extra-raw-cache` are **exact v1 roots**, not workspace paths. Use a separate private work directory and preferably a separate cache root per slot. They must be outside the input workspace. The ordinary donor partition order is taken from the frozen member registry; hash-verified, already-prepared target FASTAs can be read in place. No `.fai` or lock is created in the workspace. Plan/verify do not create the output root; they still hash inputs and validate hits. Normal stdout is a JSON summary; progress and the actual gate mode go to stderr. `--verify-only` exits nonzero if assigned keys are missing. An empty assignment is valid.

`--shard i/N` is one-based. `--shard auto` uses, in priority order: a dense Slurm array (task ID/min/count or max, optional stride); one-based LSF index/end; one-based PBS index plus `GPM_SHARD_COUNT`; SGE ID/first/last/stride; generic `GPM_SHARD_INDEX` and `GPM_SHARD_COUNT`. For sparse arrays, zero-based PBS, or nonstandard launcher variables, map them to explicit `i/N`. The same ordered Q0 inventory, eligibility mask, optional `--chromosomes` filter, and shard count must be supplied to every worker. Assignment balances total eligible query bp; it does not predict repeat-tail time.

**Consume without copying:** start a compatible owner with `GPM_LGZ_EXTRA_RAW_MUMMER_CACHE=/absolute/shard1/raw_mummer/v1:/absolute/shard2/raw_mummer/v1`, or repeat `--extra-raw-cache` on `lgz_step1.py` / `lgz_step2.py`. This setting cannot change an already running process. A missing entry falls through in order; a present invalid entry fails closed. **Consolidate:** supply repeated `--import-from /absolute/v1` and a separate external `--cache-out /absolute/consolidated/v1`. This copies verified entries, reports missing keys without computing them, and never writes to `--workspace`. Run `--verify-only` before consuming a purported complete set. Commands/stdio logs have their own hashes and may retain the producing scratch paths; they are not rewritten as owner executions.

Shared writable roots require cooperating **new** writers and a filesystem supporting inter-node atomic no-replace directory rename, or coherent directory flock + rename on fallback. Do not share a writable root with an old delete-then-replace writer. Do not mutate entries in place, follow symlinked entries, or repair corruption from a worker: stop writers and quarantine the offending entry in an approved maintenance window. There is no automatic garbage collector; interrupted hidden staging directories may be reclaimed after proving their writers are gone.

### Experimental Step 1 window cache

`--scope full` is the default. To warm only window alignments for a newly prepared `--lgz-step1-mummer-scope gap-screen` owner:

```sh
python3 "$TOOLS/lgz_mummer_prewarm.py" --workspace "$WS" --scope gap-screen \
  --cache-out "$EXTERNAL/raw_mummer_screen/v1" --work-dir "$PRIVATE" --shard 1/2
```

The same `--plan-only`, `--verify-only` and `--import-from` modes apply to this namespace. Point `GPM_LGZ_EXTRA_RAW_MUMMER_SCREEN_CACHE` (or repeated `--extra-screen-cache`) at exact screen roots. Never mix full and screen roots or share a writable directory with older screen writers. Plan disjoint shards before launching the owner: atomic publication protects the winner, not against duplicate computation. A window covering the entire chromosome uses full Q in the owner; this warmer does not compute that key or the full-query survivor reruns.

Step 1 pads the 1 Mb search by 50 kb, nominates partitions with a retained projected span, and reruns survivors on the original full Q. Verified full keys can avoid screening; a mixed source plan pins the query kind/key for each partition. Read the requested/effective scope in `chromosome_tasks.tsv` and the source and count in `screen_partitions.tsv`. A clipped alignment is not a certificate of absence: rejected candidates, line numbers, strategy, competition or selected edits may differ. Compare against an independent full run, including screening and rerun cost, before any production change.

### Memory limits and evidence

Existing optimized stages default to `legacy` pending deployment validation; baseline stays on its established path. The new warmer defaults to `auto`. `GPM_MUMMER_GATE_MODE=legacy|shadow|auto|adaptive` overrides the default for gated execution. `auto` and `adaptive` require a functioning local meter and supervisor; read the activation/fallback message, not just the environment. A cap is not additional free memory or an operating-system enforcement mechanism.

- Finite Linux memory-controller limits and ancestor headroom are read from v1/v2 mounts. v1 memsw and v2 active-swap checks apply. A tighter grant or ancestor remains a brake. A shared cgroup may supply admission information but does not authorize attributing pressure to this job and signaling a worker.
- `GPM_JOB_MEMORY_LIMIT_BYTES` or `--memory-limit-gib` declares a **single-host** cap (at least 256 MiB, no greater than host RAM). Slurm uses MiB per node or MiB per CPU × CPUs on this node. PBS/SGE launchers can export `PBS_JOB_MEMORY_LIMIT_BYTES` / `SGE_JOB_MEMORY_LIMIT_BYTES` alongside the job ID, or use the explicit cap. Donau remains an optional adapter verifying job, node, user, limits and current usage; the optimized gate can retry one cold grant lookup.
- LSF: `LSB_MEMLIMIT_ENFORCE` is a switch, not a size. IBM documents `bsub -M` in KB by default, configurable via `LSF_UNIT_FOR_LIMITS`; a soft per-process limit is not proof of a job grant. Use `LSB_DJOB_MEMLIMIT` only if the site exports a **node-local numeric cap in those units** (supported: KB/MB/GB/TB); otherwise supply the explicit byte cap. Treat such declarations as caps for admission, not kernel accounting evidence.
- If controller counters are absent/unreadable but a cap exists, `/proc` RSS is sampled for the same UID in the identified job subtree (`JobProcSample`), or for the caller and descendants in a shared membership (`ProcSample`). Because RSS can omit charged cache/kernel memory, neither tier performs RSS-only evictions: `JobProcSample` uses quantile admission with an explicit page-cache safety margin and swap accounting, whereas shared-membership `ProcSample` uses upper estimates (`h`). An inaccessible live process, ambiguous identity, or stale sample does not authorize more work. Live estimated headroom (`own`) is separate from the scheduler snapshot (`bound`); an old scheduler sample cannot hide a subsequent kernel-measured reclaim in the eviction-capable tier. This design does not guarantee zero OOM.
