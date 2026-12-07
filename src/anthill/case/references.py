"""Basic reference checks shared by Case consumers. Role and operation gates stay with callers."""

from collections.abc import Callable

from pydantic import JsonValue

from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.goals import AssessmentRecord
from anthill.contracts.observations import ObservationRecord

_GUIDANCE = {
    "NOT_FOUND": "Use an exact reference from current Case context or INSPECT_EVIDENCE.",
    "OUTSIDE_SCOPE": "Use material within the authorized scope or request a new authorized assignment.",
    "SOURCE_UNAVAILABLE": "Retrieve a successful observation from an authorized source.",
    "WRONG_SOURCE": "Read configuration on the anchored device and cite that evidence.",
    "DEVICE_MISMATCH": "Use configuration evidence from the device named in this anchor.",
    "NOT_DELIVERED": "Use INSPECT_EVIDENCE to retrieve the fact or archive window before citing it.",
    "STALE": "Obtain current evidence or reassess using current dependencies.",
    "NO_DIRECTIONAL_BASIS": (
        "Use this reference as neutral context in basis_refs. For supports or conflicts, "
        "retrieve the actual Evidence with INSPECT_EVIDENCE or cite an applicable directional assessment."
    ),
    "NOT_CURRENT_OR_DELIVERED": "Retrieve the current topology node or edge before citing it.",
    "RANGE_MISMATCH": "Retrieve the current archive range and use its delivered span or receipt ID.",
    "WRONG_TYPE": "Use a reference of the type required by this field.",
    "QUOTE_REQUIRED": "Replace the bare ID with source and an exact, unique excerpt of delivered stdout.",
    "OBJECT_NOT_RECORD": (
        "Use a current topology node or edge ID, or a same-update alias in topology_refs. "
        "For a Lead with an object alias or obj: ID, put it in object_refs and supply basis_refs."
    ),
}


class ReferenceIssue(ContractViolation):
    def __init__(self, kind: str, problem: str, field: str, ref: str):
        self.code = f"{kind}_{problem}"
        self.field = field
        self.ref = ref
        self.guidance = _GUIDANCE[problem]
        super().__init__(f"{self.code}: {self.guidance}")

    def feedback(self) -> dict[str, JsonValue]:
        return {
            "code": self.code, "field_path": self.field, "invalid_refs": [self.ref],
            "next_step": self.guidance,
        }


def require_reference(
    kind: str, field: str, ref: str, *, exists: bool, permitted: bool = True,
    applicable: bool = True, delivered: bool = True,
) -> None:
    """Check identity and scope before disclosing any delivery or applicability detail."""
    if not exists:
        raise ReferenceIssue(kind, "NOT_FOUND", field, ref)
    if not permitted:
        raise ReferenceIssue(kind, "OUTSIDE_SCOPE", field, ref)
    if not applicable:
        raise ReferenceIssue(kind, "STALE", field, ref)
    if not delivered:
        raise ReferenceIssue(kind, "NOT_DELIVERED", field, ref)


def resolve_evidence(
    case_id: str,
    field: str,
    ref: str,
    record: EvidenceRecord | None,
    source: ObservationRecord | None,
    *,
    active: bool = True,
    epochs: ContextEpochs | None = None,
    strict_epochs: bool = False,
    permitted: Callable[[ObservationRecord], bool] = lambda _: True,
    delivered: bool = True,
) -> tuple[EvidenceRecord, ObservationRecord]:
    # Cross-Case values have the same external response as a missing Case-local ID.
    require_reference(
        "EVIDENCE", field, ref,
        exists=record is not None and record.case_id == case_id and record.evidence_id == ref,
    )
    assert record is not None
    if (
        source is None or source.case_id != case_id or source.observation_id != record.observation_id
        or (source.request is not None and not source.matches_request(source.request))
    ):
        raise ReferenceIssue("EVIDENCE", "SOURCE_UNAVAILABLE", field, ref)
    require_reference("EVIDENCE", field, ref, exists=True, permitted=permitted(source))
    if source.status is not ObservationStatus.SUCCEEDED:
        raise ReferenceIssue("EVIDENCE", "SOURCE_UNAVAILABLE", field, ref)
    matches = epochs is None or all(
        expected is None or (actual is None and not strict_epochs) or expected == actual
        for name, expected in epochs.model_dump().items()
        for actual in (getattr(record.version, name, None),)
    )
    require_reference(
        "EVIDENCE", field, ref, exists=True, applicable=active and matches, delivered=delivered,
    )
    return record, source


def resolve_assessment(
    case_id: str, field: str, ref: str, record: AssessmentRecord | None, *,
    permitted: bool = True, applicable: bool = True, delivered: bool = True,
) -> AssessmentRecord:
    require_reference(
        "ASSESSMENT", field, ref,
        exists=record is not None and record.case_id == case_id and record.assessment_id == ref,
        permitted=permitted, applicable=applicable, delivered=delivered,
    )
    assert record is not None
    return record
