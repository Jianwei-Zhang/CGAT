"""Exact same-target refill batching with content-validated minimap2 indexes.

Only a chromosome numerical-cache miss triggers a batch. Original query names,
record order and within-query PAF hit order are retained. No mapping thresholds
change. Index identity includes exact target bytes, preset and executable hash.
"""
from __future__ import annotations

try:
    from workspace_layout import workspace_join
except ModuleNotFoundError:
    from ..workspace_layout import workspace_join


try:
    from run_resources import execution_threads
except ModuleNotFoundError:  # Imported through server.tools.
    from ..run_resources import execution_threads

try:
    from project_minimap import mapping_flags
except ModuleNotFoundError:
    from ..project_minimap import mapping_flags

from contextlib import contextmanager
from itertools import groupby
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time

from .common import fail, wrapped_fasta_sha256, write_fasta, sha256_file
from .stage_io import json_hash
from .stage_alignment import validate_paf
from .stage_schema import PRESET


@contextmanager
def cache_lock(path: Path):
    # Server execution is POSIX (Bash); locks are released even on process exit.
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def valid_cache(directory: Path, key: str, names: tuple[str, ...]) -> bool:
    try:
        from runtime_verification import fast_digest, strict_verify, verify_sealed_file
    except ModuleNotFoundError:
        from ..runtime_verification import fast_digest, strict_verify, verify_sealed_file
    try:
        marker = json.loads((directory / "cache.json").read_text())
        hashes = marker.get("output_hashes", {})
        stamps = marker.get("output_stamps") or {}
        if marker.get("status") != "success" or marker.get("input_fingerprint") != key:
            return False
        for name in names:
            if name not in hashes:
                return False
            path = directory / name
            if not path.is_file():
                return False
            expected = hashes[name]
            stamp = stamps.get(name)
            if not strict_verify() and stamp is None and fast_digest(path) == expected:
                continue
            if not verify_sealed_file(path, expected, stamp=stamp, check_header=True, hasher=sha256_file):
                return False
        return True
    except (OSError, ValueError, TypeError):
        return False


def publish(directory: Path, destination: Path, payload: dict, names: tuple[str, ...]):
    try:
        from runtime_verification import fast_digest, file_stat_stamp
    except ModuleNotFoundError:
        from ..runtime_verification import fast_digest, file_stat_stamp
    output_hashes = {}
    output_stamps = {}
    for name in names:
        path = directory / name
        output_hashes[name] = fast_digest(path) if name == "target.mmi" else sha256_file(path)
        output_stamps[name] = file_stat_stamp(path)
    marker = {"status": "success", "input_fingerprint": json_hash(payload),
              "fingerprint_payload": payload,
              "output_hashes": output_hashes,
              "output_stamps": output_stamps}
    (directory / "cache.json").write_text(json.dumps(marker, indent=2, sort_keys=True) + "\n")
    if destination.exists():
        shutil.rmtree(destination)
    os.replace(directory, destination)


