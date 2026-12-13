"""Deterministic binding and applicability of independent verification reports."""

from collections.abc import Callable, Collection, Iterable
from contextlib import nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING, Literal

from pydantic import ValidationError

from anthill.contracts.communication import RequestEnvelope, VerificationRequestPayload
from anthill.case.references import require_reference, topology_version
from anthill.contracts.cognition import BoundRef
from anthill.contracts.communication import AgentEndpoint, CommunicationSourceProof, ReportEnvelope, VerificationReportPayload
from anthill.contracts.enums import BudgetResource, CaseStatus, ObservationStatus
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.contracts.goals import VerificationAssignment, VerificationReport
from anthill.contracts.observations import observation_fresh

if TYPE_CHECKING:
    from anthill.case.epistemic_history import EpistemicCommit
    from anthill.case.sqlite_store import DomainTransaction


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
        "report_ref", "investigation",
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


def _current_subject(report, state, scope_revision, task_revision) -> bool:
    if report.scope_revision != scope_revision or report.task_revision != task_revision:
        return False
    if report.coverage != "FULL_MECHANISM":
        return True
    hypothesis = state.hypothesis(report.target_ref)
    return (
        hypothesis is not None
        and report.target_version == hypothesis.mechanism_version
        and report.mechanism == hypothesis.mechanism
        and set(report.fault_targets) == set(hypothesis.fault_targets)
    )


def report_is_current(report, state, scope_revision, task_revision, material: Callable) -> bool:
    from anthill.case.orchestration.cognition import material_binding

    return (
        _current_subject(report, state, scope_revision, task_revision)
        and all(material_binding(material, pin.ref) == pin.version for pin in report.material)
        and all(
            (claim := state.claims.get(pin.ref)) is not None and claim.version == pin.version
            for pin in report.claims
        )
    )


def require_report_disclosure_sources(
    session, tx: "DomainTransaction", events: tuple[dict, ...],
    report_ref: str, material: Callable,
) -> None:
    """Check immutable actual-disclosure pins, separately from cited basis."""
    from anthill.case.orchestration.history_authority import material_digest
    from anthill.evidence.ledger import InvalidationKind

    def deny() -> None:
        raise PermissionDenied("VERIFICATION_REPORT_DISCLOSURE_UNPROVEN")

    case_id = session.case.case_id
    if tx.get(case_id).task != session.case.task:
        deny()
    recipient = getattr(material, "__self__", None)
    permit = getattr(recipient, "permits_observation", None) or getattr(session, "permits_relation_source", None)
    if permit is None:
        deny()
    visited: set[str] = set()
    active: set[str] = set()
    records = {row.evidence_id: row for row in tx.evidence(case_id, include_invalid=True)}
    claims = {
        key: entry
        for entry in events if isinstance(payload := entry.get("payload"), dict)
        if entry["kind"] in ("verification_report", "scoping_result", "scoping_request_committed", "diagnosis_turn", "verification_assignment")
        if isinstance(key := payload.get("report_ref") or payload.get("communication_ref") or entry.get("communication_ref"), str)
    }
    store = session.store
    registry = getattr(getattr(session, "skill_state", None), "registry", None)

    # Recovery already projected the authorized topology for this read transaction.
    topology_basis = getattr(session, "report_topology_basis", None)

    def check(ref: str) -> None:
        nonlocal topology_basis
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
        if proof.inventory and proof.inventory != getattr(session.inventory, "source_ref", None):
            deny()
        current_observations = {}
        for key, digest in proof.observations:
            row = tx.observation(case_id, key)
            if (
                row is None or row.request is None or not row.matches_request(row.request)
                or material_digest(row) != digest or not permit(row)
                or any(value is not None and row.payload.get(key) not in (None, value)
                       for key, value in session.epochs.model_dump().items())
            ):
                deny()
            current_observations[key] = row
        for key, digest in proof.evidence:
            row = records.get(key)
            if row is None or row.observation_id not in current_observations or material_digest(row) != digest:
                deny()
            if any(event.kind is not InvalidationKind.SUPERSEDED
                   for event in tx.invalidations(case_id, key)):
                deny()
        for obs, stream, digest, length in proof.archives:
            row = current_observations.get(obs)
            if row is None or not getattr(session, "allow_model_raw_output", False) or not any(
                item.stream == stream and item.digest == digest and item.captured_bytes == length
                for item in row.raw_output_refs
            ) or any(event.kind is not InvalidationKind.SUPERSEDED
                     for event in tx.invalidations(case_id, f"ev:{obs}:raw-cli")):
                deny()
            if length:
                store.raw_outputs(case_id).read_capture(digest, length, account=lambda _: None)
            elif digest != sha256(b"").hexdigest():
                deny()
        for key, version, original_only in proof.topology:
            if original_only:
                if topology_basis is None:
                    projector = getattr(recipient, "read_relation_projection", None) or getattr(
                        recipient, "verifier_relations", None,
                    )
                    if projector is None:
                        deny()
                    topology_basis = projector().citation_basis()
                from anthill.network.topology_query import original_report_proof
                row = topology_basis.get(key)
                if row is None or topology_version(original_report_proof(row)) != version:
                    deny()
            elif material(key, "communication_sources") != version:
                deny()
        for skill, section, version, digest in proof.skills:
            document = registry.get(skill) if registry is not None else None
            if document is None or document.metadata.version != version or digest != (
                document.metadata.content_digest if section == "SKILL"
                else document.reference_bodies.get(section, ("", "", ""))[1]
            ):
                deny()
        for other in proof.communications:
            check(other)
        active.remove(ref)
        visited.add(ref)

    check(report_ref)


