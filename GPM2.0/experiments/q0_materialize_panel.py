"""Materialize a frozen RagTag panel for Q1 reader acceptance, not a Server freeze."""
import argparse
import csv
import re
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server/tools'))
from lgz_core.common import Q_SEGMENT_FIELDS, read_fasta, read_tsv, reverse_complement, write_fasta, write_tsv
from lgz_core.q0_publication import q0_rows
from lgz_core.q0_sources import Interval, subtract_intervals
from lgz_core.stage_io import gap_objects, load_q_paths


def plan(panel, run, refs):
    paths, excluded, used = {}, set(), set()
    for row in panel:
        if row['run'] != run or row['strategy'] == 'ragtag':
            continue
        chrom = row['chr']
        if chrom in paths or chrom in excluded:
            raise ValueError(f'duplicate group: {chrom}')
        if row['strategy'].startswith('excluded_'):
            excluded.add(chrom)
            continue
        if row['strategy'] != 'selected':
            raise ValueError(f"unknown panel strategy: {row['strategy']}")
        parts = []
        for entry in filter(None, row['oriented_contigs'].split(',')):
            name, strand = entry.rsplit(':', 1)
            key = row['dataset'], name
            if strand not in ('+', '-') or key in used:
                raise ValueError(f'invalid or repeated source: {entry}')
            used.add(key)
            parts.append((key, strand))
        if len(parts) != int(row['components']) or max(0, len(parts)-1) != int(row['unknown_joins']):
            raise ValueError(f'panel counts do not match: {chrom}')
        paths[chrom] = parts
    if not paths or set(paths) | excluded != set(refs):
        raise ValueError(f'panel does not cover reference catalog for {run}')
    return paths, used


def materialize(root, panel, stage):
    meta = root / '.runtime/metadata'
    with (root / '01_inputs/01_reference/ref.fa.fai').open() as f:
        refs = [r[0] for r in csv.reader(f, delimiter='\t')]
    paths, used = plan(read_tsv(panel), root.name, refs)
    selected = {}

    def inventory():
        for ds in read_tsv(meta / 'datasets.tsv'):
            dataset = ds['dataset_name']
            fasta = root / '01_inputs/02_assemblies' / (dataset + '.fa')
            with Path(str(fasta) + '.fai').open() as f:
                lengths = {r[0]: int(r[1]) for r in csv.reader(f, delimiter='\t')}
            for name, seq in read_fasta(fasta):
                key = dataset, name
                if lengths.pop(name) != len(seq):
                    raise ValueError(f'FASTA length mismatch: {key}')
                whole = Interval(0, len(seq))
                if key in used:
                    selected[key] = seq
                    spans = [('q0', whole)]
                else:
                    gaps = [Interval(m.start(), m.end()) for m in re.finditer(r'N{100,}', seq)]
                    spans = [('available', i) for i in subtract_intervals(whole, gaps)]
                    spans.extend(('source_gap', i) for i in gaps)
                for role, i in sorted(spans, key=lambda item: item[1].start):
                    yield dict(dataset=dataset, contig=name, start0=i.start, end0=i.end, role=role)
            if lengths:
                raise ValueError(f'FASTA missing indexed records: {dataset}')

    write_tsv(stage / 'source_intervals.tsv', 'dataset contig start0 end0 role'.split(), inventory())
    decisions = {'selector_identity': 'ragtag-panel-2.1.0-v1', 'searches': {}}
    for chrom, parts in paths.items():
        slices, joins = [], []
        for (ds, name), strand in parts:
            slices.append(dict(source=dict(dataset=ds, contig=name), orientation=strand,
                               interval=dict(start=0, end=len(selected[ds, name])), placement_id=[ds, name]))
            if len(slices) > 1:
                joins.append(dict(join_id=[chrom, len(joins), slices[-2]['source'], ds, name], n_bp=100))
        decisions['searches'][chrom] = dict(path=dict(slices=slices, joins=joins) if parts else None)
    segments = stage / 'grt_q_segments.tsv'
    write_tsv(segments, Q_SEGMENT_FIELDS, q0_rows(decisions, read_tsv(meta / 'chr_assignments.tsv')))
    def records():
        for chrom in refs:
            if paths.get(chrom):
                yield chrom, ('N' * 100).join(selected[k] if st == '+' else reverse_complement(selected[k])
                                               for k, st in paths[chrom])
    fasta = stage / 'q0.fa'
    write_fasta(fasta, records())
    rows = defaultdict(list)
    for row in read_tsv(segments, Q_SEGMENT_FIELDS):
        rows[row['chr']].append(row)
    result = []
    for chrom, seq in read_fasta(fasta):
        chrom_rows = rows.pop(chrom)
        load_q_paths(stage, 'q0', chrom_rows, selected, record_map={chrom: seq})
        gaps = gap_objects(chrom, 'q0', seq)
        joins = [r for r in chrom_rows if r['segment_kind'] == 'gap']
        if any(not any(g['start0'] <= int(r['q_start'])-1 and g['end0'] >= int(r['q_end']) for g in gaps)
               for r in joins):
            raise ValueError(f'Q1 cannot see scaffold join: {chrom}')
        result.append(dict(chr=chrom, length=len(seq), components=len(paths[chrom]), joins=len(joins), q1_gaps=len(gaps)))
    if rows or len(result) != sum(bool(p) for p in paths.values()):
        raise ValueError('incomplete primary record set')
    write_tsv(stage / 'acceptance.tsv', 'chr length components joins q1_gaps'.split(), result)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('run', 'panel', 'out'):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    if args.out.exists():
        parser.error('use a new output directory')
    with tempfile.TemporaryDirectory(dir=args.out.parent) as tmp:
        stage = Path(tmp) / 'panel'
        materialize(args.run, args.panel, stage)
        stage.rename(args.out)
