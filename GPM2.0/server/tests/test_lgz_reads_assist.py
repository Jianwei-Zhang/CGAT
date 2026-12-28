"""Only short synthetic windows, injected PAF and simulated libraries; no workspace reads."""
import io
import json
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from server.tests.locality_fixture import paf, write_paf
from server.tools.lgz_core import donor_assignment_policy as policy
from server.tools.lgz_core import lgz_reads_assist as assay
from server.tools.lgz_core import reference_locality as rl


def dna(n, seed=4):
    return ''.join(random.Random(seed).choices('ACGT', k=n))


def hit(name, target, length=6000, start=0, end=6000, *, clip_l=0, clip_r=0, strand='+',
        mq=60, identity=1, tp='P', cs='', cg=None, deletion=0):
    size = end - start
    query = size - deletion
    tags = ['tp:A:' + tp, 'cg:Z:' + (cg or f'{size}M')]
    if cs:
        tags.append('cs:Z:' + cs)
    fields = [name, clip_l + query + clip_r, clip_l, clip_l + query, strand, target, length,
              start, end, int(identity * size), size, mq, *tags]
    return '\t'.join(map(str, fields)) + '\n'


def clips(side='L', oid='g', offsets=(490, 495, 500, 505, 510)):
    for i, trim in enumerate(offsets):
        start, end = (0, 6000 - trim) if side == 'L' else (trim, 6000)
        strand = '-' if i % 2 else '+'
        arg = 'clip_r' if (side == 'L') == (strand == '+') else 'clip_l'
        yield hit(f'q{i}', f'flank:{oid}:{side}', start=start, end=end, strand=strand, **{arg: 500})


def splice_report(pid='p'):
    return assay.run_lgz_reads_assay(Path('.'), splice_probes=[dict(probe_id=pid, sequence=dna(6000),
        left_seam=2000, right_seam=4000)], _paf_stream=(hit(i, f'splice:{pid}') for i in range(3)))