def report_disclosable(
    session, report: VerificationReport, material: Callable, *, tx: "DomainTransaction | None" = None,
) -> bool:
    """Check a recipient, including the counter-reports named by a support report."""
    from anthill.case.orchestration.cognition import material_binding

    known = {row.report_ref: row for row in session.completed_reports.values() if row.report_ref}
    verified: set[str] = set()
    visiting: set[str] = set()

    def check(row: VerificationReport) -> bool:
        ref = row.report_ref
        if not ref or row.case_id != session.case.case_id or known.get(ref) != row:
            return False
        if ref in verified:
            return True
        if ref in visiting or len(visiting) >= 32 or not all(
            material_binding(material, pin.ref) == pin.version for pin in row.material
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

    try:
        if not check(report) or session.store is None:
            return False
        with (nullcontext(tx) if tx is not None else session.store.transaction(write=False)) as read:
            events = read.diagnosis_events(session.case.case_id)
            [pointer] = [e["payload"] for e in events if e["kind"] == "verification_report"
                         and e["payload"].get("report_ref") == report.report_ref]
            if committed_report(read, session.case.case_id, pointer) != report:
                return False
            require_report_disclosure_sources(session, read, events, report.report_ref, material)
        return True
    except (DomainError, ValidationError, SQLiteError, OSError, KeyError, ValueError, TypeError):
        return False


def hypothesis_report_pin(
    report: VerificationReport | None, ref: str, subject: BoundRef, *, case_id: str,
    state, scope_revision: int, task_revision: int, material: Callable, delivered: bool,
    directional: bool,
) -> str:
    from anthill.case.orchestration.cognition import topology_ref

    applicable = (
        report is not None and report.agent_reported and report.interaction_error is None
        and report.case_id == case_id
        and report.target_ref == subject.ref and report.target_version == subject.version
        and report.coverage == "FULL_MECHANISM"
        and report.execution_outcome in {"COMPLETED", "PARTIAL"}
        and (
            not directional or any(not topology_ref(pin.ref) for pin in report.material)
        )
        and report_is_current(report, state, scope_revision, task_revision, material)
    )
    require_reference("REPORT", "report_refs", ref, exists=report is not None,
                      applicable=applicable, delivered=delivered)
    assert report is not None
    return report_fingerprint(report)


def applicable_reports(
    session, hypothesis_ref: str, material: Callable, *, delivered: bool = True, state=None, tx=None,
) -> tuple[VerificationReport, ...]:
    state = session.epistemic if state is None else state
    seen = delivered_report_refs(session.trace.events) if delivered else None
    return tuple(
        report
        for report in session.completed_reports.values()
        if _is_independent(report, session.case.case_id, hypothesis_ref)
        and (seen is None or report.report_ref in seen)
        and report_is_current(report, state, session.scope.revision,
                              session.case.task.revision, material)
        and report_disclosable(session, report, material, tx=tx)
    )


def _is_independent(report: VerificationReport, case_id: str, hypothesis_ref: str) -> bool:
    from anthill.case.orchestration.cognition import topology_ref

    return (
        bool(report.report_ref) and report.agent_reported and report.rounds > 0
        and report.interaction_error is None and report.case_id == case_id
        and report.target_ref == hypothesis_ref and report.coverage == "FULL_MECHANISM"
        and report.execution_outcome == "COMPLETED"
        and any(not topology_ref(pin.ref) for pin in report.material)
    )


def proven_support(
    reports: tuple[VerificationReport, ...], delivered: Collection[str],
) -> tuple[set[str], set[str]]:
    refutations = {report.report_ref for report in reports if report.conclusion == "REFUTED"}
    supported = {
        report.report_ref
        for report in reports
        if report.conclusion == "SUPPORTED"
        and report.report_ref in delivered
        and refutations <= delivered
        and refutations <= set(report.reviewed_report_refs)
    }
    return supported, refutations


_Authority = Literal["CURRENT", "UNKNOWN", "SCOPE_CHANGED", "MECHANISM_CHANGED",
                     "EPOCH_CHANGED", "CLAIM_CHANGED", "MATERIAL_INVALIDATED", "OBSERVATION_EXPIRED"]


_REPORT_FAILURES = {
    "SCOPE_CHANGED": "The report belongs to a different task or scope revision.",
    "MECHANISM_CHANGED": "The report covers an earlier mechanism or attribution target.",
    "EPOCH_CHANGED": "The report was verified against a different network epoch.",
    "CLAIM_CHANGED": "A claim cited in the report has been revised.",
    "MATERIAL_INVALIDATED": "A source of the report is no longer applicable.",
    "OBSERVATION_EXPIRED": "A live observation used by the verifier has expired.",
    "AUTHORITY_UNAVAILABLE": "Host cannot verify the report provenance. Editing arguments cannot restore it.",
    "NOT_DELIVERED": "No confirmed delivery matches this report reference.",
    "TARGET_MISMATCH": "This report covers another hypothesis.",
    "PREMISE_ONLY": "This report evaluates a premise, not the complete mechanism.",
    "NOT_INDEPENDENT": "The report lacks a completed independent full-mechanism evaluation.",
    "NOT_SUPPORTED": "The independent evaluation did not support the mechanism.",
    "NOT_ACCESSIBLE": "The report or its source closure is no longer available under current access.",
    "REVIEW_REQUIRED": "Current counterevidence requires independent review before complete diagnosis.",
}



def _producer_topology(
    session, tx: "DomainTransaction", checkpoint: "EpistemicCommit", events: tuple[dict, ...],
    permitted: Callable, evaluated_at: datetime,
) -> dict[str, dict]:
    from anthill.case.diagnosis_trace import DiagnosisTrace
    from anthill.case.evidence_access import topology_source_lookup
    from anthill.contracts.scopes import InvestigationTarget
    from anthill.evidence.ledger import InMemoryEvidenceLedger
    from anthill.network.topology_query import select_topology

    case_id = session.case.case_id
    assignment = checkpoint.assignment
    devices = set(assignment.granted_scope.devices)
    for event in events:
        if event["kind"] == "verification_scope_extended":
            payload = event["payload"]
            if payload["assignment_ref"] == assignment.assignment_ref:
                devices.update(InvestigationTarget.model_validate(row).device
                               for row in payload["added_targets"])
    ledger = InMemoryEvidenceLedger()
    for row in tx.evidence(case_id, include_invalid=True):
        ledger.append_once(row)
    for event in tx.case_invalidations(case_id):
        ledger.record_invalidation(event)
    archive_trace = DiagnosisTrace(case_id, None)
    archive_trace.events.extend(events)
    scan_limit = next((q.limit for q in assignment.budget.quotas
                       if q.resource == BudgetResource.ARCHIVE_SCAN_BYTES), 0)
    sources = topology_source_lookup(
        session.store, session.case, archive_trace, session.epochs,
        allow_text=True, scan_limit=scan_limit, permits_observation=permitted,
    )
    return select_topology(
        topology=tx.topology(case_id), observations=tx.observations(case_id),
        ledger=ledger, capabilities=session.capabilities, epochs=session.epochs,
        inventories=tx.inventories(case_id), permits=permitted,
        devices=frozenset(devices) & session.readable_devices(),
        known_devices=session.inventory.devices | session.case.task.denied_read_devices,
        invalidations=ledger.invalidations, raw_material=sources, evaluated_at=evaluated_at,
    ).citation_basis()


def _report_authority(
    session, tx: "DomainTransaction", report: VerificationReport, state, events: tuple[dict, ...],
    *, pending_delivery: bool = False,
) -> _Authority:
    from anthill.case.epistemic_history import EpistemicCommit
    from anthill.case.evidence_access import EvidenceAccess
    from anthill.case.orchestration.cognition import evidence_pin, topology_ref
    from anthill.case.policies.permissions import ReadPermissionPolicy
    from anthill.network.raw_outputs import MAX_WINDOW_BYTES
    from anthill.network.route_projection import ROUTE_PROJECTION_KINDS

    case_id = session.case.case_id
    scope = tx.scope(case_id)
    case = tx.get(case_id)
    if case.task != session.case.task or (pending_delivery and case.status is not CaseStatus.RUNNING):
        return "UNKNOWN"
    indexed = [
        (i, event) for i, event in enumerate(events)
        if event["kind"] == "verification_report"
        and event["payload"].get("report_ref") == report.report_ref
    ]
    if len(indexed) != 1:
        return "UNKNOWN"
    index, event = indexed[0]
    journal = events[:index]
    checkpoint = EpistemicCommit.model_validate(event.get("epistemic_commit"))
    if (
        committed_report(tx, case_id, event["payload"]) != report
        or checkpoint.termination != "REPORTED" or checkpoint.task != session.case.task
        or checkpoint.assignment.granted_scope.revision != report.scope_revision
        or not matches_assignment(report, checkpoint.assignment, verification_request(tx, checkpoint.assignment))
        or not report_assignment_started(journal, checkpoint.assignment)
        or not any(native_report_action(row, report) for row in journal)
    ):
        return "UNKNOWN"
    if (report.scope_revision, report.task_revision) != (scope.revision, session.case.task.revision):
        return "SCOPE_CHANGED"
    if not _current_subject(report, state, scope.revision, session.case.task.revision):
        return "MECHANISM_CHANGED"
    if pending_delivery and any(
        (hypothesis := state.hypothesis(pin.hypothesis.ref)) is None
        or hypothesis.mechanism_version != pin.mechanism_version
        or hypothesis.mechanism != pin.mechanism
        or set(hypothesis.fault_targets) != set(pin.fault_targets)
        for pin in verification_request(tx, checkpoint.assignment).target_bindings
    ):
        return "MECHANISM_CHANGED"
    epochs = tuple((old, getattr(session.epochs, field))
                   for field, old in checkpoint.epochs.model_dump().items())
    if any(old is not None and current is not None and old != current for old, current in epochs):
        return "EPOCH_CHANGED"
    if any(old is None or current is None for old, current in epochs):
        return "UNKNOWN"

    for pin in report.claims:
        claim = state.claims.get(pin.ref)
        if claim is None:
            return "UNKNOWN"
        if claim.version != pin.version:
            return "CLAIM_CHANGED"

    visible = frozenset(checkpoint.visible_observation_refs)
    permissions = ReadPermissionPolicy.for_task(checkpoint.task)
    now = datetime.now(UTC)

    def producer_observation(row) -> _Authority:
        if (row is None or row.case_id != case_id or row.observation_id not in visible
                or row.request is None or not row.matches_request(row.request)
                or row.status is not ObservationStatus.SUCCEEDED):
            return "UNKNOWN"
        try:
            permissions.check(checkpoint.task, row.request)
        except DomainError:
            return "UNKNOWN"
        if observation_fresh(row, now):
            return "CURRENT"
        return "UNKNOWN" if row.collected_at > now else "OBSERVATION_EXPIRED"

    receipts = {
        f"receipt:{row['payload']['receipt_id']}": row["payload"]
        for row in journal if row["kind"] == "evidence_window_delivered"
        and row["payload"].get("actor") == report.assignment_ref
        and row["payload"].get("substantive") is True
    }
    by_evidence = {row.evidence_id: row for row in tx.evidence(case_id, include_invalid=True)}
    unresolved = False
    for pin in report.material:
        ref = pin.ref
        if topology_ref(ref):
            continue
        if ref.startswith(("receipt:", "span:")):
            if ref.startswith("receipt:"):
                window = receipts.get(ref)
            else:
                window = next(
                    (row for row in receipts.values() if row.get("evidence_ref") == ref), None,
                )
                if window is None and (span := tx.span(case_id, ref)) is not None:
                    coverage = [
                        (receipt["start_byte"], receipt["end_byte"])
                        for receipt_id in report.material_receipts.get(ref, ())
                        if (receipt := receipts.get(f"receipt:{receipt_id}")) is not None
                        and receipt["observation_id"] == span.observation_id
                        and receipt["stream"] == span.stream
                        and receipt["blob_digest"] == span.blob_digest
                    ]
                    if any(
                        start <= span.start_byte < span.end_byte <= end
                        for start, end in EvidenceAccess.merge_ranges(coverage)
                    ):
                        window = span.model_dump(mode="json")
            if window is None or ref != pin.version or window["stream"] != "stdout":
                unresolved = True
                continue
            origin = window["observation_id"]
            if tx.invalidations(case_id, f"ev:{origin}:raw-cli"):
                return "MATERIAL_INVALIDATED"
            observation = tx.observation(case_id, origin)
            status = producer_observation(observation)
            if status == "OBSERVATION_EXPIRED":
                return status
            if status == "UNKNOWN":
                unresolved = True
                continue
            blob = next((row for row in observation.raw_output_refs
                         if row.stream == "stdout" and row.digest == window["blob_digest"]), None)
            start, end = window["start_byte"], window["end_byte"]
            if (
                blob is None or type(start) is not int or type(end) is not int
                or not 0 <= start < end <= blob.captured_bytes
                or end - start > MAX_WINDOW_BYTES
            ):
                unresolved = True
                continue
            try:
                data = session.store.raw_outputs(case_id).read_range(
                    blob.digest, blob.captured_bytes, start, end,
                ).data
            except DomainError:
                unresolved = True
            else:
                unresolved |= sha256(data).hexdigest() != window["slice_digest"]
        else:
            if tx.invalidations(case_id, ref):
                return "MATERIAL_INVALIDATED"
            row = by_evidence.get(ref)
            if row is None or pin.version != evidence_pin(row):
                unresolved = True
                continue
            observation = tx.observation(case_id, row.observation_id)
            status = producer_observation(observation)
            if status == "OBSERVATION_EXPIRED":
                return status
            if status == "UNKNOWN":
                unresolved = True
                continue
            if row.fact.get("kind") in ROUTE_PROJECTION_KINDS:
                if tx.invalidations(case_id, f"ev:{row.observation_id}:raw-cli"):
                    return "MATERIAL_INVALIDATED"
                blob = next((
                    raw for raw in observation.raw_output_refs
                    if raw.stream == "stdout" and raw.digest == row.fact.get("archive_digest")
                ), None)
                version = EvidenceAccess._route_version(observation)
                if (
                    blob is None or version is None
                    or ref != f"ev:{observation.observation_id}:{version}:{blob.digest}"
                ):
                    unresolved = True
                    continue
                try:
                    session.store.raw_outputs(case_id).read_range(
                        blob.digest, blob.captured_bytes, 0, 0,
                    )
                except DomainError:
                    unresolved = True
    checkpoint.validate_report_material(tx, report, journal)
    if any(topology_ref(pin.ref) for pin in report.material):
        basis = _producer_topology(session, tx, checkpoint, journal,
                                   lambda row: producer_observation(row) == "CURRENT", now)
        unresolved |= any(
            pin.ref not in basis or topology_version(basis[pin.ref]) != pin.version
            for pin in report.material if topology_ref(pin.ref)
        )
    return "UNKNOWN" if unresolved else "CURRENT"


def pending_report_disclosable(session, report: VerificationReport, material: Callable) -> bool:
    """An unconfirmed body can be recovered only in the same active, authorized Case."""
    if session.case.status is not CaseStatus.RUNNING or not report.report_ref or session.store is None:
        return False
    try:
        if not report_disclosable(session, report, material):
            return False
        case_id = session.case.case_id
        with session.store.transaction(write=False) as tx:
            events = tx.diagnosis_events(case_id)
            return _report_authority(
                session, tx, report, session.epistemic, events, pending_delivery=True,
            ) == "CURRENT"
    except (DomainError, ValidationError, SQLiteError, OSError, KeyError, TypeError, ValueError):
        return False


def independent_report_gate(
    session, hypothesis_ref: str, material: Callable, *, state=None,
    tx: "DomainTransaction | None" = None, failures: dict[str, str] | None = None,
) -> tuple[set[str], set[str], bool]:
    """Combine producer authority and recipient eligibility, never exporting hidden refs."""
    store = getattr(session, "store", None)
    if tx is None and store is not None:
        with store.transaction(write=False) as read:
            return independent_report_gate(session, hypothesis_ref, material, state=state, tx=read, failures=failures)
    state = session.epistemic if state is None else state
    case_id = session.case.case_id
    events = tuple(session.trace.events) if tx is None else tx.diagnosis_events(case_id)
    recipient_reports = applicable_reports(
        session, hypothesis_ref, material, delivered=False, state=state, tx=tx,
    )
    recipient_by_ref = {row.report_ref: row for row in recipient_reports}
    current = []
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
    for candidate in session.completed_reports.values():
        if candidate.report_ref:
            candidates.setdefault(candidate.report_ref, candidate)
    delivered = {
        report.report_ref for event in events if event["kind"] == "verification_report_delivered"
        and (report := candidates.get(event["payload"].get("report_ref"))) is not None
        and report_delivery_record_matches(report, event["payload"])
    }
    for report in candidates.values():
        ref = report.report_ref
        if not ref:
            continue
        if ref not in delivered and report.conclusion != "REFUTED":
            continue
        if not _is_independent(report, case_id, hypothesis_ref):
            if failures is not None and ref in delivered:
                if report.coverage != "FULL_MECHANISM":
                    failures[ref] = "PREMISE_ONLY"
                elif report.target_ref != hypothesis_ref:
                    failures[ref] = "TARGET_MISMATCH"
                else:
                    failures[ref] = "NOT_INDEPENDENT"
            continue
        recipient_can_use = recipient_by_ref.get(ref) == report
        try:
            validity = _report_authority(session, tx, report, state, events) if tx else "UNKNOWN"
        except (
            DomainError, ValidationError, SQLiteError, OSError, KeyError, TypeError, ValueError,
        ):
            validity = "UNKNOWN"
        if validity not in {"CURRENT", "UNKNOWN"}:
            if failures is not None and ref in delivered:
                failures[ref] = validity
            continue
        if recipient_can_use and validity == "CURRENT":
            current.append(report)
            if failures is not None and ref in delivered and report.conclusion != "SUPPORTED":
                failures[ref] = "NOT_SUPPORTED"
        else:
            if failures is not None and ref in delivered:
                failures[ref] = "AUTHORITY_UNAVAILABLE" if validity == "UNKNOWN" else "NOT_ACCESSIBLE"
            if report.conclusion == "REFUTED":
                blocked = True
    support, counters = proven_support(tuple(current), delivered)
    if failures is not None:
        for row in current:
            if row.report_ref in delivered and row.conclusion == "SUPPORTED" and row.report_ref not in support:
                failures[row.report_ref] = "REVIEW_REQUIRED"
    return set() if blocked else support, counters, blocked


def require_independent_reports(session, selected, refs, material, *, state=None, tx=None) -> None:
    expected = set(refs)
    if len(expected) != len(refs):
        raise ContractViolation("RCA_DUPLICATE_REPORT_REFERENCE: report_refs")
    accepted = set()
    failures: dict[str, str] = {}
    for hypothesis_ref in selected:
        failures.clear()
        support, refutations, blocked = independent_report_gate(
            session, hypothesis_ref, material, state=state, tx=tx, failures=failures,
        )
        if not expected & support:
            if blocked:
                raise ContractViolation("RCA_REPORT_AUTHORITY_UNAVAILABLE: " + _REPORT_FAILURES["AUTHORITY_UNAVAILABLE"])
            if refutations and not support:
                raise ContractViolation("RCA_CONTESTED_MECHANISM: " + _REPORT_FAILURES["REVIEW_REQUIRED"])
            for ref in refs:
                reason = failures.get(ref, "NOT_DELIVERED")
                if len(selected) > 1 and reason == "TARGET_MISMATCH":
                    continue
                raise ContractViolation(f"RCA_REPORT_{reason}: {ref}. {_REPORT_FAILURES[reason]}")
            if support:
                raise ContractViolation(
                    f"RCA_REPORT_CITATION_REQUIRED: Cite an eligible delivered report for {hypothesis_ref} "
                    f"in reports. Eligible references: {', '.join(sorted(support))}."
                )
            raise ContractViolation(
                f"RCA_INDEPENDENT_HVA_REPORT_REQUIRED: No independent full-mechanism support "
                f"has been delivered for {hypothesis_ref}."
            )
        accepted |= expected & support
    if accepted != expected:
        if len(selected) == 1:
            ref = next(ref for ref in refs if ref not in accepted)
            reason = failures.get(ref, "NOT_DELIVERED")
            if reason != "TARGET_MISMATCH":
                raise ContractViolation(f"RCA_REPORT_{reason}: {ref}. {_REPORT_FAILURES[reason]}")
        raise ContractViolation("RCA_INVALID_REPORT_REFERENCE: report_refs")
