r"""应用命令与运行结果（入口与 Case Application 之间的边界模型）。

这两个模型刻意与 LangGraph State、Agent 内部状态解耦：

- `StartDiagnosisCommand` 是**操作者请求**：`requested_read_devices` 只是“希望读
  哪些设备”，不是授权凭证。真正的 `TaskContract.readable_devices` 必须由 Host
  在可信部署策略（本仓库为 Containerlab 运行时节点清单）中校验后创建。
- `CaseRunResult` 是**已提交的运行结果**：`status` 来自 Case 生命周期状态，
  `diagnosis_ref` 指向权威记录，`rendered_answer` 由 Presenter 依据结构化结果
  渲染，而不是 CLI 拼接模型字符串。

一个 Scenario 可以启动多个 Case；`case_id` 只用于新建 Case，恢复必须走独立的
``resume --diagnosis``，不能用 ``start`` 冒充恢复。
"""

from pydantic import Field, JsonValue
from typing import Literal

from anthill.contracts.base import StrictModel
from anthill.contracts.case import OutputSpec
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.diagnosis import DiagnosisResult
from anthill.contracts.enums import CaseStatus


class StartDiagnosisCommand(StrictModel):
    r"""操作者请求：希望为哪个症状启动一次诊断。

    这里只有用户的“希望”，没有授权，也没有解释结果：

    - `question` 是原始叙述 $u$；真正的 $g,\pi,\omega,\eta$ 由 Application 内部的
      `InterpretTask` 与 `ResolvePolicy` 产生；
    - `requested_read_devices` 只是收窄提示，不能作为授权凭证；
    - `excluded_fault_targets` 是操作者附加的排除项，与 Question 中的限制合并后
      一起参与策略核定。

    调查种子 $S_0$ 不在这里：它是 $\operatorname{ExtractSeeds}(g,\eta)$ 的派生结果，
    由任务解释阶段统一生成，避免出现“命令行种子”与 $g,\eta$ 两个事实来源。

    Attributes:
        case_id: 新 Case 的身份；由入口生成或由操作者显式指定。
        scenario_id: 外部场景标识；同一场景可对应多个独立 Case。
        question: 用户报告的故障叙述，属于报告线索而不是已验证事实。
        requested_read_devices: 显式只读访问限制，由 Host 按可信清单与策略核定。
            为空时采用当前环境的 Host 授权基线。
        excluded_fault_targets: 不作为故障定位目标的设备；不自动禁止读取。
        protocol_domains: 操作者显式指定的协议域提示（例如 `bgp`）。
            Host 将其规范化后并入调查范围的协议元数据。
    """

    case_id: str = Field(min_length=1)
    scenario_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    requested_read_devices: set[str] = Field(default_factory=set)
    excluded_fault_targets: set[str] = Field(default_factory=set)
    protocol_domains: frozenset[str] = Field(default_factory=frozenset)
    output_spec: OutputSpec | None = None


class CaseRunResult(StrictModel):
    r"""已提交的 Case 运行结果，而不是未经审核的模型回答。

    Attributes:
        case_id: Case 身份。
        status: Case 生命周期状态；只有 Host 认可的结果才能写到这里。
        diagnosis_ref: 指向权威结果记录的引用；无法给出时为 ``None``。
        rendered_answer: 由 Presenter 依据结构化结果生成的可读摘要；
            不是模型原文，也不决定内部 RCA 粒度。
        context_pack: 本轮结束后面向诊断调用方的结构化上下文。
    """

    case_id: str = Field(min_length=1)
    status: CaseStatus
    diagnosis_ref: str | None = None
    rendered_answer: str | None = None
    diagnosis_result: DiagnosisResult | None = None
    diagnostic_decision: Literal["complete", "partial", "abstain"] | None = None
    presentation_error: str | None = None
    termination: dict[str, JsonValue] | None = None
    investigation_snapshot: dict[str, JsonValue] | None = None
    context_pack: ContextPack | None = None
    diagnosis_trace: tuple[dict[str, JsonValue], ...] = ()
