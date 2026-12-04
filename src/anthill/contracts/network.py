from typing import Any, Literal

from pydantic import Field

from anthill.contracts.base import StrictModel

READ_CLI = "READ_CLI"
STATIC_REPLAY_CONFIGURATION = "static_replay_configuration"
BGP_PRE_POLICY_TABLE = "adj_rib_in_pre_policy"


def bgp_route_selection(table: str) -> Literal["selected", "any"]:
    """Map the route view to the selection semantics supported by its evidence."""
    return "any" if table == BGP_PRE_POLICY_TABLE else "selected"


class ReadScope(StrictModel):
    r"""只读查询的协议与表作用域。

    **形式化定义**

    设：

    - $\Sigma$ 为字符串空间；
    - $\bot$ 表示该维度未声明或未知。

    一个读取作用域是三元组

    \[
    \sigma=(v,\alpha,\theta)
    \in
    (\Sigma\cup\{\bot\})^{3},
    \]

    其中：

    - $v$ 是 VRF 标识；
    - $\alpha$ 是 AFI/SAFI；
    - $\theta$ 是表种类（如 Loc-RIB、Adj-RIB-In 等）。

    **关键语义：$\bot$ 不是通配符**

    \[
    \sigma(f)=\bot
    \;\not\Rightarrow\;
    \text{字段 }f\text{ 可以匹配任意值}.
    \]

    `None` 只表示当前请求没有声明该维度，不能解释为“所有 VRF”
    或“所有表”。若操作必须限定某个维度，Capability Registry 应拒绝
    缺少该维度的请求，而不是由 Gateway 猜测默认值。

    **当前实现边界**

    本类只校验字段类型。以下约束不在模型内：

    - VRF、AFI/SAFI、表种类的合法值域；
    - 作用域与设备平台、Operation Schema 的兼容性；
    - 否定式查询所需的 Coverage 与闭域条件。

    Attributes:
        vrf: VRF 标识 $v$；`None` 表示未指定/未知。
        afi_safi: AFI/SAFI $\alpha$；`None` 表示未指定/未知。
        table: 表种类 $\theta$；`None` 表示未指定/未知。
    """

    vrf: str | None = None
    afi_safi: str | None = None
    table: str | None = None


