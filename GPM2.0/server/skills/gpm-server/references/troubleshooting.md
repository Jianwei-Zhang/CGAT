# Diagnose before retrying

Inspect the earliest failing unit, its stderr tail, and workspace receipts rather than
the last wrapper message. Preserve the workspace, `SOURCE.json`, exact command, scheduler
allocation, and first failure evidence. Attempt at most one narrowly scoped, evidence-backed
retry; if the same failure persists, stop and report.

| Symptom | Evidence and next decision |
| --- | --- |
| `server-tools.path` validation fails | Show `server-tools.path` and stderr, then ask the user for the existing Server path (or confirm scope for a bounded search / fresh `install_tools.sh` install). Never auto-search, edit shell startup files, or switch versions silently. |
| SSH works but scheduler submission fails | Check scheduler auth, queue/account permissions, and per-user CPU/RAM slot caps separately from login SSH. Ask the user to authenticate if needed; never request passwords. |
| `GLIBCXX_* not found`, wrong ELF architecture, or tool help crashes | Verify compute-node architecture (`uname -m`: `x86_64` vs `aarch64`), resolved binary path, and C++ runtime. Prefer the isolated `cgat-server` environment (`install.sh --check`) or matching site GCC/tool modules. |
| Missing `pigz` / MUMmer flags / locked telomere tools | Verify `pigz`, `zip`, and MUMmer4 (`nucmer --batch -t`, `delta-filter -l`, `show-coords -r -l`). If telomere runtime locks changed after an update, stop jobs and run `bash "$SERVER/install.sh" --telomere-tools all`. Never silently drop tools or swap formats. |
| Mode B / Mode C `-b` validation or CLI rejection | Check `-b` FASTA for empty/all-N records or duplicate first-token IDs; move unplaced contigs to `--ds` (Mode B), never inside `-b` (no `--backbone-chrs`, `--backbone-min-len`, or `--use-unplaced-lgz` exist). Remember Mode C (no `--ds`) requires `--hifi`/`--ont` and forbids `--max-fill`. |
| `oversized publication metadata` on large genomes | Stop jobs, run `bash "$SERVER/update.sh"` inside the existing workspace to align `.lib/` to incremental metadata readers, then resume `-o "$WORK"`. Never delete checkpoints or workspace metadata. |
| `MINIMAP2_CIGAR_ASSERTION` (`mm_update_extra` / `mm_fix_cigar`) | Preserve `.run_all/diagnostics/<run-id>/minimap2_runtime.json`, `03_lgz/failed/` (or `grt/failed/`), `command.*`, and `stderr.log`. Initial-reference `asm10` queries `>=100 Mb` use automatic 5 Mb windowing on minimap2 `2.31-r1302`; never drop `-c`, filter queries with `--max-qlen`, or silently swap presets. |
| Scheduler OOM / wall-time kill or MUMmer cold-start throttling | Check scheduler RAM grant vs `--threads`. Pair CPU and memory in job submission (`-K 500M` lowers initial-reference query batch size, not RAM limit). LGZ adaptive MUMmer gating (`GPM_MUMMER_GATE_MODE=auto`, `JobProcSample`) scales `nucmer` by verified job cgroup/scheduler RAM; never treat whole-node free RAM as job quota. For giant polyploids, discuss `tools/lgz_mummer_prewarm.py` only with explicit user approval. |
| Telomere stage reports `blocked_parent` | Every requested `-gt` Gap tool failed, so `-tt` refused to fall back to stale outputs. Inspect `04_refinement/automatic/<tool>/` and `06_report/02_refinement/<tool>/` to fix the Gap failure (or explicitly run `-gt none -tt ...` if authorized). |
| Step 2 `missing its output gap interval` or Step 2/3 provenance audit fails | Preserve `03_lgz/` (or `grt/`) evidence JSON and logs. Update tools and workspace `.lib/` together via `update.sh`, then resume; never disable audits or hand-edit evidence. |
| Workspace lock held (`.runtime/run_all/lock/` or `.run_all/lock/`) | Inspect `owner.json`, hostname, PID, and active/queued scheduler jobs across all nodes. Disconnected SSH does not mean the runner died; never remove a potentially live lock. |
| Source updated, but workspace still hits old bug | Existing workspaces execute their copied `.lib/` runtime (legacy `.prepare_lib/` / `.runtime/prepared/`). Run `bash "$SERVER/update.sh"` from inside `"$WORK"` while idle; never copy random Python files across versions. |
| `refine.py` runtime/origin mismatch or missing manual patch | Run `python .lib/tools/refine.py refinement_tasks.zip` from the matching Server workspace root. Inspect `04_refinement/manual/<batch_sha>/03_report/` and `07_delivery/manual/<out>.manual-<batch16>.patch.zip`; never copy manual outputs over automatic `05_final/` FASTAs. |
| `06_report/report.html` or `07_delivery/` archives exist after nonzero exit | Failed/partial runs can leave diagnostic overviews or prior publications. Verify current run status, `05_final/results.tsv` committed receipts, and the current run's `Final delivery packages` log before claiming delivery. |

Prefer compact diagnostic bundles (`.runtime/logs/`, `status.tsv`, relevant `summary.json` /
`result.json`) over raw sequence files. Clearly distinguish zero accepted refinement edits
(valid run retaining baseline sequence) from native tool execution failure, and distinguish
`self_backbone` comparison from external reference validation.

After a verified repair, automatically retain or update a concise scoped entry in
`local/notes.md` when criteria in [local learning](local-learning.md) are met (unless
writes are restricted). Never record unverified hypotheses or mutate official reference files.
