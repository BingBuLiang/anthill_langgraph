"""Validate scenario inputs and prepare the deterministic diagnosis preview."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator

from anthill.entrypoints.interpretation import TaskInterpretationDraft, draft_interpretation
from anthill.contracts.base import StrictModel
from anthill.agents.scoping.gaps import InterpretationGap, detect_gaps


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
