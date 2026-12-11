"""Regression for N runs hidden inside historical single-slice scaffolds."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from lgz_core.q0_backbone_prepare import build_backbone
from lgz_core.q0_dataset_backbone import PathScore, select
from lgz_core.common import reverse_complement
from report_q0_tracks import project_backbone, overlay_tracks, references, snapshot_tracks
from report_lgz_data import _extract_version_tracks
from render_overview_summary import _build_stage_tracks, _GAP_KINDS
from workspace_layout import WorkspaceLayout


class GapTrackTests(unittest.TestCase):
    def test_reverse_split_paf_and_historical_single_slice(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); paf = root / 'ref.paf'
            seq = 'A'*150 + 'N'*100 + 'C'*120
            paf.write_text('x\t370\t0\t370\t-\tc\t370\t0\t370\t270\t370\t60\n')
            b = build_backbone(root, {'c':370}, {'ds':paf}, {('ds','x'):seq}, {('ds','x')})
            self.assertEqual(b.records['c'], reverse_complement(seq))
            path = b.decisions['searches']['c']['path']; env = {'construction':b.decisions}
            self.assertEqual([s['interval']['start'] for s in path['slices']], [250,0])
            def project():
                return project_backbone(WorkspaceLayout.detect(root),env,{'c':{'length_bp':370}}, {'c':370})
            bands = project()[0]['bands']
            self.assertEqual([(b['q'],b['ref'],b['bp']) for b in bands],[(0,0,120),(220,220,150)])
            path['slices'] = [dict(path['slices'][0], interval={'start':0,'end':370})]; path['joins'] = []
            tracks = project(); original_bands = tracks[0]['bands'][:]
            overlay_tracks(tracks,{'c':{'length_bp':370,'gaps':[[120,220]]}})
            self.assertEqual(tracks[0]['bands'],original_bands)
            parts = tracks[0]['parts']; self.assertEqual(parts[1]['kind'],'input_assembly_gap')
            self.assertEqual([(p['source_start'],p['source_end']) for p in parts[::2]],[(250,370),(0,150)])

    def test_stage_switch_and_final_follow_fasta(self):
        counts = {'CM113948.1':[3,3,2,2],'CM113950.1':[2]*4,'CM113952.1':[4]*4,'CM113954.1':[3,3,2,2]}
        lgz = {'stage_paths':{}}; final = []
        for i in range(4):
            ver = f'q{i}'; rows = []; stats = {'sequences':[]}
            for c, ns in counts.items():
                gaps = [[10+j*150,110+j*150] for j in range(ns[i])]
                stats['sequences'].append(dict(sequence=c,length_bp=700,gap_count=len(gaps),gap_bp=100*len(gaps),gap_intervals=gaps))
                rows.append(dict(chr=c,q_version=ver,q_start=1,q_end=700,segment_kind='source',dataset_name='DS1',contig_name=c,orientation='+',source_start=1,source_end=700))
                if i==3:
                    final.append(dict(chr=c,length=700,parts=[dict(kind='source',start=0,end=700,source={'dataset':'DS1','name':c,'span':[0,700],'strand':'+'},edit=None,gaps=[])]))
            tracks=snapshot_tracks({'available':True,'rows':rows},{},stats,ver)
            fallback = _extract_version_tracks({'tables':{'q_segments':{'rows':rows}},'sequence_versions':{ver:stats}},ver)
            for c,ns in counts.items():
                self.assertEqual(fallback[ver]['chromosomes'][c]['gap_count'],ns[i])
            if i==0: lgz['q0_scene']=tracks
            else: lgz['stage_paths'][ver]={'tracks':tracks}
        overlay_tracks(final,references(stats),final=True)
        stages,_=_build_stage_tracks({'lgz_summary':lgz},list(counts),{'DS1':1},{'tool':'quartet','tracks':final},None,{'available':False},True)
        self.assertIn('input_assembly_gap',_GAP_KINDS)
        stage_index = {'q0': 0, 'q1': 1, 'q2': 2, 'q3': 3, 'final': 3}
        self.assertEqual([stage['key'] for stage in stages], ['q0', 'q3', 'final'])
        for stage in stages:
            idx = stage_index[stage['key']]
            for c, ns in counts.items():
                row = stage['rows'][c]; self.assertEqual(row['gaps'], ns[idx])
                self.assertEqual(sum(s[2] == 9 for s in row['segs']), row['gaps'])

    def test_gap_count_and_coverage_govern_selection(self):
        a=PathScore('a',('x',),100,100,3); b=PathScore('b',('y','z'),100,100)
        self.assertIs(select([a,b],100),b)
        clean=PathScore('c',('w',),100,100)
        self.assertIs(select([b,clean],100),clean)
        near = PathScore('c', ('w',), 99, 99)
        self.assertIs(select([a, near], 100), near)
