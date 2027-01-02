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

from anthill.communication.tools import (
    MESSAGE_TOOLS,
    HandoffReferencesDenied,
    communication_rejection,
)
from anthill.context.feedback import REPEATED_DENIAL, action_identity, rejection_signature
from anthill.context.material_ranges import Ranges, Source, Span
from anthill.context.tools import PERMISSION_GUIDANCE as CONTEXT_GUIDANCE
from anthill.contracts.references import ReferenceIssue
from anthill.evidence.coverage import range_gaps
from anthill.evidence.observations import OBSERVATION_READ_ACTIONS, OBSERVATION_SEARCH_ACTIONS
from anthill.evidence.raw_outputs import OBSERVATION_WINDOW_BYTES
from anthill.evidence.tools import PERMISSION_GUIDANCE as EVIDENCE_GUIDANCE
from anthill.host.cognition_refs import public_refs
from anthill.host.history import CANCEL_EVENTS, COGNITION_WRITE_TOOLS
from anthill.host.policy import ReportReferencesDenied
from anthill.host.tools import ACTIONS, tool_arguments
from anthill.host.validation import protocol_issue, rejection_result, validation_detail
from anthill.network.tools import (
    PERMISSION_GUIDANCE as NETWORK_GUIDANCE,
    denied_cli_key,
    new_observation,
)
from anthill.reasoning.graph import load_task_graph
from anthill.topology.tools import TOPOLOGY_WRITE_EVENTS
from anthill.tools.feedback import action_result


READ_BLOCK_ROUNDS = 5
READ_RECOVERY_ROUNDS = 10
NO_PROGRESS_LIMIT = READ_BLOCK_ROUNDS + READ_RECOVERY_ROUNDS


def topology_changed(event):
    return (event.get("runtime_facts") or {}).get("topology_changed") is True

# Stage at which each legacy interpretation block is deleted.
REMOVAL_CONDITIONS = {
    "material_read_facts": "M6 (read_observation/read_cli/search_observations/recall_context)",
    "communication_result_fields": "M7 (request/report/handoff/inform/cancel_request/wait)",
    "feedback_error_enrichment": "M2-M7 per migrated tool; delete with the last old tool",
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
    "FINALIZATION_NO_REQUEST": "FINALIZING: use existing reports and evidence. Do not start a new request.",
    "FINALIZATION_NO_HYPOTHESIS": "FINALIZING: only revise an existing hypothesis with its exact ref.",
    "FINISH_ROOT_REQUIRED": "Only the main investigation can finish. Report your findings "
                            "to the requesting agent.",
    "POLICY_DENIED": "This action is unavailable in your current scope. Choose a tool from "
                     "the current menu and use only authorized inputs.",
}
PUBLIC_PERMISSION_GUIDANCE = EVIDENCE_GUIDANCE | NETWORK_GUIDANCE | CONTEXT_GUIDANCE


def material_action(action):
    """Legacy read that can supply new raw material to the current context."""
    if action["outcome"] == "EXECUTED" and "feedback" in action:
        from anthill.evidence.delivery import feedback_material

        return any(feedback_material(action))
    if action["outcome"] == "EXECUTED" and (action.get("runtime_facts") or {}).get("material_ref"):
        return True
    result = action.get("result")
    if action["outcome"] != "EXECUTED" or not isinstance(result, dict):
        return False
    name = action["name"]
    return (
        name in OBSERVATION_SEARCH_ACTIONS
        or name in OBSERVATION_READ_ACTIONS and result.get("status") == "OK"
        or (name == "read_cli" and result.get("status") == "SUCCEEDED"
            and not result.get("error_code"))
    )


def material_meaningful(action):
    """Whether a legacy read result represents newly delivered bytes, not a cache echo."""
    result = action.get("result")
    return not isinstance(result, dict) or result.get("raw_delivery") != "ALREADY_VISIBLE"


def uses_paged_material(action):
    """Recalled interaction pages do not introduce raw material ranges."""
    return action["name"] == "recall_context"


def paged_material(tx, case_id, action, prior):
    return Ranges()


DIAGNOSTIC_WRITES = COGNITION_WRITE_TOOLS | TOPOLOGY_WRITE_EVENTS | {
    "record_evidence", "update_ledger", "save_diagnosis", "record_claims",
}


