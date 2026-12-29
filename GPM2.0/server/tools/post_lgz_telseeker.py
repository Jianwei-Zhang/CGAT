#!/usr/bin/env python3
"""Standalone Q3/TelSeeker experiment. Never updates a Final Path or a project delivery.

Run with the native DEGAP environment active. The CLI acquires the project lock;
callers of evaluate_locked must already own it. Use a fresh evaluation directory.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

if __package__:
    from . import lgz_step3 as q3
    from .project_minimap import project_policy
    from .refinement_presets import (
        defaults_telomere as defaults,
        degap_args,
        effective_telomere as effective_degap,
        needs_degap_parts,
    )
    from .refinement_read_subtraction import prepare_read_subtraction_for_conversions
    from .refinement_reads import (
        prepare_degap_parts,
        prepare_degap_parts_for_subtraction,
        prepare_ont_quality_cache_dir,
    )
    from .refinement_recipes import _conversion_flight, native_safe_path, prepare_native_reads, worker_limit
    from .refinement_tools import fingerprint
    from .workspace_layout import WorkspaceLayout
else:
    import lgz_step3 as q3
    from project_minimap import project_policy
    from refinement_presets import (
        defaults_telomere as defaults,
        degap_args,
        effective_telomere as effective_degap,
        needs_degap_parts,
    )
    from refinement_read_subtraction import prepare_read_subtraction_for_conversions
    from refinement_reads import (
        prepare_degap_parts,
        prepare_degap_parts_for_subtraction,
        prepare_ont_quality_cache_dir,
    )
    from refinement_recipes import _conversion_flight, native_safe_path, prepare_native_reads, worker_limit
    from refinement_tools import fingerprint
    from workspace_layout import WorkspaceLayout

SIDES = {'5prime': 'L', '3prime': 'R'}
ENGINE = Path(__file__).resolve().parent / 'degap_core/bin/DEGAP.py'


def _q3_census(rows, rules):
    rule_ids = {r['rule_id'] for r in rules}
    ends, unresolved, hits = {}, [], {}
    for row in rows:
        chrom, terminal, status = row['chr'], row['terminal'], row['final_status']
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', chrom) or terminal not in SIDES:
            raise ValueError(f'Invalid Q3 chromosome/end: {chrom} {terminal}')
        name = f'{chrom}.{SIDES[terminal]}'
        if name in ends or status not in ('unresolved', 'recovered', 'already_present'):
            raise ValueError(f'Duplicate end or invalid Q3 status: {name} {status}')
        ends[name] = (chrom, terminal)
        ids = json.loads(row['matched_rule_ids_json'])
        if not isinstance(ids, list) or any(rid not in rule_ids for rid in ids):
            raise ValueError(f'Unknown or malformed Q3 rule IDs: {name}')
        if status == 'unresolved':
            unresolved.append(name)
        else:
            hits[name] = ids
    if not ends or any(f'{chrom}.{side}' not in ends for chrom, _ in ends.values() for side in SIDES.values()):
        raise ValueError('Incomplete Q3 terminal census')
    return ends, unresolved, hits


def _motif_votes(rules, matches):
    # Match the batch census: one vote per end and reverse-complement family,
    # including frozen rule IDs predating the '-rc' naming convention.
    families, canonical = {}, {}
    for rule in sorted(rules, key=lambda r: r['rule_id'].endswith('-rc')):
        motif = rule['motif']
        rc = motif.translate(str.maketrans('ACGT', 'TGCA'))[::-1]
        canonical[rule['rule_id']] = families.setdefault(motif, families.get(rc, motif))
    counts = Counter()
    for ids in matches:
        counts.update(sorted({canonical[rid] for rid in ids}))
    top = counts.most_common(2)
    return counts, top[0][0] if top and (len(top) == 1 or top[0][1] > top[1][1]) else None


def plan(rows, rules):
    """Historical Q3 plan for inventory validation and scheduling hints only."""
    ends, unresolved, hits = _q3_census(rows, rules)
    return ends, unresolved, *_motif_votes(rules, hits.values())


def parent_targets(ends, before):
    """Keep Q3 order, but only the actual parent can protect an end from extension."""
    if ends.keys() != before.keys():
        raise ValueError('parent/Q3 census mismatch')
    return [name for name in ends if not before[name]['present']]


def _read_fai_window(stream, offset: int, length: int, linebases: int, linewidth: int, start: int, count: int, fasta_size: int) -> str:
    """Seek directly into an indexed FASTA and read `count` sequence bases starting at `start`."""
    if count <= 0 or start >= length:
        return ""
    count = min(count, length - start)
    byte_start = offset + (start // linebases) * linewidth + (start % linebases)
    end = start + count
    byte_end = offset + ((end - 1) // linebases) * linewidth + ((end - 1) % linebases) + 1
    if byte_start < 0 or byte_end > fasta_size or byte_end < byte_start:
        raise ValueError("FASTA index window out of bounds")
    stream.seek(byte_start)
    raw = stream.read(byte_end - byte_start)
    if len(raw) != byte_end - byte_start:
        raise ValueError("short read from indexed FASTA")
    seq = raw.decode("ascii").replace("\n", "").replace("\r", "")
    if len(seq) != count or ">" in seq or any(ch.isspace() for ch in seq):
        raise ValueError("indexed FASTA window geometry mismatch")
    return seq


def _verify_fai_record_bounds(stream, chrom: str, offset: int, last_byte: int, fasta_size: int) -> None:
    """Bind a .fai row's offset/end to the actual FASTA header and record terminator (< 0.1 ms)."""
    if offset < 2:
        raise ValueError(f"Invalid FASTA header offset: {chrom}")
    hdr_start = max(0, offset - 4096)
    stream.seek(hdr_start)
    prefix = stream.read(offset - hdr_start)
    if len(prefix) != offset - hdr_start or not prefix.endswith(b"\n"):
        raise ValueError(f"FASTA header boundary mismatch: {chrom}")
    body = prefix[:-1]
    if hdr_start > 0 and b"\n" not in body:
        raise ValueError(f"FASTA header exceeds fast verification window: {chrom}")
    header_line = body.rsplit(b"\n", 1)[-1].rstrip(b"\r")
    if not header_line.startswith(b">"):
        raise ValueError(f"Missing FASTA header before offset: {chrom}")
    fields = header_line[1:].split()
    if not fields or fields[0].decode("utf-8") != chrom:
        raise ValueError(f"Stale FASTA index header mismatch: {chrom}")
    stream.seek(last_byte)
    tail = stream.read(3)
    if tail.startswith(b"\r\n"):
        after = tail[2:]
    elif tail.startswith(b"\n"):
        after = tail[1:]
    else:
        after = tail
    if after and not after.startswith(b">"):
        raise ValueError(f"Stale FASTA index end boundary mismatch: {chrom}")


