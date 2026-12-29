"""Use the native v4 receipts, not the experimental evaluator's final FASTA verdict."""

import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess
from post_lgz_telseeker import invocation, native_output
from run_orchestration import sha256_file
from telomere_admission import TANDEM_METHOD


def one(path):
    from Bio import SeqIO

    return str(SeqIO.read(path, "fasta").seq).encode()


def receipt(file, schema, field):
    value = json.loads(file.read_bytes())
    if not isinstance(value, dict) or value.get("schema") != schema:
        raise ValueError("invalid native receipt: " + str(file))
    entries = value.get(field)
    if entries is not None and not isinstance(entries, dict):
        raise ValueError("invalid native receipt field: " + str(file))
    return value


def _assembled_telomere_reads(fam_payload, linker_sha):
    """Extract verified winning-round used_reads for assembled_telomere connections.

    Only reads sealed inside the SHA-256-verified family receipt artifacts whose
    round receipt both ended with ``assembled_telomere_reached`` and produced the
    exact ``linker.fa`` SHA-256 are accepted. Fails closed to [] otherwise.
    """
    if not isinstance(fam_payload, dict):
        return []
    artifacts = fam_payload.get("artifacts")
    if not isinstance(artifacts, dict):
        return []
    matched_rounds = []
    for raw_path in sorted(artifacts):
        path = Path(raw_path)
        if path.name != "result.json":
            continue
        try:
            row = json.loads(path.read_bytes())
        except Exception:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("terminal_reason") != "assembled_telomere_reached":
            continue
        version = row.get("version")
        if not isinstance(version, dict) or version.get("sha256") != linker_sha:
            continue
        reads = sorted({
            str(r).strip()
            for r in (row.get("used_reads") or ())
            if str(r).strip() and str(r).strip() != "assembled_telomere"
        })
        matched_rounds.append(reads)
    if len(matched_rounds) != 1:
        return []
    return matched_rounds[0]


def _tandem_certificate(conn, seed, linker, side):
    """Reduce a full-seed linker to the verified retained core and distal graft."""
    plan = conn.get("tandem_plan")
    alignment = conn.get("alignment")
    if not isinstance(plan, dict) or "tip_trim_bp" not in plan:
        # Legacy diagnostic plans carry no certified cut. Keep their original
        # seed/linker geometry but never grant them replacement authority.
        return dict(method=TANDEM_METHOD)
    if not isinstance(alignment, dict):
        alignment = {}
    trim = plan["tip_trim_bp"]
    if (type(trim) is not int or not 0 < trim < len(seed)
            or conn.get("tip_trim_bp", trim) != trim):
        raise ValueError("invalid TelSeeker tandem trim")
    retained = len(seed) - trim
    # Alignment endpoints are 1-based inclusive on the seed axis.
    coord, expected = ("s1", trim + 1) if side == "L" else ("e1", retained)
    if alignment.get(coord) != expected or alignment.get("ref_len", len(seed)) != len(seed):
        raise ValueError("TelSeeker tandem trim contradicts alignment")
    core, graft = ((linker[-retained:], linker[:-retained]) if side == "L"
                   else (linker[:retained], linker[retained:]))
    if not graft or core.upper() != (seed[trim:] if side == "L" else seed[:-trim]).upper():
        raise ValueError("TelSeeker tandem linker contradicts retained seed")
    probes = plan.get("unique_probes")
    words = set()
    if isinstance(probes, list):
        words = {p.strip().upper() for p in probes if isinstance(p, str) and p.strip()}
    lengths = (alignment.get("len1"), alignment.get("len2"))
    identity = alignment.get("identity")
    return dict(
        method=TANDEM_METHOD, trim=trim, extension=graft, tip_trim_bp=trim,
        unique_probe_count=len(words),
        anchor_aligned_bp=min(lengths) if all(type(v) is int for v in lengths) else 0,
        anchor_identity=identity / 100 if type(identity) in (float, int) and 0 <= identity <= 100 else 0,
        proximal_clip_bp=conn.get("proximal_clip_bp", alignment.get("proximal_clip_bp")),
        support_tier=conn.get("support_tier"),
    )


