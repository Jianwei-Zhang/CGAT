"""Verify inherited repair decisions from sealed metadata, never sequence data."""
import csv
import json

from ..common import sha256_file, stable_id
from ..stage_io import DOVETAIL_COMPETITION
from ..structural_support import DOVETAIL
from .tables import bundle_path, fail, workspace_join


def _require(ok, message):
    if not ok:
        fail("INVALID_REPAIR_AUTHORITY", message)


def _emitter(event):
    return (event["stage"] == "step1" and event.get("edit") and event["reason"] != DOVETAIL
            and event["status"] in ("accepted", "superseded"))


def _sealed(root, checkpoint, name):
    stage = checkpoint["stage"]
    rel = f"grt/evidence/{stage}/{name}"
    path = bundle_path(root, rel, f"{stage} repair ledger")
    hashes = checkpoint.get("output_hashes")
    _require(isinstance(hashes, dict), f"missing {stage} output manifest")
    _require(hashes.get(rel, hashes.get(path.relative_to(root).as_posix())) == sha256_file(path),
             f"unbound {stage} ledger: {name}")
    return path


def _check_decision(checkpoint, event):
    if (event.get("reason") == DOVETAIL and event["stage"] == checkpoint["stage"]
            and event["status"] in ("accepted", "superseded")):
        _require(checkpoint.get("fingerprint_payload", {}).get("dovetail_competition") == DOVETAIL_COMPETITION,
                 f"obsolete dovetail competition; rerun {checkpoint['stage']}")


def _check_archived_decisions(root, checkpoint, published):
    payload = checkpoint.get("fingerprint_payload", {})
    if payload.get("dovetail_competition") == DOVETAIL_COMPETITION:
        return
    for event in published or ():
        _check_decision(checkpoint, event)
    # Compact archival profiles predating structural competition retain public
    # events but need not ship the original stage ledgers. A modern receipt or
    # a direct consumer with a declared ledger may not use this exception.
    stage = checkpoint['stage']
    rel = f"grt/evidence/{stage}/events.jsonl"
    if ("assignment_policy" in payload or "dovetail_competition" in payload
            or published is None and rel in checkpoint.get("output_hashes", {})
            or workspace_join(root, rel).is_file()):
        with _sealed(root, checkpoint, "events.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                _check_decision(checkpoint, json.loads(line))


def validate_step2_receipt(root, checkpoint, published=None):
    _require(checkpoint.get("stage") == "step2" and checkpoint.get("status") == "success", "invalid Step2 checkpoint")
    _check_archived_decisions(root, checkpoint, published)


def checked_candidates(root, checkpoint, published=None):
    """Yield verified rows. Exhaust to check for missing winners; later edits may supersede them."""
    try:
        emitters, by_evidence, matched = {}, {}, set()
        with _sealed(root, checkpoint, "events.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                event = json.loads(line)
                _check_decision(checkpoint, event)
                if event["status"] != "accepted" or not _emitter(event):
                    continue
                event_id = event["event_id"]
                _require(event_id and event_id not in emitters, "nonunique emitting Step1 event")
                emitters[event_id] = (event["chr"], event["object_id"])
                for eid in event["evidence_ids"]:
                    _require(eid not in by_evidence, "nonunique emitting Step1 evidence")
                    by_evidence[eid] = event
        if published is not None:
            applied = {}
            for event in published:
                _check_decision(checkpoint, event)
                if _emitter(event):
                    applied[event["event_id"]] = (event["chr"], event["object_id"])
            _require(emitters == applied,
                     "published Step1 edits differ from emitting Step1 events")
        with _sealed(root, checkpoint, "candidates.tsv").open(encoding="utf-8", newline="") as stream:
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
    else:
        _check_archived_decisions(root, checkpoint, published)
