![DEGAP](./DEGAP.svg)

# DEGAP 2.0 — Dynamic Elongation of a Genome Assembly Path

**English** | [中文](README_zh.md)

**DEGAP 2.0** resolves genome assembly gaps, links contigs, and extends chromosome ends using HiFi and/or Oxford Nanopore (ONT) long reads.

## What's New in DEGAP 2.0

Relative to DEGAP 1.0 ([historical v1 guide](v1/README.md)), DEGAP 2.0 introduces five core upgrades:

1. **Pre-alignment k-mer candidate-read filtering (on by default in all modes)** — Beyond DEGAP 1.0's post-alignment mapped-depth filtering, DEGAP 2.0 enables k-mer pre-filtering by default across all modes (`GapFiller`, `AutoGapfiller`, `CtgLinker`, `TelSeeker`, and `TelSeeker Ctg`; disable with `--no-kmer-filter`) to narrow candidate reads *before* alignment on large datasets.
2. **Dual-wing direct bridging (`DirectBridge`) + bidirectional historical extension families** — Before iterative extension, DEGAP checks collinear original-wing overlaps, unused assembly contigs passed via `--bridge-contigs`, and gap-spanning long-read dual-wing bridges (`DirectBridge`). Remaining gaps run alternating left/right historical extension families where every newly committed version is compared against all opposite historical versions (including initial flanks), and a normally stopped side stays frozen as a target while the other continues.
3. **Tandem-repeat / microsatellite tail-aware dynamic backoff & genome-wide single-copy landmark verification (`TandemTail.py`)** — Shared across `GapFiller`, `CtgLinker`, `DirectBridge`, and `TelSeeker`: detects 1–500 bp periodic terminal tandem arrays, backs off up to 20 kb into ≥3 kb non-tandem core sequence when extension stalls, and requires ≥3 genome-wide single-copy 31-mer landmarks spanning ≥2 kb outside the repeat. Original flanks remain strictly protected with zero edits by default; any candidate requiring original-flank trimming (`tandem_replacement`) is sealed as `diagnostic_only` inside `family-result.json` (and `bridge-input.json`) for independent audit and export via `python bin/evaluate_tandem_plan.py --isolated-evaluation`.
4. **TelSeeker chromosome-end & contig-end extension** — Adds single-ended extension of targeted chromosome ends toward telomeric reads (`telseeker`) and a contig-end variant (`telseeker_ctg`), backed by a shared telomere target index, batched candidate validation, and multi-molecule local junction corroboration.
5. **Unified offline bilingual interactive HTML reports** — Generates self-contained offline interactive HTML reports across `GapFiller`, `AutoGapfiller`, `CtgLinker`, and the upgraded CGAT-style `TelSeeker` (`Global.report.html` and `<Chr>.<L|R>.report.html`), with English/Chinese switching and light/dark themes explaining outcomes, extension history, selected connections, evidence, and stop reasons (see [HOWTO.md](HOWTO.md#reading-the-html-reports); `TelSeeker Ctg` outputs `result/status.tsv`).

## Installation

DEGAP 2.0 targets Linux. The supplied environment pins Python 3.10; packages and external tools are declared in [environment.yml](environment.yml):

- **Python packages**: Python 3.10, Biopython, Pysam, NumPy, Matplotlib, SciPy
- **External tools**: Minimap2 (2.28), Hifiasm (0.25.0), SAMtools (1.22.1), Seqkit (2.8.0), MUMmer4, GNU Parallel, Ripgrep (15.1.0)

Recommended setup with [Micromamba](https://mamba.readthedocs.io/en/latest/installation/micromamba-installation.html):

```bash
micromamba env create -f environment.yml
micromamba activate degap_env
```

To update an existing environment after `environment.yml` changes:

```bash
micromamba env update -f environment.yml --prune
```

For manual setup without Micromamba, see [HOWTO.md — Installation](HOWTO.md#installation).

## Choosing a Mode

| Mode | Command Entry | Purpose | Key Inputs |
| --- | --- | --- | --- |
| **GapFiller** | `python bin/DEGAP.py --mode gapfiller` | Fill one gap between known left and right flanks using bidirectional extension families | `--seqleft`, `--seqright`, `--hifi`/`--ont`, `-o/--out` (optional `-g/--genome`) |
| **CtgLinker** | `python bin/DEGAP.py --mode ctglinker` | Link contigs and close gaps from contig edges using primary plus forward/reverse candidate families | `--ctgseq`, `--hifi`/`--ont`, `-o/--out` (optional `-g/--genome`) |
| **TelSeeker** | `python bin/DEGAP.py --mode telseeker` | Single-ended extension of specified chromosome ends (`<chr>.L` / `<chr>.R`) toward telomeric reads | `-g/--genome`, `-m/--motif`, `-e/--target_ends`, `--hifi`/`--ont`, `-o/--out` |
| **TelSeeker Ctg** | `python bin/DEGAP.py --mode telseeker_ctg` | Single-ended extension of one or more single-record contig endpoints (`L` or `R`) with shared read/telomere caching | `--ctg <fasta> <L\|R>`, `-m/--motif`, `--hifi`/`--ont`, `-o/--out` |
| **AutoGapfiller** | `python bin/AutoGapfiller.py` | Detect genome N gaps and run one bidirectional gap-filling job per gap | `--genome`, `--hifi`/`--ont`, `-o/--output` (optional `--setup_only`) |

Optional chromosome-end review plots and 2 kb end FASTAs can be prepared before running TelSeeker with `python bin/TelSeekerCheck.py --genome <genome.fa> --motif <MOTIF> --out <dir>`.

## Quick Start

Candidate-read k-mer pre-filtering is **enabled by default across all modes** (`GapFiller`, `AutoGapfiller`, `CtgLinker`, `TelSeeker`, and `TelSeeker Ctg`) and can be disabled with `--no-kmer-filter`. In `GapFiller` and `AutoGapfiller`, left and right extensions share a default cap of 10 total extension attempts (including normal failed attempts) and a 500,000 bp cumulative extension budget per gap; a final completed attempt may exceed this length budget, and the budget is not an input gap size cutoff. Both limits can be customized via `--MaximumExtensionRound` and `--MaximumExtensionLength`, each of which accepts `unlimited` to remove its limit.

For a single gap or a whole genome, optionally pass `--bridge-contigs donors.fa` (and `-g/--genome genome.fa` in single-gap `gapfiller` runs to accelerate and improve gap filling while also supplying the whole-genome tandem baseline; `AutoGapfiller` supplies `--genome` automatically). DEGAP first checks direct collinear flank overlaps and unused contigs for exact dual-flank bridges before entering bidirectional read extension; if terminal 1–500 bp tandem/microsatellite tails block extension, dynamic backoff retreats up to 20 kb into ≥3 kb non-tandem core sequence while keeping original flanks untouched unless explicitly verified. When both families stop without an extension contig, selected reads can still bridge the gap (`DirectBridge`: one strong molecule requires ≥3 kb/MAPQ 30 per flank; multiple independent molecules require ≥2 kb/MAPQ 20). The family manifest (`family-result.json`) records source/strand/cuts, confidence, support, alternatives, and sealed `diagnostic_only` `tandem_replacement` plans (auditable via `python bin/evaluate_tandem_plan.py --isolated-evaluation`); `--remove 1` retains this evidence. Closure does not certify the biological copy number of a repeat.

Fill one gap between left and right flanking sequences (`gapfiller`):

```bash
python bin/DEGAP.py --mode gapfiller \
    --seqleft ./left_flank.fa \
    --seqright ./right_flank.fa \
    -g ./genome.fa \
    --hifi ./hifi_reads.fq.gz \
    --ont ./ont_reads.fq.gz \
    --out ./gap_out \
    --MaximumExtensionRound 25 \
    -t 20
```

(`-g/--genome` is optional in `gapfiller` mode; supplying the complete draft genome FASTA accelerates and improves gap filling.)

When the job finishes:

- Open `./gap_out/family-report.html` directly in a local web browser to inspect closure status, family histories, candidate connections, junction metrics, and stop reasons.
- Check `status: "closed"` in `./gap_out/family-result.json` (or the report header) before using `./gap_out/<name>.final.fa`; a zero process exit code alone does not mean the gap closed or that the sequence is biologically verified.
- Supply **original FASTQ/FASTQ.gz** files for `--ont` whenever ONT-only assembly or mixed-to-ONT-only fallback may occur (`--hifi` accepts FASTA or FASTQ).

For the other modes, shared budgets, resume rules, and full options, see [HOWTO.md](HOWTO.md).

## Documentation

- **Practical Users' Guide**: [HOWTO.md](HOWTO.md) — full operational reference for all five modes, parameters, HTML reports, outputs, and troubleshooting.
- **Design Notes**:
  - [docs/design/bidirectional-extension.md](docs/design/bidirectional-extension.md) — bidirectional historical families, shared budgets, and checkpoint/resume policy.
  - [docs/design/junction-validation.md](docs/design/junction-validation.md) — full-sequence fallback, original-flank protection, bounded read-supported terminal repair, and anchor-backoff retries.
  - [docs/design/telomere-target-search.md](docs/design/telomere-target-search.md) — TelSeeker shared target index, batched candidate validation, and local junction corroboration.
  - [docs/design/report-presentation.md](docs/design/report-presentation.md) — offline HTML report presentation and schema alignment.
- **Dated Validation Records**:
  - [SSH 180 expanded real-read matrix](docs/validation/2026-11-22-ssh180-expanded-matrix.md) — 39 workloads across fixed gaps, workflow modes, shared limits, and negative cases.
  - [SSH 180: two masked HiFi gaps closed](docs/validation/2026-11-22-ssh180-new-dataset.md) — measured gap-only comparisons and ONT suitability limits.
  - [SSH 180 junction validation](docs/validation/2026-11-22-junction-repair.md) — junction checks and bounded terminal repair validation.
  - [SSH 180 TelSeeker target search](docs/validation/2026-11-22-telomere-target-search.md) — shared target index, batched refinement, and local support checks.
  - Earlier records: [docs/validation/2026-11-21-ssh180-real-ont.md](docs/validation/2026-11-21-ssh180-real-ont.md), [docs/validation/2026-11-21-ont-quality-repair.md](docs/validation/2026-11-21-ont-quality-repair.md)
- **Historical v1 Guide**: [v1/README.md](v1/README.md) — legacy DEGAP 1.0 documentation (historical reference only).

## Citation

Huang, Y. et al. DEGAP: Dynamic Elongation of a Genome Assembly Path. *Briefings in Bioinformatics*, Volume 25, Issue 3, May 2024, bbae194. [DOI: 10.1093/bib/bbae194](https://doi.org/10.1093/bib/bbae194)

## Contact

For comments, bug reports, or questions, please contact <jzhang@mail.hzau.edu.cn>.
