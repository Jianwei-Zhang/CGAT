"""Validate immutable inputs before exposing them through the normal job layout."""
import gzip
import hashlib
import json
import os
from FamilyTools import (
    content_hash,
    drop_file_cache,
    fast_file_fingerprint,
    file_stat_identity,
    full_stat_fingerprint,
    _STAT_FINGERPRINT_MIN_BYTES,
)
from pathlib import Path

from Bio.SeqIO.FastaIO import SimpleFastaParser
from Bio.SeqIO.QualityIO import FastqGeneralIterator


def add_options(parser):
    for kind in ('hifi', 'ont'):
        parser.add_argument(f'--prepared-{kind}-fasta', help=f'Read-only normalized {kind} FASTA; provide raw FASTQ as well when original qualities are needed')
        parser.add_argument(f'--prepared-{kind}-manifest', help='Trusted CGAT conversion.json for byte-hash validation and normalized ID binding')
        parser.add_argument(f'--prepared-{kind}-parts', help='Read-only directory of ordered .fa/.fasta chunks (100000 records except the last); requires matching prepared FASTA')


def options(args):
    return {f'prepared_{k}_{item}': getattr(args, f'prepared_{k}_{item}', None)
            for k in ('hifi', 'ont') for item in ('fasta', 'parts', 'manifest')}


def _digest(paths, *, chunks=False, raw=False):
    digest = hashlib.sha256()
    for i, path in enumerate(paths):
        opener = gzip.open if raw and str(path).lower().endswith(('.gz', '.bgz')) else open
        with opener(path, 'rt') as stream:
            first = stream.read(1)
            stream.seek(0)
            if raw and first == '@':
                records = FastqGeneralIterator(stream)
            elif first == '>':
                records = SimpleFastaParser(stream)
            else:
                raise ValueError(f'Expected nonempty sequence input: {path}')
            count = 0
            for record in records:
                title, seq = record[:2]
                if not title.strip() or not seq:
                    raise ValueError(f'Empty sequence or header: {path}')
                digest.update(title.encode() + b'\0' + seq.encode() + b'\0')
                count += 1
            if not count or chunks and (count > 100000 or i < len(paths)-1 and count != 100000):
                raise ValueError(f'Unexpected record count {count} in {path}')
        drop_file_cache(path)
    return digest.hexdigest()


def _check_large_artifact(path, expected_stats=None):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Changed prepared artifact: {path}')
    st = path.stat()
    if st.st_size <= 0:
        raise ValueError(f'Empty prepared artifact: {path}')
    if expected_stats and (st.st_size != expected_stats.get('size') or st.st_mtime_ns != expected_stats.get('mtime_ns')):
        raise ValueError(f'Changed prepared artifact: {path}')
    suffix = path.suffix.lower()
    if suffix in ('.fa', '.fasta', '.fna'):
        with path.open('rb') as stream:
            if stream.read(1) != b'>':
                raise ValueError(f'Malformed prepared FASTA: {path}')
    elif suffix in ('.gz', '.bgz'):
        with path.open('rb') as stream:
            if stream.read(2) != b'\x1f\x8b':
                raise ValueError(f'Malformed prepared gzip artifact: {path}')


def _is_hex64(value):
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _is_stat_identity(value):
    return (
        isinstance(value, dict)
        and set(value) == {'size', 'mtime_ns', 'ctime_ns', 'dev', 'ino'}
        and all(type(v) is int and v >= 0 for v in value.values())
    )


def _stream_ordered_shards(files, expected_reads):
    combined = hashlib.sha256()
    per_shard = {}
    total_records = 0
    total_bytes = 0
    expected_chunks = len(files)
    for idx, p in enumerate(files, 1):
        sha = hashlib.sha256()
        rec_count = 0
        prev_nl = True
        first_byte = None
        chunk_bytes = 0
        with p.open('rb') as stream:
            for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
                if first_byte is None:
                    first_byte = block[:1]
                combined.update(block)
                sha.update(block)
                chunk_bytes += len(block)
                if prev_nl and block[:1] == b'>':
                    rec_count += 1
                rec_count += block.count(b'\n>')
                prev_nl = block.endswith(b'\n')
        if first_byte != b'>' or chunk_bytes <= 0:
            raise ValueError('Invalid or changed prepared FASTA parts')
        if (idx < expected_chunks and rec_count != 100000) or rec_count <= 0 or rec_count > 100000:
            raise ValueError('Invalid or changed prepared FASTA parts')
        total_records += rec_count
        total_bytes += chunk_bytes
        per_shard[p.name] = sha.hexdigest()
    if total_records != int(expected_reads):
        raise ValueError('Invalid or changed prepared FASTA parts')
    return combined.hexdigest(), per_shard, total_bytes


