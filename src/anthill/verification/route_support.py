"""Single-record proof conditions shared by the route resolver and checker."""

from collections.abc import Set

from anthill.contracts.enums import EvidenceOrigin
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord
from anthill.evidence.applicability import EvidenceApplicability, assess_applicability
from anthill.evidence.coverage import can_prove_absence
from anthill.verification.args import ExistsArgs
from anthill.verification.objects import BgpRouteIdentity

ROUTE_SELECTION_CONTRACTS = frozenset({"selected"})


def route_support(
    record: EvidenceRecord,
    subject: BgpRouteIdentity,
    args: ExistsArgs,
    evaluation: EvaluationContext,
    *,
    case_id: str,
    parser_versions: Set[str] | None,
) -> bool | None:
    """Classify a trusted L2 record as a witness, absence proof, or neither."""
    domain = subject.domain
    if (
        args.selection not in ROUTE_SELECTION_CONTRACTS
        or record.origin is not EvidenceOrigin.OBSERVED_STATE
        or record.coverage.domain != domain
        or record.fact.get("prefix") != str(subject.prefix)
        # Older L2 records were emitted under the selected-only response contract.
        or record.fact.get("selection", "selected") != args.selection
        or (parser_versions is not None and record.parser_version not in parser_versions)
        or assess_applicability(record, evaluation, case_id=case_id, subject_key=domain)
        is not EvidenceApplicability.APPLICABLE
    ):
        return None
    present = record.fact.get("present")
    if present is True:
        return True
    if present is False and can_prove_absence(record.coverage, domain):
        return False
    return None
