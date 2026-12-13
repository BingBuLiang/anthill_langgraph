from typing import Literal, Self

from pydantic import Field, model_validator

from anthill.communication.messages import ScopingHandoffPayload
from anthill.contracts.base import ProposalText, StrictModel
from anthill.network.object_ref import ObjectRef

ScopingReturnTrigger = Literal["MODEL_BUDGET"]


class ScopingGoal(StrictModel):
    """Case initialization input. Directed work uses the received REQUEST."""

    mode: Literal["INITIAL_SCOPE"] = "INITIAL_SCOPE"
    objective: ProposalText
    known_objects: tuple[ObjectRef, ...] = Field()
    structural_unknowns: tuple[ProposalText, ...] = Field(min_length=1, max_length=8)
    expected_result: ProposalText
    boundary_devices: tuple[ProposalText, ...]


class ScopingRawCoverage(StrictModel):
    """Archive coordinates still unread by Scoping, in half-open byte ranges."""

    observation_id: str
    captured_bytes: int
    capture_complete: bool
    unread_ranges: tuple[tuple[int, int], ...]


class ScopingResult(StrictModel):
    """Host-bound snapshot of one investigation and its committed sources."""

    delegation_id: str
    parent_assignment_ref: str | None = None
    goal: ScopingGoal | None = None
    outcome: Literal["ANSWERED", "PARTIAL", "BLOCKED"]
    stop_reason: str
    return_trigger: ScopingReturnTrigger | None = None
    case_revision: int
    scope_revision: int
    model_calls: int
    topology_refs: tuple[str, ...] = ()
    physical_reads: int
    evidence_accesses: int
    budget_used: dict[str, int] = Field(default_factory=dict)
    observation_refs: tuple[str, ...] = ()
    scoping_raw_coverage: tuple[ScopingRawCoverage, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
    request_ref: str | None = None
    communication_ref: str | None = Field(default=None, min_length=1)
    local_payload: ScopingHandoffPayload | None = None
    handoff_admission_partial: bool = False

    @model_validator(mode="after")
    def single_cognition_authority(self) -> Self:
        if self.communication_ref is not None and self.local_payload is not None:
            raise ValueError("scoping communication and local cognition are mutually exclusive")
        if self.local_payload is not None and (
            self.goal is None
            or self.stop_reason not in {"SUBMITTED", "SUBMITTED_AT_LIMIT"}
        ):
            raise ValueError("local cognition requires an accepted Initial Scoping return")
        if self.handoff_admission_partial and (
            self.goal is None
            or self.communication_ref is None and self.local_payload is None
        ):
            raise ValueError("partial admission requires an accepted Initial Scoping handoff")
        return self
