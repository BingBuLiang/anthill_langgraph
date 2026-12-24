"""Legacy-contract boundary for Host execution facts and feedback enrichment.

Business components already record durable execution facts (journal events,
material delivery, transaction state). Old-contract tools still expose their
effect through tool-name-specific result fields; every such read is kept in
this module so Progress Policy in ``host.loop`` and dispatch orchestration only
consume generic facts.

Removal conditions are listed per tool family. Each block is deleted when the
named migration stage moves that tool to ToolFeedback + registration metadata;
no parallel new/legacy progress framework is introduced.
"""

from hashlib import sha256
from json import dumps
from re import fullmatch

from anthill.case.ledger import LedgerRejected
from anthill.case.tools import (
    diagnosis_validation,
    finish_validation,
    result_reference,
    result_rejection,
)
from anthill.communication.tools import (
    MESSAGE_TOOLS,
    HandoffReferencesDenied,
    communication_rejection,
)
from anthill.context.feedback import REPEATED_DENIAL, rejection_signature
from anthill.context.history import historical_sources
from anthill.context.material_ranges import Ranges, Source, Span
from anthill.context.tools import PERMISSION_GUIDANCE as CONTEXT_GUIDANCE
from anthill.contracts.references import ReferenceIssue
from anthill.evidence.coverage import range_gaps
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS, OBSERVATION_SEARCH_ACTIONS
from anthill.evidence.raw_outputs import OBSERVATION_WINDOW_BYTES
from anthill.evidence.search import SearchSourcesDenied
from anthill.evidence.tools import (
    PERMISSION_GUIDANCE as EVIDENCE_GUIDANCE,
    EvidenceRangeError,
    ReadObservation,
    explain_empty_range,
)
from anthill.host.history import CANCEL_EVENTS, COGNITION_WRITE_TOOLS
from anthill.host.policy import authorized_stdout
from anthill.host.tools import ACTIONS, tool_arguments
from anthill.host.validation import protocol_issue, rejection_result, validation_detail
from anthill.network.tools import (
    PERMISSION_GUIDANCE as NETWORK_GUIDANCE,
    denied_cli_key,
    new_observation,
)
from anthill.reasoning.tools import cognition_reference, cognition_rejection
from anthill.topology.tools import TOPOLOGY_WRITE_EVENTS, structure_changed

# Stage at which each legacy interpretation block is deleted.
REMOVAL_CONDITIONS = {
    "material_read_facts": "M6 (read_observation/read_cli/search_observations/recall_context)",
    "evidence_result_fields": "M2 (record_evidence/inspect_evidence/search_evidence)",
    "cognition_and_ledger_result_fields": "M3 (record_hypotheses/revise_hypothesis/"
                                          "record_claims/update_ledger)",
    "topology_result_fields": "M4 (record_topology/correct_topology)",
    "communication_result_fields": "M5 (request/report/handoff/inform/cancel_request/"
                                   "save_diagnosis/finish_diagnosis/wait)",
    "feedback_error_enrichment": "M2-M6 per migrated tool; delete with the last old tool",
}

REJECTION_GUIDANCE = {
    "HANDOFF_REQUIRED": "Only handoff is available this turn. Call handoff with receiver GDA "
                        "and physical topology references. Use references: [] if none.",
    "STATIC_REPLAY_CATALOG_UNAVAILABLE": "No command catalog is available for this device. "
                                         "Use existing observations or another readable device.",
    "MODEL_CASE_CONTEXT_CHANGED": "The case changed after this turn began. Review the latest "
                                  "case context before submitting an updated action.",
    "TOPOLOGY_CONTEXT_CHANGED": "The topology changed after this turn began. Refresh the "
                                "affected nodes and edges with query_topology before retrying.",
    "ARCHIVE_INVALID_UTF8_RANGE": "The range splits a UTF-8 character. Use complete lines.",
    "ARCHIVE_SOURCE_CHANGED": "The captured output changed. Obtain a current observation.",
    "FINISH_ROOT_REQUIRED": "Only the main investigation can finish. Report your findings "
                            "to the requesting agent.",
    "POLICY_DENIED": "This action is unavailable in your current scope. Choose a tool from "
                     "the current menu and use only authorized inputs.",
}
PUBLIC_PERMISSION_GUIDANCE = EVIDENCE_GUIDANCE | NETWORK_GUIDANCE | CONTEXT_GUIDANCE


