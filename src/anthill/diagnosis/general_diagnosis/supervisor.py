"""Bounded diagnosis supervisor. Its tools return Host-reviewed data."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from json import dumps
from typing import Literal, Self

from pydantic import Field, JsonValue, model_validator
from pydantic_core import PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.diagnosis import (
    CandidateInterpretation,
    CliReadProposal,
    DiagnosisDecisionProposal,
    DiagnosisReadProposal,
    SkillLoadProposal,
)
from anthill.contracts.enums import DiagnosisDecision, NextAction
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.goals import EvidenceAssessment, ProposalText, VerificationReport
from anthill.contracts.scopes import ScopeExpansionRequest
from anthill.contracts.scoping import ScopingGoal
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.hypothesis_verification.tool import VerificationCall


class HypothesisUpdate(StrictModel):
    ref: ProposalText = Field(max_length=64)
    mechanism: ProposalText | None = Field(default=None, max_length=600)
    rationale: ProposalText | None = Field(default=None, max_length=800)
    investigation_priority: Literal["PRIMARY", "COMPETING", "DEPRIORITIZED"] | None = None
    finding_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    span_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[ProposalText, ...] = Field(default=(), max_length=12)
    knowledge_refs: tuple[ProposalText, ...] = Field(default=(), max_length=6)
    interpretation_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)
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
    explanation_status: Literal["ADEQUATE", "INCOMPLETE", "INSUFFICIENT", "CHALLENGED"] | None = (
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
    necessary_unknown_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=8,
        description="Critical Unknown IDs that must be resolved for this mechanism to conclude.",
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


class Hypothesis(HypothesisUpdate):
    """Host state for an accepted hypothesis revision."""

    mechanism: ProposalText = Field(max_length=600)
    rationale: ProposalText = Field(max_length=800)
    explanation_status: Literal["ADEQUATE", "INCOMPLETE", "INSUFFICIENT", "CONTRADICTED"] | None = None
    assessment: Literal["PROPOSED", "RETAINED", "WEAKENED", "STRENGTHENED", "SUPPORTED"] | None = None
    evidence_assessment: EvidenceAssessment | None = None
    assessment_basis_refs: tuple[ProposalText, ...] = ()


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
    investigation_value: ProposalText | None = Field(default=None, max_length=400)
    target_objects: tuple[ProposalText, ...] = Field(default=(), max_length=4)
    revision_reason: ProposalText | None = Field(default=None, max_length=400)


class QuestionDisposition(StrictModel):
    question_ref: ProposalText | None = Field(default=None, max_length=64)
    outcome: Literal["ANSWERED", "OPEN", "NOT_APPLICABLE", "NO_CHANGE", "DROPPED"]
    reason: ProposalText = Field(max_length=600)
    answer: ProposalText | None = Field(default=None, max_length=600)
    basis_refs: tuple[ProposalText, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def answered_has_basis(self) -> Self:
        if self.outcome == "ANSWERED" and (not self.answer or not self.basis_refs):
            raise ValueError("ANSWERED requires an answer and material basis_refs")
        return self


class DiagnosisTurn(StrictModel):
    hypotheses: tuple[Hypothesis, ...] = Field(max_length=4)
    candidate_interpretations: tuple[CandidateInterpretation, ...] = Field(default=(), max_length=8)
    critical_unknowns: tuple[CriticalUnknown, ...] = Field(default=(), max_length=6)
    question_dispositions: tuple[QuestionDisposition, ...] = Field(default=(), max_length=6)
    investigate_question: ProposalText | None = Field(default=None, max_length=64)
    verify_hypothesis: VerificationCall | None = None
    revise_scope: ScopeExpansionRequest | None = None
    read_network: DiagnosisReadProposal | None = None
    read_cli: CliReadProposal | None = None
    load_skill: SkillLoadProposal | None = None
    inspect_evidence: EvidenceAction | None = None
    delegate_scoping: ScopingGoal | None = None
    abstain: ProposalText | None = Field(default=None, max_length=1200)

    proposal: DiagnosisDecisionProposal | None = None

    @property
    def next_action(self) -> NextAction:
        if self.verify_hypothesis:
            return NextAction.VERIFY
        if self.revise_scope:
            return NextAction.REVISE_SCOPE
        if self.read_network:
            return NextAction.READ_NETWORK
        if self.read_cli:
            return NextAction.READ_CLI
        if self.load_skill:
            return NextAction.LOAD_SKILL
        if self.inspect_evidence:
            return NextAction.INSPECT_EVIDENCE
        if self.delegate_scoping:
            return NextAction.DELEGATE_SCOPING
        return NextAction.NONE

    @property
    def stop_reason(self) -> str | None:
        return self.abstain

    @property
    def decision(self) -> DiagnosisDecision:
        if self.proposal is not None:
            return self.proposal.decision
        return DiagnosisDecision.ABSTAIN if self.stop_reason else DiagnosisDecision.CONTINUE

    @model_validator(mode="after")
    def validate_refs(self) -> Self:
        actions = sum(
            action is not None
            for action in (
                self.verify_hypothesis, self.revise_scope, self.read_network,
                self.read_cli, self.load_skill, self.inspect_evidence,
                self.delegate_scoping, self.stop_reason,
            )
        )
        valid = {
            DiagnosisDecision.CONTINUE: actions == 1 and self.stop_reason is None,
            DiagnosisDecision.ABSTAIN: actions == 1 and self.stop_reason is not None,
            DiagnosisDecision.CONCLUDE: actions == 0,
        }
        if not valid[self.decision]:
            raise PydanticCustomError(
                "diagnosis_exactly_one_action",
                "CONTINUE needs exactly one investigation action, ABSTAIN needs a stop reason, "
                "and CONCLUDE takes no action.",
                {"field": "action"},
            )
        if self.decision is DiagnosisDecision.CONCLUDE:
            assert self.proposal is not None
            if not (
                self.proposal.selected_hypotheses and self.proposal.anchors
                and self.proposal.causal_adequacy and self.proposal.explained_symptoms
            ):
                raise ValueError("CONCLUDE requires hypotheses, fault anchors, C1 and symptoms")
        elif self.proposal and (self.proposal.anchors or self.proposal.causal_adequacy):
            raise ValueError("formal fault anchors and causal adequacy belong to CONCLUDE")
        for field, items in (
            ("hypotheses", self.hypotheses),
            ("candidate_interpretations", self.candidate_interpretations),
            ("critical_unknowns", self.critical_unknowns),
        ):
            if len({item.ref for item in items}) != len(items):
                raise PydanticCustomError(
                    "diagnosis_duplicate_ref", "Use unique refs in this collection.",
                    {"field": field},
                )
        for index, hypothesis in enumerate(self.hypotheses):
            if len(set(hypothesis.finding_refs)) != len(hypothesis.finding_refs):
                raise PydanticCustomError(
                    "diagnosis_duplicate_finding_ref", "Use unique Finding refs.",
                    {"field": f"hypotheses[{index}].finding_refs"},
                )
        return self


class DiagnosisDecisionUpdate(DiagnosisDecisionProposal):
    abstain: ProposalText | None = Field(default=None, max_length=1200)


class DiagnosisProposal(DiagnosisTurn):
    """The model edits candidate explanations. Formal fields are Host-owned."""

    hypotheses: tuple[HypothesisUpdate, ...] = Field(default=(), max_length=4)
    abstain: None = Field(default=None, exclude=True)
    proposal: DiagnosisDecisionUpdate | None = None

    @property
    def stop_reason(self) -> str | None:
        return self.proposal.abstain if self.proposal is not None else None


VerifyHypothesis = Callable[[VerificationCall], Awaitable[VerificationReport]]
ReviewScope = Callable[[ScopeExpansionRequest], Awaitable[str]]
ReviewTurn = Callable[[DiagnosisProposal, int, str | None], JsonValue | None]


@dataclass(frozen=True, slots=True)
class DiagnosisStop:
    code: str
    reason: str
    decision: DiagnosisDecision = DiagnosisDecision.ABSTAIN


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
        read_network: Callable[[DiagnosisReadProposal], Awaitable[None]] | None = None,
        read_cli: Callable[[CliReadProposal], Awaitable[None]] | None = None,
        load_skill: Callable[[SkillLoadProposal], None] | None = None,
        inspect_evidence: Callable[[EvidenceAction], None] | None = None,
        delegate_scoping: Callable[[ScopingGoal], Awaitable[None]] | None = None,
        evidence_input: Callable[[], dict[str, JsonValue] | None] = lambda: None,
        evidence_delivered: Callable[[object, str], None] = lambda *_: None,
        carry_evidence: Callable[
            [dict[str, JsonValue] | None, str], list[dict[str, JsonValue]]
        ] = lambda *_: [],
        committed_hypothesis_refs: Callable[[], list[str]] = list,
        decision_input: Callable[[ContextPack], JsonValue] = lambda _: None,
        record_correction: Callable[[dict[str, JsonValue]], None] = lambda _: None,
    ) -> DiagnosisStop:
        previous: DiagnosisProposal | None = None
        feedback: VerificationReport | str | None = None
        admission_feedback: JsonValue | None = None
        correction: dict[str, JsonValue] | None = None
        fingerprints: set[frozenset[str]] = set()
        consecutive_rejections = 0
        remaining_calls = getattr(self._model, "remaining_calls", lambda: None)
        remaining_seconds = getattr(self._model, "remaining_seconds", lambda: None)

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
            remaining = remaining_calls()
            if remaining == 0:
                return DiagnosisStop("LLM_CALL_BUDGET_EXHAUSTED", "LLM call budget exhausted.")
            seconds = remaining_seconds()
            if seconds == 0:
                return DiagnosisStop("LLM_CASE_DEADLINE", "Diagnosis deadline reached.")
            if remaining == 1 and stop_code is None:
                stop_code = "LLM_LAST_CALL"
            evidence_feedback = evidence_input()
            if evidence_feedback is not None:
                pack = pack.model_copy(update={"evidence_access_feedback": evidence_feedback})
            try:
                carried = carry_evidence(evidence_feedback, f"diagnosis:{revision}")
                turn = await self._model.propose(
                    "diagnosis.general",
                    self._instructions,
                    {
                        "decision_input": decision_input(pack),
                        **({"previously_delivered_windows": carried} if carried else {}),
                        "remaining_llm_calls": remaining,
                        "remaining_case_seconds": seconds,
                        "remaining_supervisor_turns": self._max_turns - revision,
                        "context_pack": pack.model_dump(
                            mode="json", exclude_defaults=True,
                            exclude={"epistemic_state": {"critical_unknowns": {
                                "__all__": {"questions", "resolutions"},
                            }}},
                        ),
                        "diagnosis_revision": revision,
                        "final_turn": stop_code is not None,
                        "required_stop": stop_code,
                        "evaluation_context_ref": f"eval:{pack.case_id}",
                        "verification_operations": sorted(
                            item.operation
                            for item in pack.available_capabilities
                            if item.operation in verification_operations
                        ),
                        "previous_turn": previous.model_dump(
                            mode="json", exclude_unset=True,
                            exclude={"critical_unknowns", "question_dispositions", "hypotheses"},
                        ) if previous else None,
                        "unavailable_hypothesis_findings": unavailable,
                        "feedback": feedback,
                        "admission_feedback": admission_feedback,
                        "admission_correction": correction,
                        "committed_hypothesis_refs": committed_hypothesis_refs(),
                    },
                    DiagnosisProposal,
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
                if str(exc) == "LLM_CASE_DEADLINE":
                    return DiagnosisStop("LLM_CASE_DEADLINE", "Diagnosis deadline reached.")
                return DiagnosisStop("SUPERVISOR_MODEL_FAILED", str(exc))
            evidence_delivered(evidence_feedback, f"diagnosis:{revision}")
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
            if turn.decision is DiagnosisDecision.CONCLUDE:
                return DiagnosisStop("CONCLUDE", "Host accepted the diagnosis.",
                                     DiagnosisDecision.CONCLUDE)
            if turn.verify_hypothesis:
                feedback = await verify_hypothesis(turn.verify_hypothesis)
            elif turn.revise_scope:
                feedback = await revise_scope(turn.revise_scope)
            elif turn.read_network:
                if read_network is None:
                    raise RuntimeError("Diagnosis read dispatcher is unavailable")
                await read_network(turn.read_network)
                feedback = None
            elif turn.read_cli:
                if read_cli is None:
                    raise RuntimeError("Diagnosis CLI read dispatcher is unavailable")
                await read_cli(turn.read_cli)
                feedback = None
            elif turn.load_skill:
                if load_skill is None:
                    raise RuntimeError("Skill loader dispatcher is unavailable")
                load_skill(turn.load_skill)
                feedback = None
            elif turn.inspect_evidence:
                if inspect_evidence is None:
                    raise RuntimeError("Evidence access dispatcher is unavailable")
                inspect_evidence(turn.inspect_evidence)
                feedback = None
            elif turn.delegate_scoping:
                if delegate_scoping is None:
                    raise RuntimeError("Scoping dispatcher is unavailable")
                await delegate_scoping(turn.delegate_scoping)
                feedback = None
            elif turn.stop_reason:
                unavailable = isinstance(feedback, VerificationReport) and (
                    feedback.stop_reason == "UNSUPPORTED"
                )
                return DiagnosisStop(
                    stop_code or ("CAPABILITY_UNAVAILABLE" if unavailable else "ABSTAIN"),
                    turn.stop_reason,
                )
        return DiagnosisStop("SUPERVISOR_TURN_LIMIT", "Supervisor turn limit reached.")