class RefillBatchAlignment:
    def __init__(self, server_dir, stage, donor_set, minimap, threads,
                 flank_records, query_map, target_lengths, artifact_dir):
        self.server_dir = Path(server_dir)
        self.stage = stage
        self.donor_set = donor_set
        self.minimap = minimap
        self.threads = threads
        self.flank_records = flank_records
        self.query_map = query_map
        self.target_lengths = target_lengths
        self.artifact_dir = Path(artifact_dir)
        self.shards = {}
        self.cache_dir = None
        self.provenance = None

    def _prepare(self, *, cache_only=False):
        names = [name for name, _sequence in self.flank_records]
        if len(names) != len(set(names)) or set(names) != set(self.query_map):
            fail("refill batch requires unique original query IDs and a complete query map")
        tool = dict(self.minimap)
        executable = Path(tool["resolved"])
        tool["sha256"] = sha256_file(executable)
        payload = {"schema_version": 2, "stage": self.stage, "tool": tool,
                   "target_sha256": self.donor_set["fasta_sha256"],
                   "query_sha256": wrapped_fasta_sha256(self.flank_records),
                   "mapping": {"preset": PRESET, "cigar": True, "keep_all_chains": True, "threads": self.threads}}
        key = json_hash(payload)
        parent = workspace_join(self.server_dir, f"grt/cache/step12/raw_refill_batch/v1/{self.stage}")
        parent.mkdir(parents=True, exist_ok=True)
        destination = parent / key
        outputs = ("flanks.fa", "result.paf", "command.txt", "stdout.log", "stderr.log", "provenance.json")
        with cache_lock(parent / f"{key}.lock"):
            if valid_cache(destination, key, outputs):
                try:
                    validate_paf(destination / "result.paf", self.query_map, self.target_lengths)
                    self.cache_dir = destination
                except SystemExit:
                    pass
            raw_hit = self.cache_dir is not None
            if not raw_hit:
                if cache_only:
                    return False
                temporary = Path(tempfile.mkdtemp(prefix=f".{key}.", dir=parent))
                try:
                    write_fasta(temporary / "flanks.fa", self.flank_records)
                    target = workspace_join(self.server_dir, self.donor_set["fasta_relpath"])
                    try:
                        from runtime_verification import load_donor_freeze_seal, verify_sealed_file
                    except ModuleNotFoundError:
                        from ..runtime_verification import load_donor_freeze_seal, verify_sealed_file
                    seal = load_donor_freeze_seal(self.server_dir, hasher=sha256_file)
                    target_stamp = seal["output_stamps"].get(target.resolve()) if seal is not None else None
                    if not verify_sealed_file(
                        target,
                        self.donor_set["fasta_sha256"],
                        stamp=target_stamp,
                        check_header=True,
                        hasher=sha256_file,
                    ):
                        fail("refill target FASTA changed since donor validation")
                    index_payload = {"schema_version": 1,
                                     "target_sha256": payload["target_sha256"], "tool": tool,
                                     "index_options": ["-x", PRESET]}
                    index_key = json_hash(index_payload)
                    index_parent = workspace_join(self.server_dir, "grt/cache/minimap_index/v1")
                    index_parent.mkdir(parents=True, exist_ok=True)
                    index_dir = index_parent / index_key
                    with cache_lock(index_parent / f"{index_key}.lock"):
                        index_hit = valid_cache(index_dir, index_key, ("target.mmi",))
                        index_temporary = None
                        command = [str(executable), "-x", PRESET, *mapping_flags(tool), "-t", str(execution_threads(self.threads)),
                                   "-c", "-P", "-o", str(temporary / "result.paf")]
                        if index_hit:
                            mapping_target = index_dir / "target.mmi"
                        else:
                            index_temporary = Path(tempfile.mkdtemp(prefix=f".{index_key}.", dir=index_parent))
                            # Official -d can dump the freshly built index while
                            # mapping. Do not build once and reload on a cold miss.
                            command += ["-d", str(index_temporary / "target.mmi")]
                            mapping_target = target
                        command += [str(mapping_target), str(temporary / "flanks.fa")]
                        started = time.monotonic()
                        (temporary / "command.txt").write_text(shlex.join(command) + "\n")
                        try:
                            with (temporary / "stdout.log").open("wb") as stdout, (temporary / "stderr.log").open("wb") as stderr:
                                subprocess.run(command, stdout=stdout, stderr=stderr, check=True)
                            validate_paf(temporary / "result.paf", self.query_map, self.target_lengths)
                            if index_temporary is not None:
                                if not (index_temporary / "target.mmi").is_file():
                                    fail("minimap2 did not publish the requested refill index")
                                publish(index_temporary, index_dir, index_payload, ("target.mmi",))
                        finally:
                            if index_temporary is not None and index_temporary.exists():
                                shutil.rmtree(index_temporary)
                    provenance = {"mode": "same_target_batch", "query_count": len(names),
                                  "index_cache_hit": index_hit, "index_fingerprint": index_key,
                                  "index_relpath": index_dir.relative_to(self.server_dir).as_posix(),
                                  "query_sha256": payload["query_sha256"],
                                  "target_sha256": payload["target_sha256"], "tool": tool,
                                  "mapping_seconds": time.monotonic() - started}
                    (temporary / "provenance.json").write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n")
                    publish(temporary, destination, payload, outputs)
                    self.cache_dir = destination
                except BaseException:
                    failed = workspace_join(self.server_dir, "grt/failed")
                    failed.mkdir(parents=True, exist_ok=True)
                    if temporary.exists():
                        os.replace(temporary, failed / temporary.name)
                    raise
        self.provenance = json.loads((self.cache_dir / "provenance.json").read_text())
        self.provenance["batch_cache_relpath"] = self.cache_dir.relative_to(self.server_dir).as_posix()
        self.provenance["batch_fingerprint"] = key
        self.artifact_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.cache_dir, self.artifact_dir)
        print(f"LGZ {self.stage}: same-target batch queries={len(names)} "
              f"raw_cache={'hit' if raw_hit else 'mapped'}", flush=True)
        return True

    def prepare_missing(self, missing, split_dir):
        """Prefer the exact existing full batch; never compute it for a partial miss."""
        by_query = {name: gap["chr"] for name, (gap, _side) in self.query_map.items()}
        wanted = set(missing)
        if wanted == set(by_query.values()) or not self._prepare(cache_only=True):
            self.flank_records = [(name, seq) for name, seq in self.flank_records if by_query[name] in wanted]
            self.query_map = {name: self.query_map[name] for name, _seq in self.flank_records}
            self._prepare()
        self.shards = {chrom: split_dir / str(n) for n, chrom in enumerate(missing)}
        for path in self.shards.values():
            path.touch()  # An actual mapped chromosome may have zero hits.
        with (self.cache_dir / "result.paf").open("rb") as raw:
            def chromosome(line):
                return by_query[line.split(b"\t", 1)[0].decode("utf-8")]
            # A split index can revisit the same chromosome. Append each run in
            # mapper order, without keeping a handle per scaffold or a raw row list.
            for chrom, lines in groupby((line for line in raw if line.strip()), chromosome):
                if chrom in self.shards:
                    with self.shards[chrom].open("ab") as shard:
                        shard.writelines(lines)

    def runner_for(self, chromosome):
        def materialize(_query_fasta, paf_path, stage_dir):
            shutil.move(self.shards[chromosome], paf_path)
            self._write_provenance(stage_dir)
        return materialize

    def __call__(self, query_fasta: Path, paf_path: Path, stage_dir: Path):
        if self.cache_dir is None:
            self._prepare()
        # Select from the original PAF stream, not query-grouped rows. With a
        # multi-part minimap2 index the original order is part1(q1,q1), then
        # part2(q1,q1); regrouping by query would silently alter line/tie order.
        names = [line[1:].split()[0] for line in query_fasta.read_text().splitlines()
                 if line.startswith(">")]
        selected = set(names)
        expected = [name for name, _sequence in self.flank_records if name in selected]
        if len(names) != len(selected) or names != expected:
            fail("refill chromosome queries must retain original unique record order")
        with (self.cache_dir / "result.paf").open("rb") as raw, paf_path.open("wb") as handle:
            for line in raw:
                if line.split(b"\t", 1)[0].decode("utf-8") in selected:
                    handle.write(line)
        self._write_provenance(stage_dir)

    def _write_provenance(self, stage_dir):
        for name in ("command.txt", "stdout.log", "stderr.log"):
            shutil.copyfile(self.cache_dir / name, stage_dir / name)
        (stage_dir / "batch_provenance.json").write_text(json.dumps(self.provenance, indent=2, sort_keys=True) + "\n")