def _validate_manifest_parts(fasta, parts, output, *, seal_sha256, expected_reads, strict, expected_pool_sha=None):
    directory = Path(parts).resolve(strict=True)
    if directory.is_relative_to(output.resolve()):
        raise ValueError('Expected external parts directory')
    manifest_path = directory / 'parts.json'
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError('Invalid or changed prepared FASTA parts')
    split = json.loads(manifest_path.read_text())
    files = sorted(directory.glob('*.fa*'))
    expected_chunks = (int(expected_reads) + 99999) // 100000 if int(expected_reads) > 0 else 0
    outputs = split.get('outputs')
    if (split.get('schema') != 'cgat.degap-parts.v1' or split.get('size') != 100000 or
            split.get('conversion_sha256') != seal_sha256 or
            expected_chunks <= 0 or
            not isinstance(outputs, dict) or
            len(files) != expected_chunks or
            set(outputs) != {p.name for p in files}):
        raise ValueError('Invalid or changed prepared FASTA parts')
    digest_mode = split.get('digest_mode')
    if digest_mode not in (None, 'sha256', 'stat-v2'):
        raise ValueError('Invalid or changed prepared FASTA parts')
    total_size = 0
    for p in files:
        if p.is_symlink() or p.suffix not in ('.fa', '.fasta') or not p.is_file():
            raise ValueError('Invalid or changed prepared FASTA parts')
        st = p.stat()
        if st.st_size <= 0:
            raise ValueError('Invalid or changed prepared FASTA parts')
        with p.open('rb') as stream:
            if stream.read(1) != b'>':
                raise ValueError('Invalid or changed prepared FASTA parts')
        total_size += st.st_size
    fasta_size = fasta.stat().st_size
    if expected_pool_sha is not None and not _is_hex64(expected_pool_sha):
        raise ValueError('Invalid or changed prepared FASTA parts')
    expected_is_true_sha = (
        expected_pool_sha is not None
        and (strict or fasta_size < _STAT_FINGERPRINT_MIN_BYTES or expected_pool_sha != fast_file_fingerprint(fasta))
    )

    if digest_mode is None:
        # Never grandfather legacy >=1 MiB stat-v1 parts receipts as content proof.
        if fasta_size >= _STAT_FINGERPRINT_MIN_BYTES:
            raise ValueError('Invalid or changed prepared FASTA parts')
        combined_sha, per_shard, streamed_bytes = _stream_ordered_shards(files, expected_reads)
        actual_pool_sha = content_hash(fasta)
        if streamed_bytes != fasta_size or per_shard != outputs or combined_sha != actual_pool_sha:
            raise ValueError('Invalid or changed prepared FASTA parts')
        if expected_is_true_sha and actual_pool_sha != expected_pool_sha:
            raise ValueError('Invalid or changed prepared FASTA parts')
        return {'parts': str(directory), 'parts_manifest_sha256': content_hash(manifest_path)}

    pool_sha = split.get('pool_sha256')
    pool_stat = split.get('pool_stat')
    sha_map = split.get('sha256_outputs') if digest_mode == 'stat-v2' else (split.get('sha256_outputs') or outputs)
    if (
        not _is_hex64(pool_sha)
        or not _is_stat_identity(pool_stat)
        or type(split.get('total_bytes')) is not int
        or split['total_bytes'] != fasta_size
        or total_size != fasta_size
        or not isinstance(sha_map, dict)
        or set(sha_map) != {p.name for p in files}
        or any(not _is_hex64(v) for v in sha_map.values())
        or any(not _is_hex64(v) for v in outputs.values())
    ):
        raise ValueError('Invalid or changed prepared FASTA parts')
    if expected_is_true_sha and pool_sha != expected_pool_sha:
        raise ValueError('Invalid or changed prepared FASTA parts')

    current_pool_stat = file_stat_identity(fasta)
    need_full_verify = strict or (pool_stat != current_pool_stat)
    if need_full_verify:
        actual_pool_sha = content_hash(fasta)
        if actual_pool_sha != pool_sha or (expected_is_true_sha and actual_pool_sha != expected_pool_sha):
            raise ValueError('Invalid or changed prepared FASTA parts')
        combined_sha, per_shard, streamed_bytes = _stream_ordered_shards(files, expected_reads)
        if streamed_bytes != fasta_size or combined_sha != actual_pool_sha or per_shard != sha_map:
            raise ValueError('Invalid or changed prepared FASTA parts')
        if digest_mode == 'stat-v2':
            for p in files:
                actual_fast = per_shard[p.name] if p.stat().st_size < _STAT_FINGERPRINT_MIN_BYTES else full_stat_fingerprint(p)
                if actual_fast != outputs[p.name]:
                    raise ValueError('Invalid or changed prepared FASTA parts')
    else:
        for p in files:
            recorded = outputs[p.name]
            size = p.stat().st_size
            if digest_mode == 'stat-v2':
                actual = content_hash(p) if size < _STAT_FINGERPRINT_MIN_BYTES else full_stat_fingerprint(p)
                if actual != recorded:
                    raise ValueError('Invalid or changed prepared FASTA parts')
            else:
                if content_hash(p) != recorded:
                    raise ValueError('Invalid or changed prepared FASTA parts')
    return {'parts': str(directory), 'parts_manifest_sha256': content_hash(manifest_path)}


