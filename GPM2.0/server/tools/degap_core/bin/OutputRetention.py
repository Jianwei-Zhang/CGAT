"""Delete only known work products, after validating the entire publication."""
import csv
import json
import re
import shutil
from pathlib import Path

from FamilyResult import load_result

HELP = 'After verified publication: 1 final sequences, logs and reports; 2 also keep round results and prepared reads (default); 3 retain all recovery files'
WORK = {'process', 'attempts', 'family-overlaps', 'ctg-overlaps', 'ctg-sources',
        'ctg-assemblies', 'shared-extension-stages', 'ont-quality-cache', 'hifiasm'}
READS = {'processed_reads', 'hifi_reads_part', 'ont_reads_part', 'reads_part',
         'reads.idx', 'hifi_reads.idx', 'ont_reads.idx'}
HEAVY = {'.bam', '.bai', '.sam', '.paf', '.csi'}


def _owned_directory(path):
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f'Unsafe cleanup directory: {path}')
    return path.resolve()


def _nonempty(path):
    if not path.is_file() or not path.stat().st_size:
        raise ValueError(f'Missing or empty final artifact: {path}')


def _fasta(path):
    _nonempty(path)
    with path.open('rb') as stream:
        if not stream.readline().startswith(b'>') or not stream.readline().strip():
            raise ValueError(f'Empty or invalid final FASTA: {path}')


def _remove(path):
    if path.is_symlink() or not path.is_dir():
        path.unlink()
    else:
        shutil.rmtree(path)


def _heavy(directory):
    for p in directory.iterdir():
        if p.name == 'hifiasm' or p.suffix in HEAVY:
            _remove(p)
        elif not p.is_symlink() and p.is_dir():
            _heavy(p)


def _prune_read_subtraction(directory, level):
    for p in directory.iterdir():
        if p.is_symlink():
            if level == 1 and (
                p.name.startswith(('filtered_hifi.fa', 'filtered_ont.fa')) or p.suffix in HEAVY
            ):
                _remove(p)
            continue
        if p.is_dir():
            _prune_read_subtraction(p, level)
        elif p.suffix in HEAVY or (
            level == 1
            and (p.name.startswith(('filtered_hifi.fa', 'filtered_ont.fa')) or p.suffix == '.fai')
        ):
            _remove(p)


def _prune(root, level, keep):
    for p in root.iterdir():
        if p.name in keep:
            continue
        if p.name == 'read-subtraction':
            if not p.is_symlink() and p.is_dir():
                _prune_read_subtraction(p, level)
            continue
        work = p.name in WORK or re.fullmatch(r'round[._-]?\d+', p.name)
        reads = (p.name in READS or p.name.endswith('.depthfilter.idx') or
                 p.name.startswith(('Genome.inputCtg.mappedReads.', 'Genome.inputCtg.usefullReads.'))
                 and p.suffix not in ('.log', '.stat'))
        if p.suffix in HEAVY or p.name == 'hifiasm' or level == 1 and (work or reads):
            _remove(p)
        elif work and p.is_dir() and not p.is_symlink():
            _heavy(p)


def _gap(root):
    result = load_result(_owned_directory(root))
    _fasta(root / result['final_sequence'])
    return set(result['artifacts'])


def _clean_telomere(root, level):
    from ExtensionFamilies import fingerprint
    from FamilyTelomere import load_telomere_result
    from FamilyTools import content_hash

    part2 = _owned_directory(root / 'part2.chr.end.job')
    part3 = _owned_directory(root / 'part3.integration.results')
    targets = (root / 'genome.telomere.check/need_extension_chr_end.txt').read_text().splitlines()
    with (part3 / 'check_part2_jobs.csv').open(newline='') as stream:
        rows = list(csv.DictReader(stream))
    if (not targets or len(targets) != len(set(targets)) or len(rows) != len(targets) or
            {r['Chr_end'] for r in rows} != set(targets)):
        raise ValueError('Incomplete TelSeeker endpoint publication')
    _nonempty(root / 'visual.report/Global.report.html')
    jobs = []
    # Verify every end before removing anything. Round-zero successes have a
    # direct check receipt instead of a family result. Negative ends have both.
    for row in rows:
        end = row['Chr_end']
        if Path(end).name != end or not end.endswith(('.L', '.R')):
            raise ValueError(f'Invalid endpoint: {end}')
        job = _owned_directory(part2 / end)
        direct = _owned_directory(job / 'direct.check')
        receipt = json.loads((direct / 'telomere-check.json').read_text())
        digest = receipt.pop('payload_sha256')
        if (receipt['schema'] != 'telomere-check-v1' or digest != fingerprint(receipt) or
                any(Path(n).name != n or content_hash(direct / n) != h for n, h in receipt['files'].items())):
            raise ValueError(f'Invalid direct check receipt: {end}')
        connection = receipt['connection']
        if not connection:
            result = load_telomere_result(_owned_directory(job / 'extension'))['result']
            if result['chr_end'] != end or result['success'] != bool(result['connection_info']):
                raise ValueError(f'Inconsistent extension result: {end}')
            connection = result['connection_info']
        if row['Extended'] != ('yes' if connection else 'no'):
            raise ValueError(f'Inconsistent integration result: {end}')
        if connection:
            _nonempty(job / 'linker.info')
            _fasta(job / 'linker.fa')
            if content_hash(job / 'linker.fa') != content_hash(connection['linker_file']):
                raise ValueError(f'Published linker differs from evidence: {end}')
        jobs.append((job, bool(receipt['connection'])))
    if any(r['Extended'] == 'yes' for r in rows):
        _fasta(part3 / 'final.genome.fa')

    for job, direct_only in jobs:
        _prune(job, level, set())
        if direct_only:
            cache = job / 'telomere-alignments'
            if level == 1 and cache.exists():
                _remove(cache)
            continue
        # Only touch known scratch siblings of immutable version FASTAs and
        # check receipts. Never traverse a symlink anywhere along the walk.
        attempts = job / 'extension/attempts'
        if attempts.is_dir() and not attempts.is_symlink():
            for family in attempts.iterdir():
                if not family.is_dir() or family.is_symlink():
                    continue
                for attempt in family.iterdir():
                    if not attempt.is_dir() or attempt.is_symlink():
                        continue
                    for name in ('assembler', 'mapping', 'reads'):
                        path = attempt / name
                        if level == 1 and (path.exists() or path.is_symlink()):
                            _remove(path)
                        elif path.is_dir() and not path.is_symlink():
                            _heavy(path)
    if level == 1 and (part2 / '.telomere-target-cache').exists():
        _remove(part2 / '.telomere-target-cache')
    _prune(root, level, set())


