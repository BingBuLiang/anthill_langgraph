"""Version and budget snapshot for diagnosis decisions."""

from anthill.contracts.base import StrictModel


class DiagnosisDecisionInput(StrictModel):
    case_id: str
    case_revision: int
    scope_revision: int
    evidence_version: str
    budget_used: dict[str, int]
    budget_limits: dict[str, int]
    constraints: tuple[str, ...] = ()
