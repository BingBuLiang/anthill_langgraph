"""Core predicates over trusted, scoped evidence."""

from collections.abc import Set
from dataclasses import dataclass

from anthill.contracts.enums import AssertionPolarity, TruthValue
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.evidence.applicability import EvidenceApplicability, assess_joint_applicability
from anthill.verification.args import ExistsArgs
from anthill.verification.objects import BgpRouteIdentity
from anthill.verification.route_support import ROUTE_SELECTION_CONTRACTS, route_support
from anthill.verification.truth import assertion_truth, truth_from_support


@dataclass(frozen=True, slots=True)
class EvidenceBundle:
    """Active evidence records from the ledger for one case."""

    case_id: str
    records: tuple[EvidenceRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class ExistsCheckResult:
    predicate_truth: TruthValue
    assertion_truth: TruthValue
    positive_evidence_refs: tuple[str, ...]
    negative_evidence_refs: tuple[str, ...]
    excluded_evidence_refs: tuple[str, ...]
    unresolved_reason: str | None = None


def check_exists(
    subject: BgpRouteIdentity,
    args: ExistsArgs,
    evidence: EvidenceBundle,
    evaluation: EvaluationContext,
    *,
    parser_versions: Set[str],
    polarity: AssertionPolarity = AssertionPolarity.POSITIVE,
) -> ExistsCheckResult:
    """Check exact selected Loc-RIB existence at the evaluation scope and version."""
    positive: list[EvidenceRecord] = []
    negative: list[EvidenceRecord] = []
    for record in evidence.records:
        support = route_support(
            record,
            subject,
            args,
            evaluation,
            case_id=evidence.case_id,
            parser_versions=parser_versions,
        )
        if support is not None:
            (positive if support else negative).append(record)

    positive_refs = {record.evidence_id for record in positive}
    negative_refs = {record.evidence_id for record in negative}
    reason = None
    if positive and negative:
        positive_refs = set()
        negative_refs = set()
        for witness in positive:
            for absence in negative:
                if assess_joint_applicability(witness, absence) is EvidenceApplicability.APPLICABLE:
                    positive_refs.add(witness.evidence_id)
                    negative_refs.add(absence.evidence_id)
        if not positive_refs:
            reason = "Opposing route evidence has no jointly applicable context."
    elif not positive and not negative:
        if args.selection not in ROUTE_SELECTION_CONTRACTS:
            reason = f"No route evidence contract covers selection={args.selection}."
        else:
            reason = "No applicable route witness or complete closed-world absence proof."

    predicate = truth_from_support(bool(positive_refs), bool(negative_refs))
    excluded = {record.evidence_id for record in evidence.records} - positive_refs - negative_refs
    return ExistsCheckResult(
        predicate_truth=predicate,
        assertion_truth=assertion_truth(predicate, polarity),
        positive_evidence_refs=tuple(sorted(positive_refs)),
        negative_evidence_refs=tuple(sorted(negative_refs)),
        excluded_evidence_refs=tuple(sorted(excluded)),
        unresolved_reason=reason,
    )