def diagnostic_progress(event) -> bool | None:
    """True for committed changes, False for explicit no-ops, None for unproven effects."""
    name = event["name"]
    if event["outcome"] != "EXECUTED" or name not in DIAGNOSTIC_WRITES:
        return None
    facts = event.get("runtime_facts") or {}
    result = action_result(event) or {}
    status = result.get("status")
    if name in COGNITION_WRITE_TOOLS:
        changed = facts.get("cognition_changed", False)
        assert type(changed) is bool
        if name == "update_claim" and status == "PARTIAL_SUCCESS":
            return changed
    elif name in TOPOLOGY_WRITE_EVENTS:
        changed = topology_changed(event)
    elif name == "record_evidence":
        changed = bool(facts.get("created_refs"))
    elif name == "update_ledger":
        changed = status in {"UPDATED", "CREATED"}
    elif name == "save_diagnosis":
        changed = status == "SAVED"
    else:  # Legacy record_claims
        changed = status == "RECORDED"
    if changed:
        return True
    return False if status == "UNCHANGED" else None


def recovery_progress(event):
    """A legacy accepted/executed action advanced communication or investigation state."""
    if event["outcome"] == "ACCEPTED":
        return not event.get("reused") and event["name"] in CANCEL_EVENTS | {
            "request", "report", "inform", "handoff",
        }
    if event["outcome"] != "EXECUTED":
        return False
    if event["name"] in DIAGNOSTIC_WRITES:
        return diagnostic_progress(event) is True
    if event["name"] in {
        "read_cli", "load_skill", "list_commands", "query_topology", "trace_path", "recall_context",
        "search_evidence", "wait", "finish_diagnosis", "bash",
    }:
        return False
    if "feedback" in event and event["name"] in OBSERVATION_READ_ACTIONS | {"read_evidence"}:
        return False
    if event.get("status") == "UNCHANGED":
        return False
    result = action_result(event)
    if event["name"] in OBSERVATION_SEARCH_ACTIONS:
        return False  # A locator is not newly delivered raw material.
    if not isinstance(result, dict):
        return True
    legacy_reuse = event["name"] in OBSERVATION_READ_ACTIONS and result.get("reused")
    if result.get("_redelivered", legacy_reuse):
        return False
    return not (
        result.get("status") in {"REJECTED", "FAILED", "READ_FAILED", "UNCHANGED",
                                 "ALREADY_VISIBLE", "REUSED_QUERY", "ALL_OBSERVATION_TEXT_DELIVERED"}
        or str(result.get("status", "")).startswith(("ARCHIVE_", "TOOL_ERROR"))
        or result.get("raw_delivery") == "ALREADY_VISIBLE"
        or result.get("reused_result")
    )


def _source_identity(source, by_id):
    observation = by_id.get(source.observation_id)
    if (observation and observation.case_id == source.case_id
            and any(ref.stream == source.stream and ref.digest == source.blob_digest
                    for ref in observation.outputs)):
        return (observation.case_id, observation.device, observation.command,
                source.stream, source.blob_digest)
    # Without verified source facts, never merge distinct observations.
    return (source.case_id, source.observation_id, None, source.stream, source.blob_digest)


def canonical_material(ranges, by_id):
    """Compare verified bytes by their origin, retaining IDs when origin is unknown."""
    return Ranges(Span(Source(s.source.case_id, repr(_source_identity(s.source, by_id)),
                              s.source.blob_digest, s.source.stream), s.start, s.end)
                  for s in ranges.spans)


def material_progress(action, prior, delta, *, by_id):
    """Progress fact for one material action within an existing read basis."""
    if action["name"] == "query_topology":
        return False
    if material_action(action):
        return bool(canonical_material(delta, by_id) - canonical_material(prior.seen, by_id))
    return recovery_progress(action)


