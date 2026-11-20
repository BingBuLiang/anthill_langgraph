r"""应用命令与运行结果（入口与 Case Application 之间的边界模型）。

这两个模型刻意与 LangGraph State、Agent 内部状态解耦：

- `StartDiagnosisCommand` 是**操作者请求**：`requested_read_devices` 只是“希望读
  哪些设备”，不是授权凭证。真正的 `TaskContract.readable_devices` 必须由 Host
  在可信部署策略（本仓库为 Containerlab 运行时节点清单）中校验后创建。
- `CaseRunResult` 是**已提交的运行结果**：`status` 来自 Case 生命周期状态，
  `diagnosis_ref` 指向权威记录，`rendered_answer` 由 Presenter 依据结构化结果
  渲染，而不是 CLI 拼接模型字符串。

一个 Scenario 可以启动多个 Case；`case_id` 只用于新建 Case，恢复必须走独立的
``resume --case-id``，不能用 ``start`` 冒充恢复。
"""

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import CaseStatus


class StartDiagnosisCommand(StrictModel):
    r"""操作者请求：希望为哪个症状启动一次诊断。

    Attributes:
        case_id: 新 Case 的身份；由入口生成或由操作者显式指定。
        scenario_id: 外部场景标识；同一场景可对应多个独立 Case。
        question: 用户报告的故障叙述，属于报告线索而不是已验证事实。
        scope_seeds: 初始调查种子对象；只是起点，不是候选根因集合。
        requested_read_devices: 希望授予只读访问的设备；**尚不是授权**，
            必须由 Host 按可信清单核定。
        excluded_fault_targets: 不作为故障定位目标的设备；不自动禁止读取。
    """

    case_id: str = Field(min_length=1)
    scenario_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    scope_seeds: list[str] = Field(default_factory=list)
    requested_read_devices: set[str] = Field(min_length=1)
    excluded_fault_targets: set[str] = Field(default_factory=set)


class CaseRunResult(StrictModel):
    r"""已提交的 Case 运行结果，而不是未经审核的模型回答。

    Attributes:
        case_id: Case 身份。
        status: Case 生命周期状态；只有 Host 认可的结果才能写到这里。
        diagnosis_ref: 指向权威结果记录的引用；无法给出时为 ``None``。
        rendered_answer: 由 Presenter 依据结构化结果生成的可读摘要；
            不是模型原文，也不决定内部 RCA 粒度。
    """

    case_id: str = Field(min_length=1)
    status: CaseStatus
    diagnosis_ref: str | None = None
    rendered_answer: str | None = None
