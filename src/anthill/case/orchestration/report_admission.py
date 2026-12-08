"""Deterministic binding and applicability of independent verification reports."""

from collections.abc import Callable, Collection, Iterable
from hashlib import sha256

from pydantic import ValidationError

from anthill.case.references import require_reference
from anthill.contracts.cognition import BoundRef
from anthill.contracts.errors import ContractViolation
from anthill.contracts.goals import VerificationAssignment, VerificationReport


def report_ref(assignment_ref: str) -> str:
    return "REPORT:" + sha256(assignment_ref.encode()).hexdigest()[:24]


def report_wire(report: VerificationReport) -> dict:
    return {
        "report_ref": report.report_ref,
        "goal_id": report.goal_id,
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
        "reviewed_report_refs": list(report.reviewed_report_refs),
    }


def report_matches_delivery(report: VerificationReport, payload: dict) -> bool:
    return payload == report_wire(report) or payload == report.model_dump(mode="json")


def matches_assignment(report: VerificationReport, assignment: VerificationAssignment) -> bool:
    goal = assignment.goal
    return (
        report.report_ref == report_ref(assignment.assignment_ref)
        and report.agent_reported and report.rounds > 0 and bool(report.rationale)
        and report.case_id == goal.case_id
        and report.goal_id == goal.goal_id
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
            and payload.get("case_id") == assignment.goal.case_id
            and payload.get("goal_id") == assignment.goal.goal_id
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


def report_audit(reports, events, result, *, delivered, current) -> list[dict]:
    """Project saved reports using confirmed delivery and committed GDA adoption."""
    from anthill.case.orchestration.cognition import topology_ref

    revised = {
        (pin["ref"], pin["version"])
        for event in events
        if event["kind"] == "cognition_committed"
        and event["payload"]["producer"]["role"] == "diagnosis.general"
        for pins in event["payload"].get("hypothesis_evaluation_basis", {}).values()
        for pin in pins if pin["ref"].startswith("REPORT:")
    }
    response_refs = set(result.proposal.report_refs) if result else set()
    eligible = set()
    by_target = {}
    for report in reports:
        if (report.report_ref in current and report.coverage == "FULL_MECHANISM"
                and report.execution_outcome == "COMPLETED" and report.interaction_error is None
                and any(not topology_ref(pin.ref) for pin in report.material)):
            by_target.setdefault(report.target_ref, []).append(report)
    for target_reports in by_target.values():
        eligible.update(proven_support(tuple(target_reports), delivered)[0])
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


def report_is_current(report, state, scope_revision, task_revision, material: Callable) -> bool:
    from anthill.case.orchestration.cognition import material_binding

    if report.scope_revision != scope_revision or report.task_revision != task_revision:
        return False
    if report.coverage == "FULL_MECHANISM":
        hypothesis = state.hypothesis(report.target_ref)
        if (
            hypothesis is None
            or report.target_version != hypothesis.mechanism_version
            or report.mechanism != hypothesis.mechanism
            or set(report.fault_targets) != set(hypothesis.fault_targets)
        ):
            return False
    return (
        all(material_binding(material, pin.ref) == pin.version for pin in report.material)
        and all(
            (claim := state.claims.get(pin.ref)) is not None and claim.version == pin.version
            for pin in report.claims
        )
    )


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
    session, hypothesis_ref: str, material: Callable, *, delivered: bool = True, state=None,
) -> tuple[VerificationReport, ...]:
    from anthill.case.orchestration.cognition import topology_ref

    state = session.epistemic if state is None else state
    seen = delivered_report_refs(session.trace.events) if delivered else None
    return tuple(
        report
        for report in session.completed_reports.values()
        if report.report_ref and report.agent_reported and report.rounds > 0
        and report.interaction_error is None
        and (seen is None or report.report_ref in seen)
        and report.case_id == session.case.case_id
        and report.target_ref == hypothesis_ref
        and report.coverage == "FULL_MECHANISM"
        and report.execution_outcome == "COMPLETED"
        and any(not topology_ref(pin.ref) for pin in report.material)
        and report_is_current(report, state, session.scope.revision,
                              session.case.task.revision, material)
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


def require_independent_reports(session, selected, refs, material, *, state=None) -> None:
    expected = set(refs)
    if len(expected) != len(refs):
        raise ContractViolation("RCA_DUPLICATE_REPORT_REFERENCE: report_refs")
    accepted = set()
    delivered = delivered_report_refs(session.trace.events)
    for hypothesis_ref in selected:
        # A known, current counterexample also prevents settlement before GDA sees it.
        all_current = applicable_reports(
            session, hypothesis_ref, material, delivered=False, state=state,
        )
        support, refutations = proven_support(all_current, delivered)
        if not expected & support:
            code = "RCA_CONTESTED_MECHANISM" if refutations else "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
            raise ContractViolation(f"{code}: {hypothesis_ref}; cite an applicable complete HVA report")
        accepted |= expected & support
    if accepted != expected:
        raise ContractViolation("RCA_INVALID_REPORT_REFERENCE: report_refs")
