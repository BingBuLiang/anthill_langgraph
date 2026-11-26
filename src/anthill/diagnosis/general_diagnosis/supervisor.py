"""Bounded diagnosis supervisor. Its tools return Host-reviewed data."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from json import dumps
from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator
from pydantic_core import PydanticCustomError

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
    # L4-P2 最小解释结构（§5.2/5.4，gap 对照分析 §10.1 的“最小档”）：由模型声明、
    # 宿主按确定性纪律核稿（只校验引用完整性/结构自洽，绝不作为真值来源）。
    explanation_status: Literal["ADEQUATE", "INCOMPLETE", "INSUFFICIENT", "CONTRADICTED"] | None = (
        None
    )
    r"""`A_t(h,g)` 四档解释力自评（§5.4），与 `VerificationReport.overall_status`
    和 `TruthValue` 互相独立：`INCOMPLETE` ≠ FALSE，`INSUFFICIENT` ≠ 被反驳。
    它是模型对“这条解释离决策还差什么”的判断，并非检查结论。
    """
    supported_findings: tuple[ProposalText, ...] = Field(
        default=(),
        max_length=8,
        description=(
            "Findings that positively support this candidate root-cause judgment "
            "($SUPPORTS$, §5.2). Must be a subset of finding_refs; the Host rejects "
            "anything supported-demanding that is not itself cited."
        ),
    )
    conflicting_findings: tuple[ProposalText, ...] = Field(
        default=(),
        max_length=8,
        description=(
            "Findings that counter this mechanism or one of its core preconditions "
            "($WEAKENS$ / the X dimension, §5.3/5.4). By nature usually OUTSIDE "
            "finding_refs (counter-evidence is not support); the Host verifies they are "
            "current available Findings. A CONTRADICTED explanation_status requires at "
            "least one conflicting_finding."
        ),
    )
    unresolved_preconditions: tuple[ProposalText, ...] = Field(
        default=(),
        max_length=8,
        description=(
            "Preconditions / user-propositions this mechanism requires but which are NOT "
            "yet met or verified (the A/U dimensions, §5.3 REQUIRES). These are honest "
            "gaps, not excuses; they feed the next Verification Goal or an "
            "explanation_status of INCOMPLETE/INSUFFICIENT."
        ),
    )
    most_specific_localization: ProposalText | None = Field(
        default=None,
        max_length=200,
        description=(
            "The most specific localization this explanation defends (the L dimension, "
            "§5.4): fault domain -> device -> configuration object -> configuration "
            "entry. Plain descriptive text; the Host does not interpret it."
        ),
    )
    alternative_to: tuple[ProposalText, ...] = Field(
        default=(),
        max_length=4,
        description=(
            "Refs of competing candidate explanations this hypothesis explicitly sets "
            "itself against ($ALTERNATIVE_TO$, §5.3). Two hypotheses may both be checked; "
            "declaring competition does NOT assert mutual exclusion and does NOT assert "
            "co-occurrence. Used by the Host to audit whether the decisive evidence "
            "actually discriminates them."
        ),
    )

    @model_validator(mode="after")
    def unique_fault_targets(self) -> Self:
        if len(set(self.fault_targets)) != len(self.fault_targets):
            raise PydanticCustomError(
                "diagnosis_unique_fault_targets", "fault_targets must be unique",
                {"field": "fault_targets"},
            )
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
            raise PydanticCustomError(
                "diagnosis_exactly_one_action",
                "Choose exactly one of verify_hypothesis, revise_scope or abstain.",
                {"field": "action"},
            )
        hypotheses = {item.ref for item in self.hypotheses}
        for field, items in (
            ("hypotheses", self.hypotheses), ("critical_unknowns", self.critical_unknowns),
        ):
            if len({item.ref for item in items}) != len(items):
                raise PydanticCustomError(
                    "diagnosis_duplicate_ref", "Use unique refs in this collection.",
                    {"field": field},
                )
        for index, unknown in enumerate(self.critical_unknowns):
            if not hypotheses.issuperset(unknown.hypothesis_refs):
                raise PydanticCustomError(
                    "diagnosis_undeclared_hypothesis",
                    "Use hypothesis refs declared in this turn.",
                    {"field": f"critical_unknowns[{index}].hypothesis_refs"},
                )
        for index, hypothesis in enumerate(self.hypotheses):
            if len(set(hypothesis.finding_refs)) != len(hypothesis.finding_refs):
                raise PydanticCustomError(
                    "diagnosis_duplicate_finding_ref", "Use unique Finding refs.",
                    {"field": f"hypotheses[{index}].finding_refs"},
                )
        return self


VerifyHypothesis = Callable[[VerificationCall], Awaitable[VerificationReport]]
ReviewScope = Callable[[ScopeExpansionRequest], Awaitable[str]]
ReviewTurn = Callable[[DiagnosisTurn, int, str | None], JsonValue | None]


@dataclass(frozen=True, slots=True)
class DiagnosisStop:
    code: str
    reason: str


MAX_CONSECUTIVE_REJECTIONS = 6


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
        committed_hypothesis_refs: Callable[[], list[str]] = list,
        record_correction: Callable[[dict[str, JsonValue]], None] = lambda _: None,
    ) -> DiagnosisStop:
        previous: DiagnosisTurn | None = None
        feedback: VerificationReport | str | None = None
        admission_feedback: JsonValue | None = None
        correction: dict[str, JsonValue] | None = None
        fingerprints: set[frozenset[str]] = set()
        consecutive_rejections = 0
        remaining_calls = getattr(self._model, "remaining_calls", lambda: None)

        def reject(
            revision: int, details: tuple[dict[str, JsonValue], ...], reason: str,
            stop_code: str | None,
        ) -> DiagnosisStop | None:
            nonlocal consecutive_rejections, correction
            consecutive_rejections += 1
            signature = frozenset(
                dumps([item.get(key) for key in (
                    "stage", "error_type", "field_path", "constraint", "hypothesis_ref", "value",
                )], sort_keys=True)
                for item in details
            )
            repeated = signature in fingerprints
            fingerprints.add(signature)
            remaining = remaining_calls()
            retryable = (
                not repeated and consecutive_rejections < MAX_CONSECUTIVE_REJECTIONS
                and stop_code is None and remaining != 0
            )
            correction = {
                "diagnosis_revision": revision,
                "consecutive_rejections": consecutive_rejections,
                "repeated": repeated,
                "retryable": retryable,
                "remaining_corrections": max(
                    0, MAX_CONSECUTIVE_REJECTIONS - consecutive_rejections,
                ) if retryable else 0,
                "remaining_llm_calls": remaining,
                "detail": list(details),
            }
            record_correction(correction)
            if retryable:
                return None
            if repeated or consecutive_rejections >= MAX_CONSECUTIVE_REJECTIONS:
                return DiagnosisStop("DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED", reason)
            if remaining == 0:
                return DiagnosisStop("LLM_CALL_BUDGET_EXHAUSTED", reason)
            return DiagnosisStop(stop_code or "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED", reason)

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
                        "admission_correction": correction,
                        "committed_hypothesis_refs": committed_hypothesis_refs(),
                    },
                    DiagnosisTurn,
                )
            except BudgetExceeded:
                return DiagnosisStop("LLM_CALL_BUDGET_EXHAUSTED", "LLM call budget exhausted.")
            except ModelCallFailed as exc:
                if str(exc).startswith("INVALID_MODEL_OUTPUT:"):
                    admission_feedback = f"Repair the previous proposal. {exc}"
                    details = exc.detail or ({
                        "stage": "MODEL_SCHEMA_VALIDATION", "error_type": "INVALID_MODEL_OUTPUT",
                        "field_path": "$", "constraint": "output_schema",
                        "message": "Follow the output schema.", "retryable": True,
                    },)
                    if stop := reject(revision, details, str(exc), stop_code):
                        return stop
                    continue
                return DiagnosisStop("SUPERVISOR_MODEL_FAILED", str(exc))
            admission_feedback = review_turn(turn, revision, stop_code)
            if admission_feedback is not None:
                issue = admission_feedback if isinstance(admission_feedback, dict) else {}
                reason = str(issue.get("reason", admission_feedback))
                code = str(issue.get("code", reason.partition(":")[0]))
                detail: dict[str, JsonValue] = {
                    "stage": "HOST_ADMISSION", "error_type": code,
                    "field_path": issue.get("field_path", "$"),
                    "constraint": issue.get("constraint", issue.get("constraints", code)),
                    "message": reason[:240], "retryable": True,
                    "hypothesis_ref": issue.get(
                        "hypothesis_ref", issue.get("rejected_hypothesis_refs"),
                    ),
                    "value": issue.get("value", issue.get("rejected_fault_targets")),
                }
                if stop := reject(revision, (detail,), reason, stop_code):
                    return stop
                continue
            if consecutive_rejections:
                record_correction({
                    "diagnosis_revision": revision, "consecutive_rejections": 0,
                    "accepted": True,
                })
                correction = None
                consecutive_rejections = 0
                fingerprints.clear()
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