def _from_manifest(raw, fasta, parts, output, manifest):
    strict = os.environ.get('CGAT_STRICT_VERIFY') == '1'
    receipt = json.loads(Path(manifest).read_text())
    binding = receipt['binding']
    key = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if (receipt.get('schema') != 'cgat.refinement-reads' or receipt.get('schema_version') != 1 or
            binding.get('recipe') != 'cgat.reads-to-fasta.v2' or
            binding.get('id_recipe') != 'cgat_<binding16>_<input_index>_<record_index>' or
            fasta.name != f'reads_{key[:16]}.fa' or Path(manifest).resolve().parent != fasta.parent or
            receipt['reads'] <= 0 or receipt['bases'] <= 0):
        raise ValueError('Invalid CGAT conversion receipt or FASTA binding')
    if raw:
        raw_list = [raw] if isinstance(raw, (str, os.PathLike)) else list(raw)
        resolved_raw = [Path(p).resolve() for p in raw_list]
        large_raw = (not strict) and any(p.is_file() and p.stat().st_size >= _STAT_FINGERPRINT_MIN_BYTES for p in resolved_raw)
        if large_raw:
            expected_paths = [entry['path'] for entry in binding.get('inputs', [])]
            if [str(p) for p in resolved_raw] != expected_paths:
                raise ValueError('Original inputs do not match CGAT conversion receipt')
            input_stats = receipt.get('input_stats') or {}
            for p in resolved_raw:
                if not p.is_file() or p.stat().st_size <= 0:
                    raise ValueError('Original inputs missing or empty')
                saved_st = input_stats.get(str(p))
                if saved_st:
                    st = p.stat()
                    if st.st_size != saved_st.get('size') or st.st_mtime_ns != saved_st.get('mtime_ns'):
                        raise ValueError('Original inputs changed since CGAT conversion')
        else:
            from PreparedReads import sources
            if sources(raw) != binding['inputs']:
                raise ValueError('Original inputs do not match CGAT conversion receipt')
    output_stats = receipt.get('output_stats') or {}
    for name in (fasta.name, fasta.name + '.fai', 'read_ids.tsv.gz'):
        path = fasta.parent / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f'Changed prepared artifact: {path}')
        if not strict and path.stat().st_size >= _STAT_FINGERPRINT_MIN_BYTES:
            _check_large_artifact(path, output_stats.get(name))
        elif content_hash(path) != receipt['outputs'][name]:
            raise ValueError(f'Changed prepared artifact: {path}')
    info = {'path': str(fasta), 'manifest_sha256': content_hash(manifest), 'id_prefix': 'cgat_' + key[:16]}
    if parts:
        info.update(_validate_manifest_parts(
            fasta, parts, output,
            seal_sha256=info['manifest_sha256'],
            expected_reads=receipt['reads'],
            strict=strict,
            expected_pool_sha=receipt['outputs'][fasta.name],
        ))
    return info


