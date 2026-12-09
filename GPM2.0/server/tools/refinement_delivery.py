"""Create and validate real full/light refinement archives for publication."""
from __future__ import annotations

import json
import gzip
import copy
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile

try:
    from refinement_bundle import (
        build_full,
        build_light,
        BundleError,
        write_json,
        MANIFEST,
        read_table,
        _expected_assembly_fasta_bytes,
    )
    from refinement_bundle_validate import validate_payload
    from refinement_reports import safe_file
    from refinement_tools import fingerprint
    from run_orchestration import sha256_file as digest
    from runtime_verification import strict_verify, verify_sealed_file
    from delivery_archive import archive_options, check_pigz_decompress_exit, create_archive
    from workspace_layout import WorkspaceLayout, TOOL_DIRECTORIES
except ModuleNotFoundError:
    from .refinement_bundle import (
        build_full,
        build_light,
        BundleError,
        write_json,
        MANIFEST,
        read_table,
        _expected_assembly_fasta_bytes,
    )
    from .refinement_bundle_validate import validate_payload
    from .refinement_reports import safe_file
    from .refinement_tools import fingerprint
    from .run_orchestration import sha256_file as digest
    from .runtime_verification import strict_verify, verify_sealed_file
    from .delivery_archive import archive_options, check_pigz_decompress_exit, create_archive
    from .workspace_layout import WorkspaceLayout, TOOL_DIRECTORIES

SCHEMA = "cgat.refinement-delivery-archives"
FAST_VERIFY_MIN_BYTES = 16 * 1024 * 1024
_VALIDATED = {}
# Serialization and its source/path helpers have a revision independent of the
# native/admission recipe. Updating these must refresh delivery, not the science.
GENERATOR_FILES = ("refinement_delivery.py", "refinement_bundle.py", "refinement_bundle_validate.py",
                   "lgz_app_package.py", "lgz_display_evidence.py", "server_source_identity.py", "delivery_archive.py", "workspace_layout.py",
                   "refinement_path.py", "refinement_sources.py", "post_lgz_degap.py",
                   "refinement_reports.py", "render_refinement_report.py", "report_privacy.py", "refinement_tools.py", "run_orchestration.py",
                   "refinement_source_payload.py", "refinement_source_delivery.py", "refinement_source_marks.py")
VALIDATOR_FILES = ("refinement_bundle_validate.py", "refinement_source_delivery.py", "refinement_source_marks.py",
                   "lgz_core/q0_alignments.py", "lgz_core/q0_sources.py")


def delivery_generation(root, result, report):
    final, directory = Path(result["staging"]), Path(report["directory"])
    if digest(safe_file(directory, "manifest.json")) != report["manifest_sha256"]:
        raise BundleError("portable refinement report changed before delivery")
    evidence = result.get("source_evidence")
    if not evidence:
        raise BundleError("complete accepted-source measurements before creating refinement delivery")
    try:
        from refinement_source_evidence import load, verify_inputs, RECEIPT
    except ModuleNotFoundError:
        from .refinement_source_evidence import load, verify_inputs, RECEIPT
    receipt = load(evidence["directory"])
    verify_inputs(receipt["recipe"], root)
    if (digest(safe_file(Path(evidence["directory"]), RECEIPT)) != evidence["receipt_sha256"]
            or receipt["recipe"]["provenance_sha256"] != digest(safe_file(final, "provenance.json"))):
        raise BundleError("source measurements do not bind this admitted refinement")
    report_binding = json.loads(safe_file(directory, "manifest.json").read_text())["binding"]
    if report_binding.get("source_evidence_receipt_sha256") != evidence["receipt_sha256"]:
        raise BundleError("report lacks the current accepted-source measurements")
    format_name, _ = archive_options(root)
    return {"schema": "cgat.refinement-delivery-generation", "schema_version": 1,
            "source_evidence_receipt_sha256": evidence["receipt_sha256"],
            "provenance_sha256": digest(safe_file(final, "provenance.json")),
            "report_manifest_sha256": report["manifest_sha256"], "archive_format": format_name,
            "generators": {name: digest(Path(__file__).with_name(name)) for name in GENERATOR_FILES}}


