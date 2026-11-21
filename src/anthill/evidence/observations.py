from pydantic import AwareDatetime, Field

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.network import ReadRequest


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

    一条观测记录是十元组

    \[
    o = (\mathrm{oid}, \mathrm{rid}, \mathrm{cid}, d, o_{\mathrm{op}},
    s_{\mathrm{stat}}, \tau_{\mathrm{col}}, p, \epsilon, q)
    \in \mathcal I_O \times \mathcal I_R \times \mathcal I_C \times \mathcal D
    \times \mathcal O \times \mathcal S_{\mathrm{obs}} \times \mathcal T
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
       `payload` 保留未经裁切或推导的原始回显（或适配器规范化的基础响应字典）。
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

    Attributes:
        observation_id: 观测记录全局唯一标识 $\mathrm{oid}$，必须非空。
        request_id: 发起查询的请求标识 $\mathrm{rid}$，必须非空。
        case_id: 所属 Case 标识 $\mathrm{cid}$，必须非空。
        device: 查询设备 $d$，必须非空。
        operation: 注册的能力操作标识 $o_{\mathrm{op}}$，必须非空。
        status: 工具采集状态 $s_{\mathrm{stat}}$（`ObservationStatus`）。
        collected_at: 采集时间戳 $\tau_{\mathrm{col}}$。
        payload: 原始响应回显载荷字典 $p$。
        error_code: 异常或拦截错误码 $\epsilon$，成功时为 `None`。
        request: 触发本次观测的原始只读请求快照 $q$。
    """

    observation_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    device: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    status: ObservationStatus
    collected_at: AwareDatetime
    payload: dict = Field(default_factory=dict)
    error_code: str | None = None
    request: ReadRequest | None = None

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


class InMemoryObservationStore:
    r"""不可变、只增的内存观测记录存储库（L2 Observation Store）。

    保存所有通过 Gateway 执行的网络查询结果快照（包括成功、超时、拦截与异常失败记录），
    为后续证据提取器（`ObservationInterpreter`）与全局审计提供唯一的物理数据源。

    **不变量与关键语义**

    1. **只增追加与单调性（Append-Only）**：
       观测记录一旦写入，绝不允许修改或删除。多次尝试追加相同内容视为幂等操作；
       若尝试使用相同 `observation_id` 写入不同内容，视为严重契约冲突并抛出 `ContractViolation`。
    2. **深拷贝快照隔离**：
       写入与读取均执行深拷贝（`model_copy(deep=True)`），防止外部组件就地篡改载荷。
    """

    def __init__(self) -> None:
        self._records: dict[str, ObservationRecord] = {}

    def append_once(self, record: ObservationRecord) -> None:
        r"""幂等地将一条观测记录写入存储库。

        Args:
            record: 待存储的观测记录实例。

        Raises:
            ContractViolation: 当存在同名 `observation_id` 但记录内容不一致时。
        """
        snapshot = record.model_copy(deep=True)
        previous = self._records.setdefault(record.observation_id, snapshot)
        if previous != snapshot:
            raise ContractViolation(f"conflicting observation ID: {record.observation_id}")

    def get(self, observation_id: str) -> ObservationRecord | None:
        r"""根据观测标识获取观测记录深拷贝副本。

        Args:
            observation_id: 观测唯一标识。

        Returns:
            匹配的 `ObservationRecord` 副本；若不存在则返回 `None`。
        """
        record = self._records.get(observation_id)
        return record.model_copy(deep=True) if record is not None else None

    def all_for_case(self, case_id: str) -> tuple[ObservationRecord, ...]:
        """Return all recorded outcomes for a Case in insertion order."""
        return tuple(
            record.model_copy(deep=True)
            for record in self._records.values()
            if record.case_id == case_id
        )
