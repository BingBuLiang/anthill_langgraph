"""Bind formal Scoping handoffs to observed execution facts."""

from anthill.contracts.enums import BudgetResource
from anthill.contracts.scoping import (
    DirectedScopingReturn, InitialScopingHandoff, ScopingGoal, ScopingResult, ScopingReturnTrigger,
)

RESULT_RELATION_LIMIT = 16


def build_scoping_result(
    *,
    delegation_id: str,
    goal: ScopingGoal | None,
    returned: InitialScopingHandoff | DirectedScopingReturn | None,
    stop_reason: str,
    model_calls: int,
    case_revision: int,
    scope_revision: int,
    topology_refs: tuple[str, ...],
    observation_operations: dict[str, str],
    new_evidence: tuple[str, ...],
    new_spans: tuple[str, ...],
    budget_used: dict[str, int],
    relevant_topology: bool = False,
    research_topology: bool = False,
    delivered_material: bool = False,
    return_trigger: ScopingReturnTrigger | None = None,
) -> ScopingResult:
    references = tuple(dict.fromkeys(topology_refs))
    spans = tuple(dict.fromkeys(new_spans))
    evidence = tuple(dict.fromkeys(new_evidence))
    observations = tuple(observation_operations)
    material = bool(relevant_topology or references or (returned is not None and delivered_material))
    answered = relevant_topology and (
        isinstance(returned, InitialScopingHandoff) and returned.handoff_readiness == "SUFFICIENT"
    )
    return ScopingResult(
        delegation_id=delegation_id, goal=goal,
        outcome=(
            "ANSWERED" if answered
            else "PARTIAL" if material
            else "BLOCKED"
        ),
        stop_reason=stop_reason, return_trigger=return_trigger, case_revision=case_revision,
        scope_revision=scope_revision,
        model_calls=model_calls,
        physical_reads=budget_used.get(BudgetResource.NETWORK_READ.value, 0),
        evidence_accesses=budget_used.get(BudgetResource.EVIDENCE_ACCESS.value, 0),
        budget_used=budget_used,
        observation_refs=observations, evidence_refs=evidence, span_refs=spans,
        topology_refs=references if research_topology else references[:RESULT_RELATION_LIMIT],
    )
