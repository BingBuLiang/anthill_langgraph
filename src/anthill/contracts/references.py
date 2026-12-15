"""Basic reference checks shared by Case consumers. Role and operation gates stay with callers."""

from pydantic import JsonValue

from anthill.contracts.errors import ContractViolation

_GUIDANCE = {
    "NOT_FOUND": "Use an exact reference from the current Case context.",
    "OUTSIDE_SCOPE": "Use material within the authorized scope or request a new authorized assignment.",
    "SOURCE_UNAVAILABLE": "Retrieve a successful observation from an authorized source.",
    "WRONG_SOURCE": "Read configuration on the anchored device and cite that evidence.",
    "DEVICE_MISMATCH": "Use configuration evidence from the device named in this anchor.",
    "NOT_DELIVERED": "Read the indicated observation range before citing its E reference.",
    "STALE": "Obtain current evidence or reassess using current dependencies.",
    "NO_DIRECTIONAL_BASIS": (
        "Use this Topology reference as a neutral GROUNDS source. For SUPPORTS or REFUTES, "
        "cite delivered Evidence or cite an applicable Claim."
    ),
    "NOT_CURRENT_OR_DELIVERED": "Retrieve the current topology node or edge before citing it.",
    "RANGE_MISMATCH": "Retrieve the current archive range and use its delivered material_ref.",
    "WRONG_TYPE": "Use a reference of the type required by this field.",
    "QUOTE_REQUIRED": "Replace the bare ID with source and an exact, unique excerpt of delivered stdout.",
    "OBJECT_NOT_RECORD": (
        "Use a current topology node or edge ID, or a same-update alias in topology_refs."
    ),
}


class ReferenceIssue(ContractViolation):
    def __init__(
        self,
        kind: str,
        problem: str,
        field: str,
        ref: str,
        *,
        guidance: str | None = None,
        details: dict[str, JsonValue] | None = None,
    ):
        self.code = f"{kind}_{problem}"
        self.field = field
        self.ref = ref
        self.guidance = guidance or _GUIDANCE[problem]
        self.details = details or {}
        super().__init__(f"{self.code}: {self.guidance}")

    def feedback(self) -> dict[str, JsonValue]:
        return {
            "code": self.code,
            "field_path": self.field,
            "invalid_refs": [self.ref] if self.ref else [],
            "next_step": self.guidance,
            **self.details,
        }


def canonical_ref(ref: str) -> str:
    return ref.rsplit("@", 1)[0]


def bind_delivered_version(
    ref: str,
    field: str,
    *,
    current: int | str,
    delivered: dict[str, set[int | str]],
    request: dict[str, set[int | str]],
    kind: str,
) -> str:
    """Resolve a current object without replacing the Agent's delivered version."""
    canonical, marker, _ = ref.rpartition("@")
    if not marker:
        canonical = ref
    known = delivered.get(canonical, set())
    shown = request.get(canonical, set())
    guidance = "Use the exact version_ref from a current result before retrying."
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
