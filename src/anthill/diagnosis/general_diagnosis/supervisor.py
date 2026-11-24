"""Bounded diagnosis supervisor. Its tools return Host-reviewed data."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.goals import ProposalText, VerificationReport
from anthill.contracts.scopes import ScopeExpansionRequest
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.hypothesis_verification.tool import VerificationCall


class Hypothesis(StrictModel):
    ref: ProposalText = Field(max_length=64)
    mechanism: ProposalText = Field(max_length=600)
    assessment: Literal["PROPOSED", "RETAINED", "WEAKENED", "STRENGTHENED", "SUPPORTED"] = (
        "PROPOSED"
    )
    rationale: ProposalText = Field(max_length=800)
    finding_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)


class CriticalUnknown(StrictModel):
    ref: ProposalText = Field(max_length=64)
    question: ProposalText = Field(max_length=600)
    hypothesis_refs: tuple[ProposalText, ...] = Field(min_length=1, max_length=4)
    observation_operation: ProposalText | None = Field(default=None, max_length=80)


class DiagnosisTurn(StrictModel):
    hypotheses: tuple[Hypothesis, ...] = Field(min_length=1, max_length=4)
    critical_unknowns: tuple[CriticalUnknown, ...] = Field(max_length=6)
    verify_hypothesis: VerificationCall | None = None
    revise_scope: ScopeExpansionRequest | None = None
    abstain: ProposalText | None = Field(default=None, max_length=1200)

    @model_validator(mode="after")
    def validate_refs(self) -> Self:
        if (
            sum(
                action is not None
                for action in (self.verify_hypothesis, self.revise_scope, self.abstain)
            )
            != 1
        ):
            raise ValueError("Choose exactly one action")
        hypotheses = {item.ref for item in self.hypotheses}
        unknowns = {item.ref for item in self.critical_unknowns}
        if len(hypotheses) != len(self.hypotheses) or len(unknowns) != len(self.critical_unknowns):
            raise ValueError("Duplicate hypothesis or unknown ref")
        if any(not hypotheses.issuperset(item.hypothesis_refs) for item in self.critical_unknowns):
            raise ValueError("Critical unknown references an undeclared hypothesis")
        if any(len(set(item.finding_refs)) != len(item.finding_refs) for item in self.hypotheses):
            raise ValueError("Duplicate hypothesis Finding ref")
        return self


VerifyHypothesis = Callable[[VerificationCall], Awaitable[VerificationReport]]
ReviewScope = Callable[[ScopeExpansionRequest], Awaitable[str]]
ReviewTurn = Callable[[DiagnosisTurn, int, str | None], str | None]


@dataclass(frozen=True, slots=True)
class DiagnosisStop:
    code: str
    reason: str


class GeneralDiagnosisAgent:
    def __init__(self, model: StructuredModel, *, max_turns: int | None = None) -> None:
        self._model = model
        definition = AgentRoleRegistry.from_package().get("diagnosis.general")
        self._instructions = definition.instructions
        self._max_turns = definition.max_turns if max_turns is None else max_turns

    async def run(
        self,
        *,
        context_pack: Callable[[], ContextPack],
        verify_hypothesis: VerifyHypothesis,
        revise_scope: ReviewScope,
        review_turn: ReviewTurn,
        required_stop: Callable[[], str | None],
        verification_operations: frozenset[str],
    ) -> DiagnosisStop:
        previous: DiagnosisTurn | None = None
        feedback: VerificationReport | str | None = None
        admission_feedback: str | None = None
        for revision in range(self._max_turns):
            pack = context_pack()
            visible_findings = {item.finding.finding_id for item in pack.finding_summary}
            unavailable = (
                {
                    hypothesis.ref: sorted(set(hypothesis.finding_refs) - visible_findings)
                    for hypothesis in previous.hypotheses
                    if set(hypothesis.finding_refs) - visible_findings
                }
                if previous
                else {}
            )
            stop_code = required_stop()
            if stop_code is None and revision == self._max_turns - 1:
                stop_code = "SUPERVISOR_TURN_LIMIT"
            try:
                turn = await self._model.propose(
                    "diagnosis.general",
                    self._instructions,
                    {
                        "context_pack": pack.model_dump(mode="json", exclude_defaults=True),
                        "diagnosis_revision": revision,
                        "final_turn": stop_code is not None,
                        "required_stop": stop_code,
                        "evaluation_context_ref": f"eval:{pack.case_id}",
                        "verification_operations": sorted(
                            item.operation
                            for item in pack.available_capabilities
                            if item.operation in verification_operations
                        ),
                        "previous_turn": previous,
                        "unavailable_hypothesis_findings": unavailable,
                        "feedback": feedback,
                        "admission_feedback": admission_feedback,
                    },
                    DiagnosisTurn,
                )
            except BudgetExceeded:
                return DiagnosisStop("LLM_CALL_BUDGET_EXHAUSTED", "LLM call budget exhausted.")
            except ModelCallFailed as exc:
                if str(exc).startswith("INVALID_MODEL_OUTPUT:"):
                    admission_feedback = f"Repair the previous proposal. {exc}"
                    if stop_code is not None:
                        return DiagnosisStop(stop_code, str(exc))
                    continue
                return DiagnosisStop("SUPERVISOR_MODEL_FAILED", str(exc))
            admission_feedback = review_turn(turn, revision, stop_code)
            if admission_feedback is not None:
                if stop_code is not None:
                    return DiagnosisStop(stop_code, admission_feedback)
                continue
            previous = turn
            if turn.verify_hypothesis:
                feedback = await verify_hypothesis(turn.verify_hypothesis)
            elif turn.revise_scope:
                feedback = await revise_scope(turn.revise_scope)
            elif turn.abstain:
                unavailable = isinstance(feedback, VerificationReport) and (
                    feedback.stop_reason == "UNSUPPORTED"
                )
                return DiagnosisStop(
                    stop_code or ("CAPABILITY_UNAVAILABLE" if unavailable else "ABSTAIN"),
                    turn.abstain,
                )
        return DiagnosisStop("SUPERVISOR_TURN_LIMIT", "Supervisor turn limit reached.")