def material_action(action):
    """Legacy read that can supply new raw material to the current context."""
    result = action.get("result")
    if action["outcome"] != "EXECUTED" or not isinstance(result, dict):
        return False
    name = action["name"]
    return (
        name in OBSERVATION_SEARCH_ACTIONS
        or name in OBSERVATION_READ_ACTIONS and result.get("status") == "OK"
        or (name == "read_cli" and result.get("status") == "SUCCEEDED"
            and not result.get("error_code"))
        or name == "inspect_evidence" and result.get("text") is not None
        or (name == "recall_context" and "_interaction_page" in result
            and result["target"]["ref"].startswith("historical:"))
    )


def material_meaningful(action):
    """Whether a legacy read result represents newly delivered bytes, not a cache echo."""
    result = action.get("result")
    return not isinstance(result, dict) or result.get("raw_delivery") != "ALREADY_VISIBLE"


def material_meaningful(action):
    """Whether a legacy read result represents newly delivered bytes, not a cache echo."""
    result = action.get("result")
    return not isinstance(result, dict) or result.get("raw_delivery") != "ALREADY_VISIBLE"


def uses_paged_material(action):
    """Historical page addressing is decided inside the legacy result payload."""
    result = action.get("result") or {}
    return result.get("status") == "HISTORICAL_ONLY" or action["name"] == "recall_context"


def paged_material(tx, case_id, action, prior):
    """Available ranges for a legacy historical page or recalled interaction page."""
    result = action["result"]
    page = result
    if action["name"] == "recall_context":
        events = tx.actor_events(case_id, action["actor"], kinds=("action",))
        pages = historical_sources([*events, (None, action)])
        page = pages.get((action["turn"], action["ordinal"]))
        if not page:
            return Ranges()
    span = tx.span(case_id, page["evidence_id"])
    source = Source(case_id, span.observation_id, span.blob_digest, span.stream)
    return Ranges([Span(source, *page["byte_range"])]) - prior.visible


def recovery_progress(event):
    """A legacy accepted/executed action advanced communication or investigation state."""
    if event["outcome"] == "ACCEPTED":
        return not event.get("reused") and event["name"] in CANCEL_EVENTS | {
            "request", "report", "inform", "handoff",
        }
    if event["outcome"] != "EXECUTED" or event.get("status") == "UNCHANGED":
        return False
    result = event.get("result")
    if event["name"] in TOPOLOGY_WRITE_EVENTS:
        return isinstance(result, dict) and structure_changed(result)
    if event["name"] in OBSERVATION_SEARCH_ACTIONS:
        return False  # A locator is not newly delivered raw material.
    if not isinstance(result, dict):
        return True
    legacy_reuse = event["name"] in OBSERVATION_READ_ACTIONS and result.get("reused")
    if result.get("_redelivered", legacy_reuse):
        return False
    if event["name"] == "read_cli" and (
        result.get("error_code") or result.get("cli_status") not in {None, "OUTPUT_PRESENT"}
    ):
        return False
    return not (
        result.get("status") in {"REJECTED", "FAILED", "READ_FAILED", "UNCHANGED",
                                 "ALREADY_VISIBLE", "REUSED_QUERY", "ALL_OBSERVATION_TEXT_DELIVERED"}
        or str(result.get("status", "")).startswith(("ARCHIVE_", "TOOL_ERROR"))
        or result.get("raw_delivery") == "ALREADY_VISIBLE"
        or result.get("reused_result")
    )


def material_progress(action, prior, delta):
    """Progress fact for one material action within an existing read basis."""
    if action["name"] == "query_topology":
        return False
    if material_action(action):
        if action["name"] == "read_cli" and new_observation(action["result"]):
            return True
        return bool(delta - prior.seen)
    return recovery_progress(action)


