"""Bounded diagnosis supervisor. Its tools return Host-reviewed data."""

from collections.abc import Awaitable, Callable
from typing import Literal, Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.enums import TruthValue
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.goals import VerificationReport
from anthill.contracts.scopes import ScopeExpansionRequest
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.hypothesis_verification.tool import VerificationCall


class Hypothesis(StrictModel):
    ref: str = Field(min_length=1, max_length=64)
    mechanism: str = Field(min_length=1, max_length=600)
    assessment: Literal["PROPOSED", "RETAINED", "WEAKENED", "STRENGTHENED"] = "PROPOSED"
    rationale: str = Field(min_length=1, max_length=800)
    finding_refs: tuple[str, ...] = Field(default=(), max_length=8)


class CriticalUnknown(StrictModel):
    ref: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=1, max_length=600)
    hypothesis_refs: tuple[str, ...] = Field(min_length=1, max_length=4)


class DiagnosisTurn(StrictModel):
    hypotheses: tuple[Hypothesis, ...] = Field(min_length=1, max_length=4)
    critical_unknowns: tuple[CriticalUnknown, ...] = Field(max_length=6)
    verify_hypothesis: VerificationCall | None = None
    revise_scope: ScopeExpansionRequest | None = None
    abstain: str | None = Field(default=None, min_length=1, max_length=1200)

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
        if self.verify_hypothesis:
            goal = self.verify_hypothesis.goal
            if not goal.critical_unknown_refs or not unknowns.issuperset(
                goal.critical_unknown_refs
            ):
                raise ValueError("Verification must address declared critical unknowns")
            if not hypotheses.issuperset(goal.hypothesis_refs):
                raise ValueError("Verification references an undeclared hypothesis")
        return self


VerifyHypothesis = Callable[[VerificationCall], Awaitable[VerificationReport]]
ReviewScope = Callable[[ScopeExpansionRequest], Awaitable[str]]
Record = Callable[[str, StrictModel], None]

INSTRUCTIONS = """Compare 2–4 distinct causal hypotheses using the approved ContextPack.
Reported symptoms, candidate domains, and topology statements are leads. A Finding can speak
only for its own Atomic Claim. Cite current terminal Finding IDs for strengthened/weakened
assessments. Retain stable hypothesis and unknown refs. State how the proposed test could
distinguish mechanisms, then call verify_hypothesis with a bounded VerificationGoal and exact
targets. Use a new goal_id per request. Copy case_id, diagnosis_revision,
evaluation_context_ref and the active scope ID supplied by the runtime. Use uppercase device IDs.
Ask one narrowly scoped observable per goal. Specify requested_operation: READ_BGP_ROUTE for
exact Loc-RIB presence, READ_BGP_PEER for a known peer session. If testing advertisement,
pre-policy receipt, FIB, import/export policy binding or evaluation, request the required
capability by name, so the Host can return an explicit unsupported result. A running-config
read alone cannot verify those questions. Populate ALL required keys in each selector.
The installed FRR IPv4 route selector format is
{"device":"R1","vrf":"default","afi_safi":"ipv4","table":"loc_rib","prefix":"203.0.113.0/24"}.
The installed IPv4 peer selector format is
{"device":"R1","vrf":"default","afi_safi":"ipv4","peer":"192.0.2.1"}.
These examples illustrate format only. Use a prefix from the task or established context.
Use concrete peer IP addresses from approved context. Do not use a device name as a peer IP.
If the peer IP is unknown, choose an observable
that does not require its identity, or keep the peer observation as an open question.
If a peer lead is available and route exchange failure is plausible, consider verifying the
session state; use a precise peer-state question. Scope any hypothesis revision to what the
Finding measures and avoid assigning either side of a link from Loc-RIB absence alone.
Loc-RIB presence does not imply advertisement to a peer. A peer state does not imply receipt
of any prefix. Neither an absent route nor a config snippet establishes a root cause.
When a necessary observation lacks a capability, keep it as a critical unknown. A follow-up may
test a remaining discriminating observable, or abstain with the exact missing evidence.
If the scope is not READY, use revise_scope to propose a task-authorized observation target
when trustworthy leads justify doing so. Include the current scope revision and rationale.
Prefer a supported observation before abandoning a goal with unobservable causal steps.
Choose the actionable observation closest to where the hypotheses diverge. If final_turn is
true, set abstain to the exact remaining uncertainty and omit verify_hypothesis and revise_scope.
This experiment only supports abstention as a final decision. Return one JSON object."""


class GeneralDiagnosisAgent:
    def __init__(self, model: StructuredModel, *, max_turns: int = 5) -> None:
        self._model = model
        self._max_turns = max_turns

    async def run(
        self,
        *,
        context_pack: Callable[[], ContextPack],
        verify_hypothesis: VerifyHypothesis,
        revise_scope: ReviewScope,
        record: Record,
    ) -> str:
        previous: DiagnosisTurn | None = None
        feedback: VerificationReport | str | None = None
        admission_feedback: str | None = None
        for revision in range(self._max_turns):
            pack = context_pack()
            try:
                turn = await self._model.propose(
                    "diagnosis.general",
                    INSTRUCTIONS,
                    {
                        "context_pack": pack.model_dump(mode="json", exclude_defaults=True),
                        "diagnosis_revision": revision,
                        "final_turn": revision == self._max_turns - 1,
                        "evaluation_context_ref": f"eval:{pack.case_id}",
                        "previous_turn": previous,
                        "feedback": feedback,
                        "admission_feedback": admission_feedback,
                    },
                    DiagnosisTurn,
                )
            except BudgetExceeded:
                return "LLM_CALL_BUDGET_EXHAUSTED"
            except ModelCallFailed as exc:
                if str(exc).startswith("INVALID_MODEL_OUTPUT:"):
                    admission_feedback = f"Repair the previous proposal. {exc}"
                    continue
                return f"SUPERVISOR_MODEL_FAILED: {exc}"
            available = {
                item.finding.finding_id: item.finding.assertion_truth
                for item in pack.finding_summary
                if not item.unavailable_evidence_refs
            }
            terminal = {
                ref
                for ref, truth in available.items()
                if truth in {TruthValue.TRUE, TruthValue.FALSE}
            }
            if any(
                not available.keys() >= set(item.finding_refs)
                or (
                    item.assessment in {"WEAKENED", "STRENGTHENED"}
                    and (not item.finding_refs or not terminal.issuperset(item.finding_refs))
                )
                for item in turn.hypotheses
            ):
                record("diagnosis_turn_rejected", turn)
                admission_feedback = (
                    "INVALID_FINDING_REFS: cite only IDs from context_pack.finding_summary. "
                    "WEAKENED and STRENGTHENED require terminal truth. "
                    "Other assessments may cite UNKNOWN as a gap."
                )
                continue
            if turn.verify_hypothesis and (
                turn.verify_hypothesis.goal.diagnosis_revision != revision
            ):
                record("diagnosis_turn_rejected", turn)
                admission_feedback = "DIAGNOSIS_REVISION_MISMATCH"
                continue
            if revision == self._max_turns - 1 and not turn.abstain:
                record("diagnosis_turn_rejected", turn)
                return "SUPERVISOR_TURN_LIMIT"
            record("diagnosis_turn", turn)
            previous = turn
            admission_feedback = None
            if turn.verify_hypothesis:
                feedback = await verify_hypothesis(turn.verify_hypothesis)
            elif turn.revise_scope:
                feedback = await revise_scope(turn.revise_scope)
            elif turn.abstain:
                return turn.abstain
        return admission_feedback or "SUPERVISOR_TURN_LIMIT"
