"""Verify inherited repair decisions from sealed metadata, never sequence data."""
import csv
import json

from ..common import sha256_file, stable_id
from ..stage_io import DOVETAIL_COMPETITION
from ..structural_support import DOVETAIL, POLICY as REPAIR_POLICY
from .tables import bundle_path, fail, workspace_join


def _require(ok, message):
    if not ok:
        fail("INVALID_REPAIR_AUTHORITY", message)


def current_decision_policy(stage, payload):
    """Pin executable decisions independently of the numerical alignment recipe."""
    return _matches_decision_policy(stage, payload, REPAIR_POLICY)


def previous_decision_policy(stage, payload, *, require_exact_screen=False):
    """Read-only recipes: v18 screened gapped proofs, v19+ also screened exact proofs."""
    versions = (19, 20, 21, 22) if require_exact_screen else (18, 19, 20, 21, 22)
    return any(_matches_decision_policy(stage, payload, dict(REPAIR_POLICY, decision_policy=f'repair_decisions_v{v}'))
               for v in versions)


def _matches_decision_policy(stage, payload, policy):
    from ..repair_common import PATCH_CUT_POLICY, STEP1_CONTROLLER
    if not isinstance(payload, dict) or stage not in ("step1", "step2"):
        return False
    if stage == "step1":
        options = payload.get("fallback_parameters", {})
        if not isinstance(options, dict) or not isinstance(payload.get("validation_parameters"), dict):
            return False
        if (options.get("controller") != STEP1_CONTROLLER or options.get("composer") != "single_working_axis_v1"
                or payload.get("validation_parameters", {}).get("cut_policy") != PATCH_CUT_POLICY):
            return False
    else:
        from ..stage_alignment import REFILL_ADMISSION, REFILL_RANKING
        refill = payload.get('refill_parameters', {})
        if (not isinstance(refill, dict) or refill.get('admission') != REFILL_ADMISSION
                or refill.get('ranking') != REFILL_RANKING):
            return False
        options = payload.get("correction_parameters", {})
    return isinstance(options, dict) and options.get("source_structural_support") == policy


def historical_splice_policy(stage, checkpoint):
    """Recognize the exact preceding recipes for read-only validation, not execution."""
    from ..repair_common import LEGACY_PATCH_CUT_POLICY
    from ..stage_alignment import LEGACY_REFILL_ADMISSION
    payload = checkpoint.get('fingerprint_payload', {})
    if previous_decision_policy(stage, payload):
        return True
    if stage == 'step1':
        return payload.get('validation_parameters', {}).get('cut_policy') == LEGACY_PATCH_CUT_POLICY
    params = payload.get('refill_parameters', {})
    return (stage == 'step2' and params.get('admission') == LEGACY_REFILL_ADMISSION and
            params.get('ranking') == 'tier_identity_per_mille_displacement_unique_live_locus_v2')


def _require_current(checkpoint):
    payload = checkpoint.get("fingerprint_payload", {})
    _require(isinstance(payload, dict), "invalid decision fingerprint payload")
    # Compact non-repair archives have no executable source authority.
    if "source_authorization" in payload:
        stage = checkpoint["stage"]
        _require(current_decision_policy(stage, payload), f"obsolete {stage} decision policy; rerun {stage}")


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


def validate_step2_receipt(root, checkpoint, published=None, *, require_current=True):
    _require(checkpoint.get("stage") == "step2" and checkpoint.get("status") == "success", "invalid Step2 checkpoint")
    if require_current:
        _require_current(checkpoint)
    _check_archived_decisions(root, checkpoint, published)


def checked_candidates(root, checkpoint, published=None, *, require_current=True):
    """Yield verified rows. Exhaust to check for missing winners; later edits may supersede them."""
    if require_current:
        _require_current(checkpoint)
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
                    if row.get('action') == 'patch' and event['source']:
                        from ..repair_common import PATCH_CUT_POLICY
                        policy = checkpoint.get('fingerprint_payload', {}).get('validation_parameters', {})
                        if policy.get('cut_policy') == PATCH_CUT_POLICY:
                            l, r = int(row['trim_left']), int(row['trim_right'])
                            _require(0 <= min(l,r) and max(l,r) <= PATCH_CUT_POLICY['max_trim_per_flank_bp']
                                     and (l, r) == (event['edit']['trim_left'], event['edit']['trim_right'])
                                     and int(row['fill_length']) == event['source']['end']-event['source']['start']+1
                                     and int(row['fill_length']) >= l+r,
                                     'invalid Step1 patch trim or collapsing edit')
                            _require(int(row['target_start'])-l == int(row['input_start'])
                                     and int(row['target_end'])+r == int(row['input_end']),
                                     'Step1 patch cuts do not identify the frozen gap object')
                    if not event["source"] and "source_authorization" in checkpoint.get("fingerprint_payload", {}):
                        edit = event["edit"]
                        _require(row.get("left_line") and row.get("right_line") and row["left_line"] != row["right_line"]
                                 and row.get("error_type") == "type5" and row.get("trim_left") == "0"
                                 and int(row["trim_right"]) == event.get("junction", {}).get("direct_overlap_bp", 0) > 0
                                 and edit.get("replacement_kind") == "none" and edit.get("replacement_length") == 0,
                                 "unproven structural Step1 winner")
                    matched.add(event_id)
                yield row
        _require(matched == emitters.keys(), "emitting Step1 event has no accepted candidate")
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as exc:
        fail("INVALID_REPAIR_AUTHORITY", f"invalid Step1 applied-candidate ledger: {exc}")


def validate_step1_ledger(root, checkpoint, published=None, *, required=False, require_current=True):
    _require(isinstance(checkpoint, dict) and checkpoint.get("stage") == "step1"
             and checkpoint.get("status") == "success", "invalid Step1 checkpoint")
    payload = checkpoint.get("fingerprint_payload", {})
    _require(isinstance(payload, dict), "invalid Step1 fingerprint payload")
    if require_current:
        _require_current(checkpoint)
    # Older non-repair profiles have no candidate ledger. Never skip an applied
    # edit, a current repair receipt, or a declared assignment/backlink policy.
    if (required or "assignment_policy" in payload or "applied_candidate_backlink_version" in payload
            or any(_emitter(e) for e in published or ())
            or workspace_join(root, "grt/evidence/step1/candidates.tsv").is_file()):
        for _ in checked_candidates(root, checkpoint, published, require_current=False):
            pass
    else:
        _check_archived_decisions(root, checkpoint, published)