def scoping_progress(event, *, by_id, seen, archive_intervals):
    """Whether one committed legacy action provided new material for Scoping idle."""
    if event["outcome"] != "EXECUTED":
        return False
    result = action_result(event)
    if not isinstance(result, dict):
        return False
    name = event["name"]
    reset = False
    if name == "bash":
        key = lookup_key(None, event)
        if not key or key in seen or not event["runtime_facts"]["nonempty"]:
            return False
        seen.add(key)
        return True
    if "feedback" in event:
        from anthill.evidence.delivery import feedback_material

        for row, _ in feedback_material(event):
            observation = by_id.get(row["observation_id"])
            if observation and observation.status != "SUCCEEDED":
                continue
            if not observation:
                key = (None, row["observation_id"], None, row["stream"], row["_archive_digest"])
            else:
                key = _source_identity(Source(observation.case_id, row["observation_id"],
                                              row["_archive_digest"], row["stream"]), by_id)
            ranges = archive_intervals.setdefault(key, [])
            start, end = row["start_byte"], row["end_byte"]
            reset |= bool(range_gaps((start, end), ranges))
            ranges.append((start, end, ""))
        return reset or name in TOPOLOGY_WRITE_EVENTS and topology_changed(event)
    new_region = None
    if name in OBSERVATION_READ_ACTIONS | {"read_cli"} and "text" in result:
        observation = by_id.get(result.get("observation_id"))
        digest = result.get("_archive_digest")
        start, end = result.get("start_byte"), result.get("end_byte")
        if (digest and result.get("observation_id") and type(start) is int and type(end) is int
                and 0 <= start < end
                and (not observation or observation.status == "SUCCEEDED")):
            key = (_source_identity(Source(observation.case_id, result["observation_id"], digest,
                                           result.get("stream")), by_id) if observation else
                   (None, result["observation_id"], None, result.get("stream"), digest))
            ranges = archive_intervals.setdefault(key, [])
            new_region = bool(range_gaps((start, end), ranges))
            ranges.append((start, end, ""))
    if name == "read_cli":
        if new_observation(result):
            # A refreshed request can produce the same capture under a new observation ID.
            observation = by_id.get(result["observation_id"])
            digest = result.get("_archive_digest")
            if not digest and observation:
                digest = next((ref.digest for ref in observation.outputs
                               if ref.stream == "stdout"), None)
            if observation and digest and any(ref.stream == "stdout" and ref.digest == digest
                                              for ref in observation.outputs):
                key = (name, observation.case_id, observation.device, observation.command, digest)
            else:
                key = (name, result["observation_id"])
            if key not in seen:
                reset = True
                seen.add(key)
        if ref := result.get("material_ref"):
            seen.add(ref)
    elif name in TOPOLOGY_WRITE_EVENTS and topology_changed(event):
        reset = True
    elif name in OBSERVATION_READ_ACTIONS:
        ref = result.get("material_ref")
        observation = by_id.get(result.get("observation_id"))
        if observation and observation.status != "SUCCEEDED":
            return False
        if (ref and ref not in seen and new_region is not False
                and not result.get("reused_result")
                and not result.get("_redelivered", result.get("reused"))
                and result.get("raw_delivery") != "ALREADY_VISIBLE"
                and result.get("status") not in {"ALREADY_VISIBLE", "REUSED", "FAILED"}):
            reset = True
            seen.add(ref)
    return reset


def lookup_key(call, event):
    """Stable information on a successful lookup, independent of delivery labels."""
    if event["outcome"] != "EXECUTED":
        return None
    name = event["name"]
    result = action_result(event)
    if not isinstance(result, dict):
        return None
    facts = event.get("runtime_facts") or {}
    status = result.get("status")
    if name == "bash" and status == "COMPLETED" and facts.get("stdout"):
        value = (result["snapshot_id"], facts["stdout"])
    elif name == "search_observations" and status in {"SUCCEEDED", "UNCHANGED"}:
        sources = facts.get("search_sources")
        matches = result.get("matches")
        if (not isinstance(sources, list) or not sources or not isinstance(matches, list)
                or not all(source.get("archive_revision") and source.get("blob_digest")
                           for source in sources)):
            return None
        hits = [{k: v for k, v in hit.items() if k != "text"} for hit in matches]
        value = (action_identity(call)[0], sources, hits, result.get("next_page"),
                 result.get("truncated"))
    elif (name == "search_evidence" and status in {"SUCCEEDED", "UNCHANGED"}
          and facts.get("search_key") and isinstance(result.get("matches"), list)):
        value = (facts["search_key"], result.get("matches"), result.get("next_after"))
    elif name in {"query_topology", "trace_path"} and status == "CANDIDATES":
        value = (action_identity(call)[0], result["derived"])
    elif name == "query_topology" and status == "SUCCEEDED":
        value = (action_identity(call)[0], result["nodes"], result["edges"], result["truncated"])
    elif name == "list_commands" and "commands" in result:
        value = (result["device"], result["commands"])
    elif name == "load_skill" and status == "LOADED":
        value = result
    else:
        return None
    return name, sha256(dumps(value, sort_keys=True).encode()).digest()