class ReadRequest(StrictModel):
    r"""一次只读网络查询的请求描述。

    **形式化定义**

    设：

    - $\Sigma$ 为字符串空间，$\Sigma^{+}$ 为非空字符串集合；
    - $\mathcal I_R\subseteq\Sigma^{+}$ 为请求标识符空间；
    - $\mathcal I_C\subseteq\Sigma^{+}$ 为 Case 标识符空间；
    - $\mathcal D\subseteq\Sigma^{+}$ 为设备标识符空间；
    - $\mathcal O\subseteq\Sigma^{+}$ 为已注册操作标识符空间；
    - $\mathcal S$ 为 `ReadScope` 空间；
    - $\mathcal P$ 为操作参数空间。

    一个请求是六元组

    \[
    q=(\mathrm{rid},\mathrm{cid},d,o,\sigma,a)
    \in
    \mathcal I_R
    \times\mathcal I_C
    \times\mathcal D
    \times\mathcal O
    \times\mathcal S
    \times\mathcal P,
    \]

    其中：

    - $\mathrm{rid}$ 是请求身份，可用于幂等、审计与结果关联；
    - $\mathrm{cid}$ 是请求所属 Case；
    - $d$ 是目标设备；
    - $o$ 是已注册的只读能力标识；
    - $\sigma$ 是 VRF、AFI/SAFI 与表作用域；
    - $a$ 是能力 Schema 定义的操作参数。

    设计文档把 Query 抽象为

    \[
    q=(\mathrm{target},\mathrm{operation},\mathrm{scope},\mathrm{params}).
    \]

    本类在该抽象上增加 `request_id` 与 `case_id`，用于把一次请求绑定到
    具体 Case 并支持幂等与审计；`target` 对应 `device`，`params` 对应
    `args`。注意这里的 `params` 是操作参数，不是 VRF/表作用域；后者由
    `scope` 承载。

    **不变量与语义**

    1. **身份非空**：

        \[
        \mathrm{rid},\mathrm{cid},d,o\in\Sigma^{+}.
        \]

    2. **设备是查询目标，不是授权结论**：`device` 只说明“想读哪台设备”。
        `TaskContract.readable_devices`、`denied_read_devices` 与
        `ReadPermissionPolicy` 才决定该请求是否被允许。

    3. **操作是能力标识，不是原始命令**：`operation` 应引用 Capability Registry
        中的注册能力，例如 `READ_BGP_PEER_STATUS`，而不是任意 CLI 字符串。
        操作是否只读、需要哪些参数，由 Registry 的 Operation Schema 决定。

    4. **参数由 Schema 解释**：`args` 的具体键和值域不在本类中硬编码；
        本类只要求键为字符串，值可以是 Operation Schema 定义的标量或
        结构化数据。Gateway 必须先按 Operation Schema 校验参数，不能把
        缺参或错误参数当作正常网络状态。

    5. **作用域未声明不等于全范围**：`ReadScope` 中的 `None` 不是通配符。
        若操作要求特定 VRF、AFI/SAFI 或表，缺失时应拒绝请求。

    6. **请求不是观测**：本对象只表达读取意图，不证明查询已执行、
        已成功、已获得完整覆盖，也不产生任何 Claim 真值。

    **特别不能混同的事**

    - `request_id` 不是 `finding_id`、`evidence_id` 或 `observation_id`。
    - `case_id` 不是设备标识，也不是 Claim 身份。
    - 请求合法不等于执行成功；执行状态属于 Gateway/Observation 层。
    - 请求合法不等于结果覆盖完整；Coverage 由 L2 证据处理组件声明。
    - `args` 不是自由文本推理上下文，不能承载未规范化的对象身份或猜测值。

    **当前实现边界**

    本类只校验四个标识字段非空、字段类型与默认容器。以下内容必须由
    Host、ReadPermissionPolicy、Capability Registry 与 Gateway 保证：

    - `case_id` 是否指向真实存在的 Case；
    - `device` 是否可读、是否被任务策略拒绝；
    - `operation` 是否已注册、是否真的只读；
    - `args` 是否符合 Operation Schema；
    - `scope` 是否与操作和目标平台兼容；
    - 请求的幂等键是否已被使用；
    - 预算是否足够；
    - 查询执行状态、超时、权限错误与输出截断。

    **谱系（P2-2）与请求端角色区分（P4：提议者/发起者/执行者/任务）**

    `initiator` 只承载**请求者的自我声明**，**不是可信来源**：L4 智能体可以在请求里
    填任意字符串，也可能完全不填。真正被归档进 `ObservationRecord` / `EvidenceRecord`
    的、受信任的 `initiator` 由**可信网关在其构造点绑定**（`GatekeepingReadGateway` 的
    构造参数，来源于 Host/Runtime，而非 Agent 自述）。网关在产生观测记录时会**覆盖**
    请求里的任何 `initiator` 值，因而本字段不能用于审计或权限判定，只能作为“规划器
    建议的身份提示”参与排查。

    请求端进一步区分三个**独立**的角色维度（P4 Provenance 粒度）：

    - `proposer`（提议者）：**谁规划/要求了这次读取**，是规划层（L4 启发器）的
      自我声明身份提示，例如 `planner:expectation`。它与 `initiator` 不同：后者是
      记录里由可信网关注入的**发起者**（Host/Runtime 身份）；`proposer` 只挂在请求
      上作为排查线索，**不会被网关搬进观测记录**（观测记录只保留可信的身份）。
    - `initiator`（发起者，请求端为自述提示）：见上；记录里真正的 `initiator` 由
      可信网关覆盖请求值后绑定。
    - `task_ref`（任务引用）：这次读取服务哪个**受理任务**（`assignment_ref` /
      Goal 身份）。生产链路里由**验证宿主**在签发授权读取时标注
      （`VerificationHost.next_authorized_read`），使观测可按任务粒度溯源；网关会把
      它作为**显式标注的任务维度**转发进记录（结构性元数据，不是身份声明）。

    Attributes:
        request_id: 请求身份 $\mathrm{rid}$，必须非空；用于幂等与审计。
        case_id: 所属 Case 身份 $\mathrm{cid}$，必须非空。
        device: 目标设备 $d$，必须非空；不是授权结论。
        operation: 已注册只读能力标识 $o$，必须非空；不是原始 CLI 命令。
        scope: 查询作用域 $\sigma$；未声明字段不是通配符。
        args: 操作参数 $a$（设计文档中的 `params`）；键和值域由 Capability
            Registry 的 Schema 决定。
        initiator: 请求方自述的发起者身份提示；**不可信、可被网关覆盖**，
            `None` 表示未声明（未知）。真正落档的 `initiator` 由可信网关绑定。
        proposer: 规划方自述的**提议者**身份提示；**不可信、不落档**，
            `None` 表示未声明。用于区分“谁要求读”与“谁发起了读”。
        task_ref: 本次读取服务的验证任务或 Scoping 委派引用；
            生产链路由验证宿主在授权点标注；网关作为任务维度转发进记录
            （结构性溯源元数据，不是身份声明、不是授权依据）。
    """

    request_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    device: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    scope: ReadScope = Field(default_factory=ReadScope)
    args: dict[str, Any] = Field(default_factory=dict)
    initiator: str | None = Field(default=None, min_length=1)
    proposer: str | None = Field(default=None, min_length=1)
    task_ref: str | None = Field(default=None, min_length=1)