def clean_job(directory, level, mode):
    if level == 3:
        return
    root = _owned_directory(Path(directory).absolute())
    if mode == 'telseeker':
        return _clean_telomere(root, level)
    if mode == 'gapfiller':
        jobs = [(root, _gap(root))]
    else:
        from FamilyCtgLinker import load_ctg_result
        result = load_ctg_result(root)
        _fasta(root / 'DG.scaffold.fa')
        jobs = [(root, set(result['artifacts']))]
        for event in result['events']:
            if event['result_dir']:
                endpoint = root / event['result_dir']
                if endpoint.resolve().parent != root / 'project':
                    raise ValueError(f'Invalid endpoint directory: {endpoint}')
                jobs.append((endpoint, _gap(endpoint)))
    for job, keep in jobs:
        _prune(job, level, keep)
    print(f'Applied --remove {level} after verifying {mode} publication')


def clean_auto(directory, level):
    if level == 3:
        return
    root = _owned_directory(Path(directory).absolute())
    gaps = _owned_directory(root / '03.gap_filling')
    pre = _owned_directory(root / '01.reads_preprocessor')
    _fasta(root / '04.genome_integration/genome.filled.fasta')
    for path in (root / 'autogapfiller_summary.json', pre / 'preprocessing_config.json',
                 root / '04.genome_integration/integration_config.json'):
        if not json.loads(path.read_text()):
            raise ValueError(f'Empty summary: {path}')
    results = json.loads((gaps / 'gap_filling_results.json').read_text())
    report = root / '05.visualization/Global.report.html'
    # There is no implicit skip for nonempty runs. An explicit skipped step
    # is distinct from a missing report after a supposedly completed step.
    summary = json.loads((root / 'autogapfiller_summary.json').read_text())
    skipped = summary.get('steps', {}).get('step5', {}).get('status') == 'skipped'
    if report.exists() or (results['gaps'] and not skipped):
        _nonempty(report)
    jobs = []
    for record in results['gaps']:
        name = f"{record['chromosome']}.{record['gap_id']}.bidirectional"
        if Path(name).name != name:
            raise ValueError(f'Invalid job name: {name}')
        job = gaps / name
        keep = _gap(job)
        if record['filled']:
            path = Path(record['final_sequence_file'])
            if path.parent.resolve() != job or path.name not in keep:
                raise ValueError(f'Unexpected integration input: {path}')
            _nonempty(path)
        jobs.append((job, keep))
    expected = json.loads((gaps / 'job_manager_config.json').read_text())['jobs']
    if (len(jobs) != results['summary']['total_gaps'] or len(jobs) != len(expected) or
            {p.name for p, _ in jobs} != {entry['job_name'] for entry in expected}):
        raise ValueError('Incomplete gap statistics')
    for job, keep in jobs:
        _prune(job, level, keep)
        if level == 1:
            # Part3 made these copies; the source flanks remain under Part2.
            for name in ('seqleft.fasta', 'seqright.fasta'):
                (job / name).unlink(missing_ok=True)
    _prune(pre, level, set())
    # The optional depth filter writes at the pipeline root, outside Part1.
    for path in root.glob('Genome.inputCtg.*'):
        if (path.name.startswith(('Genome.inputCtg.mappedReads.', 'Genome.inputCtg.usefullReads.')) and
                (path.suffix in HEAVY or level == 1 and path.suffix not in ('.log', '.stat'))):
            _remove(path)
    print(f'Applied --remove {level} after verifying genome, gap results and reports')
