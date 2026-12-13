"""Bind each verification response to its request, action and confirmed delivery."""

from collections.abc import Callable, Iterable, Iterator, Mapping
from hashlib import sha256
from json import dumps
from typing import TYPE_CHECKING

from pydantic import ValidationError

from anthill.communication.messages import (
    AgentEndpoint, CommunicationAction, communication_message_id, CommunicationSourceProof, ReportEnvelope, RequestEnvelope,
    VerificationReport, VerificationReportPayload,
    VerificationRequestPayload,
)
from anthill.reasoning.records import BoundRef
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.agents.hypothesis_verification.actions import ReportVerification
from anthill.host.assignments import VerificationAssignment

if TYPE_CHECKING:
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction


def report_ref(assignment_ref: str) -> str:
    return "REPORT:" + sha256(assignment_ref.encode()).hexdigest()[:24]


def report_wire(report: VerificationReport) -> dict:
    return {
        "report_ref": report.report_ref,
        "request_ref": report.request_ref,
        "assignment_ref": report.assignment_ref,
        "stop_reason": report.stop_reason,
        "execution_outcome": report.execution_outcome,
        "status": report.conclusion,
        "coverage": report.coverage,
        "target_ref": report.target_ref,
        "proposition": report.goal_question,
        "target_version": report.target_version,
        "rationale": report.rationale,
        "basis_refs": list(report.basis_refs),
        "claim_versions": [pin.model_dump(mode="json") for pin in report.claims],
        "material_refs": [pin.ref for pin in report.material],
        "observation_refs": list(report.observation_refs),
        "unresolved": list(report.unresolved_conditions),
        **({"limitations": list(report.limitations)} if report.limitations else {}),
        "reviewed_report_refs": list(report.reviewed_report_refs),
    }


def committed_report(tx: "DomainTransaction", case_id: str, pointer: dict) -> VerificationReport:
    try:
        if pointer["case_id"] != case_id:
            raise ValueError("case mismatch")
        envelope = tx.communication(
            case_id, pointer["communication_ref"],
            receiver=AgentEndpoint(role="diagnosis.general"),
        )
        if not isinstance(envelope, ReportEnvelope) or not isinstance(envelope.payload, VerificationReportPayload):
            raise ValueError("not a verification report")
        report = VerificationReport.model_validate(envelope.payload.model_dump(exclude={"kind"}))
        if any(getattr(report, key) != pointer[key] for key in (
            "report_ref", "assignment_ref", "request_ref", "target_ref", "conclusion", "execution_outcome",
        )):
            raise ValueError("report pointer mismatch")
        return report
    except (KeyError, ValueError, TypeError) as exc:
        raise ContractViolation("VERIFICATION_REPORT_ENVELOPE_MISMATCH") from exc


def replay_verification(
    tx: "DomainTransaction", case_id: str, request_ref: str,
) -> VerificationReport | dict | None:
    """Resolve only a previously committed action. A pending dispatch cannot be retried as new."""
    pending = False
    for event in tx.request_events(case_id, request_ref):
        pointer = event["payload"]
        if event["kind"] == "verification_report":
            return committed_report(tx, case_id, pointer)
        if event["kind"] in {"verification_status", "verification_interrupted"}:
            if pointer.get("primitive") != "STATUS" or "report_ref" in pointer:
                raise ContractViolation("VERIFICATION_ALREADY_DISPATCHED")
            confirmed_status_delivery(pointer, (event,))
            return pointer
        if event["kind"] == "verification_requested":
            pending = True
    if pending:
        raise ContractViolation("VERIFICATION_ALREADY_DISPATCHED")
    return None


def report_delivery_digest(report: VerificationReport) -> str:
    return sha256(dumps(report_wire(report), sort_keys=True).encode()).hexdigest()


def report_delivery_record_matches(report: VerificationReport, payload: dict) -> bool:
    return (
        report.report_ref is not None and payload.get("report_ref") == report.report_ref
        and payload.get("assignment_ref") == report.assignment_ref
        and payload.get("request_ref") == report.request_ref
        and payload.get("wire_digest") == report_delivery_digest(report)
    )


