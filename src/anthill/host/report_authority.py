"""Bind producer authority and viewer permissions to the same transaction snapshot."""

from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING

from pydantic import ValidationError

from anthill.communication.delivery import (
    committed_report,
    delivered_report_refs,
    matches_assignment,
    native_report_action,
    report_assignment_started,
    reviewed_reports_available,
    verification_candidates,
    verification_request,
    verify_source_closure,
)
from anthill.communication.messages import CommunicationSourceProof, VerificationReport
from anthill.case.records import CaseStatus
from anthill.evidence.status import ObservationStatus
from anthill.host.resources import BudgetResource
from anthill.contracts.errors import DomainError, PermissionDenied
from anthill.evidence.observation_records import observation_fresh
from anthill.evidence.disclosure import verify_report_disclosures
from anthill.evidence.report_material import producer_material_status
from anthill.reasoning.reports import (
    ReportAuthority,
    current_report_subject,
    independent_report_gate,
    is_independent,
    report_is_current,
    require_independent_reports,
)
from anthill.topology.versions import topology_version

if TYPE_CHECKING:
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction
    from anthill.reasoning.epistemic_history import EpistemicCommit


def require_report_disclosure_sources(
    session, tx: "DomainTransaction", events: tuple[dict, ...],
    report_ref: str, material: Callable,
) -> None:
    """Check immutable actual-disclosure pins, separately from cited basis."""

    def deny() -> None:
        raise PermissionDenied("VERIFICATION_REPORT_DISCLOSURE_UNPROVEN")

    case_id = session.case.case_id
    if tx.get(case_id).task != session.case.task:
        deny()
    recipient = getattr(material, "__self__", None)
    permit = getattr(recipient, "permits_observation", None) or getattr(session, "permits_relation_source", None)
    if permit is None:
        deny()
    records = {row.evidence_id: row for row in tx.evidence(case_id, include_invalid=True)}
    store = session.store
    registry = getattr(getattr(session, "skill_state", None), "registry", None)

    # Recovery already projected the authorized topology for this read transaction.
    topology_basis = getattr(session, "report_topology_basis", None)

    def verify(proof: CommunicationSourceProof) -> None:
        nonlocal topology_basis
        if proof.inventory and proof.inventory != getattr(session.inventory, "source_ref", None):
            deny()
        verify_report_disclosures(
            tx, case_id, records=records, observations=proof.observations, evidence=proof.evidence,
            archives=proof.archives, permit=permit, epochs=session.epochs.model_dump(),
            allow_raw=getattr(session, "allow_model_raw_output", False),
            read_capture=lambda digest, length: store.raw_outputs(case_id).read_capture(
                digest, length, account=lambda _: None,
            ),
        )
        for key, version, original_only in proof.topology:
            if original_only:
                if topology_basis is None:
                    projector = getattr(recipient, "structural_projection", None) or getattr(
                        recipient, "verifier_relations", None,
                    )
                    if projector is None:
                        deny()
                    topology_basis = projector().citation_basis()
                from anthill.topology.query import original_report_proof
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

    verify_source_closure(report_ref, events, verify)


def report_disclosable(
    session, report: VerificationReport, material: Callable, *, tx: "DomainTransaction | None" = None,
) -> bool:
    """Check a recipient, including the counter-reports named by a support report."""
    from anthill.reasoning.cognition import material_binding

    try:
        if not reviewed_reports_available(
            report, session.completed_reports.values(), session.case.case_id,
            lambda pin: material_binding(material, pin.ref) == pin.version,
        ) or session.store is None:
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


def applicable_reports(
    session, hypothesis_ref: str, material: Callable, *, delivered: bool = True, state=None, tx=None,
) -> tuple[VerificationReport, ...]:
    state = session.epistemic if state is None else state
    seen = delivered_report_refs(session.trace.events) if delivered else None
    return tuple(
        report
        for report in session.completed_reports.values()
        if is_independent(report, session.case.case_id, hypothesis_ref)
        and (seen is None or report.report_ref in seen)
        and report_is_current(report, state, session.scope.revision,
                              session.case.task.revision, material)
        and report_disclosable(session, report, material, tx=tx)
    )


def _producer_topology(
    session, tx: "DomainTransaction", checkpoint: "EpistemicCommit", events: tuple[dict, ...],
    permitted: Callable, evaluated_at: datetime,
) -> dict[str, dict]:
    from anthill.host.scopes import InvestigationTarget
    from anthill.evidence.ledger import InMemoryEvidenceLedger
    from anthill.evidence.topology_sources import topology_source_lookup
    from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
    from anthill.topology.query import select_topology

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
) -> ReportAuthority:
    from anthill.host.permissions import ReadPermissionPolicy
    from anthill.reasoning.epistemic_history import EpistemicCommit
    from anthill.topology.versions import topology_ref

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
    if not current_report_subject(report, state, scope.revision, session.case.task.revision):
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

    def producer_observation(row) -> ReportAuthority:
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

    material = producer_material_status(
        tx, report, journal, producer_observation=producer_observation,
        read_range=lambda *args: session.store.raw_outputs(case_id).read_range(*args),
    )
    if material not in {"CURRENT", "UNKNOWN"}:
        return material
    unresolved = material == "UNKNOWN"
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


def assess_reports(
    session, hypothesis_ref: str, material: Callable, *, state=None,
    tx: "DomainTransaction | None" = None, failures: dict[str, str] | None = None,
    current_refs: list[str] | None = None,
) -> tuple[set[str], set[str], bool]:
    """Combine producer authority and recipient eligibility, never exporting hidden refs."""
    store = getattr(session, "store", None)
    if tx is None and store is not None:
        with store.transaction(write=False) as read:
            return assess_reports(
                session, hypothesis_ref, material, state=state, tx=read,
                failures=failures, current_refs=current_refs,
            )
    state = session.epistemic if state is None else state
    case_id = session.case.case_id
    events = tuple(session.trace.events) if tx is None else tx.diagnosis_events(case_id)
    recipient_reports = applicable_reports(
        session, hypothesis_ref, material, delivered=False, state=state, tx=tx,
    )
    if current_refs is not None:
        current_refs.extend(row.report_ref for row in recipient_reports)
    candidates, delivered, blocked = verification_candidates(
        tx, case_id, events, hypothesis_ref, session.completed_reports.values(),
    )

    def authority(report: VerificationReport) -> ReportAuthority:
        try:
            return _report_authority(session, tx, report, state, events) if tx else "UNKNOWN"
        except (DomainError, ValidationError, SQLiteError, OSError, KeyError, TypeError, ValueError):
            return "UNKNOWN"

    return independent_report_gate(
        case_id, hypothesis_ref, candidates=candidates.values(), recipient_reports=recipient_reports,
        delivered=delivered, authority=authority, blocked=blocked, failures=failures,
    )


def require_selected_reports(session, selected, refs, material, *, state=None, tx=None) -> None:
    """Evaluate all selections in the caller's transaction, or one new read snapshot."""
    store = getattr(session, "store", None)
    with (store.transaction(write=False) if tx is None and store is not None else nullcontext(tx)) as read:
        require_independent_reports(
            selected, refs, evaluate=lambda ref, failures: assess_reports(
                session, ref, material, state=state, tx=read, failures=failures,
            ),
        )