def collect_evidence(native, parent, targets):
    genome, status = native_output(native, targets)
    evidence = {}
    if status == "no_telomeric_reads":
        return parent.path, status, evidence
    with (native / "part3.integration.results/check_part2_jobs.csv").open(newline="") as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        k = row["Chr_end"]
        chrom, s = k.rsplit(".", 1)
        end = native / "part2.chr.end.job" / k
        direct = receipt(end / "direct.check/telomere-check.json", "telomere-check-v1", "files")
        conn = direct["connection"]
        fam_payload = None
        if not conn:
            fam_payload = receipt(end / "extension/telomere-result.json", "telomere-family-result-v1", "artifacts")
            fam = fam_payload["result"]
            conn = fam["connection_info"]
            if fam["chr_end"] != k or bool(conn) != fam["success"]:
                raise ValueError("family census mismatch")
        if bool(conn) != (row["Extended"] == "yes"):
            raise ValueError("TelSeeker contradictory census")
        if not conn:
            continue
        seed_path = end / "seed.fa"
        linker_path = end / "linker.fa"
        if not seed_path.is_file() or seed_path.stat().st_size <= 0:
            raise ValueError("TelSeeker seed missing or empty")
        if not linker_path.is_file() or linker_path.stat().st_size <= 0:
            raise ValueError("TelSeeker linker missing or empty")
        seed = one(seed_path)
        n = parent.records[chrom][1]
        t = len(seed)
        if seed.upper() != (parent.seq(chrom, 0, t) if s == "L" else parent.seq(chrom, n - t, n)).upper():
            raise ValueError("TelSeeker seed mismatch")
        ext = one(linker_path)
        tier = row.get("Support_tier", "NA")
        read = row["Connected_read"]
        if read != conn["read_id"]:
            raise ValueError("inconsistent TelSeeker support")
        supporting = [
            str(r).strip()
            for r in (conn.get("supporting_read_ids") or ())
            if str(r).strip() and str(r).strip() != "assembled_telomere"
        ]
        raw_linker = conn.get("linker_file")
        linker_verified = False
        if isinstance(raw_linker, str) and raw_linker.strip():
            conn_linker = Path(raw_linker.strip())
            if not conn_linker.is_file():
                raise ValueError("TelSeeker linker mismatch")
            if not os.path.samefile(linker_path, conn_linker) and linker_path.read_bytes() != conn_linker.read_bytes():
                raise ValueError("TelSeeker linker mismatch")
            linker_verified = True
        if not linker_verified:
            # Connection-provided read IDs cannot be verified without a matching linker_file.
            supporting = []
        if read == "assembled_telomere" and not supporting and conn.get("method") == "assembled_telomere":
            linker_sha = sha256_file(linker_path)
            supporting = _assembled_telomere_reads(fam_payload, linker_sha)
        evidence_files = {
            name: (end / name).stat().st_size
            for name in ("linker.fa", "linker.info", "seed.fa", "direct.check/telomere-check.json")
            if (end / name).is_file()
        }
        if fam_payload is not None and (end / "extension/telomere-result.json").is_file():
            evidence_files["extension/telomere-result.json"] = (end / "extension/telomere-result.json").stat().st_size
        primary = [read] if (linker_verified and read != "assembled_telomere") else []
        evidence[k] = dict(
            trim=t,
            net=len(ext) - t,
            extension=ext,
            # A family motif marker is not a sequenced molecule; require real
            # supporting read IDs backed by a verified linker (either matching
            # connection_info.linker_file or sealed inside the verified winning
            # assembled_telomere round receipt).
            reads=sorted(set(primary + supporting)),
            support_tier="tool_native_read_support" if tier == "NA" else tier,
            method=row["Connection_type"],
            winner=read,
            alignment=conn.get("alignment"),
            native_tier=conn.get("support_tier"),
            evidence_files=evidence_files,
        )
        if conn.get("method") == TANDEM_METHOD:
            if tier not in ("NA", conn.get("support_tier")):
                raise ValueError("inconsistent TelSeeker tandem support tier")
            evidence[k].update(_tandem_certificate(conn, seed, ext, s))
            # Only the explicitly corroborating set counts; do not add an
            # unlisted representative as an extra molecule.
            ids = conn.get("supporting_read_ids")
            evidence[k]["reads"] = sorted(set(supporting)) if isinstance(ids, list) and read in supporting else []
    return genome or parent.path, status, evidence


def execute(root, job, parent, motif, targets, prepared, threads, *, degap_parameters=None, read_subtraction=None, cache_root=None):
    (job / "target_ends.txt").write_text("".join(t + "\n" for t in targets))
    cmd, env, _ = invocation(
        root,
        job,
        job / "ref.fa",
        motif,
        prepared,
        len(targets),
        threads,
        None,
        3,
        degap_parameters=degap_parameters,
        read_subtraction=read_subtraction,
        cache_root=cache_root,
    )
    (job / "argv.json").write_text(json.dumps(cmd))
    with (job / "native.log").open("xb") as log:
        subprocess.run(cmd, env=env, cwd=job, stdout=log, stderr=subprocess.STDOUT, check=True)
    return collect_evidence(job / "native", parent, targets)
