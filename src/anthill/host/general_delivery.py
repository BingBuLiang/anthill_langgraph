"""Bind GDA dispatch, actual receipts and source authority to the current response."""

from collections.abc import Callable

from anthill.communication.delivery import (
    confirmed_report_deliveries,
    confirmed_status_delivery,
)
from anthill.communication.scoping import (
    require_scoping_wire,
    scoping_delivery_events,
)
from anthill.contracts.context_pack import (
    KnowledgeSlice,
)
from anthill.contracts.enums import (
    BudgetResource,
    ObservationStatus,
)
from anthill.contracts.errors import (
    ContractViolation,
    DomainError,
    PermissionDenied,
)
from anthill.evidence.coverage import unread_handoffs
from anthill.evidence.decision_basis import evidence_version
from anthill.evidence.receipts import (
    delivered_answer_refs,
    delivered_fact_refs,
    delivered_lookup_ref,
)
from anthill.host.budget import protected_resources, wire_balance
from anthill.host.cognition import require_response_snapshot
from anthill.host.context_projector import DiagnosisContextProjector
from anthill.host.diagnosis_session import DiagnosisSession
from anthill.host.exceptions import ModelCallFailed
from anthill.reasoning.versions import note_cognition_delivery
from anthill.topology.versions import note_topology_delivery, project_topology_material
from anthill.workbench.general import general_handoffs, project_general_windows


def note_general_delivery(
    projector: DiagnosisContextProjector, payload: dict, invocation: str,
    tool_results: tuple[dict, ...] = (), *, bind_history: Callable,
) -> None:
    session = projector.session
    session.general_disclosures.append(bind_history(payload, tool_results))
    wire = payload.get("context_pack", {})
    session.request_cognition_versions.clear()
    note_cognition_delivery(
        session.request_cognition_versions, wire.get("cognition_graph"),
        wire.get("epistemic_state", {}).get("hypotheses", ()),
    )
    feedback = wire.get("evidence_access_feedback")
    note_topology_delivery(session.request_cognition_versions, wire.get("topology", {}))
    context = projector.model_context
    envelope = require_scoping_wire(wire, projector.initial_handoff, projector.directed_reports)
    for kind, record in scoping_delivery_events(
        wire, envelope, context.scoping_result if context is not None else None,
        session.trace.events, case_revision=session.case.revision, invocation=invocation,
    ):
        session.trace.append(kind, record)
    if envelope is not None:
        session.roles[envelope.receiver.role].note_message(envelope)
    for report in wire.get("directed_scoping_reports", ()):
        if message := session.roles["diagnosis.scoping"].messages.get(report["message_id"]):
            session.roles[message.receiver.role].note_message(message)
    delivered_feedback = [feedback]
    if session.access is not None:
        windows = payload.get("evidence_working_set", [])
        if session.access.planned_new_handoff(windows):
            session.require_current_model_context()
        session.access.confirm_working_set(invocation, windows)
        session.access.confirm_topology_versions(wire.get("topology") or {})
        session.access.delivered(feedback, invocation)
        for result in tool_results:
            if result.get("call_id") in session.pool_feedback:
                sent = result.get("evidence_access_feedback")
                if isinstance(sent, dict):
                    session.access.delivered(sent, invocation)
                    delivered_feedback.append(sent)
                    if inspected := session.access.delivered_inspected_evidence(sent):
                        session.delivered_material_refs.add(inspected)
        session.pool_feedback.clear()
        if ref := session.access.delivered_inspected_evidence(feedback):
            session.delivered_material_refs.add(ref)
    for item in delivered_feedback:
        if not isinstance(item, dict) or item.get("operation") != "query_topology":
            continue
        note_topology_delivery(session.request_cognition_versions, item)
    if slices := wire.get("knowledge_slices"):
        refs = [
            session.skill_state.canonical_ref(KnowledgeSlice.model_validate(row))
            for row in slices if row.get("content")
        ]
        session.trace.append("diagnosis_knowledge_delivered", {
            "invocation": invocation, "knowledge_refs": refs,
        })
        session.skill_state.confirm_delivery(refs)
    general_basis = delivered_fact_refs(wire)
    if session.access:
        general_basis.update(delivered_answer_refs(wire, session.access.delivered_answer_receipts))
        general_basis.update(
            row["span_id"] for row in wire.get("retained_spans", [])
            if session.access.delivered_span(row["span_id"], substantive=True)
        )
    report_feedback = payload.get("feedback")
    status = confirmed_status_delivery(report_feedback, session.trace.events)
    for record, message_id in confirmed_report_deliveries(
        report_feedback, wire, delivered_feedback, completed_reports=session.completed_reports,
        events=session.trace.events, can_disclose=projector.can_disclose_report,
        case_id=session.case.case_id, invocation=invocation,
    ):
        session.trace.append("verification_report_delivered", record)
        if message_id and (message := session.roles["diagnosis.verifier"].messages.get(message_id)):
            session.roles[message.receiver.role].note_message(message)
    if status is not None:
        session.trace.append("verification_status_delivered", {**status, "invocation": invocation})
    session.delivered_material_refs.update(general_basis)
    for item in delivered_feedback:
        if session.access is None or not isinstance(item, dict):
            continue
        graph = item.get("cognition_graph")
        if item.get("operation") == "recall" and isinstance(graph, dict):
            graph = {**graph, "nodes": [
                row for row in graph.get("nodes", ()) if not row.get("historical")
            ]}
        note_cognition_delivery(session.request_cognition_versions, graph)
        retained = item.get("span")
        if isinstance(retained, dict) and isinstance(ref := retained.get("span_id"), str):
            if session.access.delivered_span(ref, substantive=True):
                session.delivered_material_refs.add(ref)
        if ref := delivered_lookup_ref(item):
            session.delivered_material_refs.add(ref)
    for ref, versions in session.request_cognition_versions.items():
        session.delivered_cognition_versions.setdefault(ref, set()).update(versions)
    if session.access is not None:
        session.access.discard_feedback()
        # Neither planning nor provider dispatch settles first presentation.
        # At this point actual Receipt writes and the trusted feedback have succeeded.
        presented = {
            window["observation_id"] for window in payload.get("evidence_working_set", ())
            if window.get("receipt_id") in session.access.receipts
        }
        presented.update(
            result["observation_id"] for result in tool_results
            if "observation_id" in result and isinstance(result.get("raw_delivery"), dict)
            and (result["raw_delivery"].get("code")
                 or result["raw_delivery"].get("ranges_in_this_request"))
        )
        session.observe_window_pins[:] = [
            ref for ref in session.observe_window_pins if ref not in presented
        ]

    try:
        session.general_source_proofs.append(session.general_disclosures[-1].freeze())
    except (DomainError, AttributeError, KeyError, ValueError) as exc:
        session.general_source_gap = True
        session.trace.append("diagnosis_disclosure_unresolved", {
            "invocation": invocation, "failure_type": type(exc).__name__,
            "reason": str(exc).partition(":")[0] if isinstance(exc, DomainError) else "UNPROVEN",
        })