def validate(kind, raw, fasta, parts, output, manifest=None, *, baseline=None):
    if not fasta:
        if parts or manifest:
            raise ValueError(f'--prepared-{kind}-parts requires --prepared-{kind}-fasta')
        return None
    fasta = Path(fasta).resolve(strict=True)
    if fasta.suffix.lower() not in ('.fa', '.fasta', '.fna') or fasta.is_relative_to(output.resolve()):
        raise ValueError(f'Expected external plain FASTA outside output: {fasta}')
    if manifest:
        from ReadSubtraction import SCHEMA, verify
        receipt = json.loads(Path(manifest).read_text())
        if receipt.get('schema') == SCHEMA:
            if not baseline:
                raise ValueError('A whole-genome baseline is required to verify a subtraction receipt')
            strict = os.environ.get('CGAT_STRICT_VERIFY') == '1'
            verify(receipt, platform=kind, output=fasta, baseline=baseline, strict=strict)
            parent = Path(receipt['parent_fasta']['path'])
            info = {'path':str(fasta), 'parent_fasta':str(parent), 'manifest_sha256':content_hash(manifest)}
            original = None
            parent_conv_path = parent.parent / 'conversion.json'
            if parent_conv_path.is_file():
                original = _from_manifest(raw, parent, None, output, parent_conv_path)
                info['id_prefix'] = original['id_prefix']
            elif raw and _digest([parent]) != _digest(raw if isinstance(raw,(tuple,list)) else [raw], raw=True):
                raise ValueError('Subtraction parent does not match raw input')
            if parts:
                parts_dir = Path(parts).resolve(strict=True)
                is_shadow_parent = (receipt.get('mode') == 'shadow' and fasta == parent.resolve(strict=True))
                if is_shadow_parent:
                    if original is not None and (parts_dir / 'parts.json').is_file():
                        parent_conv = json.loads(parent_conv_path.read_text())
                        parent_reads = int(parent_conv['reads'])
                        info.update(_validate_manifest_parts(
                            fasta, parts_dir, output,
                            seal_sha256=original['manifest_sha256'],
                            expected_reads=parent_reads,
                            strict=strict,
                            expected_pool_sha=(parent_conv.get('outputs') or {}).get(parent.name) or '',
                        ))
                    else:
                        info['parts'] = validate(kind, None, fasta, parts, output)['parts']
                elif (parts_dir / 'parts.json').is_file():
                    expected_reads = int((receipt.get('counts') or {}).get('output_reads') or 0)
                    info.update(_validate_manifest_parts(
                        fasta, parts_dir, output,
                        seal_sha256=info['manifest_sha256'],
                        expected_reads=expected_reads,
                        strict=strict,
                        expected_pool_sha=(receipt.get('output_fasta') or {}).get('sha256') or '',
                    ))
                else:
                    info['parts'] = validate(kind, None, fasta, parts, output)['parts']
            return info
        return _from_manifest(raw, fasta, parts, output, manifest)
    digest = _digest([fasta])
    if raw and _digest(raw if isinstance(raw, (list, tuple)) else [raw], raw=True) != digest:
        raise ValueError(f'Original {kind} records do not match prepared FASTA')
    info = {'path': str(fasta), 'records_sha256': digest}
    if parts:
        directory = Path(parts).resolve(strict=True)
        files = sorted(directory.glob('*.fa*'))
        if (directory.is_relative_to(output.resolve()) or not files or
                any(not p.is_file() or p.suffix not in ('.fa', '.fasta') or
                    p.resolve().is_relative_to(output.resolve()) for p in files) or
                _digest(files, chunks=True) != digest):
            raise ValueError(f'Invalid or mismatched {kind} FASTA parts: {directory}')
        info['parts'] = str(directory)
    return info


def bind(link, source):
    if link.is_symlink() and link.resolve() == Path(source):
        return
    link.symlink_to(source)
