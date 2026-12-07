"""Verify ordinary Step1 winners using only two sealed metadata files, never sequence data."""
import csv
import json

from ..common import sha256_file, stable_id
from ..structural_support import DOVETAIL
from .tables import bundle_path, fail, workspace_join


def _require(ok, message):
    if not ok:
        fail("INVALID_REPAIR_AUTHORITY", message)


def _emitter(event):
    return (event["stage"] == "step1" and event.get("edit") and event["reason"] != DOVETAIL
            and event["status"] in ("accepted", "superseded"))


def checked_candidates(root, checkpoint, published=None):
    """Yield verified rows. Exhaust to check for missing winners; later edits may supersede them."""
    def sealed(name):
        rel = "grt/evidence/step1/" + name
        path = bundle_path(root, rel, "Step1 applied-candidate ledger")
        hashes = checkpoint.get("output_hashes")
        _require(isinstance(hashes, dict), "missing Step1 output manifest")
        _require(hashes.get(rel, hashes.get(path.relative_to(root).as_posix())) == sha256_file(path),
                 "unbound Step1 ledger: " + name)
        return path

    try:
        emitters, by_evidence, matched = {}, {}, set()
        with sealed("events.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                event = json.loads(line)
                if event["status"] != "accepted" or not _emitter(event):
                    continue
                event_id = event["event_id"]
                _require(event_id and event_id not in emitters, "nonunique emitting Step1 event")
                emitters[event_id] = (event["chr"], event["object_id"])
                for eid in event["evidence_ids"]:
                    _require(eid not in by_evidence, "nonunique emitting Step1 evidence")
                    by_evidence[eid] = event
        if published is not None:
            _require(emitters == {e["event_id"]: (e["chr"], e["object_id"]) for e in published if _emitter(e)},
                     "published Step1 edits differ from emitting Step1 events")
        with sealed("candidates.tsv").open(encoding="utf-8", newline="") as stream:
            rows = csv.DictReader(stream, delimiter="\t")
            header = rows.fieldnames or []
            _require(len(set(header)) == len(header) and
                     {"candidate_id", "outcome", "event_id", "chr", "object_id"} <= set(header),
                     "invalid Step1 candidate ledger columns")
            for row in rows:
                cid = row["candidate_id"]
                event = by_evidence.get(stable_id("ev-step1-mummer", cid, 22))
                # A patch lists losing evidence too; only its winner generated the segment.
                winner = event is not None and (not event["source"] or event["final_path_segment_id"] ==
                                                stable_id("grt-segment", [event["event_id"], cid], 24))
                _require((row["outcome"] == "accepted") == winner, "candidate outcome differs from emitting Step1 event")
                if winner:
                    event_id = event["event_id"]
                    _require(row["event_id"] == event_id and event_id not in matched and
                             emitters[event_id] == (row["chr"], row["object_id"]),
                             "accepted candidate differs from emitting Step1 event; rerun Step1")
                    matched.add(event_id)
                yield row
        _require(matched == emitters.keys(), "emitting Step1 event has no accepted candidate")
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as exc:
        fail("INVALID_REPAIR_AUTHORITY", f"invalid Step1 applied-candidate ledger: {exc}")


def validate_step1_ledger(root, checkpoint, published=None, *, required=False):
    _require(isinstance(checkpoint, dict) and checkpoint.get("stage") == "step1"
             and checkpoint.get("status") == "success", "invalid Step1 checkpoint")
    payload = checkpoint.get("fingerprint_payload", {})
    _require(isinstance(payload, dict), "invalid Step1 fingerprint payload")
    # Older non-repair profiles have no candidate ledger. Never skip an applied
    # edit, a current repair receipt, or a declared assignment/backlink policy.
    if (required or "assignment_policy" in payload or "applied_candidate_backlink_version" in payload
            or any(_emitter(e) for e in published or ())
            or workspace_join(root, "grt/evidence/step1/candidates.tsv").is_file()):
        for _ in checked_candidates(root, checkpoint, published):
            pass