def scoping_progress(event, *, by_id, seen, archive_intervals):
    """Whether one committed legacy action provided new material for Scoping idle."""
    if event["outcome"] != "EXECUTED":
        return False
    result = event.get("result")
    if not isinstance(result, dict):
        return False
    name = event["name"]
    reset = False
    new_region = None
    if name in OBSERVATION_READ_ACTIONS | {"read_cli"} and "text" in result:
        observation = by_id.get(result.get("observation_id"))
        digest = result.get("_archive_digest")
        start, end = result.get("start_byte"), result.get("end_byte")
        if (digest and result.get("observation_id") and type(start) is int and type(end) is int
                and 0 <= start < end
                and (not observation
                     or observation.payload.get("cli_status") in {None, "OUTPUT_PRESENT"})):
            key = (result["observation_id"], result.get("stream"), digest)
            ranges = archive_intervals.setdefault(key, [])
            new_region = bool(range_gaps((start, end), ranges))
            ranges.append((start, end, ""))
    if name == "read_cli":
        if new_observation(result):
            # A refreshed request can produce the same capture under a new observation ID.
            request = result.get("request", {})
            observation = by_id.get(result["observation_id"])
            digest = result.get("_archive_digest")
            if not digest and observation:
                digest = sha256(dumps(observation.payload, sort_keys=True).encode()).hexdigest()
            key = (name, request.get("device"), request.get("command"),
                   digest or result["observation_id"])
            if key not in seen:
                reset = True
                seen.add(key)
        if ref := result.get("material_ref"):
            seen.add(ref)
    elif name in TOPOLOGY_WRITE_EVENTS and structure_changed(result):
        reset = True
    elif name == "record_evidence":
        if set(result["evidence_refs"]) - seen:
            reset = True
            seen.update(result["evidence_refs"])
    elif name in OBSERVATION_READ_ACTIONS | {"inspect_evidence"}:
        ref = result.get("material_ref")
        observation = by_id.get(result.get("observation_id"))
        if observation and observation.payload.get("cli_status") not in {None, "OUTPUT_PRESENT"}:
            return False
        if (ref and ref not in seen and new_region is not False
                and not result.get("reused_result")
                and not result.get("_redelivered", result.get("reused"))
                and result.get("raw_delivery") != "ALREADY_VISIBLE"
                and result.get("status") not in {"ALREADY_VISIBLE", "REUSED", "FAILED"}):
            reset = True
            seen.add(ref)
    return reset


def verifier_action_fact(event, calls):
    """Return (accepted, key) for one action during repeated-verifier stall detection."""
    result = event.get("result")
    if (event["name"] in OBSERVATION_SEARCH_ACTIONS and event["outcome"] == "EXECUTED"
            and isinstance(result, dict) and result.get("status") == "REUSED_QUERY"):
        return True, ("REPEATED_SEARCH", result["observation_id"], result["archive_revision"],
                      tuple(result["scanned_range"]), result.get("next_cursor"))
    if event.get("reason_code") == "COMMAND_FAMILY_DENIED":
        if not (key := denied_cli_key(event, calls())):
            return False, None
        return True, ("REPEATED_COMMAND_DENIAL", *key)
    return False, None


def read_guard_item(call, event, count):
    """Build one complete repeated-read guard fact from legacy read_observation output."""
    result = event.get("result") or {}
    if (count < 3 or event["outcome"] != "EXECUTED" or result.get("status") != "OK"
            or not result.get("_redelivered") or result.get("window_truncated")
            or not result.get("_archive_digest")):
        return None
    _, args = tool_arguments(call, {"read_observation"})
    if args.get("byte_range"):
        complete = args["byte_range"] == result.get("byte_range")
    elif result.get("continuation"):
        return None
    elif args.get("lines"):
        complete = args["lines"] == result.get("lines_read")
    else:
        size = result["captured_bytes"]
        complete = size <= OBSERVATION_WINDOW_BYTES and result.get("byte_range") == [0, size]
    if not complete:
        return None
    return {"turn": event["turn"], "ordinal": event["ordinal"], "rounds": count}


def savepointless_action(name):
    """Topology scans charge the Case before the graph delta's own savepoint."""
    return name in {"record_topology", "correct_topology"}


def legacy_executed_feedback(name, value):
    """Old-contract tools wrap their wire result, except save_diagnosis."""
    return value if name == "save_diagnosis" else {"result": value}


def has_guarded_read(tools):
    """The repeated-read guard is triggered by the legacy read_observation menu."""
    return "read_observation" in tools


