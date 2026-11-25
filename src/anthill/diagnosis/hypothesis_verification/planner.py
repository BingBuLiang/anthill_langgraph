"""Verification planning interface and deterministic fake."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Protocol

from anthill.contracts.context_pack import ContextPack
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationGoal,
    VerificationObligation,
    VerificationPlanProposal,
    VerificationReferenceIssue,
)
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.verification.checkers.runtime import VerificationRuntime
from anthill.verification.plan_prompt import build_verification_plan_prompt


@dataclass(frozen=True, slots=True)
class VerificationProgress:
    rounds: int
    findings: tuple[VerificationFinding, ...]
    gaps: tuple[str, ...]
    observed_evidence: tuple[EvidenceRecord, ...] = ()
    read_statuses: tuple[str, ...] = ()
    reference_issues: tuple[VerificationReferenceIssue, ...] = ()
    obligations: tuple[VerificationObligation, ...] = ()
    remaining_budget: dict[str, int] = field(default_factory=dict)
    requirements: tuple[dict[str, object], ...] = ()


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
        runtime: VerificationRuntime,
        context: ContextPack,
        *,
        record: Callable[[str, VerificationPlanProposal], None],
    ) -> None:
        self._model = model
        self._assignment = assignment
        self._runtime = runtime
        self._instructions = build_verification_plan_prompt(
            runtime.resolver.predicates, include_output_schema=False,
        )
        self._context = context
        self._record = record

    async def propose_next(
        self, goal: VerificationGoal, progress: VerificationProgress
    ) -> VerificationPlanProposal:
        proposal = await self._model.propose(
            "diagnosis.verifier",
            self._instructions
            + (
                "\nMatch exact granted targets and use schema identity keys and typed args. "
                "Only direct checks of the Goal's observable may be DECISIVE. "
                "A capability entry describes installation and authorization, while progress "
                "reports evidence and semantics currently established for each obligation. "
                "For policy, an unconfirmed profile may become known through a permitted "
                "configuration read. Unsupported scopes and semantics must stop that branch. "
                "Do not invent a discovery permission. Copy addresses_refs only from "
                "allowed_addresses_refs. Repair structured reference issues before retrying. "
                "Consult obligations, remaining budget and requirement gaps to choose work. "
                "For an unanswerable goal, submit goal_id and a specific stopping_rationale."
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
                "verification_capabilities": self._capabilities(),
            },
            VerificationPlanProposal,
        )
        self._record("verification_plan", proposal)
        return proposal

    def _capabilities(self) -> list[dict[str, object]]:
        installed = self._runtime.checker_ids
        available = self._runtime.resolver.capabilities.operations
        approved = self._assignment.allowed_operations
        capabilities = []
        for spec in self._runtime.resolver.predicates.specifications:
            operations = set(spec.acquisition_operations) & available
            model = spec.semantic_model
            profiles = [
                profile for profile in self._runtime.profiles.all_profiles()
                if model is not None and model.accepts(profile) and profile.platform_versions
            ]
            capabilities.append({
                "predicate": spec.name.value,
                "object_type": spec.subject_type.value,
                "checker_id": spec.checker_id,
                "proof_scope": spec.proof_scope,
                "checker_installed": spec.checker_id in installed,
                "platform_read_operations": sorted(operations),
                "authorized_operations": sorted(operations & approved),
                "semantic_scope": None if model is None else {
                    "model_version": model.model_version,
                    "afi_safi": sorted(model.afi_safi),
                    "stages": sorted(model.stages),
                    "features": sorted(model.supported_features),
                    "approved_profiles": [
                        {
                            "profile_id": item.profile_id,
                            "platform": item.platform,
                            "platform_versions": item.platform_versions,
                            "config_views": sorted(item.parser.config_views),
                        }
                        for item in profiles
                    ],
                    "confirmation": "AWAITING_ATTESTATION" if profiles else "NO_APPROVED_PROFILE",
                },
            })
        return capabilities
