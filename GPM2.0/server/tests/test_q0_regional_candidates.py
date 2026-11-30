import json
import random
import shutil
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from server.tools.lgz_core.q0_catalog import build_catalog
from server.tools.lgz_core.q0_sources import SourceKey,Q0EvidenceError,Interval
from server.tools.lgz_core.q0_reference_index import ReferenceIndex
from server.tools.lgz_core.q0_regional_candidates import CandidatePlan,prepare_candidates
from server.tools.lgz_core import q0_regional_candidates as candidates
from server.tools.lgz_core.q0_regional_execution import ParentRequest
from server.tools.lgz_core.q0_query_windows import QueryWindow
from server.tools.lgz_core.q0_regional_mapping import BASE_FLAGS
from server.tools.lgz_core.common import stable_id
from server.tools.lgz_core import q0_preparation as prep


class RegionalCandidatesTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.sources={SourceKey('ds',key):'A'*10000 for key in ('a','b','c')}
        self.refs={'chr1':100000,'chr2':100000}
        p=self.root/'runs/ds_vs_ref/result.paf';p.parent.mkdir(parents=True)
        p.write_text(''.join(f'{q}\t10000\t{qs}\t{qs+1000}\t+\t{chrom}\t100000\t{ts}\t{ts+1000}\t1000\t1000\t60\tcg:Z:1000M\n'
                            for q,qs,chrom,ts in [('a',0,'chr1',100),('a',0,'chr2',100),('b',1000,'chr1',100),('b',1000,'chr2',100),('c',7000,'chr1',50000)]))
        self.catalog=build_catalog(self.root,self.sources,self.refs,[],regional_factory=lambda parts,refs:ReferenceIndex.create(self.root/'index.sqlite',self.root,parts,refs))
        self.index=ReferenceIndex.open(self.root/'index.sqlite',self.root,self.catalog.parts,self.refs);self.addCleanup(self.index.close)
        self.ids={part.source.contig:key for key,part in self.catalog.parts.items()}
        self.requests=[{'kind':'candidate_chr','chromosome':chrom,'query_ids':[self.ids['a']],'target_ids':sorted(self.ids.values())} for chrom in self.refs]

    def plan(self,observed=(),tasks=(),requests=None):
        return CandidatePlan(self.root,self.catalog,self.index,self.requests if requests is None else requests,observed,tasks,{},'asm10')

    def native_task(self,query,target):
        spec={'schema':'lgz_q0_mapping_v1','query_ids':sorted(query),'target_ids':sorted(target),
              'members':[[key,self.catalog.parts[key].sequence_sha256] for key in sorted(set(query+target))],
              'tool':{},'preset':'asm10','alignment_flags':BASE_FLAGS}
        key=stable_id('q0-map',spec);rel=f'grt/evidence/q0_prepare/tasks/{key}';directory=self.root/rel;directory.mkdir(parents=True)
        for name in ('query.fa','target.fa','result.paf','command.json'):(directory/name).write_text('')
        receipt={'status':'success','spec':spec,'outputs':[prep.identity(self.root,rel+'/'+name) for name in ('query.fa','target.fa','result.paf','command.json')]}
        (directory/'success.json').write_text(json.dumps(receipt))
        return {'task_id':key,'kind':'unplaced_discovery','query_ids':sorted(query),'target_ids':sorted(target),'paf':rel+'/result.paf','receipt':rel+'/success.json'}

    def test_chromosome_duplicates_unite_actual_query_context_once(self):
        plan=self.plan();_,eligible=plan.eligible(self.ids['a']);windows,native,reason=plan.plan_parent(self.ids['a'],eligible)
        self.assertEqual(len(windows),1);self.assertEqual(native,0);self.assertIsNone(reason)
        query,targets=windows[0];self.assertEqual(query.cores,((0,1000),))
        self.assertEqual({t.segment_id for t in targets},{self.ids['b']})

    def test_target_total_above_100mb_is_not_a_native_candidate_matrix(self):
        from server.tools.lgz_core.q0_regional_execution import plan_request
        from server.tools.lgz_core.q0_regional_mapping import target_batches
        index=mock.Mock(); index.regions.return_value={'chr':(Interval(0,1000),)}
        index.parts = {k:SimpleNamespace(interval=Interval(0,100_000_001)) for k in ('t1','t2')}
        index.targets.return_value={'t1':(Interval(0,60_000_001),),'t2':(Interval(0,40_000_000),)}
        q=QueryWindow('q',3000,0,1000,((0,1000),))
        (row,), native, reason=plan_request(ParentRequest('candidate','q',(q,),('chr',),3,0,3),index)
        self.assertEqual((native,reason),(0,None)); batches=list(target_batches(row[1]))
        self.assertEqual(len(batches),2); self.assertEqual({t.segment_id for b in batches for t in b},{'t1','t2'})

    def test_one_unanchored_candidate_window_does_not_discard_local_siblings(self):
        from server.tools.lgz_core.q0_regional_execution import plan_request
        index=mock.Mock(); index.parts={'t':SimpleNamespace(interval=Interval(0,3000))}
        index.regions.side_effect=[{'chr':(Interval(0,1000),)}, {}, {'chr':(Interval(2000,3000),)}]
        index.targets.return_value={'t':(Interval(0,1000),)}
        windows=tuple(QueryWindow('q',3000,i,i+1000,((i,i+1000),)) for i in (0,1000,2000))
        rows,native,reason=plan_request(ParentRequest('candidate','q',windows,('chr',),1,0,1),index)
        self.assertEqual(([q.start for q,_ in rows],native,reason),([0,2000],1,'query_window_without_qualified_reference'))

    def test_only_unanchored_target_is_widened_and_warm_matrix_wins(self):
        a,b,c=(self.ids[k] for k in 'abc');self.catalog.reference_routable_parts=frozenset((a,b))
        planner=self.plan()
        def frame(root,catalog,q,targets,tool,**kw):
            self.assertEqual(q.segment_id,a)
            self.assertEqual(kw["shared_targets"] is not None, targets[0].segment_id == c)
            return [(t.segment_id,t.start,t.end) for t in targets]
        for warm in (False,True):
            probe=mock.Mock(return_value={'status':'validated'} if warm else None)
            with self.subTest(warm=warm), mock.patch.object(candidates,'prepare_regional_mapping',side_effect=frame):
                tasks,pending,report=prepare_candidates(self.root,self.catalog,self.index,self.requests,(),[],{},
                    reference_lengths=self.refs,preset='asm10',threads=1,planner=planner,probe_whole=probe)
                group,=probe.call_args.args;self.assertEqual((group['query_ids'],group['target_ids']),([a],[c]))
                self.assertEqual(tasks[0][0][0],b)
                self.assertEqual(tasks[1:],[] if warm else [[(c,0,10000)]])
                self.assertEqual(pending,[group] if warm else [])
                self.assertEqual(report['unanchored_target_windows'],int(not warm))
                self.assertEqual(report['fallback_parents'],int(warm))
                self.assertNotEqual(planner.remaining_targets(c,planner.mask([a])),0)

    def test_cold_mixed_matrix_only_retains_queries_without_windows(self):
        from server.tools.lgz_core.q0_native_frontier import RegionalFallbackCache, PHASES
        a,b,c=(self.ids[k] for k in 'abc');self.catalog.reference_routable_parts=frozenset((a,))
        requests=[dict(kind='candidate_chr',chromosome='chr1',query_ids=[a,b],target_ids=[c])]
        probe=mock.Mock(return_value=None)
        with mock.patch.object(candidates,'prepare_regional_mapping',return_value={'kind':'regional_discovery'}) as mapper:
            tasks,native,report=prepare_candidates(self.root,self.catalog,self.index,requests,(),[],{},
                reference_lengths=self.refs,preset='asm10',threads=1,probe_whole=probe)
        self.assertEqual(probe.call_args.args[0]['query_ids'],sorted([a,b]));self.assertEqual(mapper.call_args.args[2].segment_id,a)
        self.assertEqual((len(tasks),report['fallback_parents'],report['unanchored_target_windows']),(1,1,1))
        self.assertEqual([(r['query_ids'],r['target_ids']) for r in native],[([b],[c])])
        bounded=RegionalFallbackCache(bounded=True);bounded.dispatch(PHASES[1],native,lambda _:None)
        self.assertEqual(bounded.omissions[0]['query_ids'],[b]);self.assertEqual(bounded.omissions[0]['target_ids'],[c])
        with self.assertRaisesRegex(Q0EvidenceError,'full Q0 evidence unavailable'):
            RegionalFallbackCache(bounded=False).dispatch(PHASES[1],native,lambda _:None)

    def test_real_candidate_core_against_unanchored_target_not_a_native_matrix(self):
        from server.tools.lgz_core.common import executable_identity
        from server.tools.lgz_core.q0_frontier_scope import UnsearchedWindows
        from server.tools.lgz_core.q0_regional_mapping import verify_regional_task
        mapper=shutil.which('minimap2')
        if not mapper:self.skipTest('requires minimap2')
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); seq=''.join(random.Random(317).choices('ACGT',k=80000)); rc=seq[35000:39000].translate(str.maketrans('ACGT','TGCA'))[::-1]
            q=SourceKey('ds','q'); t=SourceKey('ds','t'); sources={q:seq,t:'C'*1000+rc+'A'*2000}
            p=root/'runs/ds_vs_ref/result.paf';p.parent.mkdir(parents=True)
            p.write_text('q\t80000\t35000\t39000\t-\tchr1\t100000\t100\t4100\t4000\t4000\t60\tcg:Z:4000M\n')
            db=root/'refs.sqlite';cat=build_catalog(root,sources,self.refs,[],regional_factory=lambda parts,refs:ReferenceIndex.create(db,root,parts,refs))
            ix=ReferenceIndex.open(db,root,cat.parts,self.refs)
            try:
                ids={p.source:k for k,p in cat.parts.items()}; req=[dict(kind='candidate_chr',chromosome='chr1',query_ids=[ids[q]],target_ids=[ids[t]])];tool=executable_identity(mapper)
                def probe(group): return prep._supplement(root,cat,group,tool,'asm10',1,cache_only=True)
                def run(**kw):return prepare_candidates(root,cat,ix,req,(),[],tool,reference_lengths=self.refs,preset='asm10',threads=1,probe_whole=probe,**kw)
                tasks,pending,report=run();self.assertEqual(pending,[]);self.assertEqual(report['unanchored_target_windows'],1)
                task,=tasks;self.assertEqual(task['kind'],'regional_discovery');verify_regional_task(root,task)
                paf=(root/task['paf']).read_text().splitlines();self.assertTrue(any(l.split('\t')[4]=='-' and int(l.split('\t')[2])>=34990 for l in paf))
                with mock.patch('server.tools.lgz_core.q0_regional_mapping._execute',side_effect=AssertionError('valid raw not reused')):
                    self.assertEqual(run()[0][0]['task_id'],task['task_id'])
                omissions=UnsearchedWindows();self.assertEqual(run(regional_frontier={},unsearched=omissions)[2]['frontier_omitted_windows'],1)
                self.assertEqual({k for k,_ in omissions.record()},{ids[q],ids[t]})
                with self.assertRaisesRegex(Q0EvidenceError,'skip-self'):run(skip_self=True)
                # A complete exact matrix produced by the old mapper wins even over
                # a reusable regional raw. A changed PAF is not such a matrix.
                whole=prep._supplement(root,cat,req[0],tool,'asm10',1)
                with mock.patch.object(candidates,'prepare_regional_mapping',side_effect=AssertionError('valid whole ignored')):
                    regional,original,report=run()
                self.assertEqual(regional,[]);self.assertEqual(report['unanchored_target_windows'],0)
                self.assertEqual(probe(original[0])['task_id'],whole['task_id'])
                (root/whole['paf']).write_text('corrupt')
                self.assertEqual(run()[0][0]['task_id'],task['task_id'])
            finally:ix.close()

    def test_known_sources_are_excluded_before_paf_decode_and_no_local_targets_is_not_failure(self):
        known={(SourceKey('ds','a'),SourceKey('ds','b'))};plan=self.plan(known)
        _,eligible=plan.eligible(self.ids['a']);original=self.index._hit
        def hit(row):
            self.assertNotEqual(self.index.sources[row[1]],SourceKey('ds','b'))
            return original(row)
        with mock.patch.object(self.index,'_hit',side_effect=hit):
            windows,native,reason=plan.plan_parent(self.ids['a'],eligible)
        self.assertEqual(windows,[]);self.assertEqual(native,0)

    def test_complete_native_matrix_is_reused_without_inventing_a_hit(self):
        task=self.native_task([self.ids['b']],[self.ids['a']])
        plan=self.plan(tasks=[task]);_,eligible=plan.eligible(self.ids['a'])
        self.assertEqual(plan.keys(eligible),[self.ids['c']])
        path=self.root/task['receipt'];receipt=json.loads(path.read_text());receipt['outputs']=[];path.write_text(json.dumps(receipt))
        with self.assertRaises(Q0EvidenceError):self.plan(tasks=[task])

    def test_unroutable_query_or_target_retains_full_native_fallback(self):
        self.catalog.reference_routable_parts=frozenset([self.ids['a'],self.ids['b']])
        plan=self.plan();_,eligible=plan.eligible(self.ids['a']);windows,native,reason=plan.plan_parent(self.ids['a'],eligible)
        self.assertEqual(plan.keys(native),[self.ids['c']]);self.assertEqual(len(windows),1)
        self.catalog.reference_routable_parts=frozenset([self.ids['b'],self.ids['c']])
        plan=self.plan();_,eligible=plan.eligible(self.ids['a']);windows,native,reason=plan.plan_parent(self.ids['a'],eligible)
        self.assertEqual(windows,[]);self.assertEqual(native,eligible)

    def test_weak_only_alternative_keeps_evidence_without_whole_source_expansion(self):
        before=list(self.catalog.payload['candidates'])
        self.catalog.reference_routable_footprints={(key,chr):rows for (key,chr),rows in self.catalog.reference_routable_footprints.items() if not(key==self.ids['a'] and chr=='chr2')}
        plan=self.plan(requests=[self.requests[1]]);_,eligible=plan.eligible(self.ids['a'])
        windows,native,reason=plan.plan_parent(self.ids['a'],eligible)
        self.assertEqual(windows,[]);self.assertEqual(native,0)
        self.assertEqual(reason,'weak_reference_only_alternatives_not_expanded')
        plan.native_for_weak=True
        _,all_native,reason=plan.plan_parent(self.ids['a'],eligible)
        self.assertEqual(all_native,eligible);self.assertEqual(reason,'sparse_no_qualified_footprint')

        self.assertEqual(self.catalog.payload['candidates'],before)

    def test_whole_source_hit_does_not_suppress_new_split_part_relationships(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);sources={SourceKey("ds","a"):"A"*1000+"N"*100+"C"*1900,SourceKey("ds","b"):"G"*2000}
            path=root/"runs/ds_vs_ref/result.paf";path.parent.mkdir(parents=True)
            path.write_text("a\t3000\t0\t3000\t+\tchr\t100000\t0\t2900\t2900\t3000\t60\tcg:Z:1000M100I1900M\n"
                            "b\t2000\t0\t2000\t+\tchr\t100000\t0\t2000\t2000\t2000\t60\tcg:Z:2000M\n")
            refs={"chr":100000};catalog=build_catalog(root,sources,refs,[],regional_factory=lambda parts,refs:ReferenceIndex.create(root/"index.sqlite",root,parts,refs))
            index=ReferenceIndex.open(root/"index.sqlite",root,catalog.parts,refs)
            try:
                second=next(k for k,p in catalog.parts.items() if p.source.contig=="a" and p.interval.start==1100)
                target=next(k for k,p in catalog.parts.items() if p.source.contig=="b")
                requests=[{"kind":"candidate_chr","chromosome":"chr","query_ids":[second],"target_ids":sorted(catalog.parts)}]
                plan=CandidatePlan(root,catalog,index,requests,{(SourceKey("ds","a"),SourceKey("ds","b"))},[],{},"asm10")
                _,eligible=plan.eligible(second);self.assertIn(target,plan.keys(eligible))
                self.assertEqual(plan.windows(second)[0].cores,((0,1900),))
                selected=index.target_selection(plan.mask([target]))
                rows=index.targets({"chr":[Interval(0,2900)]},selection=selected)
                self.assertEqual(set(rows),{target})
            finally:index.close()

    def test_unroutable_seed_queries_small_side_once_then_removes_normal_fallback(self):
        self.catalog.reference_routable_parts=frozenset([self.ids["a"],self.ids["b"]])
        plan=self.plan();request=plan.next_unroutable_seed()
        self.assertEqual(request["query_ids"],[self.ids["c"]])
        self.assertEqual(set(request["target_ids"]),set(self.ids.values()))
        task=self.native_task(request["query_ids"],request["target_ids"])
        plan.add_complete_tasks([task]);self.assertIsNone(plan.next_unroutable_seed())
        _,eligible=plan.eligible(self.ids["a"])
        self.assertNotIn(self.ids["c"],plan.keys(eligible))

    def test_seed_batches_recompute_missing_matrix_after_each_completion(self):
        self.catalog.reference_routable_parts=frozenset([self.ids["a"]])
        # b -> a was completed. c -> (a,b,c) is the largest new matrix and
        # its completion removes b-c too; there must not be another b task.
        first=self.native_task([self.ids["b"]],[self.ids["a"]])
        plan=self.plan(tasks=[first]);request=plan.next_unroutable_seed()
        self.assertEqual(request["query_ids"],[self.ids["c"]])
        task=self.native_task(request["query_ids"],request["target_ids"])
        plan.add_complete_tasks([task]);self.assertIsNone(plan.next_unroutable_seed())

    def test_invalid_scope_does_not_poison_retry_deduplication(self):
        task=self.native_task([self.ids["b"]],[self.ids["a"]]);path=self.root/task["receipt"]
        original=path.read_text();row=json.loads(original);row["outputs"]=[];path.write_text(json.dumps(row))
        plan=self.plan()
        with self.assertRaises(Q0EvidenceError):plan.add_complete_tasks([task])
        path.write_text(original);plan.add_complete_tasks([task]);self.assertEqual(len(plan.scopes),1)

    def test_partial_phase_reuses_complete_negative_matrices_without_fake_coverage(self):
        from server.tools.lgz_core import q0_regional_discovery as partial
        from server.tools.lgz_core.q0_catalog import ObservedSourcePairs
        observed=ObservedSourcePairs({key:len(sequence) for key,sequence in self.catalog.sequences.items()})
        task=self.native_task([self.ids["a"]],[self.ids["b"],self.ids["c"]])
        with mock.patch.object(partial,"partial_source_intervals",return_value={self.ids["a"]:(Interval(0,10000),)}), \
             mock.patch.object(self.index,"regions",side_effect=AssertionError("complete matrix must not be remapped")):
            tasks,fallback,report=partial.prepare_partial(self.root,self.catalog,self.index,observed,{},reference_lengths=self.refs,preset="asm10",threads=4,
                complete_tasks=[task],required_target_ids=list(self.ids.values()))
        self.assertEqual(tasks,[]);self.assertEqual(fallback,[])
        self.assertEqual(report["parents_satisfied_by_complete_native_matrices"],1)
        self.assertEqual(observed.cross_coverage,{})

    def test_foreign_selection_and_unknown_bits_are_rejected(self):
        with self.assertRaises(Q0EvidenceError):self.index.target_selection(1<<len(self.index.parts))
        other=ReferenceIndex.open(self.root/'index.sqlite',self.root,self.catalog.parts,self.refs)
        try:
            with self.assertRaises(Q0EvidenceError):self.index.targets({'chr1':[Interval(0,1000)]},selection=other.target_selection(1))
        finally:other.close()

    def test_coordinator_maps_only_local_remaining_work(self):
        def mapper(root,catalog,query,targets,tool,**kwargs):return {'query':query.segment_id,'targets':sorted({t.segment_id for t in targets})}
        with mock.patch('server.tools.lgz_core.q0_regional_candidates.prepare_regional_mapping',side_effect=mapper) as run:
            tasks,native,report=prepare_candidates(self.root,self.catalog,self.index,self.requests,set(),[],{},reference_lengths=self.refs,preset='asm10',threads=4,probe_whole=lambda _:None)
        self.assertEqual(run.call_count,1);self.assertEqual(native,[]);self.assertEqual(tasks[0]['targets'],[self.ids['b']])
        self.assertEqual(report['regional_windows'],1)


    def test_completion_parent_order_restores_tasks_and_interleaved_native_groups(self):
        keys=sorted(self.ids.values()); requests=[]
        for ordinal,key in enumerate(keys):
            query=QueryWindow(key,10000,0,1000,((0,1000),))
            native=1 if ordinal in (0,2) else 2
            requests.append(ParentRequest('candidate',key,ready=([(query,[])],native,
                'weak_reference_only_alternatives_not_expanded')))
        planner=SimpleNamespace(root=self.root,catalog=self.catalog,index=self.index,tool={},preset='asm10',
            query_chromosomes=dict.fromkeys(keys),scope_task_ids=[],approximate_scope_task_ids=[],
            next_unroutable_seed=lambda:None,eligible=lambda key:(7,7),
            planning_request=lambda key,eligible:requests[keys.index(key)],
            keys=lambda mask:[keys[0]] if mask==1 else [keys[1]])
        def completed(runner,items):
            values=list(items)
            for ordinal in (1,2,0):yield ordinal,values[ordinal],values[ordinal].ready
        with mock.patch.object(candidates.RegionalExecutor,'completed',completed), \
             mock.patch.object(candidates,'prepare_regional_mapping',side_effect=lambda *args,**kwargs:{'query':args[2].segment_id}):
            tasks,native,report=prepare_candidates(self.root,self.catalog,self.index,[],set(),[],{},
                reference_lengths=self.refs,preset='asm10',threads=6,planner=planner,probe_whole=lambda _:None)
        self.assertEqual([row['query'] for row in tasks],keys)
        self.assertEqual([row['query_ids'] for row in native],[[keys[0],keys[2]],[keys[1]]])
        self.assertEqual([row['target_ids'] for row in native],[[keys[0]],[keys[1]]])
        self.assertEqual([[r['query'] for r in row['regional_fallback']] for row in native],
            [[keys[0],keys[2]],[keys[1]]])
        self.assertEqual(report['weak_only_parent_ids'],keys)
        self.assertEqual(report['requested_part_pairs'],9)
        self.assertEqual(report['reused_part_pairs'],0)
        self.assertEqual(report['regional_windows'],3)
        self.assertEqual(report['fallback_parents'],3)


if __name__=='__main__':unittest.main()
