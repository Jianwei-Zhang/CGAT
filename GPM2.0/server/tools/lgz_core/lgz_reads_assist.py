"""Bounded, single-pass LGZ read evidence. All positions are 0-based cuts.

Input records (sequence strings are in working chromosome orientation):
* gap_flanks: object_id, L and/or R (gap at right of L, left of R). For a
  physical tip use L for 3-prime, R for 5-prime and set terminal=True.
* splice_probes: probe_id, sequence, left_seam, right_seam; optionally
  conflict_pos (one 0-based base). Equal seams represent a single join.
* terminal_probes: probe_id, sequence, seam (internal, not telomere end).
  Optional object_id and side link to a separately assayed working tip.

Use candidate_id as probe_id for assignment. Set repetitive=True on known
high-copy objects: a local panel cannot establish genome-wide uniqueness.
PAF names: flank:<object_id>:L/R, splice:<probe_id>, terminal:<probe_id>.
Distant sites use separate windows with :L, :R or :C (conflict) suffixes.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from . import q0_chimera_assay as q0
from .common import reverse_complement
from .splice import repetitive
from .structural_support import paf_fields

SCHEMA = 'lgz_reads_assay_v1'
MIN_SPANS = 3
ANCHOR = 1500
WINDOW = 10_000
TERMINAL_WINDOW = 15_000
MAX_PANEL_BP = 5_000_000
MAX_HITS = 20_000
MAX_TRIM = 5000
TERMINAL_MAX_TRIM = 12_000


def discover_workspace_reads(server_dir: Path) -> list[dict]:
    """Only use configured libraries (or 01_inputs/03_reads); deduplicate aliases including hard links."""
    result, seen = [], set()
    def _add(path: Path, preset: str):
        try:
            stat = path.stat()
            key = stat.st_dev, stat.st_ino
            if key not in seen and stat.st_size and path.is_file():
                seen.add(key)
                result.append(dict(path=path, preset=preset))
        except (OSError, ValueError):
            pass

    for preset, discover in (('map-hifi', q0.discover_hifi_reads), ('map-ont', q0.discover_ont_reads)):
        try:
            paths = discover(Path(server_dir))
        except (OSError, ValueError, RuntimeError, TypeError):
            continue
        for path in paths:
            _add(path, preset)

    reads_dir = Path(server_dir) / '01_inputs' / '03_reads'
    if reads_dir.is_dir():
        for path in sorted(reads_dir.iterdir()):
            if not path.is_file():
                continue
            low = path.name.lower()
            if not any(low.endswith(ext) for ext in ('.fastq', '.fq', '.fastq.gz', '.fq.gz', '.fa', '.fasta', '.fa.gz', '.fasta.gz', '.bam', '.cram')):
                continue
            if re.search(r'(?:^|[^a-z])(hifi|ccs)(?:[^a-z]|$)', low):
                preset = 'map-hifi'
            elif 'nanopore' in low or re.search(r'(?:^|[^a-z])(ont|ul)(?:[^a-z]|$)', low):
                preset = 'map-ont'
            elif 'pacbio' in low or re.search(r'(?:^|[^a-z])(clr|pb)(?:[^a-z]|$)', low):
                preset = 'map-pb'
            else:
                continue
            _add(path, preset)
    return result


def has_raw_reads(server_dir: Path) -> bool:
    return bool(discover_workspace_reads(server_dir))


def reads_sources_fingerprint(server_dir: Path) -> list[dict[str, object]]:
    """Stable file-identity summary for stage cache invalidation when raw reads change."""
    rows: list[dict[str, object]] = []
    for lib in discover_workspace_reads(server_dir):
        p = lib['path']
        try:
            st = p.stat()
            rows.append({'name': p.name, 'preset': lib['preset'], 'size': st.st_size, 'mtime_ns': st.st_mtime_ns})
        except OSError:
            continue
    return rows


def _peak(offsets, minimum, tol):
    """One vote per source; reject competing peaks rather than choose a copy."""
    offsets = sorted(offsets)
    if len(offsets) < minimum:
        return 0, 0
    # Sliding window, with centre clamped so every vote is within tolerance.
    best, cut, start, centres = 0, 0, 0, []
    for end, t in enumerate(offsets):
        while t - offsets[start] > 2 * tol:
            start += 1
        n = end - start + 1
        if n >= minimum:
            median = offsets[(start + end) // 2]
            centre = max(t - tol, min(median, offsets[start] + tol))
            centres.append(centre)
            if n > best:
                best, cut = n, centre
    if not centres or max(centres) - min(centres) > 2 * tol:
        return 0, 0
    return cut, best


def multi_donor_softclip_consensus(hits_by_side, dataset_by_target, *, min_datasets=2,
                                   tol_bp=20, min_anchor_bp=3000, min_identity=0.98) -> dict[str, int]:
    """Use screened stage_alignment flank rows; never count multiple contigs as datasets."""
    trims = {'L': 0, 'R': 0}
    if min_datasets < 2 or tol_bp < 0:
        raise ValueError('consensus requires independent datasets and non-negative tolerance')
    for side in trims:
        hits = list(hits_by_side.get(side, ()))
        if len({h['target'] for h in hits}) >= 16:
            return {'L': 0, 'R': 0}
        votes = defaultdict(list)
        for h in hits:
            dataset = dataset_by_target.get(h['target'])
            anchor = h.get('paired', h.get('block_length', 0))
            if not dataset or anchor < min_anchor_bp or not min_identity <= h.get('identity', 0) <= 1:
                continue
            if _blocked(h) or h.get('rival') or h.get('global_rival'):
                return {'L': 0, 'R': 0}
            trim = h.get('trim')
            if trim is None:
                trim = h['qlen'] - h['qend'] if side == 'L' else h['qstart']
            votes[dataset].append(trim)
        # A high-quality flush/discordant anchor counters deletion, even if
        # two other assemblies happen to agree on a shorter copy.
        all_offsets = [t for group in votes.values() for t in group]
        if (not all_offsets or min(all_offsets) <= 100 or max(all_offsets) > MAX_TRIM
                or max(all_offsets) - min(all_offsets) > 2 * tol_bp):
            continue
        cut, _ = _peak([min(group) for group in votes.values()], min_datasets, tol_bp)
        if cut and all(abs(t - cut) <= tol_bp for t in all_offsets):
            trims[side] = cut
    return trims


def _unique(seq, shoulder):
    """Check complexity and spaced single-copy words, including reverse copies."""
    if len(shoulder) < ANCHOR or repetitive(shoulder):
        return False
    words = [shoulder[i:i+31] for i in range(0, len(shoulder) - 30, 100)]
    unique = sum(seq.count(w) == 1 and reverse_complement(w) not in seq for w in words)
    return unique >= .75 * len(words)


@dataclass
class _Target:
    seq: str
    sites: dict = field(default_factory=dict)
    side: str = ''
    max_trim: int = MAX_TRIM
    reason: str = ''
    hits: int = 0
    clips: dict = field(default_factory=dict)
    extents: dict = field(default_factory=dict)
    spans: dict = field(default_factory=lambda: defaultdict(set))
    votes: dict = field(default_factory=dict)


def _blocked(row):
    return any(row.get(key) for key in ('repeat', 'repetitive', 'saturated', 'high_copy'))


def _panel(flanks, splices, terminals):
    targets, groups = {}, {}
    size = 0

    def add(name, target):
        nonlocal size
        if name in targets or any(c.isspace() for c in name):
            raise ValueError(f'duplicate or invalid LGZ panel name: {name!r}')
        if not target.reason and re.search('[^ACGTN]', target.seq):
            target.reason = 'invalid_sequence'
        targets[name] = target
        if not target.reason:
            size += len(target.seq)
            if size > MAX_PANEL_BP:
                raise ValueError('LGZ reads panel exceeds 5 Mb; shortlist probes before streaming')

    for row in flanks:
        oid = row['object_id']
        terminal = bool(row.get('terminal', False))
        win = TERMINAL_WINDOW if terminal else WINDOW
        trim_limit = TERMINAL_MAX_TRIM if terminal else MAX_TRIM
        for side in ('L', 'R'):
            raw = row.get(side, '')
            if not raw:
                continue
            seq = (raw[-win:] if side == 'L' else raw[:win]).upper()
            t = _Target(seq, side=side, max_trim=trim_limit)
            inner_len = max(ANCHOR, len(seq) - trim_limit)
            inner = seq[:inner_len] if side == 'L' else seq[-inner_len:]
            if _blocked(row) or len(seq) <= ANCHOR + 100 or (repetitive(seq) and repetitive(inner)):
                t.reason = 'repetitive_or_short_flank'
            add(f'flank:{oid}:{side}', t)

    for kind, rows in (('splice', splices), ('terminal', terminals)):
        for row in rows:
            key = kind, row['probe_id']
            if key in groups:
                raise ValueError(f'duplicate LGZ probe: {key}')
            groups[key] = {}
            seq = row['sequence']
            if kind == 'terminal':
                sites = {'T': row['seam']}
            else:
                sites = {'L': row['left_seam'], 'R': row['right_seam']}
                if sites['L'] > sites['R']:
                    raise ValueError('splice cuts must be in working sequence order')
                if row.get('conflict_pos') is not None:
                    sites['C'] = row['conflict_pos']
            # A 230 kb insert costs at most two seam windows, not 230 kb.
            windows = []
            for label, pos in sorted(sites.items(), key=lambda x: x[1]):
                if not 0 <= pos <= len(seq):
                    raise ValueError('LGZ probe site outside sequence')
                start, end = max(0, pos - WINDOW), min(len(seq), pos + WINDOW)
                if windows and start <= windows[-1][1]:
                    windows[-1][1] = end
                else:
                    windows.append([start, end, {}])
                windows[-1][2][label] = pos - windows[-1][0]
            # Require outer (working-chromosome) shoulders to be unique across
            # all windows of a proposal, while allowing inner insert-side
            # shoulders of distant (>=20 kb) seams to be locally unique within
            # their own 20 kb window (e.g. a 230 kb insertion flanked by paired
            # segmental/LTR boundaries). Skip all windows of a blocked probe so
            # we never stream reads for a doomed half-probe.
            pieces = [seq[start:end].upper() for start, end, _ in windows]
            context = 'N'.join(pieces)
            probe_targets = []
            for piece, (_, _, local) in zip(pieces, windows):
                t = _Target(piece, local)
                for label, pos in local.items():
                    groups[key][label] = t
                    left_ctx = t.seq if (kind == 'splice' and len(windows) > 1 and label == 'R') else context
                    right_ctx = t.seq if (kind == 'splice' and len(windows) > 1 and label == 'L') else context
                    if (_blocked(row) or pos < ANCHOR or pos + ANCHOR > len(t.seq)
                            or not _unique(left_ctx, t.seq[pos-ANCHOR:pos])
                            or not _unique(right_ctx, t.seq[pos:pos+ANCHOR])):
                        t.reason = 'repetitive_or_short_shoulder'
                suffix = ':' + next(iter(local)) if len(windows) > 1 else ''
                probe_targets.append((f'{kind}:{key[1]}{suffix}', t))
            if kind == 'splice':
                blocked_reason = next((t.reason for _, t in probe_targets if t.reason), '')
                if blocked_reason:
                    for _, t in probe_targets:
                        t.reason = t.reason or blocked_reason
            for name, t in probe_targets:
                add(name, t)
    return targets, groups


def _base_at(cs, start, pos, seq):
    """Decode minimap2 short cs in forward target coordinates, including on '-' reads."""
    cursor = start
    for token in re.findall(r':\d+|\*[acgtn]{2}|[+=-][acgtn]+', cs.lower()):
        op, value = token[0], token[1:]
        if op == '+':
            continue
        size = int(value) if op == ':' else 1 if op == '*' else len(value)
        if cursor <= pos < cursor + size:
            if op == '-':
                return None
            return value[1].upper() if op == '*' else seq[pos]
        cursor += size
    return None


def _spans(h, pos):
    """One alignment must cover both arms; never join split hits across a seam."""
    lo, hi = pos - ANCHOR, pos + ANCHOR
    if h['c'] > lo or h['d'] < hi:
        return False
    if not h['ops']:  # endpoint-only synthetic PAF
        return True
    cursor = h['c']
    left = right = 0
    for n, op in h['ops']:
        end = cursor if op == 'I' else cursor + n
        if op in 'ID' and lo < end and cursor < hi and n > 50:
            return False
        if op in 'M=X':
            left += max(0, min(end, pos) - cursor)
            right += max(0, end - max(cursor, pos))
        cursor = end
    return min(left, right) >= ANCHOR


def _validated_hit(line, length, injected):
    h = paf_fields(line)
    if h['tn'] != length or not h['q'] or h['q'] == '*':
        raise ValueError('invalid read or target binding')
    if h['ops']:
        exact = sum(n for n, op in h['ops'] if op == '=')
        possible = exact + sum(n for n, op in h['ops'] if op == 'M')
        if not exact <= h['m'] <= possible or sum(n for n, _ in h['ops']) != h['k']:
            raise ValueError('inconsistent alignment columns')
    elif not injected or not h['m'] <= min(h['b'] - h['a'], h['d'] - h['c']) <= h['k']:
        raise ValueError('missing CIGAR or inconsistent endpoints')
    return h


def _consume(lines, targets, *, injected=False):
    for line in lines:
        if isinstance(line, bytes):
            line = line.decode('utf-8')
        parts = line.rstrip().split('\t')
        if len(parts) < 12:
            if not injected and line.strip():
                raise ValueError('truncated LGZ read alignment')
            continue
        t = targets.get(parts[5])
        if not t or t.reason:
            continue
        tags = parts[12:]
        if any(s.startswith('tp:') and s != 'tp:A:P' for s in tags):
            continue
        try:
            h = _validated_hit(line, len(t.seq), injected)
        except ValueError:
            # An omitted spanning hit could turn an intact tip into a deletion.
            t.reason = 'invalid_alignment'
            continue
        if h['d'] - h['c'] >= ANCHOR and 100 * h['m'] >= 92 * h['k']:
            t.hits += 1
            if t.hits > MAX_HITS:
                t.reason = 'hit_saturation'
                t.clips.clear()
                t.extents.clear()
                t.spans.clear()
                t.votes.clear()
                continue
        read = h['q']  # Conservatively deduplicate the same name across libraries.
        good = 0 < h['mq'] < 255 and 100 * h['m'] >= 92 * h['k']
        if t.side:
            # Measure both flanks inward from the gap; clip length is on the
            # oriented QUERY, trim distance on the working TARGET.
            left = t.side == 'L'
            near, far = (h['tn'] - h['d'], h['tn'] - h['c']) if left else (h['c'], h['d'])
            clip = h['qn'] - h['b'] if left == (h['strand'] == '+') else h['a']
            if 100 * h['m'] >= 92 * h['k']:
                t.extents.setdefault(read, []).append((near, far))
            if good and clip >= 100 and far - near >= ANCHOR and 100 < near <= t.max_trim:
                if t.clips.setdefault(read, near) != near:
                    t.clips[read] = None
        elif good:
            for label, pos in t.sites.items():
                if not _spans(h, pos):
                    continue
                if label == 'C':
                    cs = next((s[5:] for s in tags if s.startswith('cs:Z:')), '')
                    base = _base_at(cs, h['c'], pos, t.seq)
                    if base and base in 'ACGT' and t.votes.setdefault(read, base) != base:
                        t.votes[read] = None
                else:
                    t.spans[label].add(read)


def _trim(t, terminal, other):
    if t.reason:
        return 0, dict(reason=t.reason)
    cut, depth = _peak([n for n in t.clips.values() if n], 5, 20)
    if not cut:
        return 0, dict(reason='no_unique_clip_peak')
    spanning = sum(any(near <= cut - 100 and far >= cut + 100 for near, far in intervals)
                   for intervals in t.extents.values())
    if t.side == 'L':
        shoulder = t.seq[-cut-ANCHOR:-cut]
    else:
        shoulder = t.seq[cut:cut+ANCHOR]
    if not _unique(t.seq + 'N' + other, shoulder):
        reason = 'repetitive_flank'
    elif spanning > (0 if terminal else 1):
        reason = 'spanning_reads'
    else:
        reason = 'supported'
    return (cut if reason == 'supported' else 0), dict(reason=reason, peak_bp=cut, clip_reads=depth,
                                                       spanning_reads=spanning)


def _align(library, fasta, targets, threads, minimap2_bin, vote, *, collect_lines=False):
    path = library['path']
    command = [minimap2_bin, '-x', library['preset'], '-n', '5', '-m', '300', '--secondary=no', '-c', '-K', '100M',
               '-t', str(threads)]
    if vote:
        command.append('--cs=short')
    command.extend([str(fasta), '-'])
    decoder = None
    if path.suffix.lower() in ('.bam', '.cram'):
        decoder = ['samtools', 'fasta', str(path)]
    elif path.suffix.lower() in ('.gz', '.bgz', '.bgzf'):
        pigz = shutil.which('pigz')
        decoder = ([pigz, '-p', str(min(threads, 8))] if pigz else ['gzip']) + ['-dc', str(path)]
    # Pipe directly, no Python FASTQ copy and no intermediate reads/PAF.
    source = subprocess.Popen(decoder, stdout=subprocess.PIPE) if decoder else None
    collected = [] if collect_lines else None
    try:
        with (source.stdout if source else path.open('rb')) as reads:
            with subprocess.Popen(command, stdin=reads, stdout=subprocess.PIPE, text=True) as mapper:
                reads.close()  # let the decoder see EPIPE if the mapper exits early
                try:
                    if collect_lines:
                        per_target: Counter[str] = Counter()
                        for line in mapper.stdout:
                            parts = line.split('\t', 6)
                            if len(parts) < 6:
                                if line.strip():
                                    collected.append(line)
                                continue
                            tname = parts[5]
                            if tname not in targets:
                                continue
                            if '\ttp:A:' in line and '\ttp:A:P' not in line:
                                continue
                            per_target[tname] += 1
                            if per_target[tname] <= max(MAX_HITS * 5, 100_000):
                                collected.append(line)
                    else:
                        _consume(mapper.stdout, targets)
                except BaseException:
                    mapper.kill()
                    raise
                if mapper.wait():
                    raise subprocess.CalledProcessError(mapper.returncode, command)
        if source and source.wait():
            raise subprocess.CalledProcessError(source.returncode, decoder)
    finally:
        if source and source.poll() is None:
            source.kill()
            source.wait()
    return collected


def _needs_more_reads(active, groups, gap_flanks, splice_probes, terminal_probes):
    """Escalate unresolved probes or a complete miss of the active flank panel."""
    for row in splice_probes:
        sites = groups['splice', row['probe_id']]
        if any(t.reason for t in sites.values()):
            continue
        if min(len(sites['L'].spans['L']), len(sites['R'].spans['R'])) < MIN_SPANS:
            return True
    for row in terminal_probes:
        t = groups['terminal', row['probe_id']]['T']
        if not t.reason and len(t.spans['T']) < MIN_SPANS:
            return True
    flanks = [t for t in active.values() if t.side and not t.reason]
    return bool(flanks) and not any(t.clips or t.extents for t in flanks)


def _run_library_batch(batch, fasta, active, threads, minimap2_bin, vote):
    if len(batch) <= 1 or threads < 8:
        for library in batch:
            _align(library, fasta, active, max(1, threads), minimap2_bin, vote)
        return
    from concurrent.futures import ThreadPoolExecutor
    workers = min(len(batch), max(1, threads // 8))
    per_worker_threads = max(1, threads // workers)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_align, library, fasta, active, per_worker_threads, minimap2_bin, vote, collect_lines=True)
            for library in batch
        ]
        # Consume in deterministic library order so results are 100% reproducible.
        for fut in futures:
            _consume(fut.result(), active)


def run_lgz_reads_assay(server_dir: Path, *, gap_flanks: list[dict] = (), splice_probes: list[dict] = (),
                        terminal_probes: list[dict] = (), threads: int = 1, work_dir: Path | None = None,
                        minimap2_bin: str = 'minimap2', _paf_stream=None) -> dict:
    """One compact panel, one pass per distinct input. Never score a failed partial pipeline."""
    libraries = [] if _paf_stream is not None else discover_workspace_reads(server_dir)
    present = bool(libraries) or _paf_stream is not None
    result = dict(schema=SCHEMA, reads_present=present, flank_trims={}, splice_support={}, terminal_support={})
    targets, groups = _panel(gap_flanks, splice_probes, terminal_probes)
    active = {name: t for name, t in targets.items() if not t.reason}
    if _paf_stream is not None:
        _consume(_paf_stream, active, injected=True)
    elif libraries and active:
        if work_dir is not None:
            Path(work_dir).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work_dir, prefix='lgz-reads-') as temp:
            fasta = Path(temp) / 'panel.fa'
            with fasta.open('w', encoding='utf-8') as handle:
                for name, t in active.items():
                    handle.write(f'>{name}\n{t.seq}\n')
            vote = any('C' in t.sites for t in active.values())
            hifi_libs = [lib for lib in libraries if lib['preset'] == 'map-hifi']
            other_libs = [lib for lib in libraries if lib['preset'] != 'map-hifi']
            if hifi_libs:
                _run_library_batch(hifi_libs, fasta, active, max(1, threads), minimap2_bin, vote)
                if other_libs and _needs_more_reads(active, groups, gap_flanks, splice_probes, terminal_probes):
                    _run_library_batch(other_libs, fasta, active, max(1, threads), minimap2_bin, vote)
            elif other_libs:
                _run_library_batch(other_libs, fasta, active, max(1, threads), minimap2_bin, vote)
    elif not present:
        for t in active.values():
            t.reason = 'no_reads'

    for row in gap_flanks:
        oid = row['object_id']
        out = result['flank_trims'].setdefault(oid, dict(L=0, R=0, evidence={}))
        for side in ('L', 'R'):
            t = targets.get(f'flank:{oid}:{side}')
            if t:
                opposite = targets.get(f'flank:{oid}:R' if side == 'L' else f'flank:{oid}:L')
                out[side], out['evidence'][side] = _trim(t, row.get('terminal', False),
                                                          opposite.seq if opposite else '')
    for row in splice_probes:
        pid = row['probe_id']
        sites = groups['splice', pid]
        reason = next((t.reason for t in sites.values() if t.reason), '')
        left, right = (len(sites[k].spans[k]) if not sites[k].reason else 0 for k in ('L', 'R'))
        minimum = min(left, right)
        supported = not reason and minimum >= MIN_SPANS
        votes = Counter(b for b in sites['C'].votes.values() if b) if 'C' in sites and not reason else {}
        result['splice_support'][pid] = dict(supported=supported, left_span=left, right_span=right,
            min_span=minimum, conflict_base_votes=dict(votes),
            reason=reason or ('supported' if supported else 'insufficient_spans'))
    for row in terminal_probes:
        pid = row['probe_id']
        t = groups['terminal', pid]['T']
        depth = 0 if t.reason else len(t.spans['T'])
        supported = depth >= MIN_SPANS
        trim = result['flank_trims'].get(row.get('object_id', pid), {})
        side = row.get('side', 'L')
        tip = trim.get(side, 0) if supported and trim.get('evidence', {}).get(side, {}).get('spanning_reads') == 0 else 0
        result['terminal_support'][pid] = dict(supported=supported, seam_span=depth, tip_trim_bp=tip,
            reason=t.reason or ('supported' if supported else 'insufficient_spans'))
    return result