def project_report_audit_events(tx: "DomainTransaction", case_id: str, events: tuple[dict, ...]) -> tuple[dict, ...]:
    """Read-only export; raw SQLite events never store another copy of REPORT prose."""
    out = []
    reports = {}
    for entry in events:
        row = entry["payload"]
        if entry["kind"] == "verification_report" and row.get("report_ref"):
            try:
                report = committed_report(tx, case_id, row)
            except ContractViolation:
                out.append(entry)
                continue
            reports[report.report_ref] = report
            row = report.model_dump(mode="json", exclude_defaults=True)
        elif entry["kind"] == "verification_report_delivered":
            report = reports.get(row.get("report_ref"))
            if report and report_delivery_record_matches(report, row):
                row = {**report_wire(report), "invocation": row["invocation"]}
        out.append({**entry, "payload": row} if row is not entry["payload"] else entry)
    return tuple(out)


def report_matches_delivery(report: VerificationReport, payload: dict) -> bool:
    return payload == report_wire(report) or payload == report.model_dump(mode="json")


def verification_request(tx, assignment: VerificationAssignment) -> VerificationRequestPayload:
    envelope = tx.communication(
        assignment.granted_scope.case_id, assignment.request_ref,
        receiver=AgentEndpoint(role="diagnosis.verifier"),
    )
    if (not isinstance(envelope, RequestEnvelope)
            or not isinstance(envelope.payload, VerificationRequestPayload)
            or envelope.payload.diagnosis_revision != assignment.diagnosis_revision
            or envelope.message_id != assignment.request_ref):
        raise ContractViolation("VERIFICATION_REQUEST_MISMATCH")
    return envelope.payload


def matches_assignment(report: VerificationReport, assignment: VerificationAssignment,
                       goal: VerificationRequestPayload) -> bool:
    return (
        goal.request_ref == assignment.request_ref and
        report.report_ref == report_ref(assignment.assignment_ref)
        and report.agent_reported and report.rounds > 0 and bool(report.rationale)
        and report.case_id == goal.case_id
        and report.request_ref == goal.request_ref
        and report.assignment_ref == assignment.assignment_ref
        and report.coverage == goal.verification_scope
        and report.goal_question == goal.proposition
        and report.target_ref == goal.subject_ref
        and report.target_version == goal.mechanism_version
        and report.mechanism == goal.mechanism_statement
        and report.fault_targets == goal.mechanism_fault_targets
    )


def report_assignment_started(
    events: Iterable[dict], assignment: VerificationAssignment,
) -> bool:
    issued = False
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if (
            event["kind"] == "verification_assignment"
            and payload.get("assignment_ref") == assignment.assignment_ref
        ):
            try:
                issued = VerificationAssignment.model_validate(payload) == assignment
            except ValidationError:
                return False
        if (
            issued and event["kind"] == "verification_started"
            and payload.get("case_id") == assignment.granted_scope.case_id
            and payload.get("request_ref") == assignment.request_ref
            and payload.get("assignment_ref") == assignment.assignment_ref
        ):
            return True
    return False


def report_fingerprint(report: VerificationReport) -> str:
    # The action precedes the terminal transaction that publishes the report ID.
    report = report.model_copy(update={
        "claim_sources": dict(sorted(report.claim_sources.items())),
        "material_receipts": dict(sorted(report.material_receipts.items())),
    })
    return sha256(report.model_dump_json(exclude={
        "report_ref",
    }).encode()).hexdigest()


def native_report_action(event: dict, report: VerificationReport) -> bool:
    payload = event.get("payload")
    return (
        event.get("kind") == "verification_action_result"
        and isinstance(payload, dict)
        and payload.get("action_kind") == "REPORT_VERIFICATION"
        and payload.get("outcome") == "STOPPED"
        and payload.get("assignment_ref") == report.assignment_ref
        and payload.get("report_digest") == report_fingerprint(report)
        and report.native_invocation is not None
        and payload.get("native_invocation") == report.native_invocation
        and report.native_call_id is not None
        and payload.get("native_call_id") == report.native_call_id
    )


def delivered_report_refs(events: Iterable[dict]) -> set[str]:
    return {
        event["payload"]["report_ref"]
        for event in events
        if event["kind"] == "verification_report_delivered"
        and event["payload"].get("report_ref")
    }