def verifier_action_fact(event, calls):
    """Return (accepted, key) for one action during repeated-verifier stall detection."""
    result = action_result(event)
    if event["name"] == "bash" and (key := lookup_key(None, event)):
        return True, ("REPEATED_SEARCH", key)
    if (event["name"] == "search_observations" and event["outcome"] == "EXECUTED"
            and isinstance(result, dict) and "feedback" in event
            and result.get("status") in {"SUCCEEDED", "UNCHANGED"}):
        call = calls().get((event["turn"], event["ordinal"]))
        key = lookup_key(call, event) if call else None
        return (True, ("REPEATED_SEARCH", key)) if key else (False, None)
    if (event["name"] in OBSERVATION_SEARCH_ACTIONS and event["outcome"] == "EXECUTED"
            and isinstance(result, dict) and result.get("status") == "REUSED_QUERY"):
        return True, ("REPEATED_SEARCH", result["observation_id"], result["archive_revision"],
                      tuple(result["scanned_range"]), result.get("next_cursor"))
    if event.get("reason_code") == "COMMAND_FAMILY_DENIED":
        if not (key := denied_cli_key(event, calls())):
            return False, None
        return True, ("REPEATED_COMMAND_DENIAL", *key)
    return False, None


def visible_repeat(call, feedback, facts):
    """Both tools certify full coverage before returning a no-content receipt."""
    name = call["function"]["name"]
    if name not in {"read_cli", "read_observation"} or feedback.get("status") != "UNCHANGED":
        return False
    oid = feedback.get("observation_id")
    ranges = (facts or {}).get("reuse_ranges")
    if name == "read_cli":
        lines = [feedback["lines_read"]] if feedback.get("lines_read") else None
    else:
        lines = feedback.get("line_ranges")
        if action_identity(call)[1].get("observation_id") != oid:
            return False
    return bool(oid and lines and ranges and len(lines) == len(ranges) and all(
        row.get("observation_id") == oid and row.get("_archive_digest")
        and row.get("stream") == "stdout"
        and 0 <= row.get("start_byte", -1) < row.get("end_byte", -1)
        for row in ranges
    ))


def read_guard_item(call, event, count):
    """Legacy receipts require a complete, previously delivered window."""
    if count < 3 or event["outcome"] != "EXECUTED" or "feedback" in event:
        return None
    result = event.get("result") or {}
    if (result.get("status") != "OK"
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
    """Wrap an old-contract tool's wire result."""
    return {"result": value}


def has_guarded_read(tools):
    return "read_observation" in tools or "read_cli" in tools


def validation_rejection(tx, case_id, name, args, error, schema):
    """Legacy validation rejection plus tool-specific corrective detail."""
    argument_issue = protocol_issue(args, schema)
    feedback = {
        "outcome": "REJECTED", "reason_code": "INVALID_ACTION",
        "detail": validation_detail(error, schema, redact_unknown=True),
    }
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
    return feedback, argument_issue


def permission_rejection(name, args, error):
    """Legacy permission denial with scope-specific field correction."""
    code = str(error)
    guidance = PUBLIC_PERMISSION_GUIDANCE.get(code)
    feedback = {"outcome": "REJECTED", "reason_code": code if guidance else "POLICY_DENIED"}
    if name == "read_cli" and code.startswith((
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
        field = {"read_observation": "observation", "list_commands": "device"}.get(name)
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
    if isinstance(error, HandoffReferencesDenied):
        feedback["detail"] = error.detail
    elif isinstance(error, ReportReferencesDenied):
        state = load_task_graph(tx, case_id, actor)
        aliases = {ref: short for short, ref in state.communication_ids().items()} if state else {}
        feedback["detail"] = public_refs([
            {"stage": "REFERENCE_VALIDATION", "field_path": issue.field,
             "message": issue.guidance, "reference": issue.ref,
             **({"conflicts": issue.details["conflicts"]}
                if issue.code == "REPORT_SELF_REFUTATION_CONFLICT" else {})}
            for issue in error.issues
        ], aliases)
    elif isinstance(error, ReferenceIssue):
        detail = {"stage": "REFERENCE_VALIDATION", "field_path": error.field[:160],
                  "message": error.guidance[:480] or "Select an authorized, delivered reference."}
        if name in {"request", "inform", "handoff", "report", "read_cli"} and error.ref:
            detail["reference"] = error.ref[:160]
        if name == "read_cli" and "current_ref" in error.details:
            detail["current_ref"] = error.details["current_ref"]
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
        elif code in REJECTION_GUIDANCE:
            feedback["guidance"] = REJECTION_GUIDANCE[code]
    if name in {"read_cli", "cancel_request"} and feedback["outcome"] == "REJECTED":
        if "result" not in feedback:
            feedback["result"] = rejection_result(feedback)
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
