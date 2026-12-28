"""Proof and geometry for the two adaptive Final Path cards."""
from pathlib import Path
from tempfile import TemporaryDirectory
import copy
import json
import unittest
from unittest.mock import patch

from report_final_story import project_path, supplied_version, final_versions
from report_q0_tracks import SELECTION, SELECTION_SCHEMA, project_final_bands
from run_orchestration import sha256_file
from render_final_story import final_card
from refinement_commit import inventory
from workspace_layout import initialize_workspace
import test_refinement_path as path_fixture
from test_refinement_path import source, build, rp


class FinalStoryTests(unittest.TestCase):
    def setUp(self):
        f=path_fixture.RefinementPathTests('test_zero_edits_preserves_sequence_but_is_not_success_receipt'); f.setUp();self.f=f
        self.edited=build(f.base,f.catalog,[f.edit(replacement=source('degap','joint',1,3,'-'))]);self.direct=build(f.base,f.catalog,[f.edit(end=10)])
        self.temp=TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.layout=initialize_workspace(Path(self.temp.name)/'moved')

    def publication(self,final):
        layout=self.layout;folder=layout.path('05_final/01_degap');folder.mkdir(parents=True,exist_ok=True)
        (folder/'assembly.fa').write_bytes(b'>chr1\n'+b''.join(z for p in final['chromosomes'][0]['segments'] for z in rp.segment_blocks(p,self.f.catalog))+b'\n');(folder/'final_path.json').write_text(json.dumps(final))
        (folder/'sources.tsv').write_text('dataset\tcontig\tlength\nold\tright\t6\nold\tleft\t4\ndegap\tjoint\t3\n');return inventory(folder)['files']

    def selection(self, construction, hashes=None):
        path = self.layout.path(SELECTION)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(schema=SELECTION_SCHEMA, construction=construction, artifact_hashes=hashes)))
        return sha256_file(path)

    def test_final_projection_arms_cigar_inversions_and_seals(self):
        rel = 'runs/A_vs_ref/result.paf'
        paf = self.layout.path(rel)
        paf.parent.mkdir(parents=True, exist_ok=True)
        row = b'ctg\t100\t0\t100\t-\tchr1\t500\t100\t210\t100\t110\t60\tcg:Z:20M10D80M\n'
        paf.write_bytes(row + b'ctg\t100\t63\t80\t+\tchr1\t500\t5\t21\t16\t17\t255\tzw:Z:gpm_window_1\n')
        arms = [dict(target='chr1', strand='-', lo=0, hi=70, rows=[[0, 100, 0]]),
                dict(target='chr1', strand='+', lo=70, hi=100, rows=[[0, 100, 0], [63, 80, len(row)]]),
                dict(target='other', strand='+', lo=0, hi=100, rows=[[0, 100, -1]]),
                dict(target='chr1', strand='+', lo=0, hi=60, rows=[[0, 100, -1]])]
        missing = 'runs/B_vs_ref/result.paf'
        unused = 'runs/C_vs_ref/result.paf'
        evidence = {ds: dict(artifact=path) for ds, path in zip('ABC', [rel, missing, unused])}
        index = {ds: {'ctg': {'arms': arms}} for ds in evidence}
        construction = dict(schema='lgz_q0_dataset_backbone_v2', evidence=evidence, reference_row_index=index)
        sha = self.selection(construction, {rel: sha256_file(paf), unused: 'bad'})
        def part(ds, start, strand, edit=None):
            return dict(start=start, source=dict(dataset=ds, name='ctg', span=[60, 90], strand=strand), edit=edit)
        tracks = [dict(chr='chr1', parts=[part('A', 7, '-'), part('A', 37, '+'), part('B', 67, '+'),
                                          part('C', 97, '+', 'edit'), part('A', 127, '-', 'edit')]),
                  dict(chr='unknown', parts=[part('A', 0, '+')])]
        refs = {'chr1': {'length_bp': 500}}
        import report_q0_tracks
        with patch.object(report_q0_tracks, '_indexed_row', wraps=report_q0_tracks._indexed_row) as read:
            self.assertIs(project_final_bands(self.layout, tracks, refs, q0_selection_sha=sha), tracks)
            # Each slice intersects two distinct arm windows [60,70), [70,90).
            # The negative hit spans both; the positive hit is proved only on
            # the second arm, so its [63,70) prefix cannot contribute a band.
            self.assertEqual(read.call_count, 6)
        self.assertEqual(tracks[1]['bands'], [])
        self.assertEqual(tracks[0]['bands'], [
            dict(q=17, ref=11, bp=10, q_bp=10, ref_bp=10, via='reference', inverted=True),
            dict(q=47, ref=11, bp=10, q_bp=10, ref_bp=10, via='reference'),
            dict(q=7, ref=110, bp=20, q_bp=20, ref_bp=30, via='reference'),
            dict(q=47, ref=110, bp=20, q_bp=20, ref_bp=30, via='reference', inverted=True),
            dict(q=27, ref=140, bp=10, q_bp=10, ref_bp=10, via='reference'),
            dict(q=37, ref=140, bp=10, q_bp=10, ref_bp=10, via='reference', inverted=True),
        ])
        original = report_q0_tracks.file_signature
        with patch.object(report_q0_tracks, 'file_signature', side_effect=[original(paf)] * 3 + [None]):
            with self.assertRaisesRegex(ValueError, 'artifact changed'):
                project_final_bands(self.layout, tracks, refs)
        paf.write_bytes(row)
        with self.assertRaisesRegex(ValueError, 'alignment artifact no longer'):
            project_final_bands(self.layout, tracks, refs, q0_selection_sha=sha)

    def test_final_projection_flat_rows_filter_targets_and_validate_offsets(self):
        rel = 'runs/A_vs_ref/result.paf'
        paf = self.layout.path(rel)
        paf.parent.mkdir(parents=True, exist_ok=True)
        lines = [f'ctg\t100\t0\t100\t-\t{target}\t{length}\t10\t210\t100\t200\t{mq}\n'.encode()
                 for target, length, mq in [('chr1', 500, 10), ('chr2', 500, 60), ('chr1', 501, 60), ('chr1', 500, 255)]]
        paf.write_bytes(b''.join(lines))
        rows = [[0, 100, len(b''.join(lines[:i]))] for i in range(3)]
        construction = dict(schema='lgz_q0_dataset_backbone_v1', evidence={'A': {'artifact': rel}},
                            reference_row_index={'A': {'ctg': rows}})
        tracks = [dict(chr='chr1', parts=[dict(start=4, source=dict(dataset='A', name='ctg', span=[10, 40], strand='+'))])]
        refs = {'chr1': {'length_bp': 500}}
        for doc in (None, dict(construction, primary_fallback=True), dict(construction, reference_row_index=None)):
            if doc:
                self.selection(doc)
            project_final_bands(self.layout, tracks, refs)
            self.assertNotIn('bands', tracks[0])
        self.selection(construction)
        project_final_bands(self.layout, tracks, refs)
        self.assertEqual(tracks[0]['bands'], [dict(q=4, ref=130, bp=30, q_bp=30, ref_bp=60, via='reference', inverted=True)])
        for invalid in ([0, 100, len(b''.join(lines[:3]))], [1, 100, 0], [0, 100, -1]):
            rows[:] = [invalid]
            self.selection(construction)
            with self.assertRaisesRegex(ValueError, 'PAF'):
                project_final_bands(self.layout, tracks, refs)

    def test_final_projection_legacy_clips_deduplicates_and_ignores_edits(self):
        def placement(name, strand):
            block = dict(source=dict(start=1, end=4), reference=dict(start=8, end=11))
            return dict(chromosome='chr1', source=dict(dataset='A', contig=name),
                        orientation=strand, reference_blocks=[block, block])
        self.selection(dict(schema='lgz_q0_construction_v1', placements=[placement('x', '-'), placement('y', '+')]))
        parts = [dict(start=0, source=dict(dataset='A', name='x', strand='+', span=[2, 6])),
                 dict(start=4, source=dict(dataset='A', name='y', strand='-', span=[0, 6])),
                 dict(start=10, source=dict(dataset='A', name='x', strand='-', span=[2, 6]), edit='E')]
        tracks = [dict(chr='chr1', parts=parts)]
        project_final_bands(self.layout, tracks, {'chr1': {'length_bp': 20}})
        self.assertEqual(tracks[0]['bands'], [
            dict(q=0, ref=8, bp=2, q_bp=2, ref_bp=2, via='reference', inverted=True),
            dict(q=6, ref=8, bp=3, q_bp=3, ref_bp=3, via='reference', inverted=True),
        ])

    def test_reverse_slice_direct_join_and_copy_only_the_server_path(self):
        files=self.publication(self.edited);v=supplied_version(self.layout,'degap',{'server_final_directory':'/original/server-job/05_final'},files,self.edited,quick={},transaction='a',edits=1)
        p=v['tracks'][0]['parts'][1];self.assertEqual((p['start'],p['end'],p['source']['strand'],p['source']['length']),(4,7,'-',3));self.assertTrue(v['absolute']);self.assertEqual(v['fasta'],'/original/server-job/05_final/01_degap/assembly.fa')
        f=self.publication(self.direct);v2=supplied_version(self.layout,'degap',{},f,self.direct,quick={},transaction='a',edits=1);self.assertFalse(v2['absolute']);self.assertEqual([p['kind'] for p in v2['tracks'][0]['parts']],['source','source']);self.assertEqual(v2['tracks'][0]['length'],8)
        vm={'meta':{'mode':'full_pipeline'},'lgz_summary':{'inputs':{'assemblies':[]},'reference_tracks':{'chr1':{'length_bp':14}}},'refinement_summary':{'tools':[{'tool':'degap'}],'original_loci':self.edited['original_gaps']},'final_versions':[v]}
        html=final_card(vm);self.assertIn('data-copy="/original/server-job',html);self.assertIn('data-tool-index="0"',html);self.assertNotIn(' open',html);self.assertNotIn('download',html);self.assertIn('source-body',html)
        (self.layout.path('05_final/01_degap/assembly.fa')).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'FASTA differs'):supplied_version(self.layout,'degap',{},f,self.direct,quick={},transaction='a',edits=1,verify_content=True)

    def test_zero_edit_tool_delivery_keeps_gaps_and_gets_its_own_fasta(self):
        final=build(self.f.base,self.f.catalog,[]); files=self.publication(final)
        v=supplied_version(self.layout,'degap',{},files,final,quick={},transaction='t',edits=0)
        self.assertEqual(v['tracks'][0]['length'],self.f.base['chromosomes'][0]['q4_length'])
        self.assertEqual([p['kind'] for p in v['tracks'][0]['parts']],['source','gap','source'])
        vm={'meta':{'mode':'full_pipeline'},'lgz_summary':{'inputs':{'assemblies':[]}},'refinement_summary':{'tools':[{'tool':'degap'}],'original_loci':final['original_gaps']},'final_versions':[v]}
        html=final_card(vm);self.assertIn('No new edits',html);self.assertIn('01_degap/assembly.fa',html);self.assertNotIn('data-tool-index=',html)

    def test_fail_closed_and_no_preview_row_cap(self):
        rows=[dict(segment_id=f'G{i}',kind='gap',length=1) for i in range(260)];d={'chromosomes':[dict(chr='C',q4_length=260,q4_sha256='a'*64,segments=rows)]};p=project_path(d,{},refined=False)[0];self.assertEqual((len(p['parts']),p['parts'][-1]['end']),(260,260))
        bad=copy.deepcopy(self.edited);bad['chromosomes'][0]['segments'][1]['output_start']+=1
        with self.assertRaisesRegex(ValueError,'discontinuous'):project_path(bad,{},refined=True)
        self.assertEqual(final_versions(self.layout,{},dict(tools=[{'publication_verified':False}]),{'status':'failed'},[], 'full_pipeline'),[])
        vm={'meta':{'mode':'full_pipeline'},'refinement_summary':{'tools':[{'tool':'degap'}],'original_loci':[]},'lgz_summary':{},'final_versions':[]}
        self.assertIn('No verified refined version',final_card(vm));self.assertNotIn('LGZ-only',final_card(vm))

    def test_auto_selects_highest_closed_version_with_priority_tiebreak_and_header_path(self):
        files=self.publication(self.edited)
        v_tgs=supplied_version(self.layout,'degap',{'server_final_directory':'/srv/run/05_final'},files,self.edited,quick={},transaction='a',edits=0)
        v_tgs['tool']='tgsgapcloser';v_tgs['fasta']='/srv/run/05_final/02_tgsgapcloser/assembly.fa'
        v_lr=copy.deepcopy(v_tgs);v_lr['tool']='lrgapcloser';v_lr['edits']=3;v_lr['fasta']='/srv/run/05_final/04_lrgapcloser/assembly.fa'
        v_degap=copy.deepcopy(v_tgs);v_degap['tool']='degap';v_degap['edits']=2;v_degap['fasta']='/srv/run/05_final/01_degap/assembly.fa'
        # LR has 2 closed + 1 partial; DEGAP has 2 closed -> tie on closed count, DEGAP wins by priority.
        tools=[
            {'tool':'tgsgapcloser','gap_decisions':{'g1':{'state':'retained'},'g2':{'state':'retained'},'g3':{'state':'retained'}}},
            {'tool':'lrgapcloser','gap_decisions':{'g1':{'state':'closed'},'g2':{'state':'closed'},'g3':{'state':'partial'}}},
            {'tool':'degap','gap_decisions':{'g1':{'state':'closed'},'g2':{'state':'closed'},'g3':{'state':'retained'}}},
        ]
        vm={'meta':{'mode':'full_pipeline'},'lgz_summary':{'inputs':{'assemblies':[]},'reference_tracks':{'chr1':{'length_bp':14}}},
            'refinement_summary':{'tools':tools,'original_loci':self.edited['original_gaps']},'final_versions':[v_tgs,v_lr,v_degap]}
        html=final_card(vm)
        self.assertIn('LGZ + DEGAP',html)
        self.assertIn('data-copy="/srv/run/05_final/01_degap/assembly.fa"',html)
        self.assertIn('class="final-head-fasta"',html)
        self.assertNotIn('data-final-version',html)
        self.assertNotIn('class="preview-label"',html)
        self.assertIn('class="preview-part-txt"',html)

    def test_no_remaining_gaps_batch_falls_back_to_committed_lgz_baseline(self):
        layout = self.layout
        folder = layout.path('05_final/00_lgz')
        folder.mkdir(parents=True, exist_ok=True)
        base_final = copy.deepcopy(self.f.base)
        base_final['chromosomes'][0]['segments'] = [
            s for s in base_final['chromosomes'][0]['segments'] if s['kind'] != 'gap'
        ]
        seq_bytes = b'>chr1\n' + b''.join(
            z for p in base_final['chromosomes'][0]['segments'] for z in rp.segment_blocks(p, self.f.catalog)
        ) + b'\n'
        base_final['chromosomes'][0]['q4_length'] = len(seq_bytes.splitlines()[1])
        (folder / 'assembly.fa').write_bytes(seq_bytes)
        (folder / 'final_path.json').write_text(json.dumps(base_final))
        (folder / 'sources.tsv').write_text('dataset\tcontig\tlength\nold\tright\t6\nold\tleft\t4\n')
        inv = inventory(folder)
        meta_fp = layout.path('metadata/grt_final_path.json')
        meta_fp.parent.mkdir(parents=True, exist_ok=True)
        meta_fp.write_text(json.dumps(base_final))
        bl = layout.path('.runtime/refinement/lgz_baseline.json')
        bl.parent.mkdir(parents=True, exist_ok=True)
        bl.write_text(json.dumps({
            'schema': 'cgat.lgz-baseline-publication',
            'state': 'committed',
            'files': inv,
            'binding': {
                'assembly_sha256': inv['files']['assembly.fa'],
                'final_path_sha256': inv['files']['final_path.json'],
            },
        }))
        ref = {'tools': [{'tool': 'degap', 'publication_verified': False}]}
        batch = {'status': 'no_remaining_gaps', 'baseline_inputs': {str(meta_fp): sha256_file(meta_fp)}}
        lgz = {'final_fasta_sha256': inv['files']['assembly.fa']}
        vers = final_versions(layout, lgz, ref, batch, [], 'full_pipeline')
        self.assertEqual(len(vers), 1)
        self.assertEqual(vers[0]['tool'], 'lgz')
        vm = {
            'meta': {'mode': 'full_pipeline'},
            'lgz_summary': {'inputs': {'assemblies': []}, 'reference_tracks': {'chr1': {'length_bp': 10}}},
            'refinement_summary': {'tools': [{'tool': 'degap'}], 'original_loci': []},
            'final_versions': vers,
        }
        html = final_card(vm)
        self.assertNotIn('No verified refined version', html)
        self.assertNotIn('LGZ + lgz', html)
        self.assertIn('LGZ 基线（0 Gap）', html)
        self.assertIn('00_lgz/assembly.fa', html)
        self.assertNotIn('final-synteny', html)
        src = vers[0]['tracks'][0]['parts'][0]['source']
        placement = dict(chromosome='chr1', source=dict(dataset=src['dataset'], contig=src['name']),
                         orientation=src['strand'], reference_blocks=[dict(source=dict(start=0, end=4), reference=dict(start=2, end=6))])
        lgz['reference_tracks'] = vm['lgz_summary']['reference_tracks']
        lgz['q0_selection_sha256'] = self.selection(dict(schema='lgz_q0_construction_v1', placements=[placement]))
        vm['final_versions'] = final_versions(layout, lgz, ref, batch, [], 'full_pipeline')
        self.assertIn('data-stage-target="final-synteny"', final_card(vm))
        # Mode B/C user-backbone selection skips Mode A band projection without error, while still verifying SHA.
        ub_path = layout.path(SELECTION)
        ub_path.write_text(json.dumps({'schema': 'lgz_q0_user_backbone_v1', 'producer': 'user_fasta_v1', 'target_order': ['chr1']}))
        lgz['q0_selection_sha256'] = sha256_file(ub_path)
        ub_vers = final_versions(layout, lgz, ref, batch, [], 'full_pipeline')
        self.assertNotIn('bands', ub_vers[0]['tracks'][0])
        ub_path.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'selection no longer'):
            final_versions(layout, lgz, ref, batch, [], 'full_pipeline')