def confirmed_report_deliveries(
    feedback: object, wire: dict, delivered_feedback: Iterable[object], *,
    completed_reports: Mapping[str, VerificationReport], events: Iterable[dict],
    can_disclose: Callable[[VerificationReport], bool], case_id: str, invocation: str,
) -> Iterator[tuple[dict, str | None]]:
    """Confirm complete, matching responses, not references from an index or recall."""
    reported = delivered_report_refs(events)
    for report in (
        feedback, *wire.get("verification_reports", ()),
        *(report for item in delivered_feedback if isinstance(item, dict)
          for report in item.get("verification_reports", ())),
    ):
        if not isinstance(report, dict) or report.get("report_ref") in reported:
            continue
        persisted = completed_reports.get(report.get("request_ref"))
        if (
            persisted and persisted.case_id == case_id and persisted.report_ref
            and can_disclose(persisted) and report_matches_delivery(
                persisted, {key: value for key, value in report.items() if key != "applicable"},
            )
        ):
            record = {
                "report_ref": persisted.report_ref, "assignment_ref": persisted.assignment_ref,
                "request_ref": persisted.request_ref, "wire_digest": report_delivery_digest(persisted),
                "invocation": invocation,
            }
            reported.add(persisted.report_ref)
            ref = None
            if persisted.native_invocation and persisted.native_call_id:
                sender = AgentEndpoint(role="diagnosis.verifier")
                ref = communication_message_id(
                    "REPORT", case_id, sender, CommunicationAction(
                        invocation=persisted.native_invocation, call_id=persisted.native_call_id,
                    ),
                )
            yield record, ref


def submitted_verification_report(
    action: ReportVerification, *, goal: VerificationRequestPayload, assignment_ref: str,
    invocation: str, call_id: str, scope_revision: int, task_revision: int, rounds: int,
    closing_reason: str | None, claims: tuple[BoundRef, ...], material: tuple[BoundRef, ...],
    claim_sources: dict[str, tuple[str, ...]], material_receipts: dict[str, tuple[str, ...]],
    observations: tuple[str, ...],
) -> VerificationReport:
    refs = tuple(pin.ref for pin in material)
    # A constrained exit without an assessment records unfinished work.
    incomplete = action.incomplete or (action.status is None and closing_reason is not None)
    return VerificationReport(
        report_ref=report_ref(assignment_ref),
        native_invocation=invocation,
        native_call_id=call_id,
        case_id=goal.case_id,
        request_ref=goal.request_ref,
        assignment_ref=assignment_ref,
        coverage=goal.verification_scope,
        target_ref=goal.subject_ref,
        target_version=goal.mechanism_version,
        scope_revision=scope_revision,
        task_revision=task_revision,
        mechanism=goal.mechanism_statement,
        fault_targets=goal.mechanism_fault_targets,
        goal_question=goal.proposition,
        conclusion=action.status,
        rationale=action.rationale,
        basis_refs=action.basis_refs,
        material=material,
        claims=claims,
        claim_sources=claim_sources,
        material_receipts=material_receipts,
        evidence_refs=tuple(ref for ref in refs if ref.startswith("ev:")),
        observation_refs=observations,
        span_refs=tuple(ref for ref in refs if ref.startswith("span:")),
        reviewed_report_refs=action.reviewed_report_refs,
        unresolved_conditions=action.unresolved,
        limitations=action.limitations,
        answer=action.rationale,
        execution_outcome="PARTIAL" if incomplete else "COMPLETED",
        closing_reason=closing_reason,
        agent_reported=True,
        decision_impact=goal.expected_decision_impact,
        stop_reason="AGENT_STOPPED",
        rounds=rounds,
    )


def bind_verification_report(
    report: VerificationReport, *, request: RequestEnvelope, assignment: VerificationAssignment,
    case_id: str, case_revision: int, scope_revision: int,
) -> tuple[ReportEnvelope, CommunicationAction]:
    """Only the worker's real submission for this accepted request can emit a REPORT."""
    if (
        not report.native_invocation or not report.native_call_id
        or not isinstance(request.payload, VerificationRequestPayload)
        or request.message_id != assignment.request_ref or request.case_ref != case_id
        or not matches_assignment(report, assignment, request.payload)
    ):
        raise ContractViolation("VERIFICATION_REPORT_AUTHORITY_UNAVAILABLE")
    action = CommunicationAction(invocation=report.native_invocation, call_id=report.native_call_id)
    envelope = ReportEnvelope(
        message_id=communication_message_id("REPORT", case_id, request.receiver, action),
        sender=request.receiver, receiver=request.sender,
        case_ref=case_id, task_ref=request.task_ref,
        case_revision=case_revision, scope_revision=scope_revision,
        correlation_ref=request.message_id, payload=VerificationReportPayload(**report.model_dump()),
    )
    return envelope, action


