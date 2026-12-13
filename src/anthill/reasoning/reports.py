"""Evaluate independent mechanism coverage, versioned arguments and counterevidence."""

from collections import deque
from collections.abc import Callable, Collection, Iterable
from typing import Literal

from anthill.communication.delivery import report_fingerprint
from anthill.communication.messages import VerificationReport
from anthill.reasoning.records import BoundRef
from anthill.contracts.errors import ContractViolation
from anthill.agents.hypothesis_verification.actions import ReportVerification
from anthill.evidence.references import ReferenceIssue, require_reference
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.reasoning.versions import canonical_ref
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


def bind_report_basis(
    action: ReportVerification, *, state: EpistemicState, bind_version: Callable,
    delivered_versions: dict[str, set[int | str]],
    delivered_bases: dict[tuple[str, int], list[tuple[BoundRef, ...]]],
    project_sources: Callable, received: Callable[[str], str | None],
    resolve_material: Callable, citation_receipts: Callable | None,
    counter_reports: Callable, delivered_reports: Collection[str],
) -> tuple[tuple[BoundRef, ...], tuple[BoundRef, ...], dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Expand only actually delivered, version-bound sources; never evaluate the Agent's conclusion."""
    if len(set(action.basis_refs)) != len(action.basis_refs):
        raise ReferenceIssue(
            "REPORT", "DUPLICATE_BASIS", "basis_refs", "",
            guidance="Submit each supporting reference only once.",
        )
    claims: dict[str, BoundRef] = {}
    material: dict[str, BoundRef] = {}
    claim_sources: dict[str, dict[str, None]] = {}
    material_receipts: dict[str, tuple[str, ...]] = {}
    pending = deque((ref, None, f"basis_refs[{index}]", None) for index, ref in enumerate(action.basis_refs))
    while pending:
        ref, version, field, source_claim = pending.popleft()
        if claim := state.claims.get(canonical_ref(ref)):
            if version is None:
                ref = bind_version(ref, field, claim.version, "CLAIM")
            elif version != claim.version or version not in delivered_versions.get(ref, ()):
                raise ReferenceIssue("CLAIM", "NOT_DELIVERED", field, ref)
            if ref in claims:
                continue
            subject = BoundRef(ref=ref, version=claim.version)
            claims[ref] = subject
            current_bases = {
                row.basis for row in state.claim_evaluations.values()
                if row.subject == subject and row.status is not None
            }
            current_bases.update(
                (row.source,) for row in state.relations.values() if row.target == subject
            )
            stored_bases = tuple(current_bases)
            projected_bases = project_sources([
                [pin.model_dump(mode="json") for pin in basis] for basis in stored_bases
            ])
            for delivered_basis in delivered_bases.get((ref, claim.version), ()):
                for basis, wire in zip(stored_bases, projected_bases, strict=True):
                    # A stable exact-range span preserves the original source
                    # identity here. An Observation locator alone does not.
                    if all(
                        row["ref"] == pin.ref or row["ref"].startswith("span:")
                        for pin, row in zip(basis, wire, strict=True)
                    ) and delivered_basis == tuple(BoundRef.model_validate(row) for row in wire):
                        pending.extend((pin.ref, pin.version, field, subject.ref) for pin in basis)
            continue
        # A Claim may point to a window originally delivered to its producer.
        # The new verifier must have received the identical authorized bytes.
        if version is not None and ref == version and (replacement := received(ref)):
            ref = version = replacement
        current = resolve_material(ref, field)
        if version is not None and current != version:
            raise ReferenceIssue("EVIDENCE", "STALE", field, ref)
        canonical = canonical_ref(ref) if topology_ref(ref) else ref
        material[canonical] = BoundRef(ref=canonical, version=current)
        if citation_receipts is not None and (ids := citation_receipts(ref, field)):
            material_receipts[canonical] = ids
        if source_claim is not None:
            claim_sources.setdefault(source_claim, {})[canonical] = None
    if action.status in {"SUPPORTED", "REFUTED", "PROVISIONAL"} and not any(
        not topology_ref(ref) for ref in material
    ):
        raise ReferenceIssue(
            "REPORT", "EVIDENCE_BASIS_REQUIRED", "basis_refs", "",
            guidance="Cite actual evidence delivered to this assignment for a directional assessment.",
        )
    refutations = {report.report_ref for report in counter_reports()}
    for index, ref in enumerate(action.reviewed_report_refs):
        if ref not in refutations or ref not in delivered_reports:
            raise ReferenceIssue(
                "REPORT", "NOT_DELIVERED", f"reviewed_report_refs[{index}]", ref,
                guidance="Use a current, delivered counter-report or omit an unreviewed reference.",
            )
    return (
        tuple(claims.values()), tuple(material.values()),
        {claim: tuple(refs) for claim, refs in claim_sources.items()}, material_receipts,
    )
