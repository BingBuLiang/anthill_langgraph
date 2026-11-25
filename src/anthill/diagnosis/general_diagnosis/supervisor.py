"""Bounded diagnosis supervisor. Its tools return Host-reviewed data."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator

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
    fault_targets: tuple[ProposalText, ...] = Field(
        default=(),
        max_length=4,
        description=(
            "Structured attribution targets: the devices this hypothesis names as the "
            "candidate root cause. Distinct from finding_refs (evidence sources) and from "
            "the mechanism prose. Only devices in this field are subject to the "
            "excluded-fault-target admission check; an excluded device may still appear as "
            "an evidence source, propagation node, or dependency in finding_refs or prose."
        ),
    )

    @model_validator(mode="after")
    def unique_fault_targets(self) -> Self:
        if len(set(self.fault_targets)) != len(self.fault_targets):
            raise ValueError("fault_targets must be unique")
        return self


class HypothesisAdmissionIssue(StrictModel):
    r"""L4 假设准入的结构化拒绝反馈，供模型下一轮修复、并完整落进 `DiagnosisTrace`。

    约束轴刻意区分三个**互相独立**的维度（对应 $\pi$ 的三类约束），避免
    “不能归因”被读成“不能读取/不能引用”：

    - `EXCLUDED_FAULT_TARGET`：被归因目标命中 `excluded_fault_targets`（$E$）。
      该设备**仍可读、可作证据来源/依赖/传播节点**，只是不能作为根因归因目标。
    - `DENIED_READ_TARGET`：命中 `denied_read_devices`（$D_{\mathrm{read}}$）。
      $t\in D_{\mathrm{read}}$ 由读取授权层直接拒绝查询；它**不等于**归因排除，
      本闸门不因只读限制而拒绝归因（读 ≠ 归因）。
    - `DENIED_OPERATION`：命中 `denied_operations`（$O_{\mathrm{deny}}$）。
      被拒绝的能力不会进入模型可见的 `verification_operations`；任何绕过尝试在
      `authorize` 处以 `UNSUPPORTED` 拒绝。
    - `NON_INDEPENDENT_SOURCE`：Phase 2 假设级谱系闸门。引用 >=2 条 Finding 的假设
      把这些 Finding 依托的证据全部回溯到**同一次物理采样**（经 `source_observation_ids`
      反同源），把同源派生证据误当多次独立交叉印证（INV-10 过度加权）。**不要求补采**：
      修复方式是改述为只明确引用那一条源（单一充分源即可维持该假设）。

    Attributes:
        code: 命中的约束类别。
        rejected_hypothesis_refs: 需要修复的假设 `ref`。
        rejected_fault_targets: 被排除的归因目标（规范化后的设备标识）。
        constraints: 命中的约束本身（例如 `excluded_fault_targets` 的当前取值）。
        reason: 可读的修复指引。
        retryable: 是否允许模型修订后重提；本闸门恒为 `True`（单次拒绝不终止诊断）。
    """

    code: Literal[
        "EXCLUDED_FAULT_TARGET",
        "DENIED_READ_TARGET",
        "DENIED_OPERATION",
        "NON_INDEPENDENT_SOURCE",
    ]
    rejected_hypothesis_refs: tuple[str, ...] = ()
    rejected_fault_targets: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    reason: str = Field(max_length=1200)
    retryable: bool = True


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
ReviewTurn = Callable[[DiagnosisTurn, int, str | None], JsonValue | None]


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
        admission_feedback: JsonValue | None = None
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