def rebind_runner(previous, records):
    """Reuse only an ordered, identical raw query vector; never copy decisions."""
    path, digest, old_records = previous
    if len(records) != len(old_records) or any(
        a != b or old.rsplit('__', 1)[-1] != new.rsplit('__', 1)[-1]
        for (old, a), (new, b) in zip(old_records, records)
    ):
        return None
    names = {old: new for (old, _), (new, _) in zip(old_records, records)}
    if len(names) != len(records) or len(set(names.values())) != len(records):
        fail('non-bijective raw query rebind')

    def run(query, paf, directory):
        import hashlib
        actual = hashlib.sha256()
        with path.open('rb') as raw, paf.open('wb') as out:
            for line in raw:
                actual.update(line)
                if not line.strip():
                    out.write(line)
                    continue
                name, rest = line.split(b'\t', 1)
                out.write(names[name.decode()].encode() + b'\t' + rest)
        if actual.hexdigest() != digest:
            fail('refill raw PAF changed before query rebind')
        (directory / 'command.txt').write_text('query rebind from round1; see batch_provenance.json\n')
        for stream in ('stdout.log', 'stderr.log'):
            (directory / stream).touch()
        (directory / 'batch_provenance.json').write_text(json.dumps(dict(
            schema='lgz_query_rebind_v1', source_sha256=digest, query_names=names,
            source_query_sha256=wrapped_fasta_sha256(old_records), query_sha256=sha256_file(query)), sort_keys=True))
    return run
