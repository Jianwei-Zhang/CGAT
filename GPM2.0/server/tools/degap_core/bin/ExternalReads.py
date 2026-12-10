"""Validate immutable inputs before exposing them through the normal job layout."""
import gzip
import hashlib
import json
import os
from FamilyTools import content_hash, drop_file_cache, full_stat_fingerprint, read_digest, _STAT_FINGERPRINT_MIN_BYTES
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


def _validate_manifest_parts(fasta, parts, output, *, seal_sha256, expected_reads, strict):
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
    if 'total_bytes' in split:
        if type(split['total_bytes']) is not int or split['total_bytes'] != fasta.stat().st_size or total_size != split['total_bytes']:
            raise ValueError('Invalid or changed prepared FASTA parts')
    if strict:
        sha_map = split.get('sha256_outputs') if digest_mode == 'stat-v2' else outputs
        if not isinstance(sha_map, dict) or set(sha_map) != {p.name for p in files}:
            raise ValueError('Invalid or changed prepared FASTA parts')
        for p in files:
            if content_hash(p) != sha_map[p.name]:
                raise ValueError('Invalid or changed prepared FASTA parts')
            if digest_mode == 'stat-v2':
                actual_fast = content_hash(p) if p.stat().st_size < _STAT_FINGERPRINT_MIN_BYTES else full_stat_fingerprint(p)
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
            elif digest_mode == 'sha256':
                if content_hash(p) != recorded:
                    raise ValueError('Invalid or changed prepared FASTA parts')
            else:
                if size < _STAT_FINGERPRINT_MIN_BYTES:
                    if content_hash(p) != recorded:
                        raise ValueError('Invalid or changed prepared FASTA parts')
                elif recorded != read_digest(p) and recorded != content_hash(p):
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
                        parent_reads = int(json.loads(parent_conv_path.read_text())['reads'])
                        info.update(_validate_manifest_parts(
                            fasta, parts_dir, output,
                            seal_sha256=original['manifest_sha256'],
                            expected_reads=parent_reads,
                            strict=strict,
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
