"""外部输入适配：把 JSON 校验成入口模型，而不是把未知字段转发给领域层。

两类输入：

- **Scenario**：用户报障的最小任务描述（`scenario_id` + `task.question`）；
- **Verification Plan**：一个 Goal 的候选 Claim 提案列表。当前由操作者用
  ``--plan`` 提供（将来由 General Diagnosis 的规划输出提供），入口只做 Schema
  校验，不判断 Claim 内容是否“正确”。

两者都不是 Observation 或 Finding：节点名、错误类别候选与用户叙述都只是线索。
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import Field, field_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.goals import VerificationPlanProposal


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


def read_verification_plans(path: Path) -> tuple[VerificationPlanProposal, ...]:
    r"""读取并校验验证提案文件。

    接受两种形状：单个提案对象，或提案对象数组。每个提案都按
    `VerificationPlanProposal` 严格校验（未知字段直接拒绝），因此文件里的
    内容只可能是“已声明形状的 Claim 提案”，不会被整包透传给下游。

    Args:
        path: 提案文件路径。

    Returns:
        按文件顺序排列的提案元组；空数组视为错误。

    Raises:
        OSError: 文件不存在或不可读。
        ValueError: JSON 语法错误、形状不是对象/数组，或没有提案。
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else [raw]
    plans = tuple(VerificationPlanProposal.model_validate(item) for item in items)
    if not plans:
        raise ValueError("verification plan file contains no proposals")
    return plans
