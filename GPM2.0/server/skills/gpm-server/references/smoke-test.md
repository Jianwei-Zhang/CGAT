# Synthetic workflow smoke test

Use only when the user explicitly asks to verify operational execution rather than
scientific genome assembly quality. No real genomes, downloads, reads, telomere/centromere
biological claims, or Desktop UI steps are needed. This exercises real Minimap2, MUMmer4,
LGZ stages, report rendering, and `07_delivery/` archive creation on two deterministic
60 kb synthetic chromosomes.

## Prepare the dedicated test root

After completing environment and scheduler preflight checks, create an isolated task root
(`$TASK`) separate from production workspaces, with `inputs/`, `jobs/`, `runs/`, and
`logs/` subdirectories. Resolve `SERVER="$(bash "$SKILL/scripts/server_tools_path.sh")"`
(or bind a staged Server copy under `$TASK/source/server` if testing an isolated bundle)
and generate deterministic synthetic inputs:

```bash
python3 "$SKILL/scripts/make_smoke_inputs.py" --out "$TASK/inputs/tiny"
```

`make_smoke_inputs.py` refuses any existing path and writes three 120 kb FASTAs (`reference.fa`,
`primary.fa` with one 200 bp internal `N` gap per chromosome, and gap-free `support.fa`)
plus `manifest.json` with SHA-256 digests (`reads_qc: "not tested"`). Never report metrics
from synthetic sequences as biological validation.

## Execute Mode A baseline & checkpoint resume

Default budget: 4 threads on one compute node, small site-appropriate RAM (paired in the
scheduler submission), and a 15-minute wall-time cap. Submit to the cluster scheduler (never
run on a login node):

```bash
bash "$SERVER/run.sh" \
  --ref reference "$TASK/inputs/tiny/reference.fa" \
  --ds primary "$TASK/inputs/tiny/primary.fa" \
  --ds support "$TASK/inputs/tiny/support.fa" \
  -t 4 -o "$TASK/runs/gpm_server"
```

Do not mock or stub external tools, and state explicitly that typed-read Gap/Telomere
refinement is untested unless synthetic reads were separately requested. Verify the v2
workspace completion gates from [execution.md](execution.md):
- Zero exit code, `.runtime/logs/status.tsv`, and `.runtime/logs/progress.log`;
- `05_final/results.tsv` and `05_final/gpm_server.lgz.fa`;
- `06_report/report.html` (`Mode A` overview banner and completed stage status);
- `07_delivery/gpm_server.full.tar.gz` (includes FASTA) and `07_delivery/gpm_server.light.tar.gz`
  (omits FASTA), member root `gpm_server/`, embedded `report/`, and `sha256sum`.

Then run a scheduled post-completion resume check:

```bash
bash "$SERVER/run.sh" -o "$TASK/runs/gpm_server"
```

Confirm the new run ID, validated checkpoint reuse, zero exit code, and intact delivery
archives. If the user also asks to smoke-test **Mode B** user-backbone entry, run in a
separate output directory `-o "$TASK/runs/mode_b"` with `-b "$TASK/inputs/tiny/primary.fa"
--ds support "$TASK/inputs/tiny/support.fa" --ref "$TASK/inputs/tiny/reference.fa" -t 4`
and verify `Mode B` + `external` badges in `06_report/report.html`.

## Negative safeguards & reporting

In separate throwaway output paths (never touching `$TASK/runs/gpm_server` or its inputs),
confirm that a missing FASTA, an invalid `-t 0` budget, or re-running `make_smoke_inputs.py`
against an existing directory exits nonzero without claiming delivery. Report Server/skill
revisions, fixture hashes, job IDs, allocations, runtime, exit codes, verified v2 output
paths + SHA-256 digests, and whether this was a maintainer check or fresh-agent evaluation.
