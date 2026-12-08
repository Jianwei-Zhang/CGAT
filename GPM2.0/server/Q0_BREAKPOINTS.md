# Optional reviewed Q0 breakpoints

Fresh Q0 builds use the spill-aware chromosome dataset selector without cutting any input sequence by default. To supply independent, reviewed misjoin evidence on a **fresh prepared workspace**:

```bash
python3 .lib/tools/lgz_prepare_inputs.py --server-dir . --q0-breakpoints /path/to/reviewed.json
```

Use the same resource and reads-QC arguments as the generated LGZ prepare command. Do not modify `chr_assignments.tsv` or rename or split original FASTA records. To change a frozen decision, start a new generation, not an in-place migration. The selector does not collect reads or infer that disagreement with the reference proves a misjoin.

The JSON object uses `schema: lgz_q0_reviewed_breakpoints_v1`, `reference_sha256` (original FASTA file bytes), and `junctions` (one object per reviewed boundary). Each junction supplies:

- `dataset`, `contig`, `source_fasta_sha256` (entire assembly file), `paf_sha256` (entire DS→ref PAF), `left` and `right`. Each arm has `target`, `strand` and `edge` in original **forward query, 0-based interbase coordinates**, regardless of alignment strand. Left edge = query end of left anchor; right edge = query start of right anchor. Opposite strand on the same chromosome is not a cross-chromosome certificate.
- `shared_junction` (boolean); `opposing_assemblies` with `dataset`, `method` (reviewed assembler family, not a run nickname), `fasta_sha256`, `left_contig`, `right_contig`. Reviewers verify unique shoulders and competing continuations; independently named copies of the same FASTA or method are not independent witnesses.
- `assay`: `libraries` (raw library SHA-256s), `evidence_sha256` (external assay receipt), `powered` (boolean), `credible_spans`, `left_controls`, `right_controls`, `left_alternative`, `right_alternative` (nonnegative integer counts of distinct molecules). Archive the underlying read IDs, loci, evidence files and normalization procedure with the certificate. **This is a reviewed attestation, not a signature or on-the-fly read validation**; supplying a JSON file is not a substitute for examining those files. List every candidate switch on a proposed parent; omitted evidence cannot be inferred by the loader.

If any switch on a parent is shared, contrary-read-supported, underpowered, insufficiently corroborated, or wider than 10 kb, the entire parent stays intact. Invalid input bindings fail rather than changing placement silently. Cuts neither insert Ns nor mutate FASTA: the shared or unaligned bracket is unavailable for repair, and even a zero-width switch has a forbidden adjacency. The freeze stores **one interval list per original source**, not a new dataset of synthetic contigs. Empty `available` does not remove that original source from the donor context or authorize its duplication.

The frozen selection embeds the supplied certificate and its admission result, per-path `selection.alternatives`, unpenalized/penalized winners, any regression-guard reason, and PAF row offsets on each placed arm. The machine-readable example built by `server/tests/test_q0_certified_backbone.py` tests overlapping anchors, a reverse second arm, publication and refusal to reuse masked bases. Source coordinates in `grt_q_segments.tsv` remain **1-based inclusive**; JSON intervals and frozen fences are 0-based half-open.

For the reviewed Mishima-AB panel replay only, `validation/q0-mishima-reviewed-breakpoints.json` contains the two approved certificates. It is never loaded automatically. Its read-evidence digest is SHA-256 of the concatenation of the lowercase SHA-256s of the uncompressed `refmark/markers.*.tsv` receipt files, in lexical path order. Those files and the underlying direct-remap checks are named in the Phase 1 design.

## Default automatic HiFi chimera assay (fresh workspaces)

On a **fresh workspace** without an explicit `--q0-breakpoints` certificate, `lgz_prepare_inputs.py` automatically runs a bounded HiFi cross-chromosome chimera assay whenever HiFi reads are available (via `--hifi <file...>` or `.runtime/refinement/config.json` `groups["hifi"]`; ONT reads are never scanned automatically):

- **Zero-overhead short-circuit**: Stage 1+2 (pure PAF discovery + independent multi-assembler opposing check, deduplicated by assembler family) runs first. When zero candidates achieve `>= 2` independent opposing methods without a shared junction, no HiFi file is opened, hashed, or aligned and Q0 proceeds with `certificate = None`.
- **Single-pass streaming & repeat circuit breaker**: Proposed parent contigs are packed into one compact local flank target FASTA and assayed in a single sequential pass that computes each HiFi file's SHA-256 while streaming decompression (`pigz -dc` / `gzip -dc` / raw) into `minimap2 -x map-hifi`. Repeat-saturated or low-complexity flanking shoulders and hit-saturated loci trip the circuit breaker and abstain (`powered = false` → `protected`).
- **Strict precedence, fail-closed fallback, and opt-out**: Explicit `--q0-breakpoints <cert.json>` always takes precedence and stays fail-fast. Pass `--no-auto-q0-breakpoints` to disable automatic assay, or `--minimap2 <path>` to specify the aligner explicitly. In automatic mode, missing `minimap2` or unreadable HiFi files log `LGZ prepare phase: auto HiFi chimera assay skipped: ...` and fall back to `certificate = None`.
- **Published-workspace immutability**: Automatic assay never runs on an already-published frozen Q0 workspace, including when `--hifi` or `.runtime/refinement/config.json` is added later.

