"""Version and budget snapshot for diagnosis decisions."""

from anthill.contracts.base import StrictModel


class DiagnosisDecisionInput(StrictModel):
    case_id: str
    case_revision: int
    scope_revision: int
    evidence_version: str
    budget_used: dict[str, int]
    # None preserves an uncapped Case dimension, not an available-balance value.
    budget_limits: dict[str, int | None]
    constraints: tuple[str, ...] = ()