def prepare_general_evidence(
    projector: DiagnosisContextProjector, payload: dict, invocation: str, fits: Callable[[dict], bool],
    tool_results: list[dict] | None = None,
) -> dict:
    session = projector.session
    session.refresh_projection_evidence()
    try:
        session.require_current_model_context()
    except ContractViolation as exc:
        raise ModelCallFailed("DIAGNOSIS_RETRY_CONTEXT_CHANGED") from exc
    current = projector.pack()
    snapshot = (
        session.case.revision, session.scope.revision,
        evidence_version(session.epochs, session.ledger.active_for_case(session.case.case_id)),
    )
    original = projector.model_context
    if (
        snapshot != projector.model_snapshot or original is None
        or current.authorized_investigation != original.authorized_investigation
        or current.observation_summary != original.observation_summary
        or current.evidence_summary != original.evidence_summary
        or current.retained_spans != original.retained_spans
    ):
        raise ModelCallFailed("DIAGNOSIS_RETRY_CONTEXT_CHANGED")
    access = session.access
    if access is None:
        return payload
    wire = dict(payload["context_pack"])
    payload = {**payload, "context_pack": wire}
    remaining = {
        resource.value: session.budget.remaining(resource) for resource in session.budget.limits
    }
    call_limit = payload.get("remaining_llm_calls")
    if isinstance(call_limit, int):
        available = remaining.get("LLM_CALL", call_limit)
        closing = protected_resources(session.budget, "settlement").get(BudgetResource.LLM_CALL, 0)
        calls = call_limit if available is None else min(call_limit, available + closing)
        payload["remaining_llm_calls"] = calls
        remaining["LLM_CALL"] = max(0, calls - 1)
    terminal = payload.get("final_turn") is True
    session.observe_preparation.clear()
    access_options = wire.get("evidence_access_options")
    if isinstance(access_options, dict):
        wire["evidence_access_options"] = access_options = {
            **access_options, "new_raw_coverage_available_after_dispatch": False,
        }

    feedback = wire.get("evidence_access_feedback")
    if feedback is not None:
        feedback = access.prepare_delivery(feedback, invocation)
        wire["evidence_access_feedback"] = feedback
    batch_feedback = []
    for index, result in enumerate(tool_results or ()):
        if (binding := session.pool_feedback.get(result.get("call_id"))) is None:
            continue
        original_invocation, state = binding
        checked = access.revalidate_detached(state, f"{invocation}:pool:{index}")[0]
        if checked.get("operation") == "query_topology":
            project_topology_material(checked)
        if checked.get("windows"):
            checked = {**checked, "windows": [
                {**window, "tool_call_id": result["call_id"], "query_invocation": original_invocation}
                for window in checked["windows"]
            ]}
        result["evidence_access_feedback"] = checked
        batch_feedback.append(checked)
    handoffs = []
    if not terminal:
        session.verification_handoff_windows = unread_handoffs(
            session.verification_handoff_windows, coverage=access.stdout_coverage,
        )
        handoffs, session.observe_preparation = general_handoffs(
            access, invocation, observe_pins=session.observe_window_pins,
            verification_windows=session.verification_handoff_windows.keys(),
            observations=tuple(
                row for row in session.committed_observations if session.permits_relation_source(row)
            ),
            raw_observations={
                row.observation_id for row in session.ledger.active_for_case(session.case.case_id)
                if row.fact.get("kind") == "raw_cli"
            },
            excluded=session.case.task.excluded_fault_targets,
            handoff=original.scoping_result,
        )
    all_feedback = [row for row in (feedback, *batch_feedback, *handoffs) if row is not None]
    allow_terminal_restore = (
        terminal and payload.get("settlement", {}).get("may_restore_missing_range", False)
        and remaining.get("LLM_CALL", 0) >= 2 and payload["remaining_supervisor_turns"] >= 3
    )
    if terminal:
        payload.pop("settlement_restore_available", None)
        if payload.get("settlement"):
            payload["settlement"].pop("restore_options", None)
    if terminal and remaining.get("LLM_CALL", 0) < 1 and payload.get("settlement"):
        payload["settlement"]["response_correction_available"] = False

    windows = project_general_windows(
        payload, access=access, feedback=feedback, batch_feedback=batch_feedback,
        all_feedback=all_feedback, fits=fits, wide_initial_topology=session.wide_initial_topology,
        allow_terminal_restore=allow_terminal_restore,
    )
    remaining.update({key: value for key, value in access.remaining().items() if isinstance(value, int)})
    remaining["MODEL_RAW_BYTES"] = access.preview_first_delivery_remaining(
        windows, feedbacks=all_feedback,
    )
    if isinstance(access_options, dict):
        access_options["new_raw_coverage_available_after_dispatch"] = (
            not terminal and session.allow_model_raw_output and all(
                remaining[resource.value] != 0 for resource in (
                    BudgetResource.MODEL_RAW_BYTES, BudgetResource.ARCHIVE_SCAN_BYTES,
                    BudgetResource.EVIDENCE_ACCESS,
                )
            )
        )
    payload["remaining_after_planned_dispatch"] = {
        name: wire_balance(balance) for name, balance in remaining.items()
    }
    return payload


