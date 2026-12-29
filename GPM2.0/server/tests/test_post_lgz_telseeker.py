"""A standalone experiment, not a Q3/Final Path publication mechanism."""
import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from server.tools import post_lgz_telseeker as telo
from server.tools.workspace_layout import initialize_workspace


class StandaloneTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base/'5_Dm_nT2T'
        layout = initialize_workspace(self.root, job_outputs=True)
        self.status = layout.path('grt/evidence/step3/terminal_status.tsv')
        self.status.parent.mkdir(parents=True)
        rules = layout.path('metadata/grt_telomere_rules.tsv')
        rules.parent.mkdir(parents=True, exist_ok=True)
        rules.write_text('rule_id\tmotif\tchromosome_min_repeat\tdonor_min_repeat\tmin_telomere_bp\tsource\n'
                         'plant\tTTTAGGG\t5\t5\t500\tofficial\nplant-rc\tCCCTAAA\t5\t5\t500\tofficial\n')
        self.genome = layout.path('05_final/5_Dm_nT2T.lgz.fa')
        self.genome.parent.mkdir(parents=True, exist_ok=True)
        self.genome.write_text('>chr\n'+'CCCTAAA'*5+'A'*3000+'\n')
        self.out, self.cache = self.base/'eval', self.base/'refine-scratch'
        self.groups = {'hifi': [], 'ont': []}
        self.rows = [dict(chr='chr', terminal='5prime', final_status='already_present', matched_rule_ids_json='["plant-rc"]'),
                     dict(chr='chr', terminal='3prime', final_status='unresolved', matched_rule_ids_json='[]')]
        self.write_rows()

    def write_rows(self):
        with self.status.open('w', newline='') as f:
            w = csv.DictWriter(f, self.rows[0].keys(), delimiter='\t')
            w.writeheader(); w.writerows(self.rows)

    def test_skips_before_preparing_reads(self):
        for zero_hits in (False, True):
            with self.subTest(zero_hits=zero_hits), patch.object(telo, 'prepare_native_reads', side_effect=AssertionError):
                tract = '' if zero_hits else 'TTTAGGG' * 5
                self.genome.write_text('>chr\n' + tract + 'A' * 3000 + tract + '\n')
                for row in self.rows:
                    row.update(final_status='unresolved' if zero_hits else 'already_present',
                               matched_rule_ids_json='[]' if zero_hits else '["plant"]')
                self.write_rows()
                out = self.out / str(zero_hits)
                result = telo.evaluate_locked(self.root, out, self.cache, self.groups)
                self.assertEqual(result['status'], 'no_canonical_hits' if zero_hits else 'no_unresolved_ends')
                self.assertEqual(result['target_ends'], ['chr.L', 'chr.R'] if zero_hits else [])
                self.assertTrue((out/'summary.tsv').is_file()); self.assertFalse(self.cache.exists())

    def test_q3_after_requires_actual_genome_and_uses_exact_terminal_rule(self):
        prepared = {'prepared': {'hifi':['/raw.fq']}, 'conversions': {'hifi':{'fasta':'/cache/reads.fa'}}}
        def native(cmd, **kw):
            self.assertEqual(cmd[cmd.index('--motif')+1], 'TTTAGGG')
            self.assertEqual((self.out/'target_ends.txt').read_text(), 'chr.R\n')
            for option in ('--prepared-hifi-manifest', '--prepared-hifi-fasta', '--kmer-mode'):
                self.assertIn(option, cmd)
            self.assertNotIn('--prepared-hifi-parts', cmd)
            self.assertEqual(cmd[cmd.index('--kmer-mode')+1], 'auto')
            self.assertEqual(cmd[cmd.index('--MaximumExtensionLength')+1], '1000000')
            self.assertEqual(cmd[cmd.index('--MaximumExtensionRound')+1], '20')
            part3=self.out/'native/part3.integration.results'; part3.mkdir(parents=True)
            (part3/'check_part2_jobs.csv').write_text('Chr_end,Extended\nchr.R,yes\n')
            with self.assertRaisesRegex(ValueError, 'Missing extended genome'):
                telo.native_output(self.out/'native', ['chr.R'])
            (part3/'final.genome.fa').write_text(self.genome.read_text()+'tttaggg'*5+'\n')
        with patch.object(telo, 'prepare_native_reads', return_value=prepared) as prep, \
                patch.object(telo, 'prepare_read_subtraction_for_conversions', return_value={}), \
                patch.object(telo.subprocess, 'run', native):
            result = telo.evaluate_locked(self.root, self.out, self.cache, self.groups, threads=16)
        self.assertTrue(prep.call_args.kwargs['shared_degap'])
        self.assertFalse(prep.call_args.kwargs.get('include_degap_parts', False))
        self.assertEqual(result['motif_counts'], {'TTTAGGG':1})
        self.assertEqual((result['before_present'],result['after_present'],result['gain']), (1,2,1))
        self.assertEqual(result['ends']['chr.R']['after']['max_telomere_bp'], 35)
        self.assertEqual(json.loads((self.out/'summary.json').read_text()),result)

    def test_bad_census_and_missing_output_fail_closed(self):
        for bad in (self.rows[:1], self.rows*2, [dict(self.rows[0], matched_rule_ids_json='["unknown"]'), self.rows[1]]):
            with self.assertRaises(ValueError):
                telo.plan(bad, telo.q3.load_locked_telomere_rules(self.root))
        with self.assertRaisesRegex(ValueError, 'integration is missing'):
            telo.native_output(self.out, ['chr.R'])

    def test_project_policy_wrapper_and_thread_budget(self):
        self.out.mkdir()
        real = self.base/'minimap2'; real.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n'); real.chmod(0o700)
        (self.root/'.runtime/metadata/prepare_options.tsv').write_text('key\tvalue\nminimap_filter_scope\tproject\nminimap_filter\t0.01\n')
        with patch.dict(os.environ, PATH=str(self.base)+os.pathsep+os.environ['PATH']):
            cmd,env,recipe=telo.invocation(self.root,self.out,self.genome,'TTTAGGG',{'conversions':{}},2,17,6,1)
        self.assertEqual((recipe['workers'],recipe['threads_per_worker']),(2,8))
        self.assertEqual(env['OMP_NUM_THREADS'],'8')
        for key in ('OPENBLAS_NUM_THREADS','MKL_NUM_THREADS','NUMEXPR_NUM_THREADS'):
            self.assertEqual(env[key],'1')
        self.assertEqual(subprocess.check_output(['minimap2','-t','8'],env=env,text=True).splitlines(),['-f','0.01','-t','8'])
        self.assertIn('--remove',cmd)

    def test_bundled_python_is_byte_identical_to_checkout(self):
        server = Path(__file__).resolve().parents[1]
        source = server.parents[1]/'DEGAP2.0/bin'
        if not (source/'DEGAP.py').is_file():
            self.skipTest('source submodule not present in standalone distribution')
        core = server/'tools/degap_core'
        def files(d):
            return {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in d.glob('*.py')}
        self.assertEqual(files(source), files(core/'bin'))
        manifest=json.loads((core/'SOURCE.json').read_text())['files']
        self.assertEqual(files(source), {k[4:]:v for k,v in manifest.items() if k.startswith('bin/') and k.endswith('.py')})

    def test_scan_ends_fai_valid_lf_crlf_and_malformed_fallback(self):
        rules = telo.q3.load_locked_telomere_rules(self.root)
        ends = {'chr1.L': ('chr1', '5prime'), 'chr1.R': ('chr1', '3prime')}
        seq = 'CCCTAAA' * 6 + 'A' * 120 + 'TTTAGGG' * 6
        linebases = 50
        chunks = [seq[i:i + linebases] for i in range(0, len(seq), linebases)]

        # 1. Valid multiline LF FASTA + exact .fai matches streaming identically
        fa_lf = self.base / 'lf.fa'
        header_lf = b'>chr1\n'
        fa_lf.write_bytes(header_lf + b'\n'.join(c.encode() for c in chunks) + b'\n')
        expected = telo.scan_ends(fa_lf, ends, rules)
        self.assertTrue(expected['chr1.L']['present'])
        self.assertTrue(expected['chr1.R']['present'])
        fai_lf = Path(str(fa_lf) + '.fai')
        fai_lf.write_text(f'chr1\t{len(seq)}\t{len(header_lf)}\t{linebases}\t{linebases + 1}\n')
        self.assertEqual(telo.scan_ends(fa_lf, ends, rules), expected)

        # 2. Valid multiline CRLF FASTA + exact .fai matches streaming identically
        fa_crlf = self.base / 'crlf.fa'
        header_crlf = b'>chr1\r\n'
        fa_crlf.write_bytes(header_crlf + b'\r\n'.join(c.encode() for c in chunks) + b'\r\n')
        fai_crlf = Path(str(fa_crlf) + '.fai')
        fai_crlf.write_text(f'chr1\t{len(seq)}\t{len(header_crlf)}\t{linebases}\t{linebases + 2}\n')
        self.assertEqual(telo.scan_ends(fa_crlf, ends, rules), expected)

        # 3. Malformed .fai with offset=999999 falls back cleanly to streaming (never silent zeros)
        fai_lf.write_text(f'chr1\t{len(seq)}\t999999\t{linebases}\t{linebases + 1}\n')
        self.assertEqual(telo.scan_ends(fa_lf, ends, rules), expected)

        # 4. Malformed .fai with linebases=0 falls back cleanly to streaming (never ZeroDivisionError)
        fai_lf.write_text(f'chr1\t{len(seq)}\t{len(header_lf)}\t0\t1\n')
        self.assertEqual(telo.scan_ends(fa_lf, ends, rules), expected)

        # 5. Stale in-bounds .fai with reordered equal-length chromosomes AND tied mtime_ns
        # falls back cleanly to streaming instead of assigning telomere to the wrong chromosome
        ends2 = {
            'chr1.L': ('chr1', '5prime'), 'chr1.R': ('chr1', '3prime'),
            'chr2.L': ('chr2', '5prime'), 'chr2.R': ('chr2', '3prime'),
        }
        seq1 = 'CCCTAAA' * 20  # 140 bp telomere tract
        seq2 = 'A' * 140       # 140 bp non-telomere
        rec1 = b'>chr1\n' + seq1[:70].encode() + b'\n' + seq1[70:].encode() + b'\n'
        rec2 = b'>chr2\n' + seq2[:70].encode() + b'\n' + seq2[70:].encode() + b'\n'
        fa_swap = self.base / 'swap.fa'
        fai_swap = Path(str(fa_swap) + '.fai')
        # Index built for [chr1, chr2] order
        fa_swap.write_bytes(rec1 + rec2)
        fai_swap.write_text(f'chr1\t140\t6\t70\t71\nchr2\t140\t{len(rec1) + 6}\t70\t71\n')
        # Rewrite FASTA in [chr2, chr1] order WITHOUT rebuilding .fai, and tie mtime_ns
        fa_swap.write_bytes(rec2 + rec1)
        st_fa = fa_swap.stat()
        os.utime(fai_swap, ns=(st_fa.st_atime_ns, st_fa.st_mtime_ns))
        got_indexed = telo.scan_ends(fa_swap, ends2, rules)
        fai_swap.unlink()
        got_stream = telo.scan_ends(fa_swap, ends2, rules)
        self.assertEqual(got_indexed, got_stream)
        self.assertEqual(got_indexed['chr1.L']['max_telomere_bp'], 140)
        self.assertEqual(got_indexed['chr2.L']['max_telomere_bp'], 0)
