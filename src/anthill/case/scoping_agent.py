r"""Scoping Agent：接住确定性任务解释处理不了的自然语言部分。

**为什么需要这一层**

从 Question 到 $K^{\mathrm{core}}$ 全靠确定性规则会很难维护：用户的说法千变万化，
既可能写成 `Core_SW_01 的 Vlanif120 出现 VRRP Dual-Master`，也可能写成
“核心交换机双主了，另一台别查了”。规则只能覆盖有明确标记词的部分，
把剩下的全部塞进正则里，最终会得到一个脆弱且难以解释的解析器。

所以本模块的定位是**兜底**，而不是主路径：

```text
Question u
  -> draft_interpretation(u)      # 确定性部分：症状标记、字段列表、显式排除
  -> detect_gaps(draft)           # 哪些没处理
  -> [有缺口] ScopingAgent.interpret(request)
  -> merge_interpretation(...)    # Host 侧合并，不是 Agent 自己写契约
  -> ResolvePolicy -> TaskContract -> InitializeScope
```

**Agent 能做什么、不能做什么**

- 能：补充 $\hat g$、解释用户限制、识别输出格式、给出范围提示 `ScopePrior`；
- 不能：授予读取权限。`ScopingAgentProposal` 里**没有** `readable_devices` /
  `allowed_operations` 这类字段，多传一个就因 `extra="forbid"` 构造失败；
- 不能：扩大用户已经声明的限制。合并规则对禁止项取并集，对“只查哪些设备”
  取交集；Agent 无法用一句“其实可以看 Core_SW_02”推翻用户的排除。

Agent 输出的每一条仍然只是候选，必须再经过 `ResolvePolicy` 才能在契约里生效。

**当前实现边界**

仓库里还没有装配具体模型，因此这里只定义端口、请求/响应契约与合并规则。
接入 LLM 时实现 `ScopingAgent` 即可（提示词里必须包含 `gaps` 与
`known_devices`，并要求模型只返回 `ScopingAgentProposal` 的字段）。
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import Field, model_validator

from anthill.case.interpretation import (
    NOTE_CONSTRAINT_WITHOUT_OBJECT,
    NOTE_FORMAT_WITHOUT_FIELDS,
    TaskInterpretation,
    TaskInterpretationDraft,
    UserTaskConstraints,
)
from anthill.case.scoping import (
    extract_seeds,
    infer_protocol_domains,
    normalize_device_name,
)
from anthill.contracts.base import StrictModel
from anthill.contracts.case import (
    DiagnosisGoal,
    OutputSpec,
    ReportedContextItem,
    ReportedSymptom,
)
from anthill.contracts.scopes import ScopePrior


class InterpretationGap(StrEnum):
    r"""确定性解释留下的缺口；用于决定是否把 Question 交给 Scoping Agent。

    **是否阻塞**

    只有 `NO_SYMPTOM` 阻塞：没有 $\hat g$ 就没有诊断任务，必须补出来。
    其余缺口表示“解释质量不足”，可以带着说明继续运行，Agent 在时顺手补齐。

    Attributes:
        NO_SYMPTOM: 没有识别出任何可诊断的异常行为。
        UNBOUND_OBJECT_HINTS: 有症状，但症状里的对象名一个也绑定不到已部署设备。
        NO_READABLE_SEED: 症状指向的设备都不在本次可读集合内。
        FORMAT_WITHOUT_FIELDS: 提到输出格式，但没有可提取的字段列表。
        CONSTRAINT_WITHOUT_OBJECT: 有排除 / 禁止读取 / 只查的措辞，但没有对象名。
        NO_PROTOCOL_DOMAIN: 没有任何可推断的协议 / 功能域。
    """

    NO_SYMPTOM = "NO_SYMPTOM"
    UNBOUND_OBJECT_HINTS = "UNBOUND_OBJECT_HINTS"
    NO_READABLE_SEED = "NO_READABLE_SEED"
    FORMAT_WITHOUT_FIELDS = "FORMAT_WITHOUT_FIELDS"
    CONSTRAINT_WITHOUT_OBJECT = "CONSTRAINT_WITHOUT_OBJECT"
    NO_PROTOCOL_DOMAIN = "NO_PROTOCOL_DOMAIN"

    @property
    def blocking(self) -> bool:
        r"""是否必须由 Agent 补齐后才能继续（只有缺症状算阻塞）。"""
        return self is InterpretationGap.NO_SYMPTOM


def detect_gaps(
    draft: TaskInterpretationDraft,
    *,
    known_devices: Iterable[str] = (),
    readable_devices: Iterable[str] = (),
) -> tuple[InterpretationGap, ...]:
    r"""判定确定性解释留下的缺口。

    Args:
        draft: 确定性解释结果。
        known_devices: 可信节点清单（已部署设备）。
        readable_devices: Host 核定后的可读设备；用于判断“症状指向的设备能否读到”。

    Returns:
        按固定顺序排列、去重后的缺口；空元组表示确定性解释已经够用。
    """
    topology = {
        normalize_device_name(str(device)) for device in known_devices if str(device).strip()
    }
    readable = {
        normalize_device_name(str(device)) for device in readable_devices if str(device).strip()
    }

    gaps: list[InterpretationGap] = []
    if draft.goal is None:
        gaps.append(InterpretationGap.NO_SYMPTOM)
    else:
        # 绑定用的是 $S_0$（症状 + 报告上下文），不是只看症状句：
        # “client 访问不到 10.10.10.10，CE/ISP/ORIGIN 依次连接”里可用于定位的
        # 设备来自上下文，不应因为 client 不可读就判定解释失败。
        hints = {
            normalize_device_name(seed)
            for seed in extract_seeds(
                goal=draft.goal, reported_context=draft.reported_context
            )
            if seed.strip()
        }
        bound = hints & topology
        if topology and not bound:
            gaps.append(InterpretationGap.UNBOUND_OBJECT_HINTS)
        elif bound and readable and not (bound & readable):
            gaps.append(InterpretationGap.NO_READABLE_SEED)

        domains = infer_protocol_domains(
            goal=draft.goal,
            reported_context=draft.reported_context,
            output_spec=draft.output_spec,
        )
        if not domains:
            gaps.append(InterpretationGap.NO_PROTOCOL_DOMAIN)

    if any(note.startswith(NOTE_FORMAT_WITHOUT_FIELDS) for note in draft.notes):
        gaps.append(InterpretationGap.FORMAT_WITHOUT_FIELDS)
    if any(note.startswith(NOTE_CONSTRAINT_WITHOUT_OBJECT) for note in draft.notes):
        gaps.append(InterpretationGap.CONSTRAINT_WITHOUT_OBJECT)

    return tuple(dict.fromkeys(gaps))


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
    gaps: tuple[InterpretationGap, ...] = Field(min_length=1)
    known_devices: tuple[str, ...] = ()
    readable_devices: tuple[str, ...] = ()
    allowed_operations: tuple[str, ...] = ()

    @model_validator(mode="after")
    def readable_is_known(self) -> ScopingAgentRequest:
        unknown = set(self.readable_devices) - set(self.known_devices)
        if unknown:
            raise ValueError(
                "readable_devices must be deployed: " + ", ".join(sorted(unknown))
            )
        return self


class ScopingAgentProposal(StrictModel):
    r"""Scoping Agent 的补齐结果；全部字段仍然只是候选。

    **刻意缺失的字段**

    本对象没有 `readable_devices`、`denied_read_devices`、`allowed_operations`、
    `excluded_fault_targets` 之外的授权字段：授权只能由 `ResolvePolicy` 算出。
    向构造函数多传一个未声明字段会因 `extra="forbid"` 直接失败，
    而不是被静默忽略。

    Attributes:
        goal: 补充的诊断目标；确定性解释已有症状时由合并规则去重拼接。
        requested_constraints: 补充的用户限制；禁止项取并集，“只查”取交集。
        output_spec: 补充的输出规格；确定性规则已抽出格式时不覆盖。
        reported_context: 补充的报告上下文；按 (kind, statement) 去重。
        scope_prior: 范围提示；不是范围，也不是授权。
        confidence_notes: Agent 自己的说明（例如“设备名按实验命名规范化”），
            只进入展示与审计，不参与判定。
    """

    goal: DiagnosisGoal | None = None
    requested_constraints: UserTaskConstraints | None = None
    output_spec: OutputSpec | None = None
    reported_context: tuple[ReportedContextItem, ...] = ()
    scope_prior: ScopePrior | None = None
    confidence_notes: tuple[str, ...] = ()


@runtime_checkable
class ScopingAgent(Protocol):
    r"""把自然语言 Question 补成结构化任务解释的端口。

    实现可以是 LLM、规则模板或人工确认界面；共同约束是：

    1. 只返回 `ScopingAgentProposal`，不返回 `TaskContract`；
    2. 不改写 `draft.question`，不删除 `draft` 已有的限制；
    3. 不假设自己有权读取任何设备。
    """

    async def interpret(self, request: ScopingAgentRequest) -> ScopingAgentProposal: ...


def merge_interpretation(
    draft: TaskInterpretationDraft,
    proposal: ScopingAgentProposal,
    *,
    gaps: tuple[InterpretationGap, ...] = (),
) -> TaskInterpretation:
    r"""把 Agent 的补齐结果并入确定性解释。

    合并规则偏向**保留用户已表达的限制**：

    - 症状：去重后拼接，确定性规则抽到的排在前面；
    - 禁止读取 / 排除归因 / 禁止操作：取并集，Agent 无法撤销；
    - “只查哪些设备”：两侧都非空时取交集；交集为空说明 Agent 与用户冲突，
      此时保留确定性结果而不放宽；
    - 输出规格：确定性规则已经抽出时不覆盖；
    - 报告上下文：按 (kind, statement) 去重。

    Args:
        draft: 确定性解释结果。
        proposal: Agent 输出。
        gaps: 本次补齐覆盖的缺口，写入 notes 供审计。

    Returns:
        完整的解释结果。

    Raises:
        TaskInterpretationError: 合并后仍然没有症状。
    """
    notes = list(draft.notes)
    symptoms = list(draft.goal.symptoms) if draft.goal is not None else []
    seen = {symptom.description for symptom in symptoms}
    if proposal.goal is not None:
        for symptom in proposal.goal.symptoms:
            if symptom.description in seen:
                continue
            seen.add(symptom.description)
            symptoms.append(
                ReportedSymptom(
                    symptom_id=f"symptom-{len(symptoms) + 1}",
                    description=symptom.description,
                    object_hints=symptom.object_hints,
                )
            )

    constraints = _merge_constraints(
        draft.requested_constraints, proposal.requested_constraints, notes
    )
    context = _merge_context(draft.reported_context, proposal.reported_context)

    if gaps:
        notes.append(
            "scoping agent resolved gaps: " + ", ".join(gap.value for gap in gaps)
        )
    notes.extend(f"scoping agent: {note}" for note in proposal.confidence_notes)

    merged = TaskInterpretationDraft(
        question=draft.question,
        goal=DiagnosisGoal(symptoms=tuple(symptoms)) if symptoms else None,
        requested_constraints=constraints,
        output_spec=draft.output_spec or proposal.output_spec,
        reported_context=context,
        notes=tuple(notes),
    )
    return merged.require_goal(gaps=gaps)


def _merge_constraints(
    draft: UserTaskConstraints,
    proposal: UserTaskConstraints | None,
    notes: list[str],
) -> UserTaskConstraints:
    if proposal is None:
        return draft

    requested = draft.requested_devices
    if proposal.requested_devices:
        if not requested:
            requested = proposal.requested_devices
        else:
            narrowed = requested & proposal.requested_devices
            if narrowed:
                requested = narrowed
            else:
                notes.append(
                    "scoping agent proposed a disjoint 'only investigate' set; "
                    "kept the user's original narrowing"
                )

    return UserTaskConstraints(
        requested_devices=requested,
        denied_read_devices=draft.denied_read_devices | proposal.denied_read_devices,
        excluded_fault_targets=(
            draft.excluded_fault_targets | proposal.excluded_fault_targets
        ),
        denied_operations=draft.denied_operations | proposal.denied_operations,
    )


def _merge_context(
    draft: tuple[ReportedContextItem, ...],
    proposal: tuple[ReportedContextItem, ...],
) -> tuple[ReportedContextItem, ...]:
    merged = list(draft)
    seen = {(item.kind, item.statement) for item in merged}
    for item in proposal:
        key = (item.kind, item.statement)
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return tuple(merged)
