r"""观测记录契约（L2 Observation Record）。

本模块是 `ObservationRecord` 的**权威定义**。它属于契约层：`Contract` 由
Case、Network、Evidence 三方共同引用，不应反向依赖任何实现层模块。

观测记录的内存存储实现（`InMemoryObservationStore`）属于证据层，位于
`anthill.evidence.observations`，并继续导出本模型以兼容既有导入路径。
"""

from datetime import datetime, timedelta
from typing import Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.network import ReadRequest

OutputStream = Literal["stdout", "stderr"]
ArchiveStatus = Literal["AVAILABLE", "EPHEMERAL", "UNAVAILABLE", "FAILED"]
NormalizationStatus = Literal["READY", "PARTIAL", "UNSUPPORTED", "FAILED", "NOT_ATTEMPTED"]


# Independent of model, assignment and transport timeouts.
DYNAMIC_OBSERVATION_MAX_AGE = timedelta(minutes=10)


def observation_fresh(row: "ObservationRecord", now: datetime) -> bool:
    """Age policy only. Callers still check current epochs, permissions and invalidations."""
    if row.payload.get("source") == "CTBENCH_STATIC_REPLAY":
        return True
    return now - DYNAMIC_OBSERVATION_MAX_AGE <= row.collected_at <= now


class RawOutputRef(StrictModel):
    stream: OutputStream
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    captured_bytes: int = Field(ge=0)
    capture_complete: bool | None = None
    truncated: bool = False

    @model_validator(mode="after")
    def check_capture(self) -> Self:
        if self.truncated and self.capture_complete is True:
            raise ValueError("truncated stream cannot be complete")
        return self


