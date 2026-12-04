r"""Scoping Agent 的端口与请求 / 响应契约。

**为什么需要这一层**

从 Question 到 $K^{\mathrm{core}}$ 全靠确定性规则会很难维护：用户的说法千变万化，
既可能写成 `Core_SW_01 的 Vlanif120 出现 VRRP Dual-Master`，也可能写成
“核心交换机双主了，另一台别查了”。规则只能覆盖有明确标记词的部分，
把剩下的全部塞进正则里，最终会得到一个脆弱且难以解释的解析器。

所以 Agent 的定位是**兜底**，而不是主路径：

```text
Question u
  -> draft_interpretation(u)      # 确定性部分：症状标记、字段列表、显式排除
  -> detect_gaps(draft)           # 哪些没处理（gaps.py）
  -> [有缺口] ScopingAgent.interpret(request)
  -> merge_interpretation(...)    # Host 侧合并，不是 Agent 自己写契约（merge.py）
  -> ResolvePolicy -> TaskContract -> InitializeScope
```

本模块只放端口与两个数据结构，不包含任何判定或合并逻辑。

**Agent 能做什么、不能做什么**

- 能：补充 $\hat g$、给已有的 `UNCLASSIFIED` 症状贴语义标签、解释用户限制、
  识别输出格式、给出范围提议 `ScopePrior`（含候选机制领域与上下文需求）；
- 不能：授予读取权限。`ScopingAgentProposal` 里**没有** `readable_devices` /
  `allowed_operations` 这类字段，多传一个就因 `extra="forbid"` 构造失败；
- 不能：扩大用户已经声明的限制。合并规则对禁止项取并集，对“只查哪些设备”
  取交集；Agent 无法用一句“其实可以看 Core_SW_02”推翻用户的排除；
- 不能：覆盖确定性规则已判定的症状类型，也不能声明上下文需求已解决
  （提议里没有 `status` / `evidence_refs`）。

Agent 输出的每一条仍然只是候选，必须再经过 `ResolvePolicy` 与 Host 核定才能在
契约里生效。

**当前实现边界**

`ModelScopingAgent` 使用结构化模型接口生成 `ScopingAgentProposal`。
模型读取已部署设备、核定后的权限和可用解释。Host 审查输出并提交活动范围。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import Field, model_validator

from anthill.case.interpretation import TaskInterpretationDraft, UserTaskConstraints
from anthill.contracts.base import StrictModel
from anthill.contracts.case import (
    DiagnosisGoal,
    OutputSpec,
    ReportedContextItem,
    SymptomType,
    TaskContract,
)
from anthill.contracts.scopes import ScopePrior
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import StructuredModel
from anthill.diagnosis.scoping.gaps import InterpretationGap


class ScopingAgentRequest(StrictModel):
    r"""一次“请补齐任务解释”的请求。

    请求里刻意只包含**只读事实**与缺口说明：已部署设备、当前可读设备、
    可执行操作。它不包含授权凭据，也不允许 Agent 反过来修改 Host 策略。

    Attributes:
        case_id: 目标 Case；Agent 输出只对该 Case 有效。
        question: 原始 Question $u$。
        draft: 确定性解释已得到的部分；Agent 应在此基础上补齐，而不是整段重写。
        gaps: 需要补齐的缺口。
        known_devices: 可信节点清单。
        readable_devices: Host 核定后的可读设备；Agent 建议的目标必须落在其中
            才能进入观察足迹，否则只能进入 frontier。
        allowed_operations: 当前允许的只读操作。
    """

    case_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    draft: TaskInterpretationDraft
    gaps: tuple[InterpretationGap, ...] = ()
    known_devices: tuple[str, ...] = ()
    readable_devices: tuple[str, ...] = ()
    allowed_operations: tuple[str, ...] = ()
    preliminary_task: TaskContract | None = None
    device_platforms: dict[str, str] = {}
    device_capabilities: dict[str, dict[str, str]] = {}

    @model_validator(mode="after")
    def readable_is_known(self) -> ScopingAgentRequest:
        unknown = set(self.readable_devices) - set(self.known_devices)
        if unknown:
            raise ValueError(
                "readable_devices must be deployed: " + ", ".join(sorted(unknown))
            )
        return self


class SymptomTypeAssignment(StrictModel):
    r"""给某个**已存在**的报告症状补充语义标签。

    **为什么按 ID 而不是按原文匹配**

    `symptom_id` 在 `DiagnosisGoal` 内唯一且由解释器生成，用它指认症状不会因为
    重新表述而错配。若 Agent 连 ID 都引不对（症状不存在），Host 会拒绝这条补充，
    而不是猜它指的是哪一句。

    **Host 的接受规则**

    确定性规则优先：规则能从描述里判定类型时，提议被忽略（见
    `anthill.case.interpretation.accept_symptom_type`）。Agent 只能填
    `UNCLASSIFIED`，不能改写已判定的 $g$；要改 $g$ 只能走 TaskContract 修订。

    Attributes:
        symptom_id: 目标症状的标识；必须已存在于当前目标。
        symptom_type: 提议的语义标签；`UNCLASSIFIED` 等于没有补充。
    """

    symptom_id: str = Field(min_length=1)
    symptom_type: SymptomType


class ScopingAgentProposal(StrictModel):
    r"""Scoping Agent 的补齐结果；全部字段仍然只是候选。

    **刻意缺失的字段**

    本对象没有 `readable_devices`、`denied_read_devices`、`allowed_operations`、
    `excluded_fault_targets` 之外的授权字段：授权只能由 `ResolvePolicy` 算出。
    向构造函数多传一个未声明字段会因 `extra="forbid"` 直接失败，
    而不是被静默忽略。

    Attributes:
        goal: 补充的诊断目标；确定性解释已有症状时由合并规则去重拼接。
        symptom_types: 给已有症状补充的语义标签；只对 `UNCLASSIFIED` 生效。
        requested_constraints: 补充的用户限制；禁止项取并集，“只查”取交集。
        output_spec: 补充的输出规格；确定性规则已抽出格式时不覆盖。
        reported_context: 补充的报告上下文；按 (kind, statement) 去重。
        scope_prior: 范围提议；不是范围，也不是授权。
        confidence_notes: Agent 自己的说明（例如“设备名按实验命名规范化”），
            只进入展示与审计，不参与判定。
    """

    goal: DiagnosisGoal | None = None
    symptom_types: tuple[SymptomTypeAssignment, ...] = ()
    requested_constraints: UserTaskConstraints | None = None
    constraint_source_quotes: tuple[str, ...] = ()
    unresolved_constraint_quotes: tuple[str, ...] = Field(
        default=(), max_length=8,
        description=(
            "Exact clauses with observation or attribution restrictions that need clarification."
        ),
    )
    output_spec: OutputSpec | None = None
    reported_context: tuple[ReportedContextItem, ...] = ()
    scope_prior: ScopePrior | None = None
    confidence_notes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def unique_symptom_assignments(self) -> ScopingAgentProposal:
        ids = [assignment.symptom_id for assignment in self.symptom_types]
        if len(set(ids)) != len(ids):
            raise ValueError("symptom_types must not repeat a symptom_id")
        return self


@runtime_checkable
class ScopingAgent(Protocol):
    r"""把自然语言 Question 补成结构化任务解释的端口。

    实现可以是 LLM、规则模板或人工确认界面；共同约束是：

    1. 只返回 `ScopingAgentProposal`，不返回 `TaskContract`；
    2. 不改写 `draft.question`，不删除 `draft` 已有的限制；
    3. 不假设自己有权读取任何设备。
    """

    async def interpret(self, request: ScopingAgentRequest) -> ScopingAgentProposal: ...


_INTERPRET_SCOPE = """# Scoping Agent

