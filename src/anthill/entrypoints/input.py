"""Validate scenario inputs and prepare the deterministic diagnosis preview."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator

from anthill.agents.scoping.gaps import InterpretationGap, detect_gaps
from anthill.agents.scoping.merge import TaskInterpretationProposal, merge_interpretation
from anthill.contracts.base import StrictModel
from anthill.case.records import TaskContract
from anthill.case.commands import StartDiagnosisCommand
from anthill.contracts.errors import ContractViolation
from anthill.entrypoints.interpretation import (
    TaskInterpretation,
    TaskInterpretationDraft,
    draft_interpretation,
    extract_seeds,
)
from anthill.host.policy import EffectivePolicy


class ScenarioTaskInput(StrictModel):
    r"""场景中的任务描述。

    Attributes:
        id: 任务编号；仅用于对外展示，不参与任何判定。
        question: 用户故障叙述；必须非空且包含非空白字符。
    """

    id: int | None = None
    question: str = Field(min_length=1)

    @field_validator("question")
    @classmethod
    def nonblank_question(cls, value: str) -> str:
        r"""拒收空白问题，避免把空症状当成可诊断任务。"""
        if not value.strip():
            raise ValueError("task.question must not be blank")
        return value


class ScenarioInput(StrictModel):
    r"""最小场景输入：场景标识 + 任务描述。

    Attributes:
        scenario_id: 场景标识；一个场景可以启动多个独立 Case。
        task: 任务描述。
    """

    scenario_id: str = Field(min_length=1)
    task: ScenarioTaskInput


def read_scenario(path: Path) -> ScenarioInput:
    r"""读取并校验场景 JSON。

    Args:
        path: 场景文件路径。

    Returns:
        校验通过的 `ScenarioInput`。

    Raises:
        OSError: 文件不存在或不可读。
        ValueError: JSON 语法错误或字段不符合输入契约。
    """
    return ScenarioInput.model_validate_json(path.read_text(encoding="utf-8"))


def interpret_scenario(scenario: ScenarioInput) -> TaskInterpretationDraft:
    r"""把场景里的 Question 交给确定性解释器，得到结构化候选。

    这只是“入口 → 解释”的适配，而且只做规则能覆盖的部分：返回的
    $\hat g,\hat\pi_u,\hat\omega,\hat\eta$ 还没有经过 Host 核定，也没有经过
    Scoping Agent 补齐。缺口由 `scenario_gaps()` 报告。

    Args:
        scenario: 已校验的场景输入。

    Returns:
        可能不完整的解释结果；`goal` 可以为 `None`。
    """
    return draft_interpretation(scenario.task.question)


def scenario_gaps(
    scenario: ScenarioInput, draft: TaskInterpretationDraft
) -> tuple[InterpretationGap, ...]:
    r"""预览阶段可判定的缺口；不连接实验，因此不做设备绑定。

    真实执行时 `Application` 会带上已部署节点与可读设备再判定一次，
    那时才可能多出 `UNBOUND_OBJECT_HINTS` / `NO_READABLE_SEED`。

    Args:
        scenario: 已校验的场景输入。
        draft: 同一次解释的结果。

    Returns:
        缺口元组；空元组表示确定性解释暂时没有发现需要 Agent 的地方。
    """
    return detect_gaps(draft)


def checked_interpretation(
    command: StartDiagnosisCommand, draft: TaskInterpretationDraft, *,
    proposal: TaskInterpretationProposal | None, gaps: tuple[InterpretationGap, ...],
    model_available: bool, model_error: str | None,
) -> tuple[TaskInterpretation, list[str]]:
    """Merge user-backed restrictions only; a missing restriction requires clarification."""
    if (
        proposal is not None and proposal.requested_constraints is not None
        and command.requested_read_devices
        and proposal.requested_constraints.requested_devices == command.requested_read_devices
    ):
        # The operator input already supplies this exact allow-list. A model echo
        # does not establish a second constraint or need a quote from the question.
        proposal = proposal.model_copy(update={
            "requested_constraints": proposal.requested_constraints.model_copy(
                update={"requested_devices": frozenset()},
            ),
        })
    has_constraint_candidate = (
        proposal is not None
        and proposal.requested_constraints is not None
        and any(proposal.requested_constraints.model_dump().values())
    )
    # 原文引用只证明片段存在，不能证明候选覆盖了每条未解析的限制。
    unresolved_quotes = proposal.unresolved_constraint_quotes if proposal is not None else ()
    if any(not quote.strip() or quote not in command.question for quote in unresolved_quotes):
        raise ContractViolation(
            "CONSTRAINT_SOURCE_UNVERIFIED: clarify the user restriction before proceeding"
        )
    if (
        InterpretationGap.CONSTRAINT_WITHOUT_OBJECT in gaps or unresolved_quotes
        or (InterpretationGap.AMBIGUOUS_CONSTRAINT in gaps and not has_constraint_candidate)
    ):
        raise ContractViolation(
            "CONSTRAINT_UNRESOLVED: clarify the user restriction before proceeding"
        )

    if proposal is not None:
        if has_constraint_candidate:
            quotes = proposal.constraint_source_quotes
            if not quotes or any(not q.strip() or q not in command.question for q in quotes):
                raise ContractViolation(
                    "CONSTRAINT_SOURCE_UNVERIFIED: clarify the user restriction "
                    "before proceeding"
                )
        interpretation = merge_interpretation(draft, proposal, gaps=gaps)
        notes = list(interpretation.notes)
        if has_constraint_candidate:
            notes.append(
                "Scoping constraint candidate source: "
                + " | ".join(proposal.constraint_source_quotes)
            )
        return interpretation, notes

    notes = list(draft.notes)
    if model_error is not None:
        notes.append(f"task interpretation model unavailable: {model_error}")
    for gap in gaps:
        if gap.blocking:
            draft.require_goal(gaps=gaps)
        explanation = (
            "no interpretation model configured" if not model_available
            else "no usable task interpretation proposal"
        )
        notes.append(
            f"gap: {gap.value} (deterministic interpreter could not resolve it; "
            f"{explanation})"
        )
    return draft.require_goal(gaps=gaps), notes


def freeze_task(
    *,
    command: StartDiagnosisCommand,
    interpretation: TaskInterpretation,
    policy: EffectivePolicy,
    seed_hints: tuple[str, ...],
) -> TaskContract:
    r"""把解释结果与核定后的策略冻结成 `TaskContract`（$g,\pi,\omega,\eta$ 一次写全）。

    `scope_seeds` 在这里从 Goal 与已报告上下文中抽取，只作为任务线索；
    它不读取任何预设 Claim Plan，否则初始范围会被“要验证什么”反向决定。
    """
    return TaskContract(
        question=command.question,
        goal=interpretation.goal,
        readable_devices=policy.readable_devices,
        denied_read_devices=policy.denied_read_devices,
        excluded_fault_targets=policy.excluded_fault_targets,
        allowed_operations=policy.allowed_operations,
        denied_operations=policy.denied_operations,
        allowed_config_sections=policy.allowed_config_sections,
        output_spec=command.output_spec or interpretation.output_spec,
        reported_context=interpretation.reported_context,
        protocol_domains=command.protocol_domains,
        scope_seeds=tuple(dict.fromkeys((
            *extract_seeds(goal=interpretation.goal, reported_context=interpretation.reported_context),
            *seed_hints,
        ))),
    )