def visible_repeat(tx, case_id, actor, invocation, args):
    """Only throttle an exact, still valid cache hit covered by this turn's raw receipts."""
    from anthill.evidence.read_reuse import observation_fresh
    from anthill.evidence.sources import delivered_archive_ranges
    from anthill.evidence.windows import cached_window
    from anthill.case.records import current_epochs
    from datetime import UTC, datetime

    proposal = ReadObservation.model_validate(args)
    if tx.pending(case_id, actor):
        return False
    for item in invocation["read_guard"]:
        owner, reply, finished = tx.turn(case_id, item["turn"])
        if owner != actor or not finished:
            continue
        call = reply["tool_calls"][item["ordinal"]]
        _, previous = tool_arguments(call, {"read_observation"})
        prior = ReadObservation.model_validate(previous)
        if proposal.model_dump(exclude={"purpose"}) != prior.model_dump(exclude={"purpose"}):
            continue
        result = tx.actions(case_id, item["turn"])[item["ordinal"]]["result"]
        oid = proposal.observation
        source = tx.observation(case_id, oid)
        if (not authorized_stdout(tx.get(case_id), source)
                or not source.matches_epochs(current_epochs(tx, case_id))
                or not observation_fresh(source, datetime.now(UTC))):
            return False
        ref = next(r for r in source.raw_output_refs if r.stream == "stdout")
        stamp = tx.raw_outputs(case_id).archive_stamp(ref.digest, ref.captured_bytes)
        if ref.digest != result["_archive_digest"] or list(stamp) != result.get("_archive_stamp"):
            return False
        bounds = (result["start_byte"], result["end_byte"])
        selectors = proposal.line_selector() if proposal.lines else {"byte_range": bounds}
        hit = cached_window(tx, case_id, actor, oid, ref, bounds, selectors, stamp)
        if not hit or hit["material_ref"] != result["material_ref"]:
            return False
        visible = delivered_archive_ranges(
            tx, case_id, actor, oid, "stdout", ref.digest, visible_only=True,
        )
        return not range_gaps(bounds, visible)
    return False


def validation_rejection(tx, case_id, name, args, error, schema):
    """Legacy validation rejection plus tool-specific corrective detail."""
    argument_issue = protocol_issue(args, schema)
    feedback = {
        "outcome": "REJECTED", "reason_code": "INVALID_ACTION",
        "detail": validation_detail(
            error, schema, redact_unknown=True,
            report_targets=args["reports"] if name == "save_diagnosis"
            and args.get("kind") == "PARTIAL" and isinstance(args.get("reports"), dict) else (),
        ),
    }
    if name == "save_diagnosis":
        diagnosis_validation(args, feedback)
    elif name == "read_observation":
        explain_empty_range(tx, case_id, args, feedback["detail"])
    return feedback, argument_issue


def malformed_rejection(name, args, error):
    """Legacy malformed tool-call rejection with existing repair guidance."""
    argument_issue = None
    feedback = {"outcome": "REJECTED", "reason_code": "INVALID_ACTION"}
    if error.code in {"json_invalid", "duplicate_json_key"}:
        feedback.update(reason_code=error.code, detail=error.detail)
    elif error.detail:
        feedback["detail"] = error.detail
        if name in ACTIONS and error.code == "INVALID_ACTION":
            argument_issue = protocol_issue(args, ACTIONS[name].model_json_schema())
        # Keep existing repair guidance when a malformed pin fails before domain admission.
        if name == "finish_diagnosis":
            finish_validation(feedback, error)
    return feedback, argument_issue


def permission_rejection(name, args, error):
    """Legacy permission denial with scope-specific field correction."""
    code = str(error)
    guidance = PUBLIC_PERMISSION_GUIDANCE.get(code)
    feedback = {"outcome": "REJECTED", "reason_code": code if guidance else "POLICY_DENIED"}
    if isinstance(error, SearchSourcesDenied):
        feedback.update(detail=error.detail, guidance=error.guidance)
    elif name == "read_cli" and code.startswith((
        "device read denied:", "device not readable:",
    )):
        feedback["detail"] = [{
            "field_path": "device", "device": args["device"],
            "message": "This device is outside the task's read scope. Use readable_devices.",
        }]
    elif name == "read_cli" and code.startswith(("configuration ", "config section ")):
        feedback["detail"] = [{
            "field_path": "command", "device": args["device"],
            "message": "The requested configuration includes restricted sections. "
                       "Choose an authorized narrower command for this device.",
        }]
    elif guidance:
        feedback["guidance"] = guidance
        field = {"inspect_evidence": "ref", "record_evidence": "observation_id",
                 "read_observation": "observation", "list_commands": "device"}.get(name)
        if field and field in args:
            feedback["detail"] = [{"field_path": field, "reference": args[field],
                                   "message": guidance}]
    return feedback


