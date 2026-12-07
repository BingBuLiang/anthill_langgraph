"""Basic reference checks shared by Case consumers. Role and operation gates stay with callers."""

from collections.abc import Callable, Mapping
from hashlib import sha256
from json import dumps, loads

from pydantic import JsonValue
from pydantic_core import to_json

from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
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
        "Use this Topology reference as a neutral GROUNDS source. For SUPPORTS or REFUTES, "
        "retrieve actual Evidence with INSPECT_EVIDENCE or cite an applicable Claim."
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
    def __init__(
        self, kind: str, problem: str, field: str, ref: str, *,
        guidance: str | None = None, details: dict[str, JsonValue] | None = None,
    ):
        self.code = f"{kind}_{problem}"
        self.field = field
        self.ref = ref
        self.guidance = guidance or _GUIDANCE[problem]
        self.details = details or {}
        super().__init__(f"{self.code}: {self.guidance}")

    def feedback(self) -> dict[str, JsonValue]:
        return {
            "code": self.code, "field_path": self.field, "invalid_refs": [self.ref],
            "next_step": self.guidance,
            **self.details,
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


def bind_delivered_version(
    ref: str, field: str, *, current: int | str,
    delivered: dict[str, set[int | str]], request: dict[str, set[int | str]],
    kind: str,
) -> str:
    """Resolve a current object without replacing the Agent's delivered version."""
    canonical, marker, _ = ref.rpartition("@")
    if not marker:
        canonical = ref
    known = delivered.get(canonical, set())
    shown = request.get(canonical, set())
    guidance = (
        "Use the version_ref from the current Workbench or retrieve the canonical ref "
        "with INSPECT_EVIDENCE before retrying."
    )
    if marker:
        binding = {version for version in known if ref == f"{canonical}@{version}"}
    else:
        binding = shown or known
    if len(binding) > 1:
        raise ReferenceIssue(kind, "AMBIGUOUS", field, ref, guidance=guidance)
    if not binding:
        raise ReferenceIssue(kind, "NOT_DELIVERED", field, ref, guidance=guidance)
    if binding != {current}:
        raise ReferenceIssue(kind, "STALE", field, ref, guidance=guidance)
    return canonical


def canonical_ref(ref: str) -> str:
    return ref.rsplit("@", 1)[0]


def topology_version(basis: object) -> str:
    return sha256(dumps(loads(to_json(basis)), sort_keys=True).encode()).hexdigest()


def _topology_rows(view: dict):
    rows = (*view.get("nodes", ()), *view.get("edges", ()), view.get("node"))
    return (row for row in rows if isinstance(row, dict))


def present_topology_versions(view: dict, basis: Mapping[str, dict]) -> dict:
    for row in _topology_rows(view):
        if (ref := row["id"]) in basis:
            row["version_ref"] = f"{ref}@{topology_version(basis[ref])}"
    return view


def note_topology_delivery(versions: dict[str, set[int | str]], view: dict) -> None:
    for row in _topology_rows(view):
        if binding := row.get("version_ref"):
            ref, stamp = binding.rsplit("@", 1)
            versions.setdefault(ref, set()).add(stamp)