def require_verification_status(status: dict, assignment: VerificationAssignment, *, case_id: str) -> None:
    if (
        status.get("primitive") != "STATUS" or not status.get("stop_reason")
        or {"report_ref", "status", "conclusion", "agent_reported"} & status.keys()
        or status.get("request_ref") != assignment.request_ref
        or status.get("assignment_ref") != assignment.assignment_ref
        or status.get("case_id") != case_id
    ):
        raise ContractViolation("VERIFICATION_STATUS_MISMATCH")


def confirmed_status_delivery(feedback: object, events: Iterable[dict]) -> dict | None:
    """A compact STATUS can acknowledge only a recorded failure or interruption."""
    if not isinstance(feedback, dict) or feedback.get("primitive") != "STATUS":
        return None
    if {"report_ref", "status", "conclusion", "agent_reported"} & feedback.keys():
        raise ContractViolation("VERIFICATION_STATUS_MISMATCH")
    keys = ("request_ref", "assignment_ref", "execution_outcome", "stop_reason")
    identity = {key: feedback[key] for key in keys if key in feedback}
    if not any(
        event["kind"] in {"verification_status", "verification_interrupted"}
        and event["payload"].get("primitive") == "STATUS"
        and {key: event["payload"][key] for key in keys if key in event["payload"]} == identity
        for event in events
    ):
        raise ContractViolation("VERIFICATION_STATUS_MISMATCH")
    return identity


def combine_source_proofs(proofs: tuple[CommunicationSourceProof, ...]) -> CommunicationSourceProof:
    inventories = {row.inventory for row in proofs if row.inventory}
    if len(inventories) > 1:
        raise PermissionDenied("COMMUNICATION_INVENTORY_CHANGED")
    return CommunicationSourceProof(
        **{field: tuple(sorted({item for proof in proofs for item in getattr(proof, field)}))
           for field in CommunicationSourceProof.model_fields if field != "inventory"},
        inventory=next(iter(inventories), None),
    )


def report_disclosures(
    payload: dict, results: tuple[dict, ...], events: Iterable[dict],
) -> tuple[set[str], set[str]]:
    """Identify the reports selected for dispatch, distinguishing unconfirmed deliveries."""
    refs: set[str] = set()
    pending: set[str] = set()
    delivered = delivered_report_refs(events)

    def include(row: object, *, recall: bool = False) -> None:
        if isinstance(row, dict) and isinstance(ref := row.get("report_ref"), str):
            refs.add(ref)
            if ref not in delivered and (recall or row.get("delivery_status") == "UNCONFIRMED"):
                pending.add(ref)

    def include_feedback(item: object) -> None:
        include(item)
        if isinstance(item, dict) and isinstance(lookup := item.get("evidence_access_feedback"), dict):
            for graph in (lookup, lookup.get("cognition_graph") or {}):
                for row in graph.get("verification_reports", ()):
                    include(row, recall=lookup.get("operation") == "recall")

    view = payload.get("context_pack", payload.get("context", {}))
    include(payload.get("feedback"))
    if isinstance(view, dict):
        for key in ("verification_reports", "prior_verification_reports"):
            for row in view.get(key, ()):
                include(row)
        for readiness in view.get("conclusion_readiness", {}).values():
            for key in ("eligible_hva_report_refs", "full_mechanism_refutation_refs"):
                refs.update(readiness.get(key, ()))
    for item in (payload, view, *results):
        include_feedback(item)
    return refs, pending