def _scratch_parent(directory: Path) -> Path | None:
    parent = directory.parent
    if parent.is_dir() and os.access(parent, os.W_OK):
        return parent
    return None


def _read_fai_lengths(fai_path: Path) -> dict[str, int]:
    lengths = {}
    for line in fai_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) < 2 or not fields[0] or fields[0] in lengths:
            raise BundleError("invalid FASTA index for project tool source")
        length = int(fields[1])
        if length <= 0:
            raise BundleError("invalid FASTA index length for project tool source")
        lengths[fields[0]] = length
    return lengths


def _extract_tar_stream(raw_stream, member) -> None:
    with tarfile.open(fileobj=raw_stream, mode="r|") as stream:
        for item in stream:
            path = member(item.name)
            if not (item.isfile() or item.isdir()):
                raise BundleError("refined tar contains links or special files")
            if item.isdir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with stream.extractfile(item) as source, path.open("xb") as output:
                    shutil.copyfileobj(source, output, 1024 * 1024)


def _extract(archive, target):
    """Extract only single-root regular files/dirs; never use extractall()."""
    seen, roots = set(), set()
    def member(name):
        if "\\" in name or name.startswith("/") or ":" in name:
            raise BundleError("unsafe refinement archive member")
        parts = name.rstrip("/").split("/")
        if not parts or any(value in {"", ".", ".."} for value in parts):
            raise BundleError("unsafe refinement archive relative path")
        if name.rstrip("/") in seen:
            raise BundleError("duplicate refinement archive member")
        seen.add(name.rstrip("/"))
        roots.add(parts[0])
        if len(roots) != 1:
            raise BundleError("refined archive must contain one independent project root")
        return target.joinpath(*parts)
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as stream:
            for item in stream.infolist():
                path = member(item.filename)
                mode = item.external_attr >> 16
                if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))):
                    raise BundleError("refined archive contains links or special files")
                if item.is_dir():
                    path.mkdir(parents=True, exist_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with stream.open(item) as source, path.open("xb") as output:
                        shutil.copyfileobj(source, output, 1024 * 1024)
    elif archive.name.endswith(".tar.gz"):
        decompressor = shutil.which("pigz") or shutil.which("gzip")
        if decompressor:
            is_pigz = Path(decompressor).name == "pigz"
            cmd = [decompressor, "-dc", "-v", str(archive)] if is_pigz else [decompressor, "-dc", str(archive)]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                assert proc.stdout is not None and proc.stderr is not None
                try:
                    _extract_tar_stream(proc.stdout, member)
                    # Consume the full stream so the decompressor checks the gzip trailer/CRC.
                    while proc.stdout.read(1024 * 1024):
                        pass
                except (tarfile.ReadError, EOFError) as exc:
                    proc.stdout.close()
                    stderr_bytes = proc.stderr.read()
                    proc.stderr.close()
                    rc = proc.wait()
                    if rc != 0:
                        detail = stderr_bytes.decode("utf-8", "replace").strip()
                        raise gzip.BadGzipFile(f"{Path(decompressor).name} failed (exit {rc}): {detail}") from exc
                    raise
                proc.stdout.close()
                stderr_bytes = proc.stderr.read()
                proc.stderr.close()
                rc = proc.wait()
                detail = stderr_bytes.decode("utf-8", "replace").strip()
                if is_pigz:
                    check_pigz_decompress_exit(archive, rc, detail, "extracting")
                elif rc != 0:
                    raise gzip.BadGzipFile(f"{Path(decompressor).name} failed (exit {rc}): {detail}")
            finally:
                if proc.stdout is not None and not proc.stdout.closed:
                    proc.stdout.close()
                if proc.stderr is not None and not proc.stderr.closed:
                    proc.stderr.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        else:
            with gzip.open(archive, "rb") as compressed:
                _extract_tar_stream(compressed, member)
                # Consume the gzip trailer too; a valid tar prefix is not enough.
                while compressed.read(1024 * 1024):
                    pass
    else:
        raise BundleError("unsupported refinement archive extension")
    if len(roots) != 1:
        raise BundleError("empty refinement archive")
    return target / next(iter(roots))


def _validate_project_view(directory, final, definition):
    """The private view retains no genomes. Verify its source reconstruction against the real final FASTA."""
    from refinement_sources import FastaCatalog
    from refinement_path import write_assembly
    from workspace_layout import MANIFEST as WORKSPACE_MANIFEST
    from post_lgz_degap import stat_key

    root = next((p for p in final.resolve().parents if (p / WORKSPACE_MANIFEST).is_file()), None)
    if root is None or not (layout := WorkspaceLayout.detect(root)).project_delivery:
        raise BundleError("project tool views need their owning job workspace")
    light = directory / "light"
    if (set(p.name for p in directory.iterdir()) != {"delivery.json", "light"} or light.is_symlink()
            or definition.get("schema_version") != 1 or digest(safe_file(light, MANIFEST)) != definition["light_manifest"]):
        raise BundleError("incomplete project tool projection")
    proof = validate_payload(light, full=False)
    provenance = json.loads(safe_file(final, "provenance.json").read_text())
    server = json.loads(safe_file(final, "final_path.json").read_text())
    gen = definition["generation"]
    if (proof["run_id"] != definition["run_id"] or proof["tool"] != definition["tool"]
            or proof["tool"] != provenance["tool"] or proof["run_id"] != provenance["run_id"]
            or proof["final_path_sha256"] != digest(final / "final_path.json")
            or proof["provenance_sha256"] != digest(final / "provenance.json")
            or any(proof[k] != gen[k] for k in ("provenance_sha256", "report_manifest_sha256", "source_evidence_receipt_sha256"))
            or digest(safe_file(final, "sources.tsv")) != provenance["artifacts"]["sources.tsv"]):
        raise BundleError("project tool projection no longer binds the admitted sources, report and final")
    assembly_path = safe_file(final, "assembly.fa")
    assembly_size = assembly_path.stat().st_size
    expected_assembly_size = _expected_assembly_fasta_bytes(server)
    total_bp = sum(int(row["length"]) for row in server["chromosomes"])
    use_fast = (not strict_verify()) and (assembly_size >= FAST_VERIFY_MIN_BYTES or total_bp >= FAST_VERIFY_MIN_BYTES)
    if use_fast:
        if (
            assembly_size != expected_assembly_size
            or not verify_sealed_file(
                assembly_path,
                provenance["artifacts"]["assembly.fa"],
                min_bytes=FAST_VERIFY_MIN_BYTES,
                check_header=True,
                allow_symlink=False,
                hasher=digest,
            )
        ):
            raise BundleError("project tool projection no longer binds the admitted sources, report and final")
        _, rows = read_table(final / "sources.tsv")
        verified_sources = set()
        fai_cache: dict[Path, dict[str, int] | None] = {}
        for row in rows:
            source = layout.path(row["fasta_path"]) if row["path_scope"] == "workspace" else Path(row["fasta_path"])
            if source.is_symlink() or not source.is_file():
                raise BundleError("changed project tool FASTA source")
            source_key = (source, row["fasta_sha256"])
            if source_key not in verified_sources:
                if not verify_sealed_file(
                    source,
                    row["fasta_sha256"],
                    min_bytes=FAST_VERIFY_MIN_BYTES,
                    check_header=True,
                    allow_symlink=False,
                    hasher=digest,
                ):
                    raise BundleError("changed project tool FASTA source")
                verified_sources.add(source_key)
            if source not in fai_cache:
                fai = Path(str(source) + ".fai")
                if fai.is_symlink():
                    raise BundleError("changed project tool FASTA source")
                fai_cache[source] = _read_fai_lengths(fai) if fai.is_file() else None
            fai_lengths = fai_cache[source]
            if fai_lengths is not None and fai_lengths.get(row["contig"]) != int(row["length"]):
                raise BundleError("changed project tool FASTA source")
    else:
        if digest(assembly_path) != provenance["artifacts"]["assembly.fa"]:
            raise BundleError("project tool projection no longer binds the admitted sources, report and final")
        with tempfile.TemporaryDirectory(prefix="cgat-project-source-check-", dir=_scratch_parent(directory)) as scratch:
            catalog = FastaCatalog(root, Path(scratch) / "indexes")
            _, rows = read_table(final / "sources.tsv")
            for row in rows:
                source = layout.path(row["fasta_path"]) if row["path_scope"] == "workspace" else Path(row["fasta_path"])
                catalog.register(row["dataset"], row["contig"], source, origin=row["origin"])
                if (catalog.files[source.resolve()]["sha256"] != row["fasta_sha256"]
                        or catalog.length(row["dataset"], row["contig"]) != int(row["length"])):
                    raise BundleError("changed project tool FASTA source")
            fasta = Path(scratch) / "verified.fa"
            write_assembly(server, catalog, fasta)
            if (digest(fasta) != provenance["artifacts"]["assembly.fa"]
                    or any(stat_key(p) != record["identity"] for p, record in catalog.files.items())):
                raise BundleError("project view cannot reconstruct the admitted FASTA")
    return {**proof, "schema":"cgat.refinement-delivery-validation", "schema_version":1,
            "validator":"cgat.project-tool-view-and-bound-sources.v1", "modes":["full","light"],
            "generation_sha256":fingerprint(gen)}


def validate_delivery(directory, final):
    directory, final = Path(directory), Path(final)
    definition = json.loads(safe_file(directory, "delivery.json").read_text())
    if definition.get("schema") == "cgat.project-tool-projection":
        return _validate_project_view(directory, final, definition)
    path_file = safe_file(final, "final_path.json")
    path_sha = digest(path_file)
    prov_file = safe_file(final, "provenance.json")
    prov_sha = digest(prov_file)
    server = json.loads(path_file.read_text())
    provenance = json.loads(prov_file.read_text())
    if (definition.get("schema") != SCHEMA or definition.get("schema_version") != 1
            or definition.get("tool") != server["tool"] or definition.get("run_id") != provenance["run_id"]
            or definition.get("server_final_path_sha256") != path_sha
            or set(definition.get("archives", {})) != {"full", "light"}):
        raise BundleError("refinement archive set does not bind the current admitted result")
    files = {"delivery.json"}
    hashes = []
    for mode in ("full", "light"):
        row = definition["archives"][mode]
        source = safe_file(directory, row["file"])
        files.add(row["file"])
        if digest(source) != row["sha256"]:
            raise BundleError("refinement archive changed: " + mode)
        hashes.append(row["sha256"])
    if {p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file()} != files:
        raise BundleError("unknown files in refinement delivery publication")
    generation = definition.get("generation")
    if generation is not None and (not isinstance(generation, dict)
            or generation.get("schema") != "cgat.refinement-delivery-generation"
            or generation.get("schema_version") != 1
            or generation.get("provenance_sha256") != prov_sha
            or generation.get("archive_format") not in {"zip", "tar.gz"}):
        raise BundleError("refinement delivery generation does not bind this provenance")
    identity = tuple(hashes) + (path_sha, prov_sha, provenance["run_id"], fingerprint(definition),
                               digest(Path(__file__)), fingerprint({name: digest(Path(__file__).parent / name) for name in VALIDATOR_FILES}))
    # A process-local content cache avoids decompressing the exact same two
    # archives again after their filesystem rename in a publication transaction.
    if identity in _VALIDATED:
        return copy.deepcopy(_VALIDATED[identity])
    proofs = []
    for mode in ("full", "light"):
        source = safe_file(directory, definition["archives"][mode]["file"])
        with tempfile.TemporaryDirectory(prefix="cgat-refined-archive-check-", dir=_scratch_parent(directory)) as temp:
            payload = _extract(source, Path(temp))
            proof = validate_payload(payload, full=mode == "full")
            if proof["tool"] != server["tool"] or proof["run_id"] != provenance["run_id"] or proof["final_path_sha256"] != path_sha:
                raise BundleError("archived App payload is not this admitted refinement")
            if proof["provenance_sha256"] != prov_sha:
                raise BundleError("archived App payload has different admitted provenance")
            if generation is not None and (proof["report_manifest_sha256"] != generation.get("report_manifest_sha256")
                    or proof.get("source_evidence_receipt_sha256") != generation.get("source_evidence_receipt_sha256")
                    or not source.name.endswith("." + generation["archive_format"])):
                raise BundleError("archived App report/format differs from its delivery generation")
            proofs.append(proof)
    if proofs[0]["report_manifest_sha256"] != proofs[1]["report_manifest_sha256"]:
        raise BundleError("full and light archives contain different refinement reports")
    if proofs[0].get("source_evidence_receipt_sha256") != proofs[1].get("source_evidence_receipt_sha256"):
        raise BundleError("full and light archives contain different source measurements")
    if proofs[0]["assemblies"] != proofs[1]["assemblies"]:
        raise BundleError("full and light archives describe different refined sequences")
    proof = {"schema": "cgat.refinement-delivery-validation", "schema_version": 1,
             "validator": "cgat.refinement-archive-and-sources.v1", "tool": server["tool"], "run_id": provenance["run_id"],
             "modes": ["full", "light"], "final_path_sha256": path_sha, "assemblies": proofs[0]["assemblies"],
             "provenance_sha256": proofs[0]["provenance_sha256"],
             "report_manifest_sha256": proofs[0]["report_manifest_sha256"],
             "source_evidence_receipt_sha256": proofs[0].get("source_evidence_receipt_sha256"),
             "generation_sha256": fingerprint(generation) if generation is not None else None}
    expected = {row["chr"]: {"length": row["length"], "sha256": row["sha256"]} for row in server["chromosomes"]}
    if proof["assemblies"] != expected:
        raise BundleError("archive source reconstruction differs from accepted chromosomes")
    _VALIDATED[identity] = copy.deepcopy(proof)
    return proof


def build_delivery(root, result, report):
    root = Path(root).resolve()
    layout = WorkspaceLayout.detect(root)
    tool, run_id = result["tool"], result["run_id"]
    if layout.version != 2 or tool not in TOOL_DIRECTORIES:
        raise BundleError("refined delivery requires a numbered workspace")
    final = Path(result["staging"])
    format_name, threads = archive_options(root)
    generation = delivery_generation(root, result, report)
    key = fingerprint(generation)
    home = layout.path(f".runtime/refinement/delivery/{tool}/{run_id}/{key}")
    if home.exists():
        if validate_delivery(home, final)["generation_sha256"] != key:
            raise BundleError("cached delivery belongs to a different artifact generation")
        return home
    home.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".build-", dir=home.parent) as temporary:
        temporary = Path(temporary)
        bundle_name = root.name + "." + tool
        full, light = temporary / "full" / bundle_name, temporary / "light" / bundle_name
        full_file_stats = {}
        build_full(root, result, report, full, file_stats=full_file_stats)
        build_light(full, light)
        archive_set = temporary / "archives"
        archive_set.mkdir()
        if layout.project_delivery:
            # Verify the real Full and Light contracts while both views exist, but retain
            # only the small Light evidence for adding this tool to the project generation.
            full_proof = validate_payload(full, full=True, known_files=full_file_stats)
            light_proof = validate_payload(light, full=False)
            if ({k:v for k,v in full_proof.items() if k != "mode"}
                    != {k:v for k,v in light_proof.items() if k != "mode"}):
                raise BundleError("tool Full and Light disagree on admitted result or evidence")
            light.rename(archive_set / "light")
            write_json(archive_set / "delivery.json", {"schema":"cgat.project-tool-projection", "schema_version":1,
                "tool":tool,"run_id":run_id,"generation":generation,"light_manifest":digest(archive_set / "light" / MANIFEST)})
            validate_delivery(archive_set, final)
            if delivery_generation(root,result,report) != generation:
                raise BundleError("tool projection inputs changed while preparing the project delivery")
            archive_set.rename(home)
            return home
        definition = {"schema": SCHEMA, "schema_version": 1, "tool": tool, "run_id": run_id,
                      "server_final_path_sha256": digest(final / "final_path.json"), "generation": generation, "archives": {}}
        for mode, payload in (("full", full), ("light", light)):
            filename = bundle_name + (".light" if mode == "light" else "") + "." + format_name
            output = archive_set / filename
            create_archive(payload, output, format_name, threads)
            definition["archives"][mode] = {"file": filename, "sha256": digest(output)}
        write_json(archive_set / "delivery.json", definition)
        validate_delivery(archive_set, final)
        if delivery_generation(root, result, report) != generation:
            raise BundleError("delivery inputs or serializer changed during archive construction")
        archive_set.rename(home)
    return home
