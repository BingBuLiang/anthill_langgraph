"""Verification planning interface and deterministic fake."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

from anthill.contracts.context_pack import ContextPack
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationGoal,
    VerificationPlanProposal,
    VerificationReferenceIssue,
)
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.verification.plan_prompt import build_verification_plan_prompt
from anthill.verification.predicates import PredicateRegistry


@dataclass(frozen=True, slots=True)
class VerificationProgress:
    rounds: int
    findings: tuple[VerificationFinding, ...]
    gaps: tuple[str, ...]
    observed_evidence: tuple[EvidenceRecord, ...] = ()
    read_statuses: tuple[str, ...] = ()
    reference_issues: tuple[VerificationReferenceIssue, ...] = ()


class PlannerExhausted(Exception):
    """The planner has no additional proposals."""


class VerificationPlanner(Protocol):
    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationPlanProposal: ...


class FakeVerificationPlanner:
    def __init__(self, plans: Iterable[VerificationPlanProposal]) -> None:
        self._plans = iter(plan.model_copy(deep=True) for plan in plans)

    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationPlanProposal:
        plan = next(self._plans, None)
        if plan is None:
            raise PlannerExhausted
        if plan.goal_id != goal.goal_id:
            raise ValueError("Goal mismatch")
        return plan


class ModelVerificationPlanner:
    """Propose claims for one assignment using its exact Host-granted targets."""

    def __init__(
        self,
        model: StructuredModel,
        assignment: VerificationAssignment,
        registry: PredicateRegistry,
        context: ContextPack,
        *,
        record: Callable[[str, VerificationPlanProposal], None],
    ) -> None:
        self._model = model
        self._assignment = assignment
        self._instructions = build_verification_plan_prompt(registry, include_output_schema=False)
        self._context = context
        self._record = record

    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationPlanProposal:
        proposal = await self._model.propose(
            "diagnosis.verifier",
            self._instructions
            + (
                "\nFor this experiment propose only EXISTS for BGP_ROUTE in loc_rib and "
                "EQUALS on BGP_PEER session_state. Match exact granted targets. Prefer one "
                "decisive claim per goal. If the question requires unsupported checks, "
                "describe the missing capability in stopping_rationale. A proxy check is "
                "DEPENDENCY or AUXILIARY. Only a direct measurement of the goal observable "
                "can be DECISIVE. Peer state and Loc-RIB presence are both proxies for policy "
                "binding, policy evaluation, or advertisement. "
                "Copy every identity key from the exact target into subject.identity, including "
                "device, vrf and afi_safi even if also in scope. For BGP_ROUTE this includes "
                "table and prefix. For BGP_PEER this includes peer. "
                "Use an empty args object for EXISTS and claim.scope.device for the device. "
                "Do not propose wildcards or discovery: this worker has exact targets. "
                "Copy addresses_refs only from allowed_addresses_refs. Goal evidence_refs, "
                "finding_refs, object_refs and goal_id are context, never addresses_refs. "
                "If progress contains reference_issues, repair those fields before retrying. "
                'For an unanswerable goal return {"goal_id":"<copy the goal id>",'
                '"stopping_rationale":"<specific missing capability>"} alone.'
            ),
            {
                "goal": goal,
                "allowed_addresses_refs": sorted(goal.plan_addressable_refs),
                "allowed_operations": sorted(self._assignment.allowed_operations),
                "exact_targets": [
                    target.model_dump(mode="json", exclude_none=True)
                    for target in self._assignment.granted_scope.targets
                ],
                "context": self._context.model_dump(mode="json", exclude_defaults=True),
                "progress": progress,
            },
            VerificationPlanProposal,
        )
        self._record("verification_plan", proposal)
        return proposal
