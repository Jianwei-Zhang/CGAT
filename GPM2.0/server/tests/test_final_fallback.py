"""Public/strict split over the tiny frozen bridge. No native refinement engine."""
import csv
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from refinement_bundle_fixture import create
from test_unified_auto_patch_v2 import RULES, SUPPORT_MULTI, TRACT, _setup_minimal_report, _setup_tel_inputs
from job_final_catalog import OWNERS, publish_catalog
from lgz_core import highcopy_fallback as gap, telomere_fallback as tel
from lgz_core.common import read_fasta, sha256_ascii, sha256_file
from post_lgz_refinement import run, validate_completion
from post_lgz_telomere_refinement import validate_completion as validate_tel
from project_auto_patch import INDEX as PATCH
from project_delivery import INDEX
from project_delivery_publish import publish_current
from refinement_config import save_request
from refinement_commit import PublicationError
from refinement_reports import build_tool_report
from report_overview_data import build_overview_view_model
from run_all_runner import WorkspaceLock
from telomere_baseline import scan
from telomere_batch import run as run_tel
from telomere_catalog import current
from telomere_config import save
from workspace_layout import WorkspaceLayout


class PublicFallback(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = tmp / 'job'
        self.result, _, _ = create(self.root, with_source_evidence=True, job_outputs=True,
                                   project_delivery=True, sequence='GTTTAC')
        self.layout = WorkspaceLayout.detect(self.root)
        self.lock = WorkspaceLock(self.root, 'test')
        self.lock.acquire()
        self.addCleanup(self.lock.release)
        self.layout.path('metadata/prepare_options.tsv').write_text('key\tvalue\nthreads\t1\n')
        _setup_minimal_report(self.layout)
        self.q3 = self.layout.path('grt/q/q3.fa')
        self.strict = self.q3.read_bytes()
        self.sha = sha256_file(self.q3)
        self.seq = dict(read_fasta(self.q3))['chr2']
        self.fill = 'A' * 180
        self.tip = 'C'*150 + 'TTAGGG'*60
        self.enterContext(patch('lgz_core.stage_io.source_catalog', return_value={
            ('D', 'fill'): self.fill, ('D', 'tip'): self.tip}))
        # Inject only the sidecar reader boundary: the legacy frozen contract
        # predates both sidecars. Real checkpoint binding is covered separately.
        g = dict(object_id='g', chr='chr2', tier=gap.TIER, evidence_note=gap.NOTE,
                 rival_tier='high_copy_rival', trim_left=0, trim_right=0,
                 ref_delta=180, span_err=0, fill_length=180, fill_sha256=sha256_ascii(self.fill),
                 left_anchor_len=500, right_anchor_len=500, trimmed_sha256=sha256_ascii(''),
                 left_anchor_sha256=sha256_ascii(self.seq[1200:1700]),
                 right_anchor_sha256=sha256_ascii(self.seq[1837:2337]),
                 source_dataset='D', source_contig='fill', source_start=1, source_end=180, orientation='+')
        self.enterContext(patch.object(gap, 'load_sidecar', return_value=(
            dict(schema=gap.SCHEMA, candidates=[g]), '1'*64, self.sha)))
        self.tips = self.enterContext(patch.object(tel, 'load_telomere_sidecar', return_value=None))

    def with_tip(self):
        anchor = self.seq[-600:-100]
        t = dict(object_id='t', chr='chr2', terminal='3prime', fallback_tier=tel.INTERNAL,
                 displaced_bp=100, displaced_sha256=sha256_ascii(self.seq[-100:]),
                 q3_cut_after=len(self.seq)-100, inner_anchor_len=500, inner_anchor=anchor,
                 inner_anchor_sha256=sha256_ascii(anchor), source_dataset='D', source_contig='tip',
                 source_start=1, source_end=len(self.tip), orientation='+', used_length=len(self.tip),
                 used_sha256=sha256_ascii(self.tip))
        self.tips.return_value = dict(schema=tel.SCHEMA, candidates=[t], rules=RULES), '2'*64, self.sha

    def verify(self, key, strict, expected, family=None, bid=None):
        home = self.root/'05_final'
        with (home/'results.tsv').open() as stream:
            row = next(r for r in csv.DictReader(stream, delimiter='\t') if r['version'] == key)
        direct = home/row['fasta']
        self.assertEqual(row['sha256'], sha256_file(direct))
        self.assertEqual(json.loads(self.layout.path(f"{OWNERS}/{direct.name}.json").read_text())['next'], row['sha256'])
        self.assertEqual(dict(read_fasta(direct))['chr2'], expected)
        internal = home/'details'/strict/'assembly.fa'
        self.assertEqual(direct.samefile(internal), family is None)
        if family:
            self.assertTrue(direct.samefile(home/family/bid/(key+'.provisional.fa')))
        self.assertEqual(self.q3.read_bytes(), self.strict)
        self.assertEqual((home/'details/00_lgz/assembly.fa').read_bytes(), self.strict)

    def baseline(self):
        req = save_request(self.root, {'--gapfill-tools': [['none']]}, 'lgz')
        self.assertEqual(run(self.root, self.lock, req), 0)
        self.reads = _setup_tel_inputs(self.layout, self.root.parent)
        return self.completed('lgz')

    def completed(self, run_id):
        ok, reason = validate_completion(self.root, run_id)
        self.assertTrue(ok, reason)
        done = self.layout.path(f'.runtime/refinement/completions/{run_id}.json')
        return json.loads(done.read_text())['batch_id']

    def refine(self, extra=None):
        results = {'degap': self.result, **(extra or {})}
        req = save_request(self.root, {'--gapfill-tools': [[','.join(results)]], '--hifi': [[str(self.reads)]]}, 'gap')
        def native(*args, **kwargs):
            self.assertEqual(self.q3.read_bytes(), self.strict)
            self.assertNotEqual((self.root/'05_final/job.lgz.fa').read_bytes(), self.strict)
            batch = dict(schema='cgat.refinement-batch', schema_version=1, batch_id='b'*32, status='staged',
                         exit_code=0, tools={tool: dict(status='staged', run_id=result['run_id'],
                                                        report=build_tool_report(self.root, result))
                                            for tool, result in results.items()})
            return dict(batch=batch, staged_results=results, exit_code=0)
        with patch('post_lgz_refinement.execute_batch', side_effect=native):
            self.assertEqual(run(self.root, self.lock, req), 0)
        return self.completed('gap')

    def packages(self, keys):
        publish_current(self.root, self.lock)
        descriptors = []
        for mode in ('full', 'light', 'auto.patch'):
            path = self.root/f'07_delivery/job.{mode}.zip'
            if mode == 'auto.patch' and not path.exists():
                continue
            with zipfile.ZipFile(path) as archive:
                index = json.loads(archive.read(PATCH if mode == 'auto.patch' else 'job/'+INDEX))
            descriptors.append(index['descriptor'])
        self.assertTrue(all(d == descriptors[0] for d in descriptors))
        for key in keys:
            projection = descriptors[0]['public_fallbacks'][key]
            self.assertEqual(projection['sha256'], sha256_file(self.root/f'05_final/job.{key}.fa'))
        self.assertEqual(descriptors[0]['baseline']['assembly_sha256'], self.sha)

    def test_modified_public_or_ledger_cannot_pass_or_be_adopted(self):
        bid = self.baseline()
        ledger = self.layout.path(f'05_final/highcopy_fallback/{bid}/resolution.json')
        saved = ledger.read_bytes()
        ledger.write_text('{}')
        self.assertFalse(validate_completion(self.root, 'lgz')[0])
        ledger.write_bytes(saved)
        self.completed('lgz')
        public = self.layout.path('05_final/job.lgz.fa')
        public.unlink()
        public.write_text('>unowned\nACGT\n')
        self.assertFalse(validate_completion(self.root, 'lgz')[0])
        with self.assertRaisesRegex(PublicationError, 'unowned or modified'):
            publish_catalog(self.root, self.lock, 'next', {})
        self.assertEqual(public.read_text(), '>unowned\nACGT\n')

    def test_all_superseded_uses_strict_inode(self):
        self.baseline()
        with patch('refinement_bundle_fixture.materialize_patches', return_value=[]):
            unchanged, _, _ = create(self.root, with_source_evidence=True, reuse_workspace=True,
                                     tool='quartet', sequence='GTTTAC')
        bid = self.refine({'quartet': unchanged})
        self.verify('quartet', '03_quartet', self.seq[:1700]+self.fill+self.seq[1837:], 'highcopy_fallback', bid)
        doc = json.loads(self.layout.path(f'05_final/highcopy_fallback/{bid}/resolution.json').read_text())
        self.assertEqual(doc['versions']['degap']['ledger'][0]['outcome'], gap.SUPERSEDED)
        self.verify('degap', '01_degap', self.seq[:1700]+'GTTTAC'+self.seq[1837:])

    def test_combined_upgrade_delivery_and_tel_transaction(self):
        self.with_tip()
        bid = self.baseline()
        combined = self.seq[:1700]+self.fill+self.seq[1837:-100]+self.tip
        for family in ('highcopy_fallback', 'telomere_fallback'):
            self.verify('lgz', '00_lgz', combined, family, bid)
        vm = build_overview_view_model(self.root, verify_content=True)
        final, = vm['final_versions']
        self.assertTrue(final['fasta'].endswith('job.lgz.fa'))
        track = next(c for c in final['tracks'] if c['chr'] == 'chr2')
        self.assertEqual(track['length'], len(combined))
        self.assertFalse(any(p['kind'] == 'gap' for p in track['parts']))
        self.assertIn('Accepted fallbacks: 1 gap, 1 terminal', self.layout.path('06_report/report.html').read_text())
        self.packages(['lgz'])
        bid = self.refine()
        refined = self.seq[:1700]+'GTTTAC'+self.seq[1837:-100]+self.tip
        self.verify('lgz', '00_lgz', combined, 'highcopy_fallback', bid)
        self.verify('degap', '01_degap', refined, 'telomere_fallback', bid)
        self.packages(['lgz', 'degap'])
        for i, parent in enumerate(('lgz', 'lgz', 'gap:degap', 'gap:degap')):
            run_id = f'tel-{i}'
            req = save(self.root, {'--telomere-tools': [['teloclip']], '--baseline': [[parent]]}, run_id,
                       {'hifi': [str(self.reads)], 'ont': []}, standalone=i != 0)
            def census(layout, q3, genome):
                before = scan(genome, RULES)
                return RULES, dict(motif='TTAGGG', counts={'TTAGGG': 1}, targets=['chr2.R'], q3=scan(q3, RULES),
                                   before=before, discordant=[], q3_status=dict.fromkeys(before, 'unresolved'), skip=None)
            def native(tool, layout, job, genome, *args):
                self.assertIn('details', genome.path.parts)
                if i == 3:
                    candidate = job/'proposal.fa'
                    candidate.write_bytes(genome.path.read_bytes().rstrip()+TRACT+b'\n')
                    return candidate, 'completed', {'chr2.R': dict(net=len(TRACT), **SUPPORT_MULTI)}, {}
                return genome.path, 'no_candidates', {}, {}
            read, write = os.pipe()
            os.write(write, b'P')
            os.close(write)
            with (os.fdopen(read, 'rb'), patch.object(self.lock, 'refinement_fd', read if i == 0 else None, create=True),
                  patch('telomere_batch.census', side_effect=census), patch('telomere_batch.execute', side_effect=native),
                  patch('telomere_batch._can_reuse_published_batch', return_value=False)):
                self.assertEqual(run_tel(self.layout, self.lock, req, 1, integrated=i == 0), 0)
                if i == 0:
                    self.assertEqual(os.read(read, 1), b'')
            key = 'tel-'+parent.split(':')[-1]+'-teloclip'
            tx = current(self.layout)['batch']
            if i == 3:
                self.verify(key, 'telomere/'+key, self.seq[:1700]+'GTTTAC'+self.seq[1837:]+TRACT.decode())
                doc = json.loads(self.layout.path(f'05_final/telomere_fallback/{tx}/resolution.json').read_text())
                self.assertEqual(doc['versions'][key]['ledger'][0]['outcome'], tel.SUPERSEDED)
                self.packages(['lgz', 'degap'])
            else:
                self.verify(key, 'telomere/'+key, combined if i < 2 else refined, 'telomere_fallback', tx)
                page = self.layout.path('06_report/report.html').read_text()
                payload = json.loads(page.split('id="auto-tel-data">')[1].split('</script>')[0])
                end = payload['ends']['chr2.R']['by_tool']['teloclip']
                self.assertEqual((end['bucket'], end['final_present']), ('fallback', True))
                self.assertEqual(payload['tools'][0]['fallback_count'], 1)
                self.packages(['lgz', 'degap', key])
            # Reproject gap rows after Tel without rewriting Tel's ownership.
            batch = json.loads(self.layout.path(f'.runtime/refinement/batches/{bid}.json').read_text())
            publish_catalog(self.root, self.lock, 'gap', batch['tools'])
            self.completed('gap')
            ok, reason = validate_tel(self.root, run_id)
            self.assertTrue(ok, reason)
        counts = build_overview_view_model(self.root)['telomere_fallback_summary']
        self.assertEqual((counts[tel.ACCEPTED], counts[tel.SUPERSEDED]), (0, 1))
