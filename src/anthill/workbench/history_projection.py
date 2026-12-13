"""Identify source references actually present in a projected request or historical argument."""

from collections.abc import Callable, Iterable, Sequence
from json import JSONDecodeError, dumps, loads

from anthill.communication.delivery import report_wire
from anthill.communication.messages import (
    ReportEnvelope,
    VerificationReport,
    VerificationReportPayload,
)
from anthill.contracts.observations import OutputStream
from anthill.reasoning.versions import canonical_ref

_REPORT_SOURCES = {
    "basis_refs", "claim_versions", "material_refs", "observation_refs", "reviewed_report_refs",
}

_REFERENCE_FIELDS = {
    "id",
    "message_id",
    "communication_ref",
    "binding_refs",
    "ingress_binding_refs",
    "alias_refs",
    "after_report_ref",
    "ref",
    "version_ref",
    "source",
    "target",
    "source_ref",
    "report_ref",
    "endpoint_ref",
    "report_observation_refs",
    "address_observation_refs",
    "anchor_refs",
    "resolves",
    "target_ref",
    "reviewed_refs",
    "observation",
    "evidence",
    "span",
    "observation_id",
    "capture_ref",
    "evidence_id",
    "evidence_ref",
    "span_id",
    "span_ref",
    "refs",
    "material_refs",
    "supports",
    "refutes",
    "basis_refs",
    "observation_ids",
    "observation_refs",
    "evidence_refs",
    "span_refs",
    "receipt_refs",
    "source_captures",
    "topology_refs",
    "report_refs",
    "reviewed_report_refs",
    "eligible_hva_report_refs",
    "full_mechanism_refutation_refs",
}


def scan_projected_sources(
    value: object, *, known_reports: dict[str, VerificationReport], source: Callable,
    observation_ids: set[str], archive_ids: set[tuple[str, OutputStream, str, int | None]],
    sent_windows: set[str], skill_slices: set[tuple[str, str, str, str]], host: bool = False,
) -> None:
    """Scan typed slots only; a producer's exact REPORT is not a recipient raw grant."""
    def scan(obj: object, *, refs: bool = False, host: bool = False, graph: bool = False) -> None:
        if isinstance(obj, (list, tuple)):
            for row in obj:
                scan(row, refs=refs, host=host, graph=graph)
        elif isinstance(obj, str):
            if refs:
                source(obj, graph_provenance=graph)
        elif isinstance(obj, dict):
            if isinstance(obs := obj.get("observation_id"), str):
                observation_ids.add(obs)
                for row in (obj, *obj.get("raw_output_refs", ())):
                    digest = row.get("blob_digest", row.get("digest"))
                    stream = row.get("stream")
                    if isinstance(digest, str) and stream in ("stdout", "stderr"):
                        archive_ids.add((obs, stream, digest, row.get("captured_bytes")))
                        if isinstance(receipt := row.get("receipt_id"), str):
                            sent_windows.add(receipt)
            if all(
                isinstance(obj.get(key), str)
                for key in ("skill_id", "section_id", "skill_version", "content_digest")
            ):
                skill_slices.add(
                    tuple(
                        obj[key]
                        for key in (
                            "skill_id",
                            "section_id",
                            "skill_version",
                            "content_digest",
                        )
                    )
                )
            scoped_report = (
                report_wire(known_reports[ref])
                if isinstance((ref := obj.get("report_ref")), str) and ref in known_reports
                else {}
            )
            exact_report = bool(scoped_report) and all(
                key in obj and obj[key] == value for key, value in scoped_report.items()
            )
            for key, item in obj.items():
                if key in {"text", "content", "invalid_refs", "requested_refs", "decisions"}:
                    continue
                # Exact producer provenance in a REPORT is governed by the
                # complete recursive REPORT disclosure gate below. The
                # receiver is not expected to own the producer's Receipt.
                if exact_report and key in _REPORT_SOURCES:
                    continue
                scan(item, refs=key in _REFERENCE_FIELDS, host=host,
                     graph=graph or (host and key == "cognition_graph"))

    scan(value, host=host)



def prior_role_interactions(interactions: list[dict]) -> tuple[dict, ...]:
    """Project the existing bounded summary without raw text, receipts or earlier grants."""
    return tuple(
        {k: row[k] for k in ("tool", "status", "executed", "code", "committed") if k in row}
        for row in interactions[-16:]
    )


def suppress_current_cognition_duplicates(current: dict, results: Sequence[dict]) -> None:
    """An exact version's current tool result need not repeat in the current Workbench."""
    workbench = current.get("context_pack", current.get("context", {}))
    feedbacks = [
        result.get("evidence_access_feedback") for result in (current, workbench, *results)
    ]
    explicit = {
        (node["ref"], node.get("version_ref")): node
        for feedback in feedbacks if isinstance(feedback, dict)
        for node in (feedback.get("cognition_graph") or {}).get("nodes", ())
        if node.get("version_ref")
    }
    for node in (
        *(workbench.get("cognition_graph") or {}).get("nodes", ()),
        *(workbench.get("epistemic_state") or {}).get("hypotheses", ()),
    ):
        if dedicated := explicit.get((node["ref"], node.get("version_ref"))):
            for field in ("mechanism", "rationale", "statement"):
                if field in dedicated and node.get(field) == dedicated[field]:
                    node.pop(field, None)