def _scan_ends_fai(fasta_path: Path, fai_path: Path, ends, rules, width: int):
    fasta_st = fasta_path.stat()
    fai_st = fai_path.stat()
    if fai_st.st_mtime_ns < fasta_st.st_mtime_ns:
        raise ValueError("FASTA index is older than FASTA")
    fasta_size = fasta_st.st_size
    signals, seen = {}, set()
    with fai_path.open("r", encoding="utf-8") as index, fasta_path.open("rb") as stream:
        for row in index:
            row = row.strip()
            if not row:
                continue
            parts = row.split("\t")
            if len(parts) < 5:
                raise ValueError(f"Malformed FASTA index: {fai_path}")
            chrom = parts[0]
            if not chrom or chrom in seen:
                raise ValueError(f"Duplicate or empty FASTA index chromosome: {chrom}")
            length, offset, linebases, linewidth = map(int, parts[1:5])
            if length <= 0 or offset < 0 or linebases <= 0:
                raise ValueError(f"Invalid FASTA index geometry: {chrom}")
            eol = linewidth - linebases
            if eol not in (1, 2) and not (eol == 0 and length <= linebases):
                raise ValueError(f"Invalid FASTA index line width: {chrom}")
            last_byte = offset + ((length - 1) // linebases) * linewidth + ((length - 1) % linebases) + 1
            if last_byte > fasta_size:
                raise ValueError(f"Stale or truncated FASTA index: {chrom}")
            _verify_fai_record_bounds(stream, chrom, offset, last_byte, fasta_size)
            seen.add(chrom)
            left = _read_fai_window(stream, offset, length, linebases, linewidth, 0, width, fasta_size)
            tail_start = max(0, length - width)
            right = _read_fai_window(
                stream, offset, length, linebases, linewidth, tail_start, length - tail_start, fasta_size
            )
            for term, chunk in [("5prime", left), ("3prime", right)]:
                sig = q3.terminal_signal(chunk, term, rules)
                signals[f"{chrom}.{SIDES[term]}"] = {
                    k: sig[k] for k in ("present", "max_telomere_bp", "max_repeat_count", "matched_rule_ids")
                }
                signals[f"{chrom}.{SIDES[term]}"]["chromosome_bp"] = length
    if signals.keys() != ends.keys():
        raise ValueError("FASTA index chromosomes and Q3 census differ")
    return signals


def scan_ends(fasta, ends, rules):
    """Keep only the Q3 windows (not two whole assemblies); use validated .fai seek when available."""
    fasta_path = Path(fasta)
    fai_path = Path(str(fasta_path) + ".fai")
    width = q3.END_SEARCH_WINDOW

    if fai_path.is_file() and fai_path.stat().st_size > 0:
        try:
            return _scan_ends_fai(fasta_path, fai_path, ends, rules, width)
        except (OSError, ValueError, UnicodeDecodeError):
            pass

    signals, seen = {}, set()
    chrom = None

    def finish():
        if chrom is None:
            return
        if not length:
            raise ValueError(f'Empty FASTA chromosome: {chrom}')
        for term, chunk in [('5prime', left), ('3prime', right)]:
            sig = q3.terminal_signal(chunk, term, rules)
            signals[f'{chrom}.{SIDES[term]}'] = {k: sig[k] for k in ('present', 'max_telomere_bp', 'max_repeat_count', 'matched_rule_ids')}
            signals[f'{chrom}.{SIDES[term]}']['chromosome_bp'] = length

    with fasta_path.open() as stream:
        for line in stream:
            if line.startswith('>'):
                finish()
                chrom = line[1:].split()[0]
                if chrom in seen:
                    raise ValueError(f'Duplicate FASTA chromosome: {chrom}')
                seen.add(chrom)
                length, left, right = 0, '', ''
            else:
                if chrom is None:
                    raise ValueError('Sequence before first FASTA header')
                seq = line.strip()
                length += len(seq)
                left += seq[:width - len(left)]
                right = (right + seq[-width:])[-width:]
    finish()
    if signals.keys() != ends.keys():
        raise ValueError(f'{fasta}: FASTA chromosomes and Q3 census differ')
    return signals


def invocation(run, out, genome, motif, prepared, target_count, threads, work, remove, *,
               degap_parameters=None, read_subtraction=None, cache_root=None):
    work = worker_limit("TELSEEKER", threads, work)
    if min(target_count, threads, work) < 1 or remove not in (1, 2, 3):
        raise ValueError('Invalid TelSeeker resource/retention budget')
    workers = min(target_count, work, max(1, threads // 8))
    per_worker = threads // workers
    env = dict(os.environ, LC_ALL='C', LANG='C', OMP_NUM_THREADS=str(per_worker), OPENBLAS_NUM_THREADS='1',
               MKL_NUM_THREADS='1', NUMEXPR_NUM_THREADS='1', PYTHONDONTWRITEBYTECODE='1')
    policy = project_policy(run)
    if fraction := policy.get('minimap_filter'):
        mapper = shutil.which('minimap2')
        if not mapper:
            raise FileNotFoundError('project minimap2 policy requires minimap2 on PATH')
        bindir = out / 'mapper-bin'
        bindir.mkdir()
        wrapper = bindir / 'minimap2'
        wrapper.write_text('#!/bin/sh\nexec ' + shlex.join([str(Path(mapper).resolve()), '-f', fraction]) + ' "$@"\n')
        wrapper.chmod(0o700)
        env['PATH'] = str(bindir) + os.pathsep + env['PATH']
    params = dict(effective_degap(run) if degap_parameters is None else degap_parameters)
    command = [sys.executable, '-B', str(ENGINE), '--mode', 'telseeker', '--genome', str(genome),
               '--motif', motif, '--target_ends', str(out / 'target_ends.txt'), '-o', str(out / 'native'),
               '--work', str(workers), '-t', str(per_worker), '--remove', str(remove),
               *degap_args(params, read_subtraction_override=('off' if read_subtraction is not None else None))]
    if read_subtraction:
        baselines = {str(Path(info['baseline_fasta']).resolve()) for info in read_subtraction.values()}
        if len(baselines) != 1:
            raise ValueError('ReadSubtraction entries across platforms disagree on baseline')
        sub_baseline = next(iter(baselines))
        native_safe_path(Path(sub_baseline))
        command.extend(['--tandem-baseline', sub_baseline])
    for kind, conversion in prepared['conversions'].items():
        raw = prepared['prepared'][kind]
        sub = (read_subtraction or {}).get(kind)
        if sub:
            fasta = Path(sub['output_fasta'])
            manifest = Path(sub['receipt_path'])
            parts_dir = sub.get('parts') if sub['mode'] == 'auto' else conversion.get('parts')
        else:
            fasta = Path(conversion['fasta'])
            manifest = Path(conversion.get('manifest') or (fasta.parent / 'conversion.json'))
            parts_dir = conversion.get('parts')
        want_parts = bool(parts_dir) and needs_degap_parts(params, fasta if fasta.is_file() else None)
        items = [('fasta', fasta), ('manifest', manifest)]
        if want_parts:
            items.insert(1, ('parts', Path(parts_dir)))
        for path in (*raw, *(p for _, p in items)):
            native_safe_path(Path(path))
        command.extend(['--' + kind, *raw])
        for key, path in items:
            command.extend([f'--prepared-{kind}-{key}', str(path)])
    if 'ont' in prepared.get('conversions', {}):
        ont_cache_dir = prepare_ont_quality_cache_dir(prepared['conversions']['ont'], cache_root=cache_root)
        native_safe_path(ont_cache_dir)
        env['DEGAP_ONT_QUALITY_CACHE'] = str(ont_cache_dir)
    recipe = {**policy, 'workers': workers, 'threads_per_worker': per_worker, 'degap_presets': params}
    if read_subtraction:
        recipe['read_subtraction'] = {
            kind: {
                'mode': info['mode'],
                'receipt_path': info['receipt_path'],
                'receipt_sha256': info['receipt_sha256'],
                'output_fasta': info['output_fasta'],
                'baseline_sha256': info['baseline_sha256'],
                'motif': info.get('motif'),
                'reused_from_step3': bool(info.get('reused_from_step3')),
            }
            for kind, info in sorted(read_subtraction.items())
        }
    return command, env, recipe


def native_output(native, targets):
    """Only an explicit, complete negative result may reuse the baseline."""
    part3 = native / 'part3.integration.results'
    genome = part3 / 'final.genome.fa'
    if not part3.exists():
        pools = [native / 'part1.telo.reads' / f'Global.{side}.telo.reads.fa' for side in ('left', 'right')]
        if ((native / 'part1.telo.reads/part1.log').is_file() and all(p.is_file() and p.stat().st_size == 0 for p in pools)):
            return None, 'no_telomeric_reads'
        raise ValueError('TelSeeker integration is missing')
    with (part3 / 'check_part2_jobs.csv').open(newline='') as stream:
        rows = list(csv.DictReader(stream))
    if (len(rows) != len(targets) or {r['Chr_end'] for r in rows} != set(targets) or
            any(r['Extended'] not in ('yes', 'no') for r in rows)):
        raise ValueError('Incomplete TelSeeker integration census')
    if any(r['Extended'] == 'yes' for r in rows):
        if not genome.is_file() or not genome.stat().st_size:
            raise ValueError('Missing extended genome')
        return genome, 'completed'
    if genome.exists():
        raise ValueError('Unexpected final genome without any published linker')
    return None, 'no_connections'


def evaluate_locked(run, out, scratch, reads, *, threads=8, work=None, remove=1):
    run, out, scratch = (Path(p).resolve() for p in (run, out, scratch))
    if (out.is_relative_to(run) or scratch.is_relative_to(run) or out.is_relative_to(scratch)
            or scratch.is_relative_to(out)):
        raise ValueError('Use separate evaluation and scratch directories outside the run')
    layout = WorkspaceLayout.detect(run)
    genome = layout.path('05_final/' + (layout.result_prefix or run.name) + '.lgz.fa')
    rules = q3.load_locked_telomere_rules(run)
    ends, unresolved, hits = _q3_census(q3.read_tsv(layout.path('grt/evidence/step3/terminal_status.tsv')), rules)
    before = after = scan_ends(genome, ends, rules)
    targets = parent_targets(ends, before)
    counts, motif = _motif_votes(rules, (before[k]['matched_rule_ids'] for k in hits if before[k]['present']))
    out.mkdir(parents=True, exist_ok=False)
    output, recipe = None, {}
    if not targets:
        status = 'no_unresolved_ends'
    elif not motif:
        status = 'ambiguous_motif' if counts else 'no_canonical_hits'
    else:
        worker_limit("TELSEEKER", threads, work)  # fail before conversion if no owned grant
        for path in (run, genome, ENGINE, scratch, out):
            native_safe_path(path)
        cache = scratch / ('cgat-refinement-' + fingerprint(str(run))[:24]) / 'converted'
        prepared = prepare_native_reads('degap', reads, cache, shared_degap=True, include_degap_parts=False)
        params = effective_degap(run)
        sub_mode = params.get('read_subtraction', 'auto')
        baseline_bp = (sum(s['chromosome_bp'] for s in before.values()) // 2) if before else None
        read_subtraction = (
            prepare_read_subtraction_for_conversions(
                prepared['conversions'],
                genome,
                mode=sub_mode,
                threads=threads,
                policy=project_policy(run),
                motif=motif,
                allow_step3_reuse=True,
                target_count=len(targets),
                baseline_bp=baseline_bp,
            )
            if sub_mode in ('shadow', 'auto') and prepared['conversions']
            else {}
        )
        if prepared.get('conversions'):
            for kind, conversion in prepared['conversions'].items():
                sub = read_subtraction.get(kind)
                if sub and sub.get('mode') == 'auto':
                    sub_fasta = Path(sub['output_fasta'])
                    if needs_degap_parts(params, sub_fasta):
                        parts_dir = prepare_degap_parts_for_subtraction(sub)
                        if parts_dir is not None:
                            sub['parts'] = str(parts_dir)
                    continue
                fasta_path = Path(conversion['fasta'])
                if needs_degap_parts(params, fasta_path):
                    with _conversion_flight(cache, prepared['prepared'][kind]):
                        conversion['parts'] = str(prepare_degap_parts(conversion))
        (out / 'target_ends.txt').write_text(''.join(end + '\n' for end in targets))
        cmd, env, recipe = invocation(
            run, out, genome, motif, prepared, len(targets), threads, work, remove,
            degap_parameters=params, read_subtraction=read_subtraction, cache_root=cache,
        )
        recipe['argv'] = cmd
        with (out / 'native.log').open('x') as log:
            subprocess.run(cmd, cwd=out, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
        output, status = native_output(out / 'native', targets)
        if output:
            after = scan_ends(output, ends, rules)
    n_before = sum(s['present'] for s in before.values())
    n_after = sum(s['present'] for s in after.values())
    summary = dict(schema='cgat.telseeker-evaluation.v1', species=layout.result_prefix or run.name, status=status, run=str(run), baseline=str(genome),
                   final_genome=str(output) if output else None, motif=motif, motif_counts=dict(counts),
                   target_ends=targets, recipe=recipe, total_ends=len(ends), q3_unresolved=len(unresolved),
                   q3_reported_present=len(ends)-len(unresolved), before_present=n_before, after_present=n_after,
                   gain=n_after-n_before,
                   ends={k: {'before': before[k], 'after': after[k]} for k in before})
    fields = ('species', 'status', 'motif', 'total_ends', 'q3_reported_present', 'q3_unresolved', 'before_present', 'after_present', 'gain')
    with (out / 'summary.tsv').open('x', newline='') as stream:
        writer = csv.DictWriter(stream, fields, delimiter='\t', extrasaction='ignore', lineterminator='\n')
        writer.writeheader()
        writer.writerow(summary)
    (out / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    return summary


def main():
    from run_all_runner import WorkspaceLock, new_run_id
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('run-dir', 'out-dir', 'scratch-dir'):
        parser.add_argument('--' + flag, required=True, type=Path)
    for kind in ('hifi', 'ont'):
        parser.add_argument('--' + kind, nargs='+', default=[])
    parser.add_argument('--threads', type=int, default=8, help='Total CPU budget, not threads per end')
    parser.add_argument('--work', type=int, help='Maximum concurrent ends')
    parser.add_argument('--remove', type=int, choices=(1, 2, 3), default=1)
    args = parser.parse_args()
    root = args.run_dir.resolve(strict=True)
    lock = WorkspaceLock(root, new_run_id())
    lock.acquire()
    try:
        result = evaluate_locked(root, args.out_dir, args.scratch_dir, {'hifi': args.hifi, 'ont': args.ont},
                                 threads=args.threads, work=args.work, remove=args.remove)
        print(result['status'], args.out_dir / 'summary.json')
    finally:
        lock.release()


if __name__ == '__main__':
    main()