class ObservationRecord(StrictModel):
    r"""网络只读查询的原始观测执行结果记录（L2 Observation Record）。

    **形式化定义**

    设：

    - $\Sigma$ 为字符串空间，$\Sigma^{+}$ 为非空字符串集合；
    - $\mathcal I_O \subseteq \Sigma^{+}$ 为观测唯一标识空间；
    - $\mathcal I_R \subseteq \Sigma^{+}$ 为请求标识空间；
    - $\mathcal I_C \subseteq \Sigma^{+}$ 为 Case 标识空间；
    - $\mathcal D \subseteq \Sigma^{+}$ 为目标设备标识空间；
    - $\mathcal O \subseteq \Sigma^{+}$ 为已注册只读操作标识空间；
    - $\mathcal S_{\mathrm{obs}}$ 为执行状态空间 `ObservationStatus`；
    - $\mathcal T$ 为带时区的时间空间 `AwareDatetime`；
    - $\mathcal P_{\mathrm{load}}$ 为原始输出回显载荷字典空间；
    - $\mathcal E_{\mathrm{code}} \subseteq \Sigma^{+} \cup \{\bot\}$ 为执行错误码空间；
    - $\mathcal Q \cup \{\bot\}$ 为关联的原始只读请求对象空间。

    一条观测记录是十二元组

    \[
    o = (\mathrm{oid}, \mathrm{rid}, \mathrm{cid}, d, o_{\mathrm{op}},
    s_{\mathrm{stat}}, \tau_{\mathrm{col}}, \tau_{\mathrm{start}}, \tau_{\mathrm{end}},
    p, \epsilon, q)
    \in \mathcal I_O \times \mathcal I_R \times \mathcal I_C \times \mathcal D
    \times \mathcal O \times \mathcal S_{\mathrm{obs}} \times \mathcal T
    \times (\mathcal T \cup \{\bot\}) \times (\mathcal T \cup \{\bot\})
    \times \mathcal P_{\mathrm{load}} \times \mathcal E_{\mathrm{code}}
    \times (\mathcal Q \cup \{\bot\}),
    \]

    其概念化生成过程由设计文档定义为：

    \[
    o_i = \operatorname{Observe}(s_{\tau_i}, q_i).
    \]

    表示在物理时间 $\tau_i$ 对真实网络状态 $s_{\tau_i}$ 执行查询 $q_i$ 所获得的物理响应。

    **符号约定**

    | 符号 | 含义 | 对应字段 |
    |---|---|---|
    | $\mathrm{oid}$ | 观测记录全局唯一标识 | `observation_id` |
    | $\mathrm{rid}$ | 关联请求的唯一标识 | `request_id` |
    | $\mathrm{cid}$ | 所属诊断 Case 标识 | `case_id` |
    | $d$ | 实际执行查询的目标设备 | `device` |
    | $o_{\mathrm{op}}$ | 执行的已注册只读能力标识 | `operation` |
    | $s_{\mathrm{stat}}$ | 工具或适配器执行状态 | `status` |
    | $\tau_{\mathrm{col}}$ | 物理采集完成时间戳 | `collected_at` |
    | $\tau_{\mathrm{start}}$ | 查询执行起始时间（可选） | `collection_started_at` |
    | $\tau_{\mathrm{end}}$ | 查询执行结束时间（可选） | `collection_ended_at` |
    | $p$ | 原始回显数据载荷 | `payload` |
    | $\epsilon$ | 异常或拒绝错误码；成功时为 $\bot$ | `error_code` |
    | $q$ | 发起查询的原始请求快照 | `request` |

    **不变量与关键语义**

    1. **执行状态与语义事实解耦（INV-04）**：
       `status` 记录的是网络只读查询的物理执行情况（`SUCCEEDED`、`FAILED`、
       `TIMED_OUT`、`PERMISSION_DENIED`、`UNSUPPORTED`）。
       查询超时、权限拒绝或执行失败是**工具执行层的物理异常**，
       绝对不能被上层诊断与推理逻辑解释为“没有路由”、“接口已 Down”或“配置不存在”。

    2. **失败必须留痕**：
       即使底层网络不可达、超时或权限校验失败，网关也必须生成并归档对应的
       `ObservationRecord`（附带 `error_code`），确保每次发起的尝试都具备审计与预算核算依据。

    3. **原始数据保留与不可变性**：
       `raw_output_refs` 指向实际捕获的分流字节，`payload` 可保留规范化载荷及执行元数据。
       后续所有 `EvidenceRecord` 均需保留指向本记录的 `observation_id`，以支持谱系回溯与证据复核。

    **特别不能混同的事**

    - `observation_id` 不是 `evidence_id`：一次观测可衍生多个 Evidence，但自身只代表一次物理调用。
    - `ObservationRecord` 不是 `EvidenceRecord`：Observation 是未加工的物理执行产物，
      Evidence 是带覆盖与版本的语义事实。
    - 查询成功（`status == SUCCEEDED`）不等于断言成立：成功仅代表通信与采集顺利完成。

    **当前实现边界**

    本模型负责验证观测字段类型与必填约束。以下内容由 Gateway 与 Store 维护：
    - `observation_id` 在 `InMemoryObservationStore` 中的单调唯一性；
    - 执行请求与返回记录的一致性检验（`matches_request`）；
    - 采集时间戳的时区感知保证。

    **三个必须分开的事实（T05）**

    | 事实 | 承载字段 | 含义 |
    | --- | --- | --- |
    | 传输完成状态 | `status` | 这次调用有没有跑完（成功/超时/被拒/失败） |
    | 传输截断标记 | `truncated` | 输出是否因上限被**截断**（信息丢失，但不能反推“没有”） |
    | 解析完整性 | `payload` 里的 `completeness` | 这次回显能覆盖多少（由能力判定） |

    三者互不等价：`status=SUCCEEDED` 且 `truncated=True` 完全可能出现——进程正常退出，
    但我们只拿到了前面一段输出。此时解析完整性通常只能是 `PARTIAL`，
    **不得**用来证明“不存在”，只能作为有界正向见证。反过来，
    整体 JSON 被截断到无法安全解析时，`status` 仍应是失败，
    不能拿半截数据猜状态。

    `raw_archive_status=None` 表示历史记录没有归档状态。原始流完整性仅描述
    Capture 的可见边界。独立的 `normalization_status` 说明结构化载荷是否可用。

    **谱系与执行归属（P2-2 / P4）**

    - `initiator`（发起者）与 `executor`（操作者）是 Provenance 四要素里
      发起者/操作者两个维度的显式字段（设计 3.3 节）。两者都**由可信网关在
      构造点绑定**：`initiator` 取自网关构造参数（Host/Runtime 身份），
      `executor` 取自实际执行回显的适配器身份；网关返回前会覆盖请求/适配器
      携带的任何值。`None` 表示未知，显式标记而不是猜测。
    - **执行者只在真正执行时出现（P4 防伪造执行记录）**：被网关门禁拦截的请求
      从未派发到适配器，因此 `executor` 保持 `None`、`collection_started_at` /
      `collection_ended_at` 执行窗口同样为 `None` —— 不产生“某个执行者跑了”的
      假记录。只有真正调用过适配器（含适配器超时/抛错）的观测才绑定 `executor`。
    - `proposer`（提议者）**绝不落档**：请求上的规划层自述 `proposer` 只是排查
      提示，网关在归档时丢弃它，观测记录里不会有 `proposer` 字段 —— “Agent
      自述永不落档”只允许可信身份进记录。
    - `task_ref`（任务维度）是**显式标注的任务引用**，记录它服务的验证任务
      （`assignment_ref` / Goal 身份）。生产链路由验证宿主签发授权读取时标注，网关
      原样转发；它是结构性溯源元数据，不是身份声明、不参与任何权限判定（权限由
      网关策略在绑定前完成）。
    - `initiator` 不是凭据：它只说明“谁（哪个运行时组件）让这次只读被执行”，
      不携带登录信息，也不参与任何权限判定（权限由网关策略在绑定前完成）。
    - 历史记录（字段引入前落库）反序列化后为 `None`，不重算、不重解释。

    Attributes:
        observation_id: 观测记录全局唯一标识 $\mathrm{oid}$，必须非空。
        request_id: 发起查询的请求标识 $\mathrm{rid}$，必须非空。
        case_id: 所属 Case 标识 $\mathrm{cid}$，必须非空。
        device: 查询设备 $d$，必须非空。
        operation: 注册的能力操作标识 $o_{\mathrm{op}}$，必须非空。
        status: 工具采集状态 $s_{\mathrm{stat}}$（`ObservationStatus`）。
        collected_at: 采集时间戳 $\tau_{\mathrm{col}}$。
        collection_started_at: 查询执行起始时间 $\tau_{\mathrm{start}}$；
            `None` 表示未执行或被门禁拦截。**这是查询窗口，不是事实有效区间。**
        collection_ended_at: 查询执行结束时间 $\tau_{\mathrm{end}}$；
            `None` 表示未记录。
        payload: 原始响应回显载荷字典 $p$。
        error_code: 异常或拦截错误码 $\epsilon$，成功时为 `None`。
        request: 触发本次观测的原始只读请求快照 $q$。
        truncated: 本次回显是否在传输层被截断（保留 `OUTPUT_TRUNCATED` 诊断信息）；
            与 `status`、`payload` 的 `completeness` 分别独立。
        initiator: 受信任的发起者身份（由可信网关绑定）；`None` 表示未知。
        executor: 实际执行采集的适配器身份（由可信网关绑定）；`None` 表示未知
            或未真正执行（被门禁拦截的请求）。
        task_ref: 本次读取服务的验证任务引用（由签发请求的宿主/调用方标注；
            网关原样转发）。结构性溯源元数据，不是授权依据。
    """

    observation_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    device: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    status: ObservationStatus
    collected_at: AwareDatetime
    collection_started_at: AwareDatetime | None = None
    collection_ended_at: AwareDatetime | None = None
    payload: dict = Field(default_factory=dict)
    error_code: str | None = None
    request: ReadRequest | None = None
    truncated: bool = False
    # Whether the adapter reached the device query transport, when supported.
    query_dispatched: bool | None = None
    exit_code: int | None = None
    raw_archive_status: ArchiveStatus | None = None
    raw_archive_error: str | None = None
    raw_output_refs: tuple[RawOutputRef, ...] = ()
    normalization_status: NormalizationStatus | None = None
    normalization_error: str | None = None
    initiator: str | None = Field(default=None, min_length=1)
    executor: str | None = Field(default=None, min_length=1)
    task_ref: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _collection_window_is_ordered(self) -> "ObservationRecord":
        """查询窗口（若给出）必须非空且起始不晚于结束。"""
        if (
            self.collection_started_at is not None
            and self.collection_ended_at is not None
            and self.collection_started_at > self.collection_ended_at
        ):
            raise ValueError("collection window must start at or before it ends")
        if (self.raw_archive_status in {"AVAILABLE", "EPHEMERAL"}) != bool(self.raw_output_refs):
            raise ValueError("available archive requires stream references")
        if len({ref.stream for ref in self.raw_output_refs}) != len(self.raw_output_refs):
            raise ValueError("raw output streams must be unique")
        if self.normalization_status == "PARTIAL" and not self.truncated:
            raise ValueError("partial salvage requires capture truncation")
        return self

    @property
    def has_partial_normalization(self) -> bool:
        return (
            self.truncated and self.normalization_status == "PARTIAL"
            and self.status in {ObservationStatus.SUCCEEDED, ObservationStatus.FAILED}
            and self.error_code in {None, "OUTPUT_TRUNCATED"}
        )

    def matches_request(self, request: ReadRequest) -> bool:
        r"""验证本观测记录是否与给定的查询请求在核心维度上严格匹配。

        检验维度包括：`request_id`、`case_id`、`device`、`operation` 以及
        记录中已有的 `request` 快照（若存在）。用于防止适配器返回跨设备、
        跨 Case 或请求身份错位的响应数据。

        Args:
            request: 待校验的原始只读请求 `ReadRequest`。

        Returns:
            若全部核心标识完全一致返回 `True`；否则返回 `False`。
        """
        return (
            self.request_id == request.request_id
            and self.case_id == request.case_id
            and self.device == request.device
            and self.operation == request.operation
            and (self.request is None or self.request == request)
        )


def observation_version_scope(observation: ObservationRecord) -> str | None:
    r"""从观测推导 Epoch 标签的版本作用域（$\sigma^{version}$）。

    Epoch 标签是**作用域局部的**：`config_epoch` / `state_epoch` 都指向某个设备
    （或某个 lab 快照）上的版本，不同作用域上的相同标签不可直接比较。这里以设备
    为命名空间，让跨设备联合判定能发现“两个标签其实不在同一个命名空间”。

    Args:
        observation: 待推导作用域的观测记录。

    Returns:
        `device:<device>`，设备名缺失或空白时返回 `None`（作用域未声明）。
    """
    device = (observation.device or "").strip()
    if not device:
        return None
    return f"device:{device}"


__all__ = ["ObservationRecord", "observation_version_scope"]