def historical_tool_data(value: object) -> object:
    if isinstance(value, list):
        return [historical_tool_data(item) for item in value]
    if not isinstance(value, dict):
        return value
    if {"observation_id", "stream", "start_byte", "end_byte", "text"} <= value.keys():
        return {
            **{key: historical_tool_data(item) for key, item in value.items() if key != "text"},
            "text_omitted": "HISTORICAL_RAW_PAYLOAD",
        }
    return {key: historical_tool_data(item) for key, item in value.items()}


def _interaction_selectors(value: object) -> set[str]:
    if isinstance(value, dict):
        found = set()
        comparable = {
            "ref", "device", "capture_ref", "observation_id", "observation_refs",
            "observation_ids", "relation_ref", "node_ref", "device_id", "version_ref",
            "evidence_ref", "target_hypotheses", "report_ref", "reviewed_report_refs",
        }
        for key, item in value.items():
            if key in comparable:
                if isinstance(item, str):
                    found.update((item, canonical_ref(item)))
                elif isinstance(item, list):
                    found.update(ref for ref in item if isinstance(ref, str))
                    found.update(canonical_ref(ref) for ref in item if isinstance(ref, str))
            if isinstance(item, (dict, list)):
                found.update(_interaction_selectors(item))
        return found
    if isinstance(value, list):
        return {ref for item in value for ref in _interaction_selectors(item)}
    return set()


def recalled_interaction(
    messages: Sequence[dict], invocation: str, *, explicit: bool, selectors: set[str] | None,
    history_arguments: Callable,
) -> dict | None:
    """Project a single authorized exchange without recursively replaying a recall."""
    assistant, *tools = messages
    outcomes = []
    found = set()
    has_recall = False
    for call in assistant.get("tool_calls", ()):
        try:
            args = loads(call["function"]["arguments"])
            request = args.get("request", {}) if isinstance(args, dict) else {}
            has_recall |= isinstance(request, dict) and request.get("operation") == "recall"
            if isinstance(args, dict):
                args = history_arguments(args)
            found.update(_interaction_selectors(args))
        except JSONDecodeError:
            pass
    if has_recall and not explicit:
        return None
    for tool in tools:
        payload = loads(tool["content"])
        feedback = payload.get("evidence_access_feedback")
        if isinstance(feedback, dict) and feedback.get("operation") == "recall":
            # Preserve the actual recall request/outcome, not a recursive replay of it.
            payload = {**payload, "evidence_access_feedback": {
                key: value for key, value in feedback.items()
                if key in {"operation", "status", "code", "target"}
            }, "nested_recall_omitted": True}
        outcomes.append({"tool_call_id": tool["tool_call_id"], "result": payload})
        found.update(_interaction_selectors(payload))
    if selectors is not None and not selectors.intersection(found):
        return None
    return {
        "invocation": invocation, "historical": True,
        "assistant": assistant, "outcomes": outcomes,
    }


def prior_verification_scopes(messages: Iterable, bindings: Iterable) -> list[dict]:
    # Advertise only the scope of our own prior reports for the currently
    # authorized candidate. Re-evaluate each new request independently.
    targets = {row.hypothesis.ref for row in bindings}
    prior_scopes = [
        {"ref": item.target_ref, "mechanism_version": item.target_version,
         "coverage": item.coverage}
        for envelope in messages
        if isinstance(envelope, ReportEnvelope)
        and isinstance(item := envelope.payload, VerificationReportPayload)
        and item.target_ref in targets
    ]
    return prior_scopes[-8:]


def initial_tool_history(sent_batch: Sequence[dict]) -> Iterable[dict]:
    """Label previous deliveries without mutating the original archived frame."""
    for sent in sent_batch:
        previous = loads(sent["content"])
        feedback = previous.get("evidence_access_feedback")
        if isinstance(feedback, dict) and (
            "ranges_in_this_request" in feedback or feedback.get("operation") == "query_topology"
        ):
            # Actual initial send is retained in the private audit.
            # Keep its factual outcome, but label delivery details as past.
            feedback["delivery_context"] = "HISTORICAL_REQUEST"
            if associations := feedback.pop("reference_associations", ()):
                # A derived candidate view is not a replayable current proof.
                # Retain the historical negative outcome against its original
                # referenced report, but never replay old candidate endpoints
                # as current authority. The complete sent result is archived.
                reports = {row["id"] for row in feedback.get("references", ())}
                negatives = [
                    row["report_ref"] for row in associations
                    if row["match_status"] == "NO_VISIBLE_MATCH" and row["report_ref"] in reports
                ]
                if negatives:
                    feedback["historical_no_visible_match_for"] = negatives
                feedback["association_details"] = "USE_CURRENT_TOPOLOGY"
            sent = {**sent, "content": dumps(previous, ensure_ascii=False)}
        yield sent


def detached_sources(feedback: dict, *, omit_empty: bool = False) -> dict:
    """Archive the tool outcome and window identities without copying raw text."""
    sources = [
        {key: value for key, value in window.items() if key != "text"}
        for window in feedback.get("windows", ())
    ]
    result = {key: value for key, value in feedback.items() if key != "windows"}
    if sources or not omit_empty:
        result["window_source_refs"] = sources
    return result
