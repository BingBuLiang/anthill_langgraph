r"""外部输入适配：把 JSON 校验成入口模型，而不是把未知字段转发给领域层。

两类输入：

- **Scenario**：用户报障的最小任务描述（`scenario_id` + `task.question`）；
- **Verification Plan**：一个 Goal 的候选 Claim 提案列表。它只是 **L3 开发测试入口**
  （单独测试 Verifier / Registry / Checker）；正常诊断不应依赖它。

入口还负责把 Question 交给任务解释器，得到结构化候选
$(\hat g,\hat\pi_u,\hat\omega,\hat\eta)$。预览阶段只运行**确定性部分**
（`draft_interpretation`）：它可能留下缺口，这些缺口在 `--execute` 时才会
交给 Scoping Agent 补齐。但入口不核定授权：设备能否读取、操作能否执行，
只能由 Application 里的 `ResolvePolicy` 在可信清单上决定。

Scenario、Claim 提案与解释结果都不是 Observation 或 Finding：
节点名、错误类别候选与用户叙述都只是线索。
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import Field, field_validator

from anthill.case.interpretation import TaskInterpretationDraft, draft_interpretation
from anthill.contracts.base import StrictModel
from anthill.contracts.goals import VerificationTurnProposal
from anthill.diagnosis.scoping.gaps import InterpretationGap, detect_gaps
from anthill.repair.contracts import Text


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


class ScenarioRepairInput(StrictModel):
    change_devices: frozenset[Text] = Field(min_length=1)
    goal: Text | None = None
    known_requirements: tuple[Text, ...] = Field(default=(), max_length=16)


class ScenarioInput(StrictModel):
    r"""最小场景输入：场景标识 + 任务描述。

    Attributes:
        scenario_id: 场景标识；一个场景可以启动多个独立 Case。
        task: 任务描述。
    """

    scenario_id: str = Field(min_length=1)
    task: ScenarioTaskInput
    repair: ScenarioRepairInput | None = None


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


def read_verification_plans(path: Path) -> tuple[VerificationTurnProposal, ...]:
    r"""读取并校验验证提案文件。

    接受两种形状：单个提案对象，或提案对象数组。每个提案都按
    `VerificationTurnProposal` 严格校验（未知字段直接拒绝），因此文件里的
    内容必须是已声明的单动作，开发执行模式从 EVALUATE 的 Claim 提取授权目标。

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
    plans = tuple(VerificationTurnProposal.model_validate(item) for item in items)
    if not plans:
        raise ValueError("verification plan file contains no proposals")
    return plans
