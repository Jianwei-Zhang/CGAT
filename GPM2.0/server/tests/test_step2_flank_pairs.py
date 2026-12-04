"""Decision, evidence and memory regressions for repeat-rich Step2 refill."""
import hashlib
import itertools
from pathlib import Path
import re
import tempfile
import tracemalloc
import unittest

from server.tools.lgz_core.common import canonical_json, sha256_file
from server.tools.lgz_core.flank_pairs import DonorGaps, RejectionTable
from server.tools.lgz_core.repair_common import REJECTION_FIELDS, arbitrate
from server.tools.lgz_core.stage_alignment import build_candidates, materialize_fill


def fixture():
    gap = dict(chr='chr"1\talt', object_id="gap1", start0=5000, end0=5100)
    records = {"a": "ACGT" * 500 + "N" * 115 + "G" * 4000, "b": "CGTA" * 1600}
    members = {k: dict(member_id=k, dataset_name="ds", contig_name=k, orientation="-" if k=="b" else "+",
                       source_start="1", source_end=str(len(v))) for k,v in records.items()}

    def hit(line, side, target, strand, start, end, **kw):
        row = dict(line_number=line, side=side, target=target, strand=strand, tstart=start, tend=end,
                   block_length=1000, identity=.99, mapq=30, qlen=1000, qstart=0, qend=1000,
                   object_id=gap["object_id"], chr=gap["chr"])
        return {**row, **kw}

    rows = [hit(1,"L","a","+",0,1000), hit(2,"R","b","-",1100,2100),
            hit(3,"R","a","+",1199,2199), hit(4,"R","a","+",2100,3100),
            hit(5,"R","a","-",1500,2500), hit(6,"R","a","+",900,1900),
            hit(7,"L","b","-",3000,4000), hit(8,"L","a","+",0,1000),
            hit(9,"R","a","+",5000,6000), hit(10,"R","b","-",0,1000,identity=.39),
            hit(11,"L","a","+",0,999,block_length=999),hit(12,"R","a","+",2400,3400)]
    fragments = {"a":[dict(fragment_id="fa",fragment_start=1001,fragment_end=1250),
                        dict(fragment_id="fb",fragment_start=1001,fragment_end=2150)],
                 "b":[dict(fragment_id="fc",fragment_start=2101,fragment_end=3000)]}
    return rows,[gap],members,records,fragments


class PairTests(unittest.TestCase):
    def test_mixed_targets_legacy_golden(self):
        # Pre-fix nested loops, including oriented bases, candidate IDs, tie
        # order, fragment priority and CSV escaping in the actual stage schema.
        rows,gaps,members,records,fragments=fixture()
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"rejections.tsv"
            table=RejectionTable(REJECTION_FIELDS,path)
            candidates,_=build_candidates("step2",rows,gaps,members,records,fragments,
                                          max_fill_length=1500,rejection_table=table,defer_fills=True)
            for c in candidates:
                materialize_fill(c,records)
            self.assertTrue(all("anchor_source_interval" in c for c in candidates))
            self.assertEqual(hashlib.sha256(canonical_json(candidates).encode()).hexdigest(),"177e0a7d79535fabd9abe531b85deeeef5020a597ad5076868cf4021acd12bcf")
            self.assertEqual(sha256_file(path),"cc02c328a47151cbf9716f63ec209db9ae204775b2efa61ceed83e72dd9a5afb")
            self.assertEqual(len(table),len(list(table)))
            self.assertEqual({r["reason"] for r in table}, {"alignment_length_lt_1000","alignment_identity_lt_0.40",
                "anchors_on_different_donor_members","anchor_strands_disagree","empty_or_overlapping_donor_interval",
                "fill_length_gt_1500","donor_interval_crosses_unresolved_gap","donor_interval_not_within_fragment"})
            for c in candidates:
                c.update(outcome="candidate",input_start=5001,input_end=5100,validation_passed=True)
            self.assertEqual([c["candidate_id"] for c in arbitrate(candidates,[]) if c["outcome"]=="accepted"],
                             ["candidate-7d64f38550c8ff632287313d"])
            # Late decision evidence and round two append under one header.
            first=path.read_bytes(); extra=dict(zip(REJECTION_FIELDS,["step2","x","gap1","c",18,19,"additional"]))
            with table.append_late() as emit: emit(extra)
            build_candidates("step2",rows,gaps,members,records,fragments,max_fill_length=1500,rejection_table=table)
            self.assertEqual(path.read_bytes(),first+b"step2\tx\tgap1\tc\t18\t19\tadditional\n"+first.split(b"\n",1)[1])

    def test_n_runs_match_exact_sliced_regex_including_partial_ends(self):
        seq="N"*130+"A"+"N"*99+"C"+"N"*100+"A"+"N"*260
        index=DonorGaps({"donor":seq})
        for start,end in itertools.combinations(range(0,len(seq)+1,3),2):
            self.assertEqual(index.crosses("donor",start,end),bool(re.search("N{100,}",seq[start:end])))

    def test_large_cartesian_product_writes_every_row_under_bounded_heap(self):
        rows,gaps,members,records,_=fixture(); n=1024
        left,right=rows[:2]; alignments=[{**r,"line_number":i+1+offset} for r,offset in ((left,0),(right,n)) for i in range(n)]
        alignments.append({**rows[2],"line_number":2*n+1})
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"rows.tsv"; table=RejectionTable(REJECTION_FIELDS,p)
            tracemalloc.start()
            try:
                candidates,_=build_candidates("step2",alignments,gaps,members,records,rejection_table=table,defer_fills=True)
                peak=tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertLess(peak,8<<20)
            self.assertEqual(len(table),n*n)
            self.assertEqual([c["left_paf_line"] for c in candidates],list(range(1,n+1)))
            self.assertTrue(all(c["right_paf_line"]==2*n+1 for c in candidates))
            expect=hashlib.sha256(("\t".join(REJECTION_FIELDS)+"\n").encode())
            for l in range(1,n+1):
                expect.update("".join(f'step2\t"chr""1\talt"\tgap1\t\t{l}\t{r}\tanchors_on_different_donor_members\n' for r in range(n+1,2*n+1)).encode())
            self.assertEqual(expect.hexdigest(),sha256_file(p))
