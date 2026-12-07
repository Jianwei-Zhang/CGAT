"""Use the native v4 receipts, not the experimental evaluator's final FASTA verdict."""

import csv
import hashlib
import json
from pathlib import Path
import subprocess
from post_lgz_telseeker import invocation, native_output
from run_orchestration import sha256_file


def one(path):
    from Bio import SeqIO

    return str(SeqIO.read(path, "fasta").seq).encode()


def receipt(file, schema, field):
    value = json.loads(file.read_bytes())
    sha = value.pop("payload_sha256")
    if (
        value["schema"] != schema
        or hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest() != sha
    ):
        raise ValueError("invalid native receipt: " + str(file))
    for name, expected in value[field].items():
        path = Path(name) if field == "artifacts" else file.parent / name
        if field == "files" and Path(name).name != name:
            raise ValueError("invalid native receipt path")
        if sha256_file(path) != expected:
            raise ValueError("changed native evidence: " + name)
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
        seed = one(end / "seed.fa")
        n = parent.records[chrom][1]
        t = len(seed)
        if seed.upper() != (parent.seq(chrom, 0, t) if s == "L" else parent.seq(chrom, n - t, n)).upper():
            raise ValueError("TelSeeker seed mismatch")
        linker_sha = sha256_file(end / "linker.fa")
        if linker_sha != sha256_file(Path(conn["linker_file"])):
            raise ValueError("TelSeeker linker mismatch")
        ext = one(end / "linker.fa")
        tier = row.get("Support_tier", "NA")
        read = row["Connected_read"]
        info = dict(
            line.split(": ", 1) for line in (end / "linker.info").read_text().splitlines() if ": " in line
        )
        if (
            info.get("Support Tier", "NA") != tier
            or info.get("Connected Read") != read
            or read != conn["read_id"]
        ):
            raise ValueError("inconsistent TelSeeker support")
        supporting = [
            str(r).strip()
            for r in (conn.get("supporting_read_ids") or ())
            if str(r).strip() and str(r).strip() != "assembled_telomere"
        ]
        if read == "assembled_telomere" and not supporting and conn.get("method") == "assembled_telomere":
            supporting = _assembled_telomere_reads(fam_payload, linker_sha)
        evidence_files = {
            name: sha256_file(end / name)
            for name in ("linker.fa", "linker.info", "seed.fa", "direct.check/telomere-check.json")
        }
        if fam_payload is not None:
            evidence_files["extension/telomere-result.json"] = sha256_file(end / "extension/telomere-result.json")
        evidence[k] = dict(
            trim=t,
            net=len(ext) - t,
            extension=ext,
            # A family motif marker is not a sequenced molecule; require real
            # supporting read IDs (either in connection_info or sealed inside the
            # verified winning assembled_telomere round receipt).
            reads=sorted(set(([] if read == "assembled_telomere" else [read]) + supporting)),
            support_tier="tool_native_read_support" if tier == "NA" else tier,
            method=row["Connection_type"],
            winner=read,
            alignment=conn.get("alignment"),
            native_tier=conn.get("support_tier"),
            evidence_files=evidence_files,
        )
    return genome or parent.path, status, evidence


def execute(root, job, parent, motif, targets, prepared, threads):
    (job / "target_ends.txt").write_text("".join(t + "\n" for t in targets))
    cmd, env, _ = invocation(root, job, job / "ref.fa", motif, prepared, len(targets), threads, None, 3)
    (job / "argv.json").write_text(json.dumps(cmd))
    with (job / "native.log").open("xb") as log:
        subprocess.run(cmd, env=env, cwd=job, stdout=log, stderr=subprocess.STDOUT, check=True)
    return collect_evidence(job / "native", parent, targets)