def contract_rejection(tx, case_id, actor, name, args, error):
    """Legacy contract/reference rejection with tool-specific corrective detail."""
    code = getattr(error, "code", str(error).partition(":")[0])
    feedback = {"outcome": "REJECTED", "reason_code": (
        code if isinstance(code, str) and fullmatch("[A-Z][A-Z0-9_]{1,95}", code)
        else "CONTRACT_DENIED"
    )}
    if isinstance(error, EvidenceRangeError):
        feedback["detail"] = [error.detail]
    elif isinstance(error, (HandoffReferencesDenied, LedgerRejected)):
        feedback["detail"] = error.detail
    elif isinstance(error, ReferenceIssue):
        detail = {"stage": "REFERENCE_VALIDATION", "field_path": error.field[:160],
                  "message": error.guidance[:480] or "Select an authorized, delivered reference."}
        if name in {"request", "inform", "handoff", "report", "read_cli"} and error.ref:
            detail["reference"] = error.ref[:160]
        if name == "read_cli" and "current_ref" in error.details:
            detail["current_ref"] = error.details["current_ref"]
        if name in COGNITION_WRITE_TOOLS:
            detail = cognition_reference(error)
        elif name in {"save_diagnosis", "finish_diagnosis"}:
            detail = result_reference(tx, case_id, actor, name, args, error)
        feedback["detail"] = [detail]
    return feedback


def apply_legacy_feedback(tx, case_id, actor, name, args, feedback, previous_denial,
                          *, menu_blocked=False, argument_issue=None):
    """Apply legacy tool-specific error enrichment to one committed action event."""
    if name in MESSAGE_TOOLS and feedback["outcome"] == "REJECTED":
        communication_rejection(feedback, actor, tx, case_id, name, args)
    if (feedback["outcome"] == "REJECTED" and not feedback.get("detail")
            and not feedback.get("guidance")):
        code = feedback["reason_code"]
        if code == "POLICY_DENIED" and menu_blocked:
            feedback["guidance"] = f"{name} is not available this turn. Choose a listed tool."
        elif code == "POLICY_DENIED" and name == "update_ledger":
            feedback["guidance"] = "Only the owner of this diagnostic task can update its ledger."
        elif code in REJECTION_GUIDANCE:
            feedback["guidance"] = REJECTION_GUIDANCE[code]
    if name in {"save_diagnosis", "finish_diagnosis"} and feedback["outcome"] == "REJECTED":
        result_rejection(feedback)
    if name in {"read_cli", "cancel_request"} and feedback["outcome"] == "REJECTED":
        if "result" not in feedback:
            feedback["result"] = rejection_result(feedback)
    if name in COGNITION_WRITE_TOOLS and feedback["outcome"] == "REJECTED":
        cognition_rejection(feedback)
    # Domain guidance may replace details. Preserve it and the structural error together.
    if argument_issue:
        feedback["detail"] = [*feedback.get("detail", ()), argument_issue]
    event = dict(kind="action", actor=actor, name=name, **feedback)
    # Keep the existing protective receipt only after the current admission failed.
    if (previous_denial and event.get("reason_code") in {
        "ARCHIVE_SOURCE_UNAVAILABLE", "EVIDENCE_UNAVAILABLE", "COMMAND_FAMILY_DENIED",
    } and rejection_signature(previous_denial) == rejection_signature(event)):
        event.update(reason_code=REPEATED_DENIAL, guidance=(
            f"Repeated rejection ({event['reason_code']}). Stop repeating this request. "
            "Choose a different valid action now."
        ))
    return {k: v for k, v in event.items() if k not in {"kind", "actor", "name"}}
