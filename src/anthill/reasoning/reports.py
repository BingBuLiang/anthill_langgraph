"""Evaluate independent mechanism coverage, versioned arguments and counterevidence."""

from collections.abc import Callable, Collection, Iterable
from typing import Literal

from anthill.communication.delivery import report_fingerprint
from anthill.communication.messages import VerificationReport
from anthill.contracts.cognition import BoundRef
from anthill.contracts.errors import ContractViolation
from anthill.evidence.references import require_reference
from anthill.reasoning.cognition import material_binding
from anthill.topology.versions import topology_ref


def current_report_subject(report, state, scope_revision, task_revision) -> bool:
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
    return (
        current_report_subject(report, state, scope_revision, task_revision)
        and all(material_binding(material, pin.ref) == pin.version for pin in report.material)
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


def is_independent(report: VerificationReport, case_id: str, hypothesis_ref: str) -> bool:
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


ReportAuthority = Literal["CURRENT", "UNKNOWN", "SCOPE_CHANGED", "MECHANISM_CHANGED",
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


def independent_report_gate(
    case_id: str, hypothesis_ref: str, *, candidates: Iterable[VerificationReport],
    recipient_reports: Iterable[VerificationReport], delivered: Collection[str],
    authority: Callable[[VerificationReport], ReportAuthority], blocked: bool,
    failures: dict[str, str] | None = None,
) -> tuple[set[str], set[str], bool]:
    """Require independent support and review of every current refutation."""
    recipient_by_ref = {row.report_ref: row for row in recipient_reports}
    current = []
    for report in candidates:
        ref = report.report_ref
        if not ref:
            continue
        if ref not in delivered and report.conclusion != "REFUTED":
            continue
        if not is_independent(report, case_id, hypothesis_ref):
            if failures is not None and ref in delivered:
                if report.coverage != "FULL_MECHANISM":
                    failures[ref] = "PREMISE_ONLY"
                elif report.target_ref != hypothesis_ref:
                    failures[ref] = "TARGET_MISMATCH"
                else:
                    failures[ref] = "NOT_INDEPENDENT"
            continue
        recipient_can_use = recipient_by_ref.get(ref) == report
        validity = authority(report)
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


def require_independent_reports(
    selected: Collection[str], refs: Collection[str], *, evaluate: Callable,
) -> None:
    expected = set(refs)
    if len(expected) != len(refs):
        raise ContractViolation("RCA_DUPLICATE_REPORT_REFERENCE: report_refs")
    accepted = set()
    failures: dict[str, str] = {}
    for hypothesis_ref in selected:
        failures.clear()
        support, refutations, blocked = evaluate(hypothesis_ref, failures)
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