Interpret the reported symptoms and propose an initial investigation scope.
Use requested_devices for explicit restrictions on where investigation may read,
denied_read_devices for explicit read prohibitions, and excluded_fault_targets for
explicit attribution exclusions. An authorized device excluded from attribution can
still supply comparison evidence. A device mentioned only as topology is context.
Quote exact clauses for restrictions and put ambiguous clauses in
unresolved_constraint_quotes. The Host determines access. Propose unresolved environment
questions and relevant protocol domains using the user's report and supplied inventory.
Treat reported information as leads pending observation."""


class ModelScopingAgent:
    """Fill interpretation gaps and propose an initial scope using the configured model."""

    def __init__(self, model: StructuredModel) -> None:
        self._model = model
        self._role = AgentRoleRegistry.from_package().get("diagnosis.scoping")

    async def interpret(self, request: ScopingAgentRequest) -> ScopingAgentProposal:
        return await self._model.propose(
            "diagnosis.scoping",
            _INTERPRET_SCOPE,
            request.model_dump(mode="json", exclude_defaults=True),
            ScopingAgentProposal,
        )

    @property
    def max_investigation_turns(self) -> int:
        return self._role.max_turns

    @property
    def manages_model_delivery(self) -> bool:
        return getattr(self._model, "manages_model_delivery", False)

    def project_payload(self, payload: object) -> object:
        project = getattr(self._model, "project_payload", None)
        return project(payload) if project is not None else payload

    async def propose_tools(self, messages: list[dict], tools: list[dict]) -> dict:
        method = getattr(self._model, "propose_tools", None)
        if method is None:
            raise ModelCallFailed("MODEL_TOOLS_UNSUPPORTED")
        return await method("diagnosis.scoping", self._role.instructions, messages, tools)