class ReadsTests(unittest.TestCase):
    def test_flanks_oriented_clips_and_span_veto(self):
        row = dict(object_id='g', L=dna(6000), R=dna(6000, 7))
        lines = [*clips(), *clips('R'), hit('ok', 'flank:g:L'), hit('s1', 'flank:g:R'), hit('s2', 'flank:g:R')]
        out = assay.run_lgz_reads_assay(Path('.'), gap_flanks=[row], _paf_stream=iter(lines))
        self.assertEqual(out['schema'], 'lgz_reads_assay_v1')
        t = out['flank_trims']['g']
        self.assertEqual((t['L'], t['R']), (500, 0))
        self.assertEqual(t['evidence']['R']['spanning_reads'], 2)
        self.assertEqual(t['evidence']['L']['clip_reads'], 5)

    def test_no_overtrim_or_duplicate_molecules(self):
        for offsets in ([100]*5, [5001]*5, [500]*4, [200]*5 + [800]*5):
            lines = list(clips(offsets=offsets))
            lines += [hit('end', 'flank:g:L', end=5500), hit('s', 'flank:g:L', end=5500, clip_r=500, tp='S')]
            out = assay.run_lgz_reads_assay(Path('.'), gap_flanks=[dict(object_id='g', L=dna(6000))],
                                             _paf_stream=lines * 2)
            self.assertEqual(out['flank_trims']['g']['L'], 0)

    def test_corrupt_alignment_must_not_erase_counterevidence(self):
        lines = [*clips(), hit('spanning', 'flank:g:L', cg='5000M')]
        out = assay.run_lgz_reads_assay(Path('.'), gap_flanks=[dict(object_id='g', L=dna(6000))],
                                        _paf_stream=lines)
        self.assertEqual(out['flank_trims']['g']['L'], 0)
        self.assertEqual(out['flank_trims']['g']['evidence']['L']['reason'], 'invalid_alignment')

    def test_high_copy_flag_and_homologous_opposite_flank(self):
        for extra in (dict(high_copy=True), dict(R=assay.reverse_complement(dna(6000)))):
            out = assay.run_lgz_reads_assay(Path('.'), gap_flanks=[dict(object_id='g', L=dna(6000), **extra)],
                                            _paf_stream=clips())
            self.assertEqual(out['flank_trims']['g']['L'], 0)

    def test_both_seams_primary_identity_and_local_cigar(self):
        probe = dict(probe_id='p', sequence=dna(6000), left_seam=2000, right_seam=4000)
        lines = [hit(i, 'splice:p', identity=.92) for i in range(2)]
        lines += [lines[0], hit('left', 'splice:p', end=3500), hit('short', 'splice:p', end=5499),
                  hit('weak', 'splice:p', identity=.919), hit('s', 'splice:p', tp='S'),
                  hit('amb', 'splice:p', mq=0), hit('split', 'splice:p', cg='3900M200D1900M',
                                                     deletion=200, identity=.96), 'bad\n']
        def support():
            return assay.run_lgz_reads_assay(Path('.'), splice_probes=[probe], _paf_stream=lines)['splice_support']['p']
        result = support()
        self.assertFalse(result['supported'])
        self.assertEqual((result['left_span'], result['right_span']), (5, 2))
        lines.append(hit('right', 'splice:p', start=2500))
        self.assertTrue(support()['supported'])
        self.assertEqual(support()['min_span'], 3)

    def test_single_seam_overlap_conflict_voting(self):
        seq = dna(6000)
        probe = dict(probe_id='p', sequence=seq, left_seam=3000, right_seam=3000, conflict_pos=3000)
        lines = [hit(i, 'splice:p', cs=':6000') for i in range(2)]
        alt = 'A' if seq[3000] != 'A' else 'G'
        lines.append(hit('rev', 'splice:p', strand='-', cs=f':3000*{seq[3000]}{alt}:2999', identity=.9999))
        out = assay.run_lgz_reads_assay(Path('.'), splice_probes=[probe], _paf_stream=lines)
        self.assertEqual(out['splice_support']['p']['conflict_base_votes'], {seq[3000]: 2, alt: 1})

    def test_internal_not_outer_telomere_and_independent_tip_veto(self):
        row = dict(object_id='g', L=dna(6000), terminal=True)
        probe = dict(probe_id='tip', object_id='g', side='L', sequence=dna(5000) + 'TTAGGG'*500, seam=2500)
        lines = [*clips(), *(hit(i, 'terminal:tip', 8000, 1000, 4000, identity=.92) for i in range(3))]
        for expected in (500, 0):
            out = assay.run_lgz_reads_assay(Path('.'), gap_flanks=[row], terminal_probes=[probe], _paf_stream=lines)
            tip = out['terminal_support']['tip']
            self.assertTrue(tip['supported'])
            self.assertEqual((tip['seam_span'], tip['tip_trim_bp'], out['flank_trims']['g']['L']), (3, expected, expected))
            lines.append(hit('against', 'flank:g:L'))

    def test_repeat_and_saturation_veto(self):
        for seq, cap in [('ACGT'*1500, 100), (dna(3000)*2, 100), (dna(6000), 4)]:
            with patch.object(assay, 'MAX_HITS', cap):
                out = assay.run_lgz_reads_assay(Path('.'), gap_flanks=[dict(object_id='g', L=seq)],
                    splice_probes=[dict(probe_id='p', sequence=seq, left_seam=2000, right_seam=4000)],
                    _paf_stream=[*clips(), *(hit(i, 'splice:p') for i in range(5))])
            self.assertFalse(out['splice_support']['p']['supported'])
            self.assertEqual(out['flank_trims']['g']['L'], 0)
        # Short/secondary/low-identity MITE fragments must not falsely trip hit_saturation.
        seq = dna(6000)
        junk = [hit(f'j{i}', 'splice:p', start=100, end=500) for i in range(10)] + [
            hit(f's{i}', 'splice:p', tp='S') for i in range(10)]
        with patch.object(assay, 'MAX_HITS', 5):
            out = assay.run_lgz_reads_assay(
                Path('.'), splice_probes=[dict(probe_id='p', sequence=seq, left_seam=2000, right_seam=4000)],
                _paf_stream=[*junk, *(hit(i, 'splice:p') for i in range(4))])
        self.assertTrue(out['splice_support']['p']['supported'])
        self.assertEqual(out['splice_support']['p']['min_span'], 4)

    def test_reads_free_consensus(self):
        def row(target, trim, **kw):
            return dict(target=target, qlen=6000, qend=6000-trim, qstart=trim, identity=.98, block_length=3000, **kw)
        def consensus(*rows):
            return assay.multi_donor_softclip_consensus({'L': rows, 'R': rows}, {'a': '1', 'b': '1', 'c': '2'})
        self.assertEqual(consensus(row('a', 500), row('c', 540)), {'L': 520, 'R': 520})
        for other in (row('b', 500), row('c', 541), row('c', 100), row('c', 510, repeat=True),
                      row('c', 500, paired=2999), row('c', 500, rival=True)):
            self.assertEqual(consensus(row('a', 500), other), {'L': 0, 'R': 0})

    def test_unique_shoulder_tolerates_minor_local_repeat_and_terminal_trim_reaches_12kb(self):
        # 12/15 (80%) unique non-repetitive 1.5 kb shoulder passes (>=75%), matching 02_ZS11 C06 R_inner.
        base = dna(10000, 41)
        shoulder = base[1000:2500]
        # Duplicate 250 bp inside the window so 3/15 spaced 31-mers are non-unique (12/15 = 80%).
        seq_80 = base[:6000] + shoulder[100:350] + base[6250:]
        self.assertTrue(assay._unique(seq_80, shoulder))
        # Duplicating 600 bp drops uniqueness below 75% and is rejected.
        seq_50 = base[:6000] + shoulder[100:700] + base[6600:]
        self.assertFalse(assay._unique(seq_50, shoulder))

        # Terminal flanks support up to 15 kb window and 12 kb verified tip trim (e.g. 9,988 bp),
        # while internal gap flanks stay capped at 10 kb window / 5 kb trim.
        tip_seq = dna(15000, 53)
        long_clips = [hit(f'q{i}', 'flank:t:L', length=15000, start=0, end=5012, clip_r=500) for i in range(5)]
        out_term = assay.run_lgz_reads_assay(
            Path('.'), gap_flanks=[dict(object_id='t', L=tip_seq, terminal=True)], _paf_stream=long_clips)
        self.assertEqual(out_term['flank_trims']['t']['L'], 9988)
        out_gap = assay.run_lgz_reads_assay(
            Path('.'), gap_flanks=[dict(object_id='t', L=tip_seq, terminal=False)], _paf_stream=[
                hit(f'q{i}', 'flank:t:L', length=10000, start=0, end=4000, clip_r=500) for i in range(5)])
        self.assertEqual(out_gap['flank_trims']['t']['L'], 0)

    def test_long_repetitive_terminal_tip_is_not_disabled_before_alignment(self):
        # A 9,988 bp repetitive/telomeric false tip on a 12,988 bp terminal flank leaves
        # a 3,000 bp unique retained shoulder; _panel must not kill it as repetitive_or_short_flank.
        rep_tip = ('TTTAGGG' * 1427)[:9988]
        shoulder = dna(3000, 61)
        for side, seq, start, end, clip_kw in (
            ('L', shoulder + rep_tip, 0, 3000, dict(clip_r=500)),
            ('R', rep_tip + shoulder, 9988, 12988, dict(clip_l=500)),
        ):
            lines = [hit(f'q{i}', f'flank:t:{side}', length=len(seq), start=start, end=end, **clip_kw)
                     for i in range(5)]
            out = assay.run_lgz_reads_assay(
                Path('.'), gap_flanks=[dict(object_id='t', terminal=True, **{side: seq})], _paf_stream=lines)
            self.assertEqual(out['flank_trims']['t'][side], 9988)
            self.assertEqual(out['flank_trims']['t']['evidence'][side]['reason'], 'supported')
        # A repetitive shoulder directly behind the cut is still rejected, as is a pure-repeat flank.
        bad_shoulder = dna(1500, 62) + 'G' * 1500 + rep_tip
        out_bad = assay.run_lgz_reads_assay(
            Path('.'), gap_flanks=[dict(object_id='t', terminal=True, L=bad_shoulder)],
            _paf_stream=[hit(f'q{i}', 'flank:t:L', length=len(bad_shoulder), start=0, end=3000, clip_r=500)
                         for i in range(5)])
        self.assertEqual(out_bad['flank_trims']['t']['L'], 0)
        self.assertEqual(out_bad['flank_trims']['t']['evidence']['L']['reason'], 'repetitive_flank')
        out_pure = assay.run_lgz_reads_assay(
            Path('.'), gap_flanks=[dict(object_id='t', terminal=True, L='ACGT' * 3247)], _paf_stream=[])
        self.assertEqual(out_pure['flank_trims']['t']['evidence']['L']['reason'], 'repetitive_or_short_flank')


class StreamTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.config = self.root / '.runtime/refinement/config.json'
        self.config.parent.mkdir(parents=True)

    def configure(self, groups):
        self.config.write_text(json.dumps({'groups': groups}))
        for paths in groups.values():
            for name in paths:
                (self.root / name).write_bytes(b'>synthetic\nACGT\n')

    def test_absent_or_invalid_workspace(self):
        self.assertFalse(assay.has_raw_reads(self.root))
        self.config.write_text('not JSON')
        self.assertEqual(assay.discover_workspace_reads(self.root), [])
        self.config.write_text('{"groups":{"hifi":["missing"]}}')
        with patch.object(subprocess, 'Popen') as popen:
            out = assay.run_lgz_reads_assay(self.root, terminal_probes=[dict(probe_id='p', sequence=dna(6000), seam=3000)])
            popen.assert_not_called()
        self.assertFalse(out['reads_present'])
        self.assertEqual(out['terminal_support']['p']['reason'], 'no_reads')

    @staticmethod
    def process(stdout, code=0):
        proc = MagicMock(stdout=stdout, returncode=code)
        proc.__enter__.return_value = proc
        proc.poll.return_value = proc.wait.return_value = code
        return proc

    def test_one_panel_once_per_library_raw_and_compressed(self):
        self.configure({'hifi': ['a.fa.gz', 'a.fa.gz'], 'ont': ['b.fa']})
        self.assertTrue(assay.has_raw_reads(self.root))
        panels = []
        def launch(cmd, **kw):
            if cmd[0] == 'gzip':
                return self.process(io.BytesIO(b'fake'))
            panel = Path(cmd[-2])
            panels.append(panel)
            self.assertEqual(cmd[3:7], ['-n', '5', '-m', '300'])
            self.assertEqual(cmd[cmd.index('-K') + 1], '100M')
            self.assertIn('--secondary=no', cmd)
            self.assertIn('-c', cmd)
            self.assertEqual(cmd[-1], '-')
            self.assertEqual(panel.read_text().count('>'), 4)
            self.assertLess(panel.stat().st_size, 53_000)
            lines = [hit(i, 'splice:p:' + side, 20000, 8500, 11500) for side in 'LR' for i in range(3)]
            return self.process(io.StringIO(''.join(lines)))
        with patch.object(assay.shutil, 'which', return_value=None), patch.object(
                subprocess, 'Popen', side_effect=launch) as popen:
            out = assay.run_lgz_reads_assay(self.root, work_dir=self.root, gap_flanks=[dict(object_id='g', L=dna(6000))],
                splice_probes=[dict(probe_id='p', sequence=dna(60000), left_seam=10000, right_seam=50000)],
                terminal_probes=[dict(probe_id='t', sequence=dna(6000), seam=3000)])
        cmds = [call.args[0] for call in popen.call_args_list]
        self.assertEqual([c[:2] for c in cmds], [['gzip', '-dc'], ['minimap2', '-x'], ['minimap2', '-x']])
        self.assertEqual([cmds[1][2], cmds[2][2]], ['map-hifi', 'map-ont'])
        self.assertEqual(panels[0], panels[1])
        self.assertFalse(panels[0].exists())
        self.assertEqual(out['splice_support']['p']['min_span'], 3)

    def test_ont_fallback_requires_unresolved_probe_or_complete_flank_miss(self):
        self.configure({'hifi': ['a.fa'], 'ont': ['b.fa']})
        for flank, splice, terminal, expected in ((1, 3, 3, 1), (0, 3, 3, 2), (1, 2, 3, 2), (1, 3, 2, 2)):
            with self.subTest(flank=flank, splice=splice, terminal=terminal):
                def batch(libs, fasta, active, *args):
                    if libs[0]['preset'] == 'map-hifi':
                        for name, n in [('flank:g:L', flank), ('splice:p', splice), ('terminal:t', terminal)]:
                            assay._consume((hit(i, name) for i in range(n)), active)
                with patch.object(assay, '_run_library_batch', side_effect=batch) as stream:
                    assay.run_lgz_reads_assay(self.root, gap_flanks=[dict(object_id='g', L=dna(6000), R=dna(6000, 7))],
                        splice_probes=[dict(probe_id='p', sequence=dna(6000, 9), left_seam=2000, right_seam=4000)],
                        terminal_probes=[dict(probe_id='t', sequence=dna(6000, 11), seam=3000)])
                self.assertEqual(stream.call_count, expected)

    @unittest.skipUnless(shutil.which('minimap2'), 'synthetic minimap2 test')
    def test_real_mapper_preserves_minimum_anchors(self):
        self.configure({'hifi': ['a.fa']})
        seq = dna(6000, 19)
        (self.root / 'a.fa').write_text(''.join(f'>r{i}\n{seq[1500:4500]}\n' for i in range(3)))
        result = assay.run_lgz_reads_assay(self.root, work_dir=self.root,
            splice_probes=[dict(probe_id='p', sequence=seq, left_seam=3000, right_seam=3000)])
        self.assertEqual(result['splice_support']['p']['min_span'], 3)

    def test_panel_overflow_fails_before_reading(self):
        self.configure({'ont': ['a.fa']})
        with patch.object(assay, 'MAX_PANEL_BP', 5999), patch.object(subprocess, 'Popen') as popen:
            with self.assertRaisesRegex(ValueError, 'panel exceeds'):
                assay.run_lgz_reads_assay(self.root, gap_flanks=[dict(object_id='g', L=dna(6000))])
            popen.assert_not_called()

    def test_failed_decoder_or_mapper_never_yields_partial_proof(self):
        self.configure({'hifi': ['a.fa.gz']})
        for decoder, mapper in ((2, 0), (0, 1)):
            pipes = [self.process(io.BytesIO(), decoder), self.process(io.StringIO(''.join(
                hit(i, 'terminal:t') for i in range(3))), mapper)]
            with patch.object(assay.shutil, 'which', return_value='pigz'), patch.object(
                    subprocess, 'Popen', side_effect=pipes), self.assertRaises(subprocess.CalledProcessError):
                assay.run_lgz_reads_assay(self.root, work_dir=self.root,
                    terminal_probes=[dict(probe_id='t', sequence=dna(6000), seam=3000)])
            self.assertFalse(list(self.root.glob('lgz-reads-*')))


class JunctionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # PAF geometry only: approximate outer boundaries; audited junctions,
        # chromosome pairs and C06 reference arm coordinates.
        axes = {name: 60_000_000 for name in ('C06', 'NC_141021.1', 'NC_141035.1')}
        lengths = {('ds', 'ctg004470'): 3236590, ('ds', 'ctg001460'): 14000000}
        lines = [paf('ctg004470', 3236590, 0, 976473, '-', 'C06', 54998165, 55976392, tl=60000000),
                 paf('ctg004470', 3236590, 709128, 3236590, '-', 'C06', 52471395, 54998857, tl=60000000),
                 paf('ctg001460', 14000000, 0, 13198488, '-', 'NC_141021.1', 0, 13198488, tl=60000000),
                 paf('ctg001460', 14000000, 13164551, 14000000, '-', 'NC_141035.1', 0, 835449, tl=60000000)]
        with tempfile.TemporaryDirectory() as d:
            path = write_paf(Path(d) / 'tiny.paf', lines)
            cls.loc = rl.build_reference_locality({'ds': path}, lengths, axes)
        cls.v2 = policy.LocusAssignmentPolicy(policy.snapshot([], lengths, sorted(axes)), lambda: cls.loc)

    def test_02_c06_requires_two_flanks_or_both_seams(self):
        row = dict(candidate_id='3b599c82', chr='C06', source_dataset='ds', source_contig='ctg004470',
                   used_source_start=718526, used_source_end=968329)
        self.assertIsNone(self.v2.check(row, 'addition', preliminary=True))
        self.assertEqual(self.v2.check(row, 'addition'), 'same_axis_overlap_without_proof')
        self.assertEqual(row['assignment_decision']['locality']['status'], 'needs_proof')
        for kind in ('two_discriminating_target_flanks_v1', 'two_discriminating_target_flanks_v2'):
            self.assertIsNone(self.v2.check(row, 'addition', proof=policy.AnchorProof('C06', kind, ('l', 'r'))))
        report = splice_report('3b599c82')
        proof = policy.reads_splice_proof(report, probe_id='3b599c82', target_chr='C06')
        self.assertIsNone(self.v2.check(row, 'addition', proof=proof))
        self.assertEqual(row['assignment_decision']['reason'], 'reads_splice_proof')
        self.assertTrue(self.v2.check(dict(row, candidate_id='other'), 'addition', proof=proof))
        self.assertTrue(self.v2.check(row, 'guide', proof=proof))
        self.assertTrue(self.v2.check(row, 'terminal_addition', proof=proof))
        self.assertTrue(self.v2.check(row, 'addition', proof={'supported': True}))
        report['splice_support']['3b599c82']['right_span'] = 2
        self.assertIsNone(policy.reads_splice_proof(report, probe_id='3b599c82', target_chr='C06'))

    def test_06_cross_chromosome_hard_veto_even_with_proof(self):
        target = 'NC_141021.1'
        row = dict(candidate_id='bd9eb802', chr=target, source_dataset='ds', source_contig='ctg001460',
                   source_start=13164565, source_end=13190602)
        self.assertEqual(self.loc.profiles['ds', 'ctg001460']['junctions'], [[13164551, 13198488]])
        proof = policy.reads_splice_proof(splice_report('bd9eb802'), probe_id='bd9eb802', target_chr=target)
        for p in (None, proof, policy.AnchorProof(target, 'two_discriminating_target_flanks_v1', ('a', 'b'))):
            self.assertEqual(self.v2.check(row, 'addition', proof=p), 'donor_crosses_suspected_junction')

    def test_no_flip_jump_or_touching_foreign_arm_exception(self):
        for case in ('flip', 'jump', 'foreign', 'hole'):
            loc = rl.ReferenceLocality.from_bytes(self.loc.payload)
            c = loc.profiles['ds', 'ctg004470']
            if case == 'flip':
                c['arms'][0]['strand'] = '+'
            elif case == 'jump':
                c['arms'][0].update(r_lo=0, r_hi=2527462)
            elif case == 'foreign':
                c['others'].append(dict(target='A01', q_lo=976473, q_hi=1000000))
            else:
                c['loci'][0]['intervals'] = [[709128, 800000], [900000, 3236590]]
            decision = loc.authorize_donor_interval('ds', 'ctg004470', 718525, 968329, 'C06', 'addition')
            self.assertEqual(decision.status, 'rejected', case)