def verify_source_closure(
    report_ref: str, events: Iterable[dict], verify: Callable[[CommunicationSourceProof], None],
) -> None:
    """Follow actual disclosure edges, including reviewed messages, exactly once."""
    def deny() -> None:
        raise PermissionDenied("VERIFICATION_REPORT_DISCLOSURE_UNPROVEN")

    visited: set[str] = set()
    active: set[str] = set()
    claims = {
        key: entry
        for entry in events if isinstance(payload := entry.get("payload"), dict)
        if entry["kind"] in ("verification_report", "scoping_result", "scoping_request_committed", "diagnosis_turn", "verification_assignment")
        if isinstance(key := payload.get("report_ref") or payload.get("communication_ref") or entry.get("communication_ref"), str)
    }

    def check(ref: str) -> None:
        if ref in visited:
            return
        if ref in active or len(active) >= 32 or ref not in claims:
            deny()
        entry = claims[ref]
        checkpoint = entry.get("epistemic_commit") or {}
        raw = checkpoint.get("communication_sources") or entry.get("communication_sources")
        if raw is None:
            deny()
        proof = CommunicationSourceProof.model_validate(raw)
        active.add(ref)
        verify(proof)
        for other in proof.communications:
            check(other)
        active.remove(ref)
        visited.add(ref)

    check(report_ref)


def reviewed_reports_available(
    report: VerificationReport, reports: Iterable[VerificationReport], case_id: str,
    matches: Callable[[BoundRef], bool],
) -> bool:
    """Check the reviewed REPORT closure against the recipient's material authority."""
    known = {row.report_ref: row for row in reports if row.report_ref}
    verified: set[str] = set()
    visiting: set[str] = set()

    def check(row: VerificationReport) -> bool:
        ref = row.report_ref
        if not ref or row.case_id != case_id or known.get(ref) != row:
            return False
        if ref in verified:
            return True
        if ref in visiting or len(visiting) >= 32 or not all(
            matches(pin) for pin in row.material
        ):
            return False
        visiting.add(ref)
        if not all(
            reviewed in known and check(known[reviewed])
            for reviewed in row.reviewed_report_refs
        ):
            return False
        visiting.remove(ref)
        verified.add(ref)
        return True

    return check(report)


def report_audit(reports, events, result, *, delivered, current, eligible) -> list[dict]:
    """Project saved reports using confirmed delivery and committed GDA adoption."""

    revised = {
        (pin["ref"], pin["version"])
        for event in events
        if event["kind"] == "cognition_committed"
        and event["payload"]["producer"]["role"] == "diagnosis.general"
        for pins in event["payload"].get("hypothesis_evaluation_basis", {}).values()
        for pin in pins if pin["ref"].startswith("REPORT:")
    }
    response_refs = set(result.proposal.report_refs) if result else set()
    return [
        {
            **report_wire(report),
            "producer": {"role": "diagnosis.verifier", "assignment_ref": report.assignment_ref},
            "delivered": report.report_ref in delivered,
            "applicable": report.report_ref in current,
            "eligible_for_rca": report.report_ref in eligible,
            "adopted_in_revise": (report.report_ref, report_fingerprint(report)) in revised,
            "adopted_in_response": report.report_ref in response_refs,
        }
        for report in reports
    ]


def verification_candidates(
    tx: "DomainTransaction | None", case_id: str, events: tuple[dict, ...],
    hypothesis_ref: str, known: Iterable[VerificationReport],
) -> tuple[dict[str, VerificationReport], set[str], bool]:
    """Use committed envelopes and matching deliveries; never silently lose a disputed report."""
    blocked = False
    candidates = {}
    for event in events:
        if event["kind"] != "verification_report":
            continue
        payload = event["payload"]
        if payload.get("target_ref") != hypothesis_ref or not payload.get("report_ref"):
            continue
        try:
            if tx is None:
                raise ContractViolation("VERIFICATION_REPORT_AUTHORITY_UNAVAILABLE")
            candidate = committed_report(tx, case_id, payload)
        except (ContractViolation, ValidationError):
            blocked |= payload.get("conclusion") == "REFUTED"
            continue
        candidates[candidate.report_ref] = candidate
    for candidate in known:
        if candidate.report_ref:
            candidates.setdefault(candidate.report_ref, candidate)
    delivered = {
        report.report_ref for event in events if event["kind"] == "verification_report_delivered"
        and (report := candidates.get(event["payload"].get("report_ref"))) is not None
        and report_delivery_record_matches(report, event["payload"])
    }
    return candidates, delivered, blocked