def annotate_general_wire(session: DiagnosisSession, payload: dict, results: tuple[dict, ...]) -> None:
    access = session.access
    if access is None:
        return
    access.annotate_wire(payload, results)
    coverage = {}
    for result in results:
        if (result.get("execution_status") != ObservationStatus.SUCCEEDED
                or not isinstance(ref := result.get("observation_id"), str)):
            continue
        if ref not in coverage:
            preparation = session.observe_preparation.get(ref, {})
            coverage[ref] = access.observe_stdout_delivery(
                ref, payload.get("evidence_working_set", []),
                terminal=payload.get("final_turn") is True,
                preparation_code=preparation.get("code"),
            )
        result["raw_delivery"] = coverage[ref]
    if coverage and (scoping := payload.get("context_pack", {}).get("scoping_result")):
        scoping["coverage_scope"] = "AT_SCOPING_HANDOFF"


def authorize_general_material(
    projector: DiagnosisContextProjector, payload: dict, results: tuple[dict, ...],
) -> None:
    session = projector.session
    require_scoping_wire(
        payload.get("context_pack", {}), projector.initial_handoff, projector.directed_reports,
    )
    projector.authorize_report_wire(payload, results)
    if session.access is not None:
        session.access.authorize_wire(payload, results)
        session.access.authorize_observe_stdout(results)


def authorize_general_wire(projector: DiagnosisContextProjector) -> None:
    session = projector.session
    access = session.access
    if access is not None and access.allow_text != session.allow_model_raw_output:
        raise PermissionDenied("MODEL_WIRE_RAW_POLICY_CHANGED")
    session.refresh_projection_evidence()
    require_response_snapshot(session, projector.model_snapshot)


def dispatch_general_evidence(
    session: DiagnosisSession, payload: dict, invocation: str, tool_results: tuple[dict, ...] = (),
) -> None:
    access = session.access
    session.require_current_model_context()
    if access is not None:
        access.dispatch_working_set(
            invocation, payload.get("evidence_working_set", []),
            feedbacks=[row for row in (
                payload["context_pack"].get("evidence_access_feedback"),
                *(result.get("evidence_access_feedback") for result in tool_results),
            ) if isinstance(row, dict)],
            retain_unconfirmed=True,
        )
    session.trace.append("diagnosis_action_space_dispatched", {
        "invocation": invocation,
        "tools": payload.get("available_tools", []),
        "combinations": payload.get("call_combinations"),
        "required_stop": payload.get("required_stop"),
        "action_availability": (payload.get("context_pack") or {}).get("action_availability"),
        "planned_remaining": payload.get("remaining_after_planned_dispatch"),
        "actual_remaining": {
            resource.value: session.budget.remaining(resource)
            for resource in session.budget.limits
        },
    })
