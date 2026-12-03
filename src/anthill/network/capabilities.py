r"""只读网络能力契约与能力注册表（L2 Gateway Capability Registry）。

本模块回答的是“系统当前有哪些受支持的只读网络读操作”，而不是
“哪些命题可以被可靠检查”。后者属于 L3 的 Predicate Registry 与
Evidence Requirement Contract。两者的职责边界是：

- **Capability Registry**：声明操作的参数/作用域 Schema、解析器与语义模型版本，
  以及适配器承诺的结果语义（例如是否具备闭域负向证明能力）；
- **Predicate Registry / $\Gamma$**：声明某类命题需要哪些证据条件、正反证明
  条件是否可满足，以及当前缺口；
- **Gateway**：执行授权后的只读 I/O，并把执行结果记录为 `ObservationRecord`。

因此，注册了某个能力不等于该能力当前已被授权，也不等于查询已经执行或
结果覆盖完整。能力声明只是“可以怎样读”的契约，不是观测事实，更不是
Claim 的真值。
"""

import json
from collections.abc import Collection, Iterable, Mapping
from typing import Any, ClassVar, Literal, Protocol

from pydantic import (
    Field,
    IPvAnyAddress,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from anthill.contracts.addressing import RoutePrefix as RoutePrefix
from anthill.contracts.base import StrictModel
from anthill.contracts.discovery import DiscoveryIntent
from anthill.contracts.enums import (
    BgpPeerState,
    ConfigSection,
    CoverageCompleteness,
    EvidenceOrigin,
    EvidenceReadStatus,
    NegativeProofStatus,
    PrefixQuerySemantics,
)
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence import ConfigPath, Coverage
from anthill.contracts.network import ReadRequest, ReadScope, bgp_route_selection
from anthill.evidence.coverage import can_prove_absence
from anthill.knowledge import validate_protocol_vocabulary
from anthill.network.config_slicer import slice_running_config
from anthill.network.frr import (
    _PER_PEER_SEMANTICS,
    CONFIG_PARSER_VERSION,
    CONFIG_SEMANTIC_MODEL_VERSION,
    IP_ROUTE_PARSER_VERSION,
    IP_ROUTE_SEMANTIC_MODEL_VERSION,
    LLDP_PARSER_VERSION,
    LLDP_SEMANTIC_MODEL_VERSION,
    PARSER_VERSION,
    PEER_SEMANTIC_MODEL_VERSION,
    PEER_SESSION_SEMANTIC_MODEL_VERSION,
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    READ_IP_ROUTE,
    READ_LLDP_NEIGHBORS,
    READ_VRRP_STATUS,
    SEMANTIC_MODEL_VERSION,
    VRRP_PARSER_VERSION,
    VRRP_SEMANTIC_MODEL_VERSION,
    config_body_digest,
)

#: 能力声明里属于“功能域”而不是网络协议域的取值。
#: 协议域词汇表由 `anthill.knowledge` 的协议知识模型持有（可校验、可版本化）；
#: `config` / `qos` 这类设备功能面不是 L1 协议知识收录的对象，单独放行，避免把
#: “协议知识没收录”误判成“能力拼错了协议名”。
_NON_PROTOCOL_CAPABILITY_DOMAINS = frozenset({"config", "qos"})

# `READ_BGP_ROUTE` / `READ_IP_ROUTE` 归一化操作码统一由 `anthill.network.frr`
# 定义并在此导入（避免同整数值在两处漂移）；其余操作码仍由本模块声明。
READ_BGP_PEER_STATUS = "READ_BGP_PEER_STATUS"
READ_BGP_PEER = "READ_BGP_PEER"


class CapabilityEvidenceDraft(StrictModel):
    r"""能力解释结果中可提升为 `EvidenceRecord` 的结构化事实草稿。

    能力负责回答“这次观测的内容意味着什么”，但不应直接生成
    `EvidenceRecord`：证据身份、来源观测、Case、采集时间与解析器版本仍由
    L2 解释器统一绑定，避免能力重复或绕过审计字段。

    Attributes:
        subject_key: 该事实所描述的主体域键，必须与 Claim/覆盖率域可对齐。
        fact: 能力规范化后的结构化事实；键和值域由能力契约定义。
        coverage: 该事实对应的 Coverage 声明。
        config_epoch: 观测时的配置版本标签；`None` 表示未知。
        state_epoch: 观测时的运行状态版本标签；`None` 表示未知。
        origin: 事实来源（运行状态、显式配置等）。
        source_span: Step 2 配置证据的来源片段定位；非配置证据与历史记录为
            `None`，此时证据身份回退到历史公式 `ev:{obs}:{kind}`。
        source_config_digest: 配置内容的规范化正文摘要（`sha256:<64hex>`）；
            `None` 表示不是配置片段，不是通配。
    """

    subject_key: str = Field(min_length=1)
    fact: dict[str, Any] = Field(default_factory=dict)
    coverage: Coverage
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)
    origin: EvidenceOrigin
    source_span: ConfigPath | None = None
    source_config_digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$"
    )


class CapabilityReadResult(StrictModel):
    r"""能力对一次成功观测载荷的完整解释结果。

    与 `EvidenceReadStatus` 对齐：即使载荷解析成功，也可能因为覆盖不完整或
    无法建立闭域缺失证明而返回 `INCOMPLETE`。此时 `evidence` 可以为空，
    但 `coverage` 仍应尽量保留，供上层决定是否继续取证。

    Step 2 / 2-c：一次配置观测通过语义切片可以派生出**多条**事实草稿
    （BGP 邻居、邻居↔策略绑定、route-map 条目、prefix-list），它们共享同一次
    观测与同一配置摘要，但各自携带精确的 `source_span`。`evidence` 因此是
    **有序元组**；解释器为每条草稿绑定独立、稳定的 `evidence_id`。

    Attributes:
        status: 面向本次目标读取的取证状态。
        coverage: 本次观测的覆盖声明；解析失败或未产生覆盖时可为 `None`。
        evidence: 可提升为 `EvidenceRecord` 的事实草稿元组；无法形成确定事实时为空。
    """

    status: EvidenceReadStatus
    coverage: Coverage | None = None
    evidence: tuple[CapabilityEvidenceDraft, ...] = ()


class FactSummary(StrictModel):
    r"""能力对自己规范化事实的**展示摘要**（ContextPack 用）。

    这是纯展示层的投影，不参与判定：不改 Coverage、不改真值、不重新解释原始 CLI。
    它存在的理由是“哪种事实该怎么显示”本来就是能力的知识，
    不该让 Case 层按 `if kind == "BGP_ROUTE"` 分支去猜。

    **两类成员的可信度不同**

    - `fields` 是可以直接给人看的键值，已经被 `limit` 裁剪过；
    - `match_tokens` 是“这条事实与哪些对象相关”的完整标识集合，
      **不随 `limit` 裁剪**：条目被裁剪掉不代表这条证据与目标无关。

    Attributes:
        fields: 可以直接展示的键值，值必须是标量（`str` / `int` / `bool`）；
            `None` 会被丢弃——`None` 表示未知，不是“空值”。列表型字段已按
            `limit` 裁剪。
        omitted: 因条目上限或值不可展示而省略的条目数；必须能让读者知道
            “这里还有东西没显示”，不能悄悄丢。
        match_tokens: 该事实内部**可以用于相关性匹配**的额外标识
            （例如邻居摘要里的对端地址）。主体键之外的匹配依据由能力声明，
            避免 Case 层再按协议解析 `fact`。
    """

    fields: dict[str, JsonValue] = Field(default_factory=dict)
    omitted: int = Field(default=0, ge=0)
    match_tokens: tuple[str, ...] = ()


class ReadCapability(Protocol):
    r"""已注册只读能力的结构协议（$\mathcal C_t$ 中单个能力的最小公共面）。

    一个具体能力至少需要声明：

    \[
    c=(o,\mathcal A_o,\mathcal R_o,\operatorname{Validate}_o,
    \operatorname{Interpret}_o,\nu_p,\nu_m),
    \]

    其中：

    - $o\in\Sigma^{+}$ 是唯一操作标识；
    - $\mathcal A_o$ 是请求参数/作用域 Schema；
    - $\mathcal R_o$ 是结果载荷 Schema `response_model`；
    - $\operatorname{Validate}_o$ 校验请求；
    - $\operatorname{Interpret}_o$ 定义“结果如何变成证据事实”的查询语义；
    - $\nu_p$ 是解析器版本，$\nu_m$ 是语义模型版本。

    具体实现可以携带更多字段，但通用 Runtime 只依赖上述最小面。
    这样新增协议能力时，不需要修改 `ObservationInterpreter` 的分支。

    除形式化元组外，能力还必须能回答“自己的事实该怎么展示”（`summarize_fact`）：
    该接口只影响 ContextPack 的投影，不参与真值判定，但**同样是能力的责任**，
    不是 Case 层的知识。缺少它时 Case 层只能退化到“不猜字段”的安全摘要。

    **不变量**

    1. **操作标识非空且唯一**：$o\in\Sigma^{+}$，同一 `CapabilityRegistry`
       内不得出现重复操作标识。
    2. **校验不等于执行**：`validate_request` 只检查契约，不发起 I/O，
       不产生 `ObservationRecord` 或 `EvidenceRecord`。
    3. **结果 Schema 与查询语义由能力拥有**：`response_model` 声明结果形状，
       `interpret_payload` 负责把已校验载荷解释为事实草稿、Coverage 与
       取证状态；解释器不再硬编码协议分支。
    4. **失败必须显式**：参数缺失、类型不符、作用域不满足 Schema 或载荷
       无法解释时，必须抛出 `ContractViolation`，不能被静默解释为正常
       网络状态。
    5. **声明不等于事实**：能力存在只说明“支持这种读操作”，不证明本次
       查询成功、结果完整或覆盖满足闭域条件。
    """

    operation: ClassVar[str]
    # 该能力对应的唯一操作标识 $o \in \Sigma^{+}$；唯一性由 Registry 保证。

    response_model: ClassVar[type[StrictModel]]
    # 适配器成功回显规范化后的结果 Schema $\mathcal R_o$。

    evidence_kind: ClassVar[str]
    # 由该能力生成的证据种类后缀；用于构造稳定、可区分的 evidence_id。

    discovery_intents: ClassVar[frozenset[DiscoveryIntent]]
    # 该能力能提供的观测种类；空集合表示“不能用于发现”。
    # 必须显式声明：一项只能检验已知对象的能力（如按前缀查路由）不应被当成
    # 对象发现能力，缺省为空比默认“什么都能发现”安全。

    protocol_domains: ClassVar[frozenset[str]]
    # 该能力产出的证据描述哪个协议 / 功能域，取值与
    # `InvestigationScope.protocol_domains` 同一词汇表（小写，如 `bgp`、`vrrp`）。
    # 发现规划要求它与当前范围**已确立**的协议域相交，因此：
    # - 空集表示“没有声明”，不能证明与任何已确立协议域相关，会被排除；
    # - 声明了协议域的能力只在任务确实指向该协议时才会被调用，
    #   避免“某处不通”就默认去读 BGP 表这类替换问题。
    # 这不是权限，也不是能力可用性：注册与授权仍由 Registry 与策略回答。

    required_parameters: ClassVar[tuple[str, ...]]
    # 执行前必须补齐的操作参数名（不含设备与作用域）。
    # 规划层据此判断能否发出请求；缺参数时不得猜测取值。

    @property
    def parser_version(self) -> str:
        """返回该能力使用的解析器版本。"""
        ...

    @property
    def semantic_model_version(self) -> str | None:
        """The semantic model version reported by this capability."""
        ...

    def validate_request(self, request: ReadRequest) -> None:
        r"""校验给定请求的作用域与参数是否满足本能力的 Operation Schema。

        Args:
            request: 待校验的只读请求；其 `operation` 应与本能力的标识一致。

        Raises:
            ContractViolation: 当请求操作不匹配、参数缺失、类型不符或
                作用域超出本能力限定的范围时。
        """
        ...

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        r"""把一次成功观测的原始载荷解释为能力定义的事实草稿。

        本方法只做纯计算，不访问网络、不写 Ledger，也不决定最终 Claim 真值。
        实现必须显式区分“明确观察到事实”与“覆盖不足、无法证明缺失”：
        后者应返回 `INCOMPLETE`，不能伪造 `present=False` 的负向事实。

        Args:
            request: 原始只读请求，用于复核响应作用域是否越界。
            payload: 适配器返回的原始载荷字典。

        Returns:
            能力定义的结构化解释结果。

        Raises:
            ContractViolation: 当载荷不符合 `response_model`，或响应作用域、
                结果语义超出请求契约时。
        """
        ...

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        r"""把本能力产生的规范化事实摘要成可展示字段（**纯函数**）。

        ContextPack 通过能力注册表分派到本方法，因此“哪种事实显示哪些字段”
        由能力拥有，Case 层不再按协议分支拼装。新增协议只需要实现本方法，
        不需要修改 `case/context_pack.py`。

        实现约束：

        1. 只读 `fact` 的已规范化字段，不解析原始 CLI、不重新判定 Coverage/真值；
        2. 值必须是标量；未知（`None`）不展示，不补默认值；
        3. 列表型字段必须按 `limit` 裁剪，并把裁掉的条数写进 `omitted`；
        4. 不得把原始日志整块塞进 `fields`；
        5. `match_tokens` 必须完整，不因 `limit` 裁剪而丢失——它用于判断
           “这条证据与哪个对象相关”，不是展示内容。

        Args:
            fact: 本能力 `interpret_payload` 产出的规范化事实。
            limit: 列表型字段最多保留的条目数；`0` 表示只做匹配、不展示条目。
            relevant: 已做 `casefold` 归一化的相关性标识集合（例如当前 Pack 的
                对象线索）。能力可以据此把相关条目排在前面，但**不得**因此
                改变条数上限，也不得因匹配不到而丢弃条目。

        Returns:
            展示摘要；能力无法识别该事实形状时应返回空摘要，由调用方兜底。
        """
        ...


class CapabilityRegistry:
    r"""系统只读能力注册表（$\mathcal C_t$）。

    维护操作标识到能力对象的有限映射：

    \[
    \mathcal C_t=\{c_i\}_{i=1}^{n},
    \qquad
    \operatorname{op}(c_i)=o_i,
    \qquad
    o_i\neq o_j\ (i\neq j).
    \]

    **它回答的问题**

    - 某个 `operation` 是否受支持；
    - 该操作对应的请求参数/作用域 Schema 是什么。

    **它不回答的问题**

    - 当前 Case 是否有权读取目标设备：由 `ReadPermissionPolicy` 回答；
    - 当前预算是否允许执行：由预算账本回答；
    - 这次查询是否值得执行：由 Verification Subagent 与需求计划回答；
    - 查询是否成功、结果是否完整：由 Gateway、Observation 与 Coverage 回答。

    一个操作即使已注册，也只说明系统“具备这种读能力”，不说明它属于
    当前合法查询集合 $\mathcal Q_t$。$\mathcal Q_t$ 还需要叠加授权、任务约束、
    预算与目标范围。

    **不变量**

    1. **操作标识非空且唯一**：空标识或重复标识在构造时立即失败。
    2. **封闭能力集**：未注册的操作标识由 `get` 抛出
       `UnsupportedCapability`，不能临时猜测或回退到其他能力。
    3. **注册表不执行能力**：构造与查找均无 I/O，也不修改能力对象。
    """

    def __init__(self, capabilities: Iterable[ReadCapability]) -> None:
        self._operations: dict[str, ReadCapability] = {}
        for capability in capabilities:
            operation = capability.operation
            if not operation:
                raise ContractViolation("capability operation must be non-empty")
            if operation in self._operations:
                raise ContractViolation(f"duplicate operation: {operation}")
            self._validate_declared_protocol_domains(capability, operation)
            self._operations[operation] = capability

    @staticmethod
    def _validate_declared_protocol_domains(
        capability: ReadCapability, operation: str
    ) -> None:
        r"""能力声明的协议域必须属于协议知识词汇表（与 `InvestigationScope`
        ``protocol_domains`` 同一份来源），避免拼错协议名后静默失效。

        只校验**协议**域：`_NON_PROTOCOL_CAPABILITY_DOMAINS`（`config` 等设备功能面）
        不在协议知识模型里，单独放行。漏声明（空集）表示“没有可见的协议证据面”，
        也是一种合法状态。
        """
        declared = getattr(capability, "protocol_domains", None)
        if not declared:
            return
        unknown = validate_protocol_vocabulary(
            declared - _NON_PROTOCOL_CAPABILITY_DOMAINS
        )
        if unknown:
            raise ContractViolation(
                f"capability {operation} declares unregistered protocol domain(s): "
                + ", ".join(unknown)
            )

    @property
    def operations(self) -> frozenset[str]:
        r"""所有已注册操作标识的只读快照。

        该集合表示“能力存在”，不表示这些操作对当前 Case 均已授权，
        也不表示当前预算足以执行它们。
        """
        return frozenset(self._operations)

    def get(self, operation: str) -> ReadCapability:
        r"""按操作标识查找能力对象。

        Args:
            operation: 操作标识字符串 $o$。

        Returns:
            对应的 `ReadCapability` 实例。

        Raises:
            UnsupportedCapability: 当该操作未在注册表中时；调用方不得把
                该异常解释为“查询结果为空”或“对象不存在”。
        """
        try:
            return self._operations[operation]
        except KeyError:
            raise UnsupportedCapability(operation) from None


class BgpRouteArgs(StrictModel):
    r"""`READ_BGP_ROUTE` 操作的操作参数（`ReadRequest.args` 的类型化 Schema）。

    当前操作接受一个精确 CIDR 前缀、一个查询语义与一个**可选 Peer 选择子**：

    \[
    a=(\mathrm{prefix},\mathrm{semantics},\pi),
    \qquad
    \mathrm{prefix}\in\mathcal P_{\mathrm{CIDR}},
    \qquad
    \mathrm{semantics}\in\mathcal S_{\mathrm{query}},
    \qquad
    \pi\in\mathcal A_{\mathrm{ip}}\cup\{\bot\}.
    \]

    **参数不是作用域**

    - `prefix` 是被查询的目标路由条件，属于操作参数 `args`；
    - VRF、AFI/SAFI 与表种类属于 `ReadScope`，由 `BgpRouteScope` 与
      参数合并后统一校验；
    - `peer` 是**逐 Peer 视图**（`adj_rib_out` / `adj_rib_in_pre_policy` /
      `adj_rib_in_post_policy`）的选择子：它回答"哪个邻居方向"。`loc_rib`
      **禁止**携带 `peer`（Loc-RIB 是最优路径选择结果，不属于任何邻居）。

    **不变量**

    **（沿用原文档 1-4 条：显式 CIDR / 语义显式 / 封闭参数 / 参数合法≠覆盖完整）**

    5. **`peer` 的正交性由视图决定**：`BgpRouteScope` 校验"视图 ↔ Peer"条件，
       单个 `BgpRouteArgs` 不自己规定——同一参数在 Loc-RIB 上是越界、在
       逐 Peer 视图上是必需，建模成"可选字段 + 视图校验"而不是两套参数类。

    Attributes:
        prefix: 待查询的目标网络前缀（如 `192.0.2.0/24`、宿主 `10.0.0.1/32`）。
        semantics: 本次查询的前缀查询语义，缺省 `EXACT_PREFIX`。
        peer: 逐 Peer 视图的邻居地址；`loc_rib` 下必须缺省。
    """

    prefix: RoutePrefix
    semantics: PrefixQuerySemantics = PrefixQuerySemantics.EXACT_PREFIX
    peer: IPvAnyAddress | None = None


class BgpRouteScope(BgpRouteArgs):
    r"""BGP 路由查询规范化后的完整多维确定性作用域。

    `loc_rib`（无 Peer）形式化表达为六元组：

    \[
    \sigma_{\mathrm{bgp}} = (d, v, \alpha, \theta, \mathrm{prefix}, s)
    \in
    \Sigma^{+}\times\Sigma^{+}\times\{\mathrm{ipv4},\mathrm{ipv6}\}
    \times\{\mathrm{loc\_rib}\}\times\mathcal P_{\mathrm{CIDR}}
    \times\mathcal S_{\mathrm{query}},
    \]

    逐 Peer 视图再叠加 Peer 维度，成为七元组：

    \[
    \sigma_{\mathrm{bgp}} = (d, v, \alpha, \theta, \pi, \mathrm{prefix}, s).
    \]

    其中：
    - $d$ 为目标设备；
    - $v$ 为 VRF 标识；
    - $\alpha$ 为地址族（`ipv4` 或 `ipv6`）；
    - $\theta$ 为表类型（`loc_rib` / `adj_rib_out` / `adj_rib_in_pre_policy` /
      `adj_rib_in_post_policy`）；
    - $\pi$ 为 Peer 选择子（仅逐 Peer 视图存在）；
    - $\mathrm{prefix}$ 为严格对齐地址族的网络前缀；
    - $s$ 为前缀查询语义（决定"看到什么"与"没看到意味着什么"）。

    **作用域语义**

    1. **维度共同确定查询范围**：缺少设备、VRF、AFI/SAFI 或表种类
       都不是"查所有"，而是无法构成一个合法的 `READ_BGP_ROUTE` 请求。
    2. **`None` 不是通配符**：`ReadScope` 中未声明的维度会在本模型校验时
       失败，而不是被 Gateway 猜测为默认 VRF 或默认表。
    3. **地址族严格匹配**：$\mathrm{prefix}$ 的 IP 版本必须与 $\alpha$
       一致；IPv4 前缀不能配 `ipv6`，反之亦然。
    4. **视图 ↔ Peer 条件必填**：`loc_rib` 下 `peer` 必须为 `None`（本机最优路径
       不隶属于邻居）；三种逐 Peer 视图下 `peer` 必须给出。这与
       `BgpRouteIdentity` 的身份约束完全一致，确保 Claim / 证据 / 请求三段域对齐。
    5. **本能力观察四种视图**（Pilot-B）：`RouteView`（身份侧）的四种视图现在都能
       读。逐 Peer 视图只接受 `EXACT_PREFIX` 语义（读该邻居完整集合做成员判定）。
    6. **域标识不是真值**：`domain` 只用于对齐 Claim/证据的覆盖作用域，
       不证明该作用域内一定存在或不存在路由。

    Attributes:
        device: 目标设备标识 $d$，必须非空。
        vrf: VRF 标识 $v$，必须非空。
        afi_safi: 地址族标识 $\alpha$，当前只允许 `ipv4` 或 `ipv6`。
        table: 表类型 $\theta$，四种 `RouteView` 之一。
        prefix: 精确 CIDR 前缀，必须与 `afi_safi` 的地址族一致。
        semantics: 前缀查询语义（继承自 `BgpRouteArgs`），缺省 `EXACT_PREFIX`。
        peer: Peer 选择子 $\pi$；仅逐 Peer 视图可携带（且必需）。
    """

    device: str = Field(min_length=1)
    vrf: str = Field(min_length=1)
    afi_safi: Literal["ipv4", "ipv6"]
    table: Literal[
        "loc_rib",
        "adj_rib_out",
        "adj_rib_in_pre_policy",
        "adj_rib_in_post_policy",
    ]

    @model_validator(mode="after")
    def validate_address_family(self) -> "BgpRouteScope":
        r"""校验前缀地址族、视图 ↔ Peer 条件必填、逐 Peer 语义白名单。

        Raises:
            ValueError: 当前缀版本与 `afi_safi` 不匹配、`loc_rib` 携带 peer、
                逐 Peer 视图缺 peer、或逐 Peer 视图使用非 `EXACT_PREFIX` 语义时；
                由 Pydantic 转换为 `ValidationError`，再由能力层转为 `ContractViolation`。
        """
        if self.afi_safi != f"ipv{self.prefix.version}":
            raise ValueError("prefix address family does not match afi_safi")
        if self.table == "loc_rib":
            if self.peer is not None:
                raise ValueError(
                    "loc_rib is the best-path selection result, not a per-peer view; "
                    "the peer selector is not allowed"
                )
        else:
            if self.peer is None:
                raise ValueError(
                    f"{self.table} is a per-peer view; the peer selector is required"
                )
            if self.semantics not in _PER_PEER_SEMANTICS:
                raise ValueError(
                    f"{self.table} reads the peer's full collection; supported "
                    "per-peer semantics: "
                    + ", ".join(sorted(s.value for s in _PER_PEER_SEMANTICS))
                )
        return self

    @property
    def domain(self) -> str:
        r"""生成无歧义、规范化的证据覆盖域（Coverage Domain）唯一字符串。

        格式为标准紧凑 JSON 数组字符串。`loc_rib`（无 Peer）保持历史 7 段：

        ```text
        ["BGP_ROUTE", device, vrf, afi_safi, table, prefix, semantics]
        ```

        逐 Peer 视图在 prefix 前插入 Peer 段（8 段）：

        ```text
        ["BGP_ROUTE", device, vrf, afi_safi, table, peer, prefix, semantics]
        ```

        查询语义是**判别维度**：`EXACT_PREFIX` 与 `COVERING_PREFIXES` 对
        同一前缀产生不同域标识，两者的空结果永远不能互相顶替；Peer 同样进域，
        "从 A 收到"与"从 B 收到"永远不会落在同一个覆盖域。

        Returns:
            规范化后的覆盖域字符串。

        Note:
            该字符串是作用域身份，不是"路由存在/不存在"的结论。
        """
        # 逐维编码并固定顺序，避免字符串拼接在设备/VRF 含分隔符时产生歧义。
        parts = [
            "BGP_ROUTE",
            self.device,
            self.vrf,
            self.afi_safi,
            self.table,
        ]
        if self.peer is not None:
            parts.append(str(self.peer))
        parts.append(str(self.prefix))
        parts.append(self.semantics.value)
        return json.dumps(parts, separators=(",", ":"))


class BgpRouteEntry(StrictModel):
    """A matching prefix with a best-path marker only where the view supplies one."""

    prefix: RoutePrefix
    selected: Literal[True] | None = True

    @field_validator("selected", mode="before")
    @classmethod
    def validate_selected_marker(cls, value: object) -> object:
        if value is not True and value is not None:
            raise ValueError("expected true or an unavailable selection marker")
        return value


class BgpRouteResponse(StrictModel):
    r"""`READ_BGP_ROUTE` 适配器成功回显的规范化结果载荷契约。

    该模型是能力结果 Schema 的一部分，从解释器中收回能力层，确保
    “结果形状 + 查询语义”由同一声明拥有。

    **不变量**

    1. 实际采集作用域必须与请求作用域完全一致；
    2. 入向前视图使用 `any` 表达集合成员，其他视图沿用 `selected`；
    3. 路由条目的选路标记必须匹配视图语义；
    4. `completeness` 只描述本次覆盖，不自动等于闭域负向证明能力；
    5. Epoch 允许未知，但未知不能解释为与任意版本兼容。

    Attributes:
        scope: 适配器实际采集的 BGP 路由多维作用域。
        selection: 结果对应的视图选路语义。
        routes: 采集到的路由条目列表。
        completeness: 覆盖完整度（`COMPLETE`、`PARTIAL`、`UNKNOWN`）。
        config_epoch: 设备当前的配置 Epoch 标识。
        state_epoch: 设备当前的运行状态 Epoch 标识。
    """

    scope: BgpRouteScope
    selection: Literal["selected", "any"] = "selected"
    routes: list[BgpRouteEntry]
    completeness: CoverageCompleteness = CoverageCompleteness.UNKNOWN
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)


def _route_matches_semantics(
    scope: BgpRouteScope, route_prefix: RoutePrefix
) -> bool:
    r"""判断单条路由前缀是否满足请求所声明查询语义的相对位置关系。

    Bounds-check 用：解析层已经按语义过滤，这里只防止适配器把“越界”的
    前缀塞进结果载荷（如 `EXACT_PREFIX` 响应里出现一条覆盖前缀）。

    Args:
        scope: 规范化后的请求作用域（含目标前缀与查询语义）。
        route_prefix: 结果载荷中的单条路由前缀。

    Returns:
        该前缀是否落在当前语义允许的相对位置集合内。
    """
    target = scope.prefix
    semantics = scope.semantics
    if semantics is PrefixQuerySemantics.EXACT_PREFIX:
        return route_prefix == target
    if semantics is PrefixQuerySemantics.MORE_SPECIFIC_PREFIXES:
        return route_prefix.subnet_of(target) and route_prefix != target
    if semantics in (
        PrefixQuerySemantics.COVERING_PREFIXES,
        PrefixQuerySemantics.LONGEST_PREFIX_MATCH,
    ):
        # 覆盖语义：目标 ⊆ 路由；目标自身（如 /32 被 /32 覆盖）亦合法。
        return target.subnet_of(route_prefix)
    if semantics is PrefixQuerySemantics.FULL_TABLE:
        return True
    return False


class BgpRouteCapability(StrictModel):
    r"""BGP Loc-RIB 精确前缀只读查询能力（`READ_BGP_ROUTE`）。

    该能力声明：

    \[
    c_{\mathrm{bgp}}=(o,\mathcal A_o,\mathcal S_o,\mathcal R_o,\nu_p,\nu_m,n),
    \]

    其中：

    - $o$ 为 `READ_BGP_ROUTE` 操作标识；
    - $\mathcal A_o$ 为 `BgpRouteArgs` 参数 Schema；
    - $\mathcal S_o$ 为 `BgpRouteScope` 作用域 Schema；
    - $\mathcal R_o$ 为 `BgpRouteResponse` 结果 Schema；
    - $\nu_p$ 为适配器回显解析器版本 `parser_version`；
    - $\nu_m$ 为网络语义模型版本 `semantic_model_version`；
    - $n$ 为适配器声明的负向证明能力 `negative_proof`。

    **不变量与关键语义**

    1. **操作标识是能力声明，不是实例数据**：`operation` 是 `ClassVar`，
       同一能力类型始终对应同一操作标识。
    2. **版本必须显式**：`parser_version` 与 `semantic_model_version` 均非空；
       不允许用“未知版本”静默复用证据或执行查询。
    3. **负向证明声明是必要条件，不是充分条件**：即使
       `negative_proof = CLOSED_WORLD`，要证明“不存在”仍必须同时满足
       实际 `Coverage.completeness = COMPLETE`、覆盖域与 Claim 域一致，
       以及查询语义可靠；能力字段本身不能替代运行时覆盖检查。
    4. **能力不执行查询**：本类只描述请求/结果 Schema 与适配器承诺；
       `interpret_payload` 只产生事实草稿，不写 Ledger，也不生成
       `ObservationRecord` 或 `EvidenceRecord`。
    5. 入向前视图的成员关系使用 `any`，不表达优选、策略执行或安装状态。
       其他视图沿用原有的 `selected` 契约。

    **特别不能混同的事**

    - `negative_proof` 不是 `Coverage.completeness`：前者是适配器的闭域
      语义声明，后者是本次观测实际覆盖了多少。
    - `semantic_model_version` 不是 `parser_version`：前者约束语义解释，
      后者约束回显解析。
    - `operation` 是抽象操作标识，不是原始 CLI 命令。
    - 能力声明不是查询结果；注册本能力不代表任何路由已被观察到。

    Attributes:
        parser_version: 该能力绑定的适配器回显解析器版本 $\nu_p$，必须非空。
        semantic_model_version: 该能力关联的网络语义模型版本 $\nu_m$，必须非空。
        negative_proof: 适配器声明的否定证明状态 $n$，取 `CLOSED_WORLD`、
            `OPEN_WORLD` 或 `UNKNOWN`；默认 `UNKNOWN` 是保守选择。
    """

    operation: ClassVar[str] = READ_BGP_ROUTE
    response_model: ClassVar[type[StrictModel]] = BgpRouteResponse
    evidence_kind: ClassVar[str] = "bgp-route"
    # 证据描述 BGP Loc-RIB；发现规划据此只在任务指向 BGP 时才考虑本能力。
    protocol_domains: ClassVar[frozenset[str]] = frozenset({"bgp"})
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset()
    # 本能力不能用于发现：它必须知道精确前缀才能发出请求。
    # 因此“CE 上有哪些 BGP 邻居”不能靠重复调用 READ_BGP_ROUTE 来回答，
    # 也不能解释为“没有邻居”——那需要另一项枚举能力（P3-B）。
    required_parameters: ClassVar[tuple[str, ...]] = ("prefix", "semantics")
    # 当前能力声明的查询语义集合：宿主/网络/整表查询都能回答。若未来某能力
    # 只支持精确前缀（例如不支持整表读回），收窄此集合即可，需求层会据此把
    # “查询能力不足”的 Claim 归为 UNKNOWN，而不是错误地给出缺席结论。
    supported_semantics: ClassVar[frozenset[PrefixQuerySemantics]] = frozenset(
        PrefixQuerySemantics
    )
    parser_version: str = Field(min_length=1)
    semantic_model_version: str = Field(min_length=1)
    # UNKNOWN 是保守默认值：未声明闭域能力时，空结果不能解释为“不存在”。
    negative_proof: NegativeProofStatus = NegativeProofStatus.UNKNOWN

    def requested_scope(self, request: ReadRequest) -> BgpRouteScope:
        r"""从原始读取请求中提取并校验规范化的 `BgpRouteScope`。

        本方法把两类信息合并为一个完整作用域：

        \[
        (\mathrm{args},\mathrm{scope})
        \longmapsto
        (d,v,\alpha,\theta,\mathrm{prefix},s),
        \]

        其中设备、VRF、AFI/SAFI 与表来自 `request.scope`，精确前缀与查询
        语义来自 `request.args`。任一必需维度缺失或类型不符都会失败，而不是被
        补成默认值或通配范围。

        Args:
            request: 发起的网络只读请求。

        Returns:
            校验通过的 `BgpRouteScope` 规范化作用域。

        Raises:
            ContractViolation: 请求操作与本能力不一致，或参数/作用域无法
                满足 `READ_BGP_ROUTE` 的 Operation Schema。
        """
        if request.operation != self.operation:
            raise ContractViolation(
                f"{self.operation} cannot validate request for {request.operation}"
            )
        try:
            args = BgpRouteArgs.model_validate(request.args)
            table = request.scope.table
            return BgpRouteScope.model_validate(
                {
                    "prefix": str(args.prefix),
                    "semantics": args.semantics,
                    "peer": str(args.peer) if args.peer is not None else None,
                    "device": request.device,
                    "vrf": request.scope.vrf,
                    "afi_safi": request.scope.afi_safi,
                    # 仅接受规范名与连字符别名；其他拼写不做猜测。
                    "table": "loc_rib" if table == "loc-rib" else table,
                }
            )
        except ValidationError as exc:
            raise ContractViolation(f"invalid {self.operation} request parameters") from exc

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        r"""解释 `READ_BGP_ROUTE` 回显并生成 BGP 路由事实草稿。

        **查询语义**

        1. 先校验请求作用域，再用 `BgpRouteResponse` 校验结果 Schema；
        2. 结果作用域必须与请求作用域完全一致，且每条条目的前缀必须满足
           请求所声明查询语义的相对关系（精确相等 / 覆盖 / 更具体 / 整表）；
        3. 结果的选路语义与路径标记必须符合当前视图；
        4. 有路由 = 正向存在见证；无路由只有在
           `can_prove_absence(coverage, scope.domain)` 成立时才形成负向事实；
        5. 覆盖不完整时，即使工具执行成功，也返回 `INCOMPLETE`，不伪造缺失；
        6. 语义进入 `scope.domain` 与事实的 `Coverage`：不同语义的空结果
           落在不同域，永远不能互相顶替。

        Args:
            request: 原始 `READ_BGP_ROUTE` 请求。
            payload: 适配器上报的规范化结果载荷。

        Returns:
            包含取证状态、Coverage 与可选事实草稿的能力结果。

        Raises:
            ContractViolation: 请求作用域非法、载荷不符合结果 Schema、
                响应越界或选路语义与视图不符时。
        """
        scope = self.requested_scope(request)
        try:
            body = BgpRouteResponse.model_validate(payload)
        except ValidationError as exc:
            raise ContractViolation("invalid BGP route response or request") from exc
        selection = bgp_route_selection(scope.table)
        if body.selection != selection:
            raise ContractViolation(f"selection must be {selection} for {scope.table}")
        selected_marker = True if selection == "selected" else None
        if any(route.selected is not selected_marker for route in body.routes):
            raise ContractViolation(f"invalid path selection marker for {scope.table}")
        if body.scope != scope:
            raise ContractViolation("response outside the requested route scope")
        if any(not _route_matches_semantics(scope, route.prefix) for route in body.routes):
            raise ContractViolation(
                "response routes violate the requested prefix query semantics"
            )
        if (
            scope.semantics is PrefixQuerySemantics.LONGEST_PREFIX_MATCH
            and body.routes
            and len({route.prefix.prefixlen for route in body.routes}) != 1
        ):
            # 最长匹配语义只允许返回唯一的“最长（最具体）覆盖前缀”。
            raise ContractViolation("longest-prefix-match response is not a single longest route")

        coverage = Coverage(
            domain=body.scope.domain,
            completeness=body.completeness,
            negative_proof=self.negative_proof,
        )
        present = bool(body.routes)
        if not present and not can_prove_absence(coverage, scope.domain):
            # 空结果 + 覆盖不足/开域：只能说明“未完成取证”，不能形成不存在事实。
            return CapabilityReadResult(status=EvidenceReadStatus.INCOMPLETE, coverage=coverage)

        status = (
            EvidenceReadStatus.ACQUIRED
            if coverage.completeness is CoverageCompleteness.COMPLETE
            else EvidenceReadStatus.INCOMPLETE
        )
        return CapabilityReadResult(
            status=status,
            coverage=coverage,
            evidence=(CapabilityEvidenceDraft(
                subject_key=scope.domain,
                fact={
                    "prefix": str(scope.prefix), "present": present,
                    **({"selection": selection} if selection == "any" else {}),
                    **({"observed_prefixes": sorted({str(route.prefix) for route in body.routes})}
                       if present else {}),
                },
                coverage=coverage,
                config_epoch=body.config_epoch,
                state_epoch=body.state_epoch,
                origin=EvidenceOrigin.OBSERVED_STATE,
            ),
            ),
        )

    def validate_request(self, request: ReadRequest) -> None:
        r"""校验读取请求的 Operation Schema 合法性。

        这是 Gateway 在调用适配器前使用的统一入口；本方法只做契约校验，
        不执行查询、不访问设备、不产生观测。

        Args:
            request: 待校验的只读请求。

        Raises:
            ContractViolation: 请求操作不匹配，或参数/作用域不满足
                `READ_BGP_ROUTE` Schema 时。
        """
        scope = self.requested_scope(request)
        if scope.semantics not in self.supported_semantics:
            raise UnsupportedCapability(
                f"{self.operation} does not support query semantics {scope.semantics.value}"
            )

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        """Expose the query selector and the separately observed NLRIs."""
        kind = fact.get("kind")
        if kind == "bgp_loc_rib_prefix_projection":
            fields = {
                key: fact[key] for key in (
                    "kind", "device", "vrf", "afi_safi", "safi", "view", "requested_prefix",
                    "requested_semantics", "presence", "present",
                ) if key in fact
            }
            return FactSummary(
                fields=fields,
                match_tokens=tuple(value for key in ("device", "requested_prefix")
                                   if isinstance(value := fact.get(key), str)),
            )
        if kind == "bgp_peer_prefix_projection":
            selection, paths = fact.get("selection"), fact.get("paths")
            if isinstance(selection, dict) and isinstance(paths, list):
                return FactSummary(
                    fields={
                        "kind": kind, "selection": selection, "presence": fact.get("presence"),
                        "paths": paths[:limit], "path_count": len(paths),
                    },
                    omitted=max(0, len(paths) - limit),
                    match_tokens=tuple(value for key in ("device", "prefix", "peer")
                                       if isinstance(value := selection.get(key), str)),
                )
        fields: dict[str, JsonValue] = {}
        prefix = fact.get("prefix")
        if isinstance(prefix, str):
            fields["prefix"] = prefix
        present = fact.get("present")
        if isinstance(present, bool):
            fields["present"] = present
        if fact.get("selection") == "any":
            fields["selection"] = "any"
        observed = fact.get("observed_prefixes")
        if isinstance(observed, list) and all(isinstance(item, str) for item in observed):
            fields["observed_prefixes"] = observed[:limit]
            fields["observed_prefix_count"] = len(observed)
            return FactSummary(fields=fields, omitted=max(0, len(observed) - limit))
        return FactSummary(fields=fields)


class IpRouteArgs(StrictModel):
    r"""`READ_IP_ROUTE` 操作的操作参数（`ReadRequest.args` 的类型化 Schema）。

    接受一个精确 CIDR 前缀与一个查询语义；**没有 `peer`**——IP RIB/FIB 是
    本机最优路由与转发平面的结果，不隶属于任何邻居。

    Attributes:
        prefix: 待查询的目标网络前缀（如 `10.0.0.0/24`）。
        semantics: 查询语义，缺省 `EXACT_PREFIX`。
    """

    prefix: RoutePrefix
    semantics: PrefixQuerySemantics = PrefixQuerySemantics.EXACT_PREFIX


class IpRouteScope(IpRouteArgs):
    r"""`READ_IP_ROUTE` 规范化后的多维确定性作用域。

    ```text
    ["IP_ROUTE", device, vrf, afi_safi, table, prefix]
    ```

    - `table` 取值 `ip_rib`（zebra IP RIB，最优路由汇聚）或 `fib`
      （Linux 主路由表，转发平面）；
    - `vrf` 在 Pilot-B 只支持 `default`（zebra 默认 VRF / Linux main 表），
      其他 VRF 显式拒绝而不是猜默认；
    - 查询语义进入 `domain`：同上，`EXACT_PREFIX` 的"FIB 里没有这条前缀"
      与 `FULL_TABLE` 的空结果语义不同，永不互相顶替。
    """

    device: str = Field(min_length=1)
    vrf: str = Field(min_length=1)
    afi_safi: Literal["ipv4", "ipv6"]
    table: Literal["ip_rib", "fib"]

    @model_validator(mode="after")
    def validate_address_family(self) -> "IpRouteScope":
        r"""前缀地址族必须与 `afi_safi` 一致。"""
        if self.afi_safi != f"ipv{self.prefix.version}":
            raise ValueError("prefix address family does not match afi_safi")
        return self

    @property
    def domain(self) -> str:
        parts = [
            "IP_ROUTE",
            self.device,
            self.vrf,
            self.afi_safi,
            self.table,
            str(self.prefix),
            self.semantics.value,
        ]
        return json.dumps(parts, separators=(",", ":"))


class IpRouteEntry(StrictModel):
    r"""`READ_IP_ROUTE` 结果中的单条 IP 路由条目。

    `selected` 恒为 `True`：本能力只报告**已进入最终 RIB / FIB 表**的路由条目，
    与 `BgpRouteEntry` 的"只返回 selected"契约同构，但语义是"已安装/已存在"，
    不是"被 BGP 优选"。
    """

    prefix: RoutePrefix
    selected: Literal[True] = True

    @field_validator("selected", mode="before")
    @classmethod
    def require_selected_route(cls, value: object) -> object:
        if value is not True:
            raise ValueError("only installed/selected IP routes are supported")
        return value


class IpRouteResponse(StrictModel):
    r"""`READ_IP_ROUTE` 适配器成功回显的规范化结果载荷契约。"""

    scope: IpRouteScope
    selection: Literal["selected"] = "selected"
    routes: list[IpRouteEntry]
    completeness: CoverageCompleteness = CoverageCompleteness.UNKNOWN
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)


def _ip_route_matches_semantics(
    scope: IpRouteScope, route_prefix: RoutePrefix
) -> bool:
    r"""Bounds-check：单条 IP 路由前缀是否满足请求声明的查询语义关系。"""
    target = scope.prefix
    if scope.semantics is PrefixQuerySemantics.EXACT_PREFIX:
        return route_prefix == target
    if scope.semantics is PrefixQuerySemantics.FULL_TABLE:
        return True
    return False


class IpRouteCapability(StrictModel):
    r"""zebra IP RIB / Linux FIB 精确前缀只读查询能力（`READ_IP_ROUTE`）。

    该能力回答的是"某条前缀是否已进入**本机路由表 / 转发平面**"，与 BGP 各视图
    （Loc-RIB、Adj-RIB-*）完全解耦，用于证明故障是否出在"路由已选出但没落地"
    与"BGP 层面根本没收到/没受理"之间。

    **为什么 `negative_proof` 取 `CLOSED_WORLD`**

    对精确前缀查询，zebra ``show ip route <prefix> json`` 回显 ``{}`` 是**权威缺失**
    信号；``ip -j route show table main`` 是整表枚举，缺席前缀不在 `dst` 里同样是
    权威缺失。两者配 `COMPLETE` 覆盖即可证明"该前缀不在 RIB/FIB"。这与 Loc-RIB 的
    闭域约定一致，但**只在 `EXACT_PREFIX` 语义下成立**（`FULL_TABLE` 的空表不等于
    任何单条前缀的缺席）。

    **支持语义白名单**

    `supported_semantics = {EXACT_PREFIX, FULL_TABLE}`；`COVERING_PREFIXES` /
    `MORE_SPECIFIC_PREFIXES` / `LONGEST_PREFIX_MATCH` 需要 `show ip route <prefix>
    longer-prefixes` 等本能力未校验的行为，不纳入 Pilot-B——宿主可达性断言因此是
    **可表达但不可验证**（需求层给出明确的缺口，而不是退回一次退化查询）。
    """

    operation: ClassVar[str] = READ_IP_ROUTE
    selection: ClassVar[str] = "selected"
    response_model: ClassVar[type[StrictModel]] = IpRouteResponse
    evidence_kind: ClassVar[str] = "ip-route"
    # 证据描述 IP 路由表；路由取证（含 BGP）共用 bgp 协议域，使发现规划在指向
    # 路由问题时考虑本能力。
    protocol_domains: ClassVar[frozenset[str]] = frozenset({"bgp"})
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset()
    required_parameters: ClassVar[tuple[str, ...]] = ("prefix", "semantics")
    supported_semantics: ClassVar[frozenset[PrefixQuerySemantics]] = frozenset(
        {PrefixQuerySemantics.EXACT_PREFIX, PrefixQuerySemantics.FULL_TABLE}
    )
    parser_version: str = Field(min_length=1)
    semantic_model_version: str = Field(min_length=1)
    # 精确前缀查询空结果在 zebra / ip route 上权威，闭域负向证明成立（EXACT 语义下）。
    negative_proof: NegativeProofStatus = NegativeProofStatus.UNKNOWN

    def requested_scope(self, request: ReadRequest) -> IpRouteScope:
        r"""从原始读取请求提取并校验规范化的 `IpRouteScope`。"""
        if request.operation != self.operation:
            raise ContractViolation(
                f"{self.operation} cannot validate request for {request.operation}"
            )
        try:
            args = IpRouteArgs.model_validate(request.args)
            table = request.scope.table
            return IpRouteScope.model_validate(
                {
                    "prefix": str(args.prefix),
                    "semantics": args.semantics,
                    "device": request.device,
                    "vrf": request.scope.vrf,
                    "afi_safi": request.scope.afi_safi,
                    "table": "ip_rib" if table == "ip-rib" else table,
                }
            )
        except ValidationError as exc:
            raise ContractViolation(f"invalid {self.operation} request parameters") from exc

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        r"""解释 `READ_IP_ROUTE` 回显并生成 IP 路由事实草稿。"""
        scope = self.requested_scope(request)
        try:
            body = IpRouteResponse.model_validate(payload)
        except ValidationError as exc:
            raise ContractViolation("invalid IP route response or request") from exc
        if body.selection != self.selection:
            raise ContractViolation(
                f"invalid IP route response or request: selection must be {self.selection}"
            )
        if body.scope != scope:
            raise ContractViolation("response outside the requested IP route scope")
        if any(not _ip_route_matches_semantics(scope, route.prefix) for route in body.routes):
            raise ContractViolation(
                "response routes violate the requested IP route query semantics"
            )

        coverage = Coverage(
            domain=body.scope.domain,
            completeness=body.completeness,
            negative_proof=self.negative_proof,
        )
        # `present` 是“目标前缀在表里”，不是“表非空”：FULL_TABLE 整表枚举时，
        # `routes` 含有整张表的所有前缀，缺席目标前缀仍返回一张非空表。改为
        # 成员判定（EXACT 解析层已只剩 0/1 条，成员判定与之等价且更稳健）。
        observed = {str(route.prefix) for route in body.routes}
        present = str(scope.prefix) in observed
        if not present and not can_prove_absence(coverage, scope.domain):
            # 空结果 + 覆盖不足/开域：只能说明"未完成取证"，不能形成不存在事实。
            return CapabilityReadResult(status=EvidenceReadStatus.INCOMPLETE, coverage=coverage)

        status = (
            EvidenceReadStatus.ACQUIRED
            if coverage.completeness is CoverageCompleteness.COMPLETE
            else EvidenceReadStatus.INCOMPLETE
        )
        return CapabilityReadResult(
            status=status,
            coverage=coverage,
            evidence=(CapabilityEvidenceDraft(
                subject_key=scope.domain,
                fact={
                    "prefix": str(scope.prefix), "present": present,
                    **({"observed_prefixes": sorted(observed)} if present else {}),
                },
                coverage=coverage,
                config_epoch=body.config_epoch,
                state_epoch=body.state_epoch,
                origin=EvidenceOrigin.OBSERVED_STATE,
            ),
            ),
        )

    def validate_request(self, request: ReadRequest) -> None:
        scope = self.requested_scope(request)
        if scope.semantics not in self.supported_semantics:
            raise UnsupportedCapability(
                f"{self.operation} does not support query semantics {scope.semantics.value}"
            )

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        r"""投影查询选择子与本次观测到的前缀。"""
        fields: dict[str, JsonValue] = {}
        prefix = fact.get("prefix")
        if isinstance(prefix, str):
            fields["prefix"] = prefix
        present = fact.get("present")
        if isinstance(present, bool):
            fields["present"] = present
        observed = fact.get("observed_prefixes")
        if isinstance(observed, list) and all(isinstance(item, str) for item in observed):
            fields["observed_prefixes"] = observed[:limit]
            fields["observed_prefix_count"] = len(observed)
            return FactSummary(fields=fields, omitted=max(0, len(observed) - limit))
        return FactSummary(fields=fields)


class BgpPeerScope(StrictModel):
    r"""`READ_BGP_PEER_STATUS` 的规范化查询作用域。

    \[
    \sigma_{\mathrm{peer}}=(d,v,\alpha)\in
    \Sigma^{+}\times\Sigma^{+}\times\{\mathrm{ipv4},\mathrm{ipv6}\}.
    \]

    **为什么没有 `table`**

    邻居摘要枚举的是“这台设备在该 VRF / AFI-SAFI 下**配置了哪些邻居**及其会话状态”，
    它不按 RIB/Loc-RIB 这类表划分。把 `table` 当成必需维度会让一个不存在的问题维度
    出现在域标识里，从而把同一份邻居视图拆成多个互不相认的证据域。

    这与 `BgpRouteScope` 的差别不是实现细节：路由前缀视图必须声明表，邻居视图必须
    不声明表。两者都用 `ReadScope` 表达请求，但“可以省略哪些维度”不同。

    Attributes:
        device: 目标设备 $d$，必须非空。
        vrf: VRF 标识 $v$，必须非空。
        afi_safi: 地址族标识 $\alpha$，当前只允许 `ipv4` 或 `ipv6`。
    """

    device: str = Field(min_length=1)
    vrf: str = Field(min_length=1)
    afi_safi: Literal["ipv4", "ipv6"]

    @property
    def domain(self) -> str:
        r"""生成无歧义的证据覆盖域标识。

        格式为标准紧凑 JSON 数组字符串：

        ```text
        ["BGP_PEER", device, vrf, afi_safi]
        ```

        固定字段顺序与紧凑编码使同一作用域在不同组件中产生完全相同的域标识；
        该字符串是**作用域身份**，不是“有/没有邻居”的结论。
        """
        parts = ["BGP_PEER", self.device, self.vrf, self.afi_safi]
        return json.dumps(parts, separators=(",", ":"))


class BgpPeerEntry(StrictModel):
    r"""邻居摘要中的一条邻居记录。

    Attributes:
        peer: 邻居地址；必须是规范化 IP 地址（`192.0.2.2`，不带掩码）。
        remote_as: 对端 AS 号。
        state: 设备报告的会话状态；取值域见 `BgpPeerState`。
    """

    peer: IPvAnyAddress
    remote_as: int = Field(gt=0, lt=2**32)
    state: BgpPeerState


class BgpPeerResponse(StrictModel):
    r"""`READ_BGP_PEER_STATUS` 适配器成功回显的规范化结果载荷契约。

    **不变量**

    1. **作用域可复核**：`vrf` 与 `afi_safi` 必须与请求一致；否则结果越界；
    2. **状态封闭**：`state` 只能取 `BgpPeerState` 里的值，自由文本不被接受；
    3. **计数与集合一致**：`total_peers` / `displayed_peers` 与 `peers` 长度不一致时
       只能声明 `PARTIAL`，不能声明 `COMPLETE`；
    4. **空集合不等于无邻居**：能否把空结果解释为“没有邻居”，要同时看覆盖完整度与
       能力的闭域声明（`can_prove_absence`），不能只看 `peers == []`。

    Attributes:
        vrf: 回显确认的 VRF 名。
        afi_safi: 回显确认的 AFI/SAFI（BGP 侧的 `ipv4-unicast` 形式）。
        peers: 邻居列表。
        total_peers: 设备报告的邻居总数；`None` 表示未报告。
        displayed_peers: 设备报告的本次显示条数；`None` 表示未报告。
        router_id: 设备 BGP Router ID；`None` 表示未报告。
        local_as: 设备本地 AS；`None` 表示未报告。
        completeness: 本次观测的覆盖完整度。
        config_epoch: 观测时的配置版本标签；`None` 表示未知。
        state_epoch: 观测时的运行状态版本标签；`None` 表示未知。
    """

    vrf: str = Field(min_length=1)
    afi_safi: Literal["ipv4-unicast", "ipv6-unicast"]
    peers: list[BgpPeerEntry]
    total_peers: int | None = Field(default=None, ge=0)
    displayed_peers: int | None = Field(default=None, ge=0)
    router_id: IPvAnyAddress | None = None
    local_as: int | None = Field(default=None, gt=0, lt=2**32)
    completeness: CoverageCompleteness = CoverageCompleteness.UNKNOWN
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def complete_listing_has_consistent_counts(self) -> "BgpPeerResponse":
        """校验覆盖完整的声明与实际邻居集合一致。"""
        if self.completeness is CoverageCompleteness.COMPLETE and not (
            self.total_peers == self.displayed_peers == len(self.peers)
            and len({entry.peer for entry in self.peers}) == len(self.peers)
        ):
            raise ValueError("complete BGP listing requires consistent counts and unique peers")
        return self

    @property
    def scope_afi_safi(self) -> Literal["ipv4", "ipv6"]:
        r"""把回显的 AFI/SAFI 组合映射为作用域里的单一 AFI。

        回显写 `ipv4-unicast`，`ReadScope` 写 `ipv4`；两者不是同一个维度。
        映射表是闭域的，字段本身也已被 `Literal` 限制，因此这里不做前缀猜测，
        也不接受 `ipv4-multicast` 之类的“看起来像 ipv4”的值。
        """
        return _PEER_AFI_SAFI[self.afi_safi]


_PEER_AFI_SAFI: Mapping[
    Literal["ipv4-unicast", "ipv6-unicast"], Literal["ipv4", "ipv6"]
] = {
    "ipv4-unicast": "ipv4",
    "ipv6-unicast": "ipv6",
}
r"""BGP 回显的 AFI/SAFI 写法到作用域 AFI 的映射。

两者不是同一个维度：`ipv4-unicast` 是 AFI+SAFI 组合，作用域只记 AFI。映射写死
在这里而不是做前缀匹配，避免 `ipv4-multicast` 之类被当成 `ipv4` 静默接受。
"""


class BgpPeerArgs(StrictModel):
    r"""`READ_BGP_PEER` 的操作参数：**恰好一个**邻居地址。

    \[
    a=(\mathrm{peer}),\qquad \mathrm{peer}\in\mathcal A_{\mathrm{ip}}.
    \]

    **为什么要有这个参数**

    邻居摘要（`READ_BGP_PEER_STATUS`）回答“有哪些邻居、各自什么状态”，
    但它不是一个可以顶替精确查询的检验工具：一次摘要命中只证明“集合里出现过它”。
    “这个邻居现在是不是 Established”必须由一个带 `peer` 的独立读取回答，
    否则“邻居集合里有它”会被偷换成“它当前处于该状态”。

    **不接受前缀长度**

    `peer` 是单个 IP 地址，不是网络前缀。`192.0.2.2/32` 这类写法会被拒绝：
    `args` 里混入掩码，会让“请求哪个 Peer”和“回显哪个 Peer”的比较标准不一致。
    """

    peer: IPvAnyAddress


class BgpPeerSessionScope(StrictModel):
    r"""`READ_BGP_PEER` 的规范化作用域：设备 + VRF + AFI/SAFI + **单个 Peer**。

    \[
    \sigma_{\mathrm{session}}=(d,v,\alpha,\mathrm{peer})
    \in\Sigma^{+}\times\Sigma^{+}\times\{\mathrm{ipv4},\mathrm{ipv6}\}
    \times\mathcal A_{\mathrm{ip}}.
    \]

    **与 `BgpPeerScope` 只差一段，但语义完全不同**

    邻居摘要的域是 `["BGP_PEER", device, vrf, afi_safi]`——它描述“这张邻居清单”。
    单 Peer 读取的域是 `["BGP_PEER", device, vrf, afi_safi, peer]`——它描述
    “这个会话”。两个域**不相等**，因此一次枚举观测不会被当成单 Peer 证据，
    反之亦然。这不是命名洁癖：如果两者共用一个域，一条“清单里出现过邻居 A”
    的记录就能满足“A 当前是 Established”的需求，精确查询就白做了。

    **没有 `table`**

    会话状态不分 RIB/Loc-RIB 表阶段。把 `table` 当成必需维度，会在域标识里
    引入一个不存在的问题维度，把同一份会话视图拆成多个互不相认的证据域。

    **`afi_safi` 是 Claim 上下文，不是 CLI 选择器**

    `show bgp neighbors <peer> json` 不接受 AFI/SAFI 参数。本作用域里的地址族
    表达“这条断言在哪个地址族上下文里被评估”，**不**表示该地址族已使能或
    正在交换路由。需要证明“某地址族是否协商可用”时，应另行取证。

    Attributes:
        device: 目标设备 $d$，必须非空。
        vrf: 所属 VRF $v$，必须非空。
        afi_safi: 地址族上下文 $\alpha$，只允许 `ipv4` 或 `ipv6`。
        peer: 目标邻居地址；传输层地址族与 $\alpha$ 可以不同（RFC 8950）。
    """

    device: str = Field(min_length=1)
    vrf: str = Field(min_length=1)
    afi_safi: Literal["ipv4", "ipv6"]
    peer: IPvAnyAddress

    @property
    def domain(self) -> str:
        r"""生成单 Peer 会话的证据覆盖域标识。

        ```text
        ["BGP_PEER", device, vrf, afi_safi, peer]
        ```

        五段而不是四段：最后一段是**对象身份**，不是过滤条件。域相等即
        “同一个设备、同一个 VRF、同一个地址族上下文里的同一个邻居”。
        """
        parts = ["BGP_PEER", self.device, self.vrf, self.afi_safi, str(self.peer)]
        return json.dumps(parts, separators=(",", ":"))


class BgpPeerDetailResponse(StrictModel):
    r"""`READ_BGP_PEER` 适配器成功回显的规范化结果载荷契约。

    **不变量**

    1. **Peer 身份必须回显并对齐**：`peer` 不是可选装饰。查询指定 Peer 却返回
       另一个 Peer 的状态时，这次观测不能形成任何有效证据。
    2. **状态封闭**：`bgp_state` 只能取 `BgpPeerState`；自由文本不被接受，
       更不能把缺失补成 `Idle`。
    3. **作用域可复核**：回显的 VRF 与 AFI/SAFI 必须与经校验的请求一致。
    4. **计数器缺失不等于失败**：`remote_as` / `local_as` / `last_reset_reason`
       允许缺失。它们只是诊断上下文，不参与本轮的 `EQUALS(session_state)` 裁决。
    5. **`completeness` 相对于本对象**：`COMPLETE` 只表示“这个 Peer 的目标字段
       被完整解析”，不表示设备上所有 Peer、所有会话属性都被观测。

    Attributes:
        vrf: 回显确认（或由已校验命令确定）的 VRF 名。
        afi_safi: 请求的地址族上下文（BGP 侧的 `ipv4-unicast` 形式）。
        peer: 回显声明的邻居地址。
        bgp_state: 设备报告的会话状态；取值域见 `BgpPeerState`。
        remote_as: 对端 AS 号；`None` 表示设备未报告。
        local_as: 本地 AS 号；`None` 表示设备未报告。
        last_reset_reason: 最近一次重置原因；`None` 表示未报告。
        completeness: 本次观测对本对象的覆盖完整度。
        config_epoch: 观测时的配置版本标签；`None` 表示未知。
        state_epoch: 观测时的运行状态版本标签；`None` 表示未知。
    """

    vrf: str = Field(min_length=1)
    afi_safi: Literal["ipv4-unicast", "ipv6-unicast"]
    peer: IPvAnyAddress
    bgp_state: BgpPeerState
    remote_as: int | None = Field(default=None, gt=0, lt=2**32)
    local_as: int | None = Field(default=None, gt=0, lt=2**32)
    last_reset_reason: str | None = Field(default=None, min_length=1)
    completeness: CoverageCompleteness = CoverageCompleteness.UNKNOWN
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)

    @property
    def scope_afi_safi(self) -> Literal["ipv4", "ipv6"]:
        r"""把回显的 AFI/SAFI 组合映射为作用域里的单一 AFI（闭域映射）。"""
        return _PEER_AFI_SAFI[self.afi_safi]



class BgpPeerStatusCapability(StrictModel):
    r"""BGP 邻居枚举能力（`READ_BGP_PEER_STATUS`，P3-B 的第一项发现能力）。

    **它回答什么**

    > 这台设备在该 VRF / AFI-SAFI 下有哪些 BGP 邻居，各自处于什么会话状态？

    **它不是“给一个邻居查状态”**

    本能力**不需要** `peer` 参数：它读取的是邻居摘要（全部邻居），因此可以用于
    *发现*。这也意味着它不能反过来被当成“某个特定邻居存在且 Established”的检验
    工具——那需要一次带 `peer` 参数的读取，并配套独立的 Operation Schema。用一次
    枚举的成功去回答“某条特定会话建立了”会把“邻居集合里有它”偷换成“它现在是
    Established”。

    **为什么声明两种观测种类**

    - `LOGICAL_BINDING_LISTING`：邻居集合是逻辑邻接（谁与谁建会话）的枚举；
    - `PROTOCOL_STATE_LISTING`：回显同时给出每条会话的状态。

    两者都不表示物理直连：`Established` 只说明会话层可用，路由可达性与转发平面
    连通性仍要另行取证。

    Attributes:
        parser_version: 适配器回显解析器版本 $\nu_p$，必须非空。
        semantic_model_version: 该能力关联的网络语义模型版本 $\nu_m$，必须非空。
        negative_proof: 空邻居表能否解释为“没有邻居”的闭域声明；默认 `UNKNOWN`
            是保守选择，实际判定仍由 `can_prove_absence` 逐次复核。
    """

    operation: ClassVar[str] = READ_BGP_PEER_STATUS
    response_model: ClassVar[type[StrictModel]] = BgpPeerResponse
    evidence_kind: ClassVar[str] = "bgp-peer"
    # 邻居摘要是 BGP 的会话视图；VRRP / VLAN 类症状不该因此去读 BGP 邻居表。
    protocol_domains: ClassVar[frozenset[str]] = frozenset({"bgp"})
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset(
        {DiscoveryIntent.LOGICAL_BINDING_LISTING, DiscoveryIntent.PROTOCOL_STATE_LISTING}
    )
    # 枚举已有的邻居，不需要任何操作参数；设备与作用域由请求本身确定。
    required_parameters: ClassVar[tuple[str, ...]] = ()
    parser_version: str = Field(min_length=1)
    semantic_model_version: str = Field(min_length=1)
    negative_proof: NegativeProofStatus = NegativeProofStatus.UNKNOWN

    def requested_scope(self, request: ReadRequest) -> BgpPeerScope:
        r"""从原始请求提取并校验邻居视图的规范化作用域。

        Args:
            request: 发起的网络只读请求。

        Returns:
            校验通过的 `BgpPeerScope`。

        Raises:
            ContractViolation: 操作不匹配、携带了本能力不接受的操作参数，或
                作用域缺少 VRF / AFI-SAFI。
        """
        if request.operation != self.operation:
            raise ContractViolation(
                f"{self.operation} cannot validate request for {request.operation}"
            )
        if request.args:
            raise ContractViolation(f"{self.operation} does not accept arguments")
        try:
            return BgpPeerScope.model_validate(
                {
                    "device": request.device,
                    "vrf": request.scope.vrf,
                    "afi_safi": request.scope.afi_safi,
                }
            )
        except ValidationError as exc:
            raise ContractViolation(
                f"invalid {self.operation} request parameters"
            ) from exc

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        r"""把邻居摘要回显解释为“邻居集合 + 会话状态”的事实草稿。

        **查询语义**

        1. 先校验请求作用域，再用 `BgpPeerResponse` 校验结果形状；
        2. 回显的 VRF 与 AFI/SAFI 必须与请求一致，否则结果越界；
        3. 有邻居 = 正向事实；空邻居表只有在
           `can_prove_absence(coverage, scope.domain)` 成立时才形成负向事实；
        4. 覆盖不完整时即使执行成功也返回 `INCOMPLETE`——`PARTIAL` 的邻居列表可以
           作为“这些邻居存在”的见证，但不能作为“只有这些邻居”的结论。

        Args:
            request: 原始 `READ_BGP_PEER_STATUS` 请求。
            payload: 适配器上报的规范化结果载荷。

        Returns:
            取证状态、Coverage 与可选事实草稿。

        Raises:
            ContractViolation: 请求非法、载荷不符合结果 Schema，或回显作用域与请求
                不一致时。
        """
        scope = self.requested_scope(request)
        try:
            body = BgpPeerResponse.model_validate(payload)
        except ValidationError as exc:
            raise ContractViolation("invalid BGP peer response or request") from exc
        if body.vrf != scope.vrf or _PEER_AFI_SAFI.get(body.afi_safi) != scope.afi_safi:
            raise ContractViolation(
                "response outside the requested peer scope: "
                f"{body.vrf}/{body.afi_safi} is not {scope.vrf}/{scope.afi_safi}"
            )

        coverage = Coverage(
            domain=scope.domain,
            completeness=body.completeness,
            negative_proof=self.negative_proof,
        )
        if not body.peers and not can_prove_absence(coverage, scope.domain):
            # 空邻居表 + 覆盖不足/开域：只能说明“未完成枚举”，不能形成“没有邻居”。
            return CapabilityReadResult(
                status=EvidenceReadStatus.INCOMPLETE, coverage=coverage
            )

        status = (
            EvidenceReadStatus.ACQUIRED
            if coverage.completeness is CoverageCompleteness.COMPLETE
            else EvidenceReadStatus.INCOMPLETE
        )
        return CapabilityReadResult(
            status=status,
            coverage=coverage,
            evidence=(CapabilityEvidenceDraft(
                subject_key=scope.domain,
                fact={
                    "peer_count": len(body.peers),
                    "peers": [
                        {
                            "peer": str(entry.peer),
                            "remote_as": entry.remote_as,
                            "state": entry.state.value,
                        }
                        for entry in body.peers
                    ],
                    "router_id": None if body.router_id is None else str(body.router_id),
                    "local_as": body.local_as,
                },
                coverage=coverage,
                config_epoch=body.config_epoch,
                state_epoch=body.state_epoch,
                origin=EvidenceOrigin.OBSERVED_STATE,
            ),
            ),
        )

    def validate_request(self, request: ReadRequest) -> None:
        r"""校验读取请求（操作标识、参数与作用域）是否符合本能力 Schema。

        Args:
            request: 待校验的只读请求。

        Raises:
            ContractViolation: 请求不符合 `READ_BGP_PEER_STATUS` Schema 时。
        """
        self.requested_scope(request)

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        r"""BGP 邻居摘要事实的展示摘要：计数器 + 邻居明细。

        邻居明细按 `(是否与 `relevant` 相关, 对端地址)` 排序后裁剪到 `limit` 条，
        裁掉的条数写进 `omitted`——**被裁掉不等于不相关**，因此每个对端地址都会
        出现在完整的 `match_tokens` 里，让 Case 层靠能力声明判断相关性，
        而不是自己去解析 `peers`。
        """
        fields: dict[str, JsonValue] = {}
        count = fact.get("peer_count")
        if type(count) is int:
            fields["peer_count"] = count
        router_id = fact.get("router_id")
        if isinstance(router_id, str):
            fields["router_id"] = router_id
        local_as = fact.get("local_as")
        if type(local_as) is int:
            fields["local_as"] = local_as

        rows: list[tuple[bool, int, dict[str, JsonValue]]] = []
        tokens: list[str] = []
        raw_peers = fact.get("peers")
        total = len(raw_peers) if isinstance(raw_peers, list) else 0
        if isinstance(raw_peers, list):
            for position, entry in enumerate(raw_peers):
                if not isinstance(entry, dict):
                    continue
                address = entry.get("peer")
                if not isinstance(address, str):
                    continue
                row: dict[str, JsonValue] = {"peer": address}
                remote_as = entry.get("remote_as")
                if type(remote_as) is int:
                    row["remote_as"] = remote_as
                state = entry.get("state")
                if isinstance(state, str):
                    row["state"] = state
                # 第三键是原始位置：排序完全确定，不因同址重名而随机。
                rows.append((address.casefold() not in relevant, position, row))
                tokens.append(address)
            rows.sort(key=lambda item: (item[0], str(item[2]["peer"]).casefold(), item[1]))
            visible: list[JsonValue] = [row for _, _, row in rows[: max(limit, 0)]]
            fields["peers"] = visible
            # 条目上限裁掉的和形状不可用的都算省略，不能悄悄少显示。
            total -= len(visible)
        return FactSummary(fields=fields, omitted=total, match_tokens=tuple(tokens))


#: 设备回显里**可以进入断言属性域**的会话状态。
#:
#: `Deleted` 不在其中：它是观测域里“邻居正在消失”的短暂标记，不是 FSM 状态。
#: 断言“状态等于 Deleted”没有意义；把一次删除过程写成状态事实，会让后续
#: 判定建立在一个本就不属于状态机的取值上。该集合与 L3 的
#: `anthill.verification.objects.BgpSessionState` 等值（有测试守护）。
_ASSERTABLE_PEER_STATES: frozenset[str] = frozenset(
    state.value for state in BgpPeerState if state is not BgpPeerState.DELETED
)


class BgpPeerReadCapability(StrictModel):
    r"""单邻居会话状态读取能力（`READ_BGP_PEER`）。

    **它回答什么（以及不回答什么）**

    > 这台设备、这个 VRF 里，**这个邻居**当前的 BGP 会话状态是什么？

    它**不**回答：

    - 这个地址族是否已协商、是否正在交换路由——`bgpState=Established` 是会话
      层的事实，不是 AFI/SAFI 能力的事实；
    - 邻居是否存在——单对象读取没有闭域枚举，查不到不等于不存在；
    - 会话是否曾经建立过——状态是当前观测，不是历史。

    因此本能力固定声明 `negative_proof = OPEN_WORLD`，且**不接受配置**：
    一次单对象读取在结构上不可能证明“Peer 不存在”，把它配成 `CLOSED_WORLD`
    只会制造一个假的负向证明入口。

    **与邻居枚举的分工**

    `READ_BGP_PEER_STATUS` 是发现工具（有哪些邻居），`READ_BGP_PEER` 是检验工具
    （这个邻居现在什么状态）。两者的证据域不同（四段 vs 五段），因此一次枚举
    观测不会被当成单 Peer 证据。

    Attributes:
        parser_version: 适配器回显解析器版本 $\nu_p$，必须非空。
        semantic_model_version: 会话事实的语义模型版本 $\nu_m$，必须非空。
            **不等于**路由能力的 `bgp-route-v1`：同一份回显在不同语义模型下
            解释出的字段不同，混用会让适用性检查形同虚设。
    """

    operation: ClassVar[str] = READ_BGP_PEER
    response_model: ClassVar[type[StrictModel]] = BgpPeerDetailResponse
    evidence_kind: ClassVar[str] = "bgp-peer-session"
    protocol_domains: ClassVar[frozenset[str]] = frozenset({"bgp"})
    #: 需要先知道具体 Peer 才能读取，因此不是发现工具。空集合是故意声明，
    #: 不是“忘了填”：允许它参与发现会让规划层以为可以靠它枚举邻居。
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset()
    required_parameters: ClassVar[tuple[str, ...]] = ("peer",)
    #: 单对象读取不能证明对象不存在；这是能力语义，不是可调开关。
    negative_proof: ClassVar[NegativeProofStatus] = NegativeProofStatus.OPEN_WORLD
    parser_version: str = Field(min_length=1)
    semantic_model_version: str = Field(min_length=1)

    def requested_scope(self, request: ReadRequest) -> BgpPeerSessionScope:
        r"""从请求提取并校验单 Peer 会话作用域。

        `table` 不参与：会话视图没有 RIB 表维度（与邻居摘要一致）。

        Raises:
            ContractViolation: 操作不匹配，或缺 VRF / AFI-SAFI / peer，
                或 peer 不是单个地址。
        """
        if request.operation != self.operation:
            raise ContractViolation(
                f"{self.operation} cannot validate request for {request.operation}"
            )
        try:
            args = BgpPeerArgs.model_validate(request.args)
            return BgpPeerSessionScope.model_validate(
                {
                    "device": request.device,
                    "vrf": request.scope.vrf,
                    "afi_safi": request.scope.afi_safi,
                    "peer": str(args.peer),
                }
            )
        except ValidationError as exc:
            raise ContractViolation(f"invalid {self.operation} request parameters") from exc

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        r"""把单邻居回显解释为一条会话状态事实。

        **查询语义**

        1. 先校验请求作用域，再用 `BgpPeerDetailResponse` 校验结果形状；
        2. 回显的 `peer` 必须等于请求的地址，VRF / AFI-SAFI 必须与请求一致；
        3. 只有**可断言**的状态才形成事实：`Deleted` 返回 `INCOMPLETE` 且
           不产出证据，不能把它写成某个 FSM 状态；
        4. `completeness` 原样进入 Coverage（截断打捞为 `PARTIAL`）。
           对 `EQUALS` 而言部分覆盖仍是有效见证；但 `negative_proof=OPEN_WORLD`
           保证它永远不会被当成“Peer 不存在”的证明。

        Raises:
            ContractViolation: 请求非法、载荷形状不符、回显 Peer 或作用域与请求
                不一致时。
        """
        scope = self.requested_scope(request)
        try:
            body = BgpPeerDetailResponse.model_validate(payload)
        except ValidationError as exc:
            raise ContractViolation("invalid BGP peer detail response or request") from exc
        if str(body.peer) != str(scope.peer):
            raise ContractViolation(
                f"response peer {body.peer} does not match the requested peer {scope.peer}"
            )
        if body.vrf != scope.vrf or body.scope_afi_safi != scope.afi_safi:
            raise ContractViolation(
                "response outside the requested peer scope: "
                f"{body.vrf}/{body.afi_safi} is not {scope.vrf}/{scope.afi_safi}"
            )

        coverage = Coverage(
            domain=scope.domain,
            completeness=body.completeness,
            negative_proof=self.negative_proof,
        )
        if body.bgp_state.value not in _ASSERTABLE_PEER_STATES:
            # 观测到了状态，但它不属于断言属性域：保留 Coverage 供上层判断缺口，
            # 不造一条“状态 = Deleted”的事实。
            return CapabilityReadResult(status=EvidenceReadStatus.INCOMPLETE, coverage=coverage)

        status = (
            EvidenceReadStatus.ACQUIRED
            if coverage.completeness is CoverageCompleteness.COMPLETE
            else EvidenceReadStatus.INCOMPLETE
        )
        return CapabilityReadResult(
            status=status,
            coverage=coverage,
            evidence=(CapabilityEvidenceDraft(
                subject_key=scope.domain,
                fact={
                    "peer": str(body.peer),
                    "session_state": body.bgp_state.value,
                    # None 表示设备未报告，不是“值为空”；本轮不参与等值裁决。
                    "remote_as": body.remote_as,
                    "local_as": body.local_as,
                    "last_reset_reason": body.last_reset_reason,
                },
                coverage=coverage,
                config_epoch=body.config_epoch,
                state_epoch=body.state_epoch,
                origin=EvidenceOrigin.OBSERVED_STATE,
            ),
            ),
        )

    def validate_request(self, request: ReadRequest) -> None:
        r"""校验请求（操作标识、参数与作用域）是否符合本能力 Schema。"""
        self.requested_scope(request)

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        r"""会话事实的展示摘要：Peer + 状态 + 可选 AS / 重置原因。

        单条事实没有列表字段，`limit` 不改变输出；`peer` 同时作为匹配标识，
        让 Case 层不必自己解析 `fact` 就知道这条证据与哪个邻居相关。
        """
        fields: dict[str, JsonValue] = {}
        peer = fact.get("peer")
        if isinstance(peer, str):
            fields["peer"] = peer
        state = fact.get("session_state")
        if isinstance(state, str):
            fields["session_state"] = state
        remote_as = fact.get("remote_as")
        if type(remote_as) is int:
            fields["remote_as"] = remote_as
        local_as = fact.get("local_as")
        if type(local_as) is int:
            fields["local_as"] = local_as
        reason = fact.get("last_reset_reason")
        if isinstance(reason, str):
            fields["last_reset_reason"] = reason
        tokens = (peer,) if isinstance(peer, str) else ()
        return FactSummary(fields=fields, match_tokens=tokens)


class LldpNeighborsScope(StrictModel):
    r"""`READ_LLDP_NEIGHBORS` 的规范化查询作用域：只有设备维度。

    ```text
    ["LLDP_ADJACENCY", device]
    ```

    LLDP 邻接表是设备级观测（本机各接口的对端），没有 VRF / AFI 维度；把不存在
    的维度塞进域标识会把同一份邻接表拆成互不相认的证据域。
    """

    device: str = Field(min_length=1)

    @property
    def domain(self) -> str:
        return json.dumps(["LLDP_ADJACENCY", self.device], separators=(",", ":"))


class LldpNeighborEntry(StrictModel):
    r"""LLDP 观测里一条可表达的接口邻接。

    Attributes:
        local_device: 本端设备名（观测所属设备）。
        local_interface: 本端接口名。
        remote_device: 对端设备名（chassis sysname；无名字的邻接不派生）。
        remote_interface: 对端接口名（远端 port id）。
    """

    local_device: str = Field(min_length=1)
    local_interface: str = Field(min_length=1)
    remote_device: str = Field(min_length=1)
    remote_interface: str = Field(min_length=1)


class LldpNeighborsResponse(StrictModel):
    r"""`READ_LLDP_NEIGHBORS` 适配器成功回显的规范化载荷契约。

    **不变量**

    1. `adjacencies` 是 LLDP **报告**到的邻接，不是物理链路清单：LLDP 静默、
       未收到 TLV、邻居未启用 LLDP 都会让一条真实链路不出现在这里；
    2. 空 `adjacencies` ≠ 无链路：能否证明“没有链路”由 Coverage 与
       `can_prove_absence` 决定，而本能力的 `negative_proof` 是 `OPEN_WORLD`，
       因此空邻接表永远不能构成负向证明；
    3. 镜像不支持 `show lldp neighbor json` 时该命令根本不会成功（传输层按
       ``COMMAND_FAILED`` 显式失败），不会走到这里伪造空表。
    """

    device: str = Field(min_length=1)
    adjacencies: list[LldpNeighborEntry] = Field(default_factory=list)
    completeness: CoverageCompleteness = CoverageCompleteness.UNKNOWN
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)


class LldpNeighborsCapability(StrictModel):
    r"""LLDP 邻接发现能力（`READ_LLDP_NEIGHBORS`，Part-3 纵向切片）。

    **它回答什么**

    > 这台设备通过 LLDP 报告了哪些接口邻接（对端设备 + 对端接口）？

    它**不**声称数出全部物理链路：LLDP 是尽力而为的 L2 发现协议，没有报告
    不等于没有链路。因此本能力固定 `negative_proof = OPEN_WORLD`，把空表的
    负向语义完全交给 `can_probe_absence` 的闭域判定，绝不静默生成“无链路”。

    **声明域与真实可用性分离**

    声明 `protocol_domains = {"l2"}` 只是“该能力产出的证据属于二层邻接域”。
    当前 FRR 镜像没有集成 lldpd，`show lldp neighbor json` 不可用：传输层会
    以显式失败上报，能力注册、命令模板与解析器仍然如实存在，但成功回显只在
    带 lldpd 的平台上出现（上线前须按模块纪律用 `lab_smoke` 核对回显布局）。
    """

    operation: ClassVar[str] = READ_LLDP_NEIGHBORS
    response_model: ClassVar[type[StrictModel]] = LldpNeighborsResponse
    evidence_kind: ClassVar[str] = "lldp-neighbors"
    # LLDP 报告的是二层邻接（物理/直连意义上），归入 l2 协议域而不是单独注册
    # 一个 lldp 域：协议知识模型里 LLDP 是 l2 域的关键词之一（acronyms）。
    protocol_domains: ClassVar[frozenset[str]] = frozenset({"l2"})
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset(
        {DiscoveryIntent.ADJACENCY_LISTING}
    )
    required_parameters: ClassVar[tuple[str, ...]] = ()
    parser_version: str = Field(min_length=1)
    semantic_model_version: str = Field(min_length=1)
    negative_proof: NegativeProofStatus = NegativeProofStatus.OPEN_WORLD

    def requested_scope(self, request: ReadRequest) -> LldpNeighborsScope:
        if request.operation != self.operation:
            raise ContractViolation(
                f"{self.operation} cannot validate request for {request.operation}"
            )
        if request.args:
            raise ContractViolation(f"{self.operation} does not accept arguments")
        return LldpNeighborsScope.model_validate({"device": request.device})

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        scope = self.requested_scope(request)
        try:
            body = LldpNeighborsResponse.model_validate(payload)
        except ValidationError as exc:
            raise ContractViolation("invalid LLDP neighbors response") from exc
        if body.device != scope.device:
            raise ContractViolation(
                f"LLDP response device {body.device!r} is not the requested {scope.device!r}"
            )

        coverage = Coverage(
            domain=scope.domain,
            completeness=body.completeness,
            negative_proof=self.negative_proof,
        )
        if not body.adjacencies:
            # LLDP 空表永远不能构成“无链路”的负向证明（开域）。
            return CapabilityReadResult(
                status=EvidenceReadStatus.INCOMPLETE, coverage=coverage
            )
        status = (
            EvidenceReadStatus.ACQUIRED
            if coverage.completeness is CoverageCompleteness.COMPLETE
            else EvidenceReadStatus.INCOMPLETE
        )
        return CapabilityReadResult(
            status=status,
            coverage=coverage,
            evidence=(CapabilityEvidenceDraft(
                subject_key=scope.domain,
                fact={
                    "device": scope.device,
                    "adjacency_count": len(body.adjacencies),
                    "adjacencies": [
                        {
                            "local_interface": entry.local_interface,
                            "remote_device": entry.remote_device,
                            "remote_interface": entry.remote_interface,
                        }
                        for entry in body.adjacencies
                    ],
                },
                coverage=coverage,
                config_epoch=payload.get("config_epoch"),
                state_epoch=payload.get("state_epoch"),
                origin=EvidenceOrigin.OBSERVED_STATE,
            ),
            ),
        )

    def validate_request(self, request: ReadRequest) -> None:
        self.requested_scope(request)

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        fields: dict[str, JsonValue] = {}
        count = fact.get("adjacency_count")
        if type(count) is int:
            fields["adjacency_count"] = count
        rows: list[tuple[bool, int, dict[str, JsonValue]]] = []
        tokens: list[str] = []
        raw = fact.get("adjacencies")
        total = len(raw) if isinstance(raw, list) else 0
        if isinstance(raw, list):
            for position, entry in enumerate(raw):
                if not isinstance(entry, dict):
                    continue
                remote = entry.get("remote_device")
                local_if = entry.get("local_interface")
                if not isinstance(remote, str) or not isinstance(local_if, str):
                    continue
                remote_if = entry.get("remote_interface")
                row: dict[str, JsonValue] = {
                    "local_interface": local_if,
                    "remote_device": remote,
                    "remote_interface": remote_if if isinstance(remote_if, str) else "",
                }
                rows.append((remote.casefold() not in relevant, position, row))
                tokens.extend([remote, remote_if if isinstance(remote_if, str) else ""])
            rows.sort(
                key=lambda item: (
                    item[0],
                    str(item[2]["remote_device"]).casefold(),
                    str(item[2]["local_interface"]).casefold(),
                    item[1],
                )
            )
            visible = [row for _, _, row in rows[: max(limit, 0)]]
            fields["adjacencies"] = visible
            total -= len(visible)
        return FactSummary(fields=fields, omitted=total, match_tokens=tuple(tokens))


class VrrpStatusScope(StrictModel):
    r"""`READ_VRRP_STATUS` 的规范化查询作用域：只有设备维度。

    ```text
    ["VRRP_STATUS", device]
    ```

    ``show vrrp json`` 读的是整张实例表；``interface`` / ``vrid`` / ``family``
    属于实例身份维度，不在查询作用域里。设备级作用域让跨实例的关系派生
    （`VRRP_INSTANCE_ON_INTERFACE`）共享同一个证据域。
    """

    device: str = Field(min_length=1)

    @property
    def domain(self) -> str:
        return json.dumps(["VRRP_STATUS", self.device], separators=(",", ":"))


class VrrpInstanceEntry(StrictModel):
    r"""VRRP 观测里单个 ``(interface, vrid, family)`` 实例的角色事实。

    Attributes:
        vrid: 虚拟路由器 ID（1..255，协议合法区间）。
        interface: 实例绑定的接口名。
        family: 该实例承载的地址族（ipv4 或 ipv6）。
        status: 设备报告的实例角色（Master / Backup / Init 等，观测原文）。
        effective_priority: 生效优先级；`None` 表示设备未报告。
        primary_address: 虚拟地址主地址；`None` 表示未报告。
        addresses: 虚拟地址列表。
    """

    vrid: int = Field(ge=1, le=255)
    interface: str = Field(min_length=1)
    family: Literal["ipv4", "ipv6"]
    status: str = Field(min_length=1)
    effective_priority: int | None = None
    primary_address: IPvAnyAddress | None = None
    addresses: tuple[str, ...] = ()


class VrrpStatusResponse(StrictModel):
    r"""`READ_VRRP_STATUS` 适配器成功回显的规范化载荷契约。

    **不变量**

    1. 顶层是实例数组；设备未运行 vrrpd 时命令非零退出（“vrrpd is not
       running”），由传输层按 ``COMMAND_FAILED`` 显式失败——那**不是**
       “没有 VRRP 实例”；
    2. 空 `instances` 只出现在命令确实成功且 vrrpd 确实在运行时；能否据此证明
       “该设备无 VRRP 实例”由 `can_prove_absence` 决定，而本能力固定
       `negative_proof = OPEN_WORLD`，因此不做负向证明；
    3. `v4` / `v6` 块缺失表示该实例不承载那个地址族，不是“地址族状态未知”。
    """

    device: str = Field(min_length=1)
    instances: list[VrrpInstanceEntry] = Field(default_factory=list)
    completeness: CoverageCompleteness = CoverageCompleteness.UNKNOWN
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)


class VrrpStatusCapability(StrictModel):
    r"""VRRP 实例表读取能力（`READ_VRRP_STATUS`，Part-3 纵向切片）。

    **它回答什么**

    > 这台设备上有哪些 VRRP 实例，各自绑在哪个接口、处于什么角色？

    实例身份 (device, interface, vrid, family) 与 L3 的 `VrrpInstanceIdentity`
    对齐，因此派生出的 `VRRP_INSTANCE_ON_INTERFACE` 关系能被对象注册表核实。

    **单调与开域**

    一次成功回显只枚举实例状态；空表、角色切换、vrrpd 告警都不能被解读为
    “没有 VRRP”。固定 `negative_proof = OPEN_WORLD`，负向语义交给闭域判定，
    本能力永远不生成“该设备没有 VRRP 实例”的事实。
    """

    operation: ClassVar[str] = READ_VRRP_STATUS
    response_model: ClassVar[type[StrictModel]] = VrrpStatusResponse
    evidence_kind: ClassVar[str] = "vrrp-status"
    protocol_domains: ClassVar[frozenset[str]] = frozenset({"vrrp"})
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset(
        {
            DiscoveryIntent.LOGICAL_BINDING_LISTING,
            DiscoveryIntent.PROTOCOL_STATE_LISTING,
        }
    )
    required_parameters: ClassVar[tuple[str, ...]] = ()
    parser_version: str = Field(min_length=1)
    semantic_model_version: str = Field(min_length=1)
    negative_proof: NegativeProofStatus = NegativeProofStatus.OPEN_WORLD

    def requested_scope(self, request: ReadRequest) -> VrrpStatusScope:
        if request.operation != self.operation:
            raise ContractViolation(
                f"{self.operation} cannot validate request for {request.operation}"
            )
        if request.args:
            raise ContractViolation(f"{self.operation} does not accept arguments")
        return VrrpStatusScope.model_validate({"device": request.device})

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        scope = self.requested_scope(request)
        try:
            body = VrrpStatusResponse.model_validate(payload)
        except ValidationError as exc:
            raise ContractViolation("invalid VRRP status response") from exc
        if body.device != scope.device:
            raise ContractViolation(
                f"VRRP response device {body.device!r} is not the requested {scope.device!r}"
            )

        coverage = Coverage(
            domain=scope.domain,
            completeness=body.completeness,
            negative_proof=self.negative_proof,
        )
        if not body.instances:
            # 空实例表 + 开域：不能形成“没有 VRRP 实例”。
            return CapabilityReadResult(
                status=EvidenceReadStatus.INCOMPLETE, coverage=coverage
            )
        status = (
            EvidenceReadStatus.ACQUIRED
            if coverage.completeness is CoverageCompleteness.COMPLETE
            else EvidenceReadStatus.INCOMPLETE
        )
        return CapabilityReadResult(
            status=status,
            coverage=coverage,
            evidence=(CapabilityEvidenceDraft(
                subject_key=scope.domain,
                fact={
                    "device": scope.device,
                    "instance_count": len(body.instances),
                    "instances": [
                        {
                            "interface": entry.interface,
                            "vrid": entry.vrid,
                            "family": entry.family,
                            "status": entry.status,
                            "effective_priority": entry.effective_priority,
                            "primary_address": (
                                None
                                if entry.primary_address is None
                                else str(entry.primary_address)
                            ),
                        }
                        for entry in body.instances
                    ],
                },
                coverage=coverage,
                config_epoch=payload.get("config_epoch"),
                state_epoch=payload.get("state_epoch"),
                origin=EvidenceOrigin.OBSERVED_STATE,
            ),
            ),
        )

    def validate_request(self, request: ReadRequest) -> None:
        self.requested_scope(request)

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        fields: dict[str, JsonValue] = {}
        count = fact.get("instance_count")
        if type(count) is int:
            fields["instance_count"] = count
        rows: list[tuple[bool, int, dict[str, JsonValue]]] = []
        tokens: list[str] = []
        raw = fact.get("instances")
        total = len(raw) if isinstance(raw, list) else 0
        if isinstance(raw, list):
            for position, entry in enumerate(raw):
                if not isinstance(entry, dict) or type(entry.get("vrid")) is not int:
                    continue
                interface = entry.get("interface")
                family = entry.get("family")
                status = entry.get("status")
                if not isinstance(interface, str) or not isinstance(family, str):
                    continue
                identity = f"{interface}:vrid={entry['vrid']}:{family}"
                row: dict[str, JsonValue] = {
                    "interface": interface,
                    "vrid": entry["vrid"],
                    "family": family,
                }
                if isinstance(status, str):
                    row["status"] = status
                rows.append((identity.casefold() not in relevant, position, row))
                tokens.append(identity)
            rows.sort(
                key=lambda item: (
                    item[0],
                    str(item[2].get("interface")).casefold(),
                    int(item[2]["vrid"]),
                    str(item[2].get("family")).casefold(),
                    item[1],
                )
            )
            visible = [row for _, _, row in rows[: max(limit, 0)]]
            fields["instances"] = visible
            total -= len(visible)
        return FactSummary(fields=fields, omitted=total, match_tokens=tuple(tokens))


class ConfigSectionArgs(StrictModel):
    r"""`READ_DEVICE_CONFIG` 的操作参数：**必填** section。

    - 显式声明 'bgp' 或 'all'；
    - 不设置默认值，拒绝通过省略参数默认读取整机配置（§5.1）。
    """

    section: ConfigSection


class ConfigSnapshotResponse(StrictModel):
    r"""`READ_DEVICE_CONFIG` 适配器成功回显的规范化结果载荷契约（§5.6）。

    Attributes:
        section: 请求的配置切片（bgp 或 all）。
        view: 实测视图种类（integrated-vtysh 或 bgpd）。
        daemon: vtysh -d 指定的目标 daemon；整机配置为 None。
        command: 实际执行的 argv 命令串（复核用，不进 fact）。
        raw_lines: 剥离 banner 后的规范化配置正文行元组。
        banner_offset: 原始输出到规范化正文的行偏移（满足 raw_line == line + banner_offset）。
        source_config_digest: 规范化配置正文的 sha256 摘要（格式固定为 sha256:<64hex>）。
        completeness: 覆盖完整性（COMPLETE 或 PARTIAL）。
        config_epoch: 部署级版本标识，由适配器在留痕时附加。
        state_epoch: 与该配置观测对齐的运行状态版本标签；运行状态观测为 None。
        platform_version: 平台版本（例如从回显中识别出的 frr 版本）。
        diagnostics: 诊断信息元组。
    """

    section: ConfigSection
    view: Literal["integrated-vtysh", "bgpd"]
    daemon: str | None
    command: str
    raw_lines: tuple[str, ...]
    banner_offset: int = Field(ge=0)
    source_config_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    completeness: CoverageCompleteness
    config_epoch: str | None = None
    state_epoch: str | None = None
    platform_version: str | None = None
    diagnostics: tuple[str, ...] = ()


class DeviceConfigScope(StrictModel):
    r"""`READ_DEVICE_CONFIG` 的规范化查询作用域。"""

    device: str
    section: ConfigSection

    @property
    def domain(self) -> str:
        r"""返回用于 Ledger/Coverage 记录的配置域标识。"""
        return f"{self.device}/config/{self.section.value}"


class DeviceConfigCapability(StrictModel):
    r"""设备运行配置只读读取能力（`READ_DEVICE_CONFIG`，Step 2-a）。

    **它回答什么**
    > 这台设备在指定 section（bgp 或 all）下的当前运行配置文本是什么？

    **安全边界**
    - section 必填（'bgp' 或 'all'），无默认值；
    - 负向证明恒为 `OPEN_WORLD`：配置读取不能做负向闭域证明；
    - 2-a 阶段仅完成观测与载荷解析（生成 `ConfigSnapshotResponse`）；
      一份 Observation 派生多个结构化 EvidenceRecord 的工作属于 2-c。
    """

    operation: ClassVar[str] = READ_DEVICE_CONFIG
    response_model: ClassVar[type[StrictModel]] = ConfigSnapshotResponse
    evidence_kind: ClassVar[str] = "device-config"
    protocol_domains: ClassVar[frozenset[str]] = frozenset({"config", "bgp"})
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset()
    required_parameters: ClassVar[tuple[str, ...]] = ("section",)
    negative_proof: ClassVar[NegativeProofStatus] = NegativeProofStatus.OPEN_WORLD
    parser_version: str = Field(min_length=1)
    semantic_model_version: str = Field(min_length=1)

    def requested_scope(self, request: ReadRequest) -> DeviceConfigScope:
        r"""从请求提取并校验配置查询作用域。"""
        if request.operation != self.operation:
            raise ContractViolation(
                f"{self.operation} cannot validate request for {request.operation}"
            )
        if not isinstance(request.args, dict):
            raise ContractViolation(f"{self.operation} request args must be a dictionary")
        try:
            args = ConfigSectionArgs.model_validate(request.args)
            return DeviceConfigScope(device=request.device, section=args.section)
        except (ValidationError, Exception) as exc:
            raise ContractViolation(f"invalid {self.operation} request parameters: {exc}") from exc

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        r"""把配置回显解释为能力结果。

        2-c：一次配置观测经语义切片派生**多条** `EXPLICIT_CONFIG` 事实草稿
        （BGP 邻居 / 邻居↔策略绑定 / route-map 条目 / prefix-list），各带精确
        `source_span` 并共享同一 `source_config_digest`；banner / stderr 在
        `parse_device_config` 已被剥离，不是配置，不含在内。没有可识别语义对象时
        `evidence` 为空但 `status/coverage` 仍保留。
        """
        scope = self.requested_scope(request)
        try:
            body = ConfigSnapshotResponse.model_validate(payload)
        except ValidationError as exc:
            raise ContractViolation(f"invalid device config response: {exc}") from exc

        expected_view = "bgpd" if scope.section is ConfigSection.BGP else "integrated-vtysh"
        if body.section is not scope.section or body.view != expected_view:
            raise ContractViolation("device config response does not match the requested view")
        if body.source_config_digest != config_body_digest(body.raw_lines):
            raise ContractViolation("device config response body does not match its digest")
        if body.completeness is CoverageCompleteness.COMPLETE and next(
            (line.strip() for line in reversed(body.raw_lines) if line.strip() not in ("", "!")),
            None,
        ) != "end":
            raise ContractViolation("complete device config response is missing its end marker")

        slices = slice_running_config(
            body, device=request.device, section=scope.section.value, view=body.view
        )
        evidence = tuple(
            CapabilityEvidenceDraft(
                subject_key=slc.subject_key,
                fact=slc.fact,
                coverage=Coverage(
                    domain=slc.coverage_domain,
                    completeness=body.completeness,
                    negative_proof=self.negative_proof,
                ),
                config_epoch=body.config_epoch,
                state_epoch=body.state_epoch,
                origin=EvidenceOrigin.EXPLICIT_CONFIG,
                source_span=slc.source_span,
                source_config_digest=body.source_config_digest,
            )
            for slc in slices
        )
        coverage = Coverage(
            domain=scope.domain,
            completeness=body.completeness,
            negative_proof=self.negative_proof,
        )
        status = (
            EvidenceReadStatus.ACQUIRED
            if coverage.completeness is CoverageCompleteness.COMPLETE
            else EvidenceReadStatus.INCOMPLETE
        )
        return CapabilityReadResult(status=status, coverage=coverage, evidence=evidence)

    def validate_request(self, request: ReadRequest) -> None:
        self.requested_scope(request)

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        r"""把本能力产出的配置语义事实投影成可展示字段（纯函数）。

        设备配置切片有四种语义事实（见 `config_slicer`）：

        - `route_map_sequence`：路由策略条目。投影 `route_map`/`sequence`/
          **`action`**（PERMIT/DENY）、被引用的 **`match` 前缀列表名**、以及该
          策略的 **`policy_sequences`** 全貌；
        - `prefix_list`：前缀列表。投影 `name` 与 **`entries`**
          （sequence/action/prefix 明细）；
        - `bgp_peer`：邻居，投影 `peer`/`remote_as`；
        - `peer_policy_binding`：邻居↔策略绑定，投影 `peer`/`policy`/`direction`。

        `action`、`match` 与 `entries` 是 L4 能否定位到**具体配置条目**的关键字段；
        `policy_sequences`/`entries` 是列表，按 `limit` 裁剪并由 `omitted` 如实计数
        ——“这里还有没显示的条目”必须可见，不能悄悄丢。

        **匹配标识不随展示裁剪**：`match_tokens` 完整保留被引用前缀列表名与每个
        entry 的前缀，条目被裁掉不代表这条证据与目标无关。
        """
        fields: dict[str, JsonValue] = {}
        tokens: list[str] = []
        omitted = 0
        kind = fact.get("kind")

        def put(key: str, *, token: bool = True) -> None:
            value = fact.get(key)
            if isinstance(value, (str, int, bool)):
                fields[key] = value
                if token and isinstance(value, str):
                    tokens.append(value)

        # 身份与完整性字段（四种切片共享）。
        for key in ("kind", "device", "vrf", "afi_safi", "stage"):
            put(key)
        put("normalization_complete", token=False)

        if kind == "route_map_sequence":
            for key in ("route_map", "sequence", "action"):
                put(key, token=(key == "route_map"))
            match = fact.get("match")
            if isinstance(match, dict):
                match_kind = match.get("kind")
                match_name = match.get("name")
                if isinstance(match_kind, str):
                    fields["match_kind"] = match_kind
                if isinstance(match_name, str):
                    fields["match_name"] = match_name
                    tokens.append(match_name)
            sequences = fact.get("policy_sequences")
            if isinstance(sequences, list):
                ordered = sorted(int(item) for item in sequences if isinstance(item, int))
                visible = ordered[: max(limit, 0)]
                fields["policy_sequences"] = visible
                omitted += len(ordered) - len(visible)
        elif kind == "prefix_list":
            put("name")
            raw_entries = fact.get("entries")
            if isinstance(raw_entries, list):
                rows: list[tuple[bool, int, dict[str, JsonValue]]] = []
                for position, entry in enumerate(raw_entries):
                    if not isinstance(entry, dict):
                        continue
                    sequence = entry.get("sequence")
                    action = entry.get("action")
                    prefix = entry.get("prefix")
                    if (
                        not isinstance(sequence, int)
                        or not isinstance(action, str)
                        or not isinstance(prefix, str)
                    ):
                        continue
                    rows.append((
                        prefix.casefold() not in relevant,
                        position,
                        {"sequence": sequence, "action": action, "prefix": prefix},
                    ))
                    tokens.append(prefix)
                rows.sort(key=lambda item: (item[0], item[1]))
                visible = [row for _, _, row in rows[: max(limit, 0)]]
                fields["entries"] = visible
                omitted += len(rows) - len(visible)
        elif kind == "bgp_peer":
            put("peer")
            put("remote_as", token=False)
        elif kind == "peer_policy_binding":
            for key in ("peer", "policy", "direction"):
                put(key)
        return FactSummary(fields=fields, omitted=omitted, match_tokens=tuple(tokens))


def capability_parameters(capability: ReadCapability) -> dict[str, Any] | None:
    """Project built-in request models into the existing read proposal shape.

    This is descriptive metadata, not a native tool registration. Custom capabilities
    may expose their own ``parameters`` dictionary; absent metadata remains unknown.
    """
    declarations = {
        BgpRouteCapability: (BgpRouteScope, BgpRouteArgs, ("vrf", "afi_safi", "table")),
        IpRouteCapability: (IpRouteScope, IpRouteArgs, ("vrf", "afi_safi", "table")),
        BgpPeerStatusCapability: (BgpPeerScope, None, ("vrf", "afi_safi")),
        BgpPeerReadCapability: (BgpPeerSessionScope, BgpPeerArgs, ("vrf", "afi_safi")),
        LldpNeighborsCapability: (LldpNeighborsScope, None, ()),
        VrrpStatusCapability: (VrrpStatusScope, None, ()),
        DeviceConfigCapability: (DeviceConfigScope, ConfigSectionArgs, ()),
    }
    declaration = declarations.get(type(capability))
    if declaration is None:
        return getattr(capability, "parameters", None)

    scope_model, args_model, scope_fields = declaration
    scope_schema = scope_model.model_json_schema()
    args_schema = args_model.model_json_schema() if args_model else {
        "type": "object", "properties": {}, "additionalProperties": False,
    }
    definitions = args_schema.pop("$defs", {})
    definitions.update(scope_schema.get("$defs", {}))
    # ReadScope accepts the remaining dimensions, but these operations ignore them.
    scope_properties = ReadScope.model_json_schema()["properties"]
    for name in scope_fields:
        scope_properties[name] = scope_schema["properties"][name]
    if isinstance(capability, (BgpRouteCapability, IpRouteCapability)):
        table = scope_properties["table"]
        table["enum"].append("loc-rib" if isinstance(capability, BgpRouteCapability) else "ip-rib")
        args_schema["properties"]["semantics"] = {
            "type": "string",
            "enum": sorted(item.value for item in capability.supported_semantics),
            "default": PrefixQuerySemantics.EXACT_PREFIX.value,
        }
    scope = {
        "type": "object", "properties": scope_properties,
        "required": list(scope_fields), "additionalProperties": False,
        "description": "Fields not required by this operation are ignored by its validation.",
    }
    result: dict[str, Any] = {
        "type": "object",
        "description": (
            "Parameters within the existing read action: device, scope and args. "
            "The action protocol and host admission remain unchanged."
        ),
        "properties": {
            "device": scope_schema["properties"]["device"],
            "scope": scope,
            "args": args_schema,
        },
        "required": ["device"] + (["scope"] if scope_fields else [])
        + (["args"] if args_schema.get("required") else []),
    }
    if definitions:
        result["$defs"] = definitions
    if isinstance(capability, (BgpRouteCapability, IpRouteCapability)):
        result["description"] += " The prefix address family must match scope.afi_safi."
    if isinstance(capability, BgpRouteCapability):
        result["description"] += (
            " loc_rib (also loc-rib) forbids a non-null peer; per-peer tables require "
            "args.peer and support only exact_prefix semantics."
        )
        result["allOf"] = [{
            "if": {"properties": {"scope": {"properties": {"table": {
                "enum": ["loc_rib", "loc-rib"]
            }}, "required": ["table"]}}, "required": ["scope"]},
            "then": {"properties": {"args": {"properties": {"peer": {"type": "null"}}}}},
            "else": {"properties": {"args": {
                "required": ["peer"], "properties": {
                    "peer": {"type": "string"},
                    "semantics": {"const": PrefixQuerySemantics.EXACT_PREFIX.value},
                },
            }}},
        }]
    return result


def containerlab_capabilities() -> CapabilityRegistry:
    r"""当前装配的只读能力；没有注册能力时不能核定出有效策略。

    七项状态/配置能力：

    - `READ_BGP_ROUTE`：需要精确前缀与视图，是**检验**工具；读 Loc-RIB 以及
      逐 Peer 的 `adj_rib_out` / `adj_rib_in_pre_policy` / `adj_rib_in_post_policy`
      （Pilot-B）；
    - `READ_IP_ROUTE`：读 zebra IP RIB / Linux FIB，检验"路由是否已落地到
      路由表 / 转发平面"（Pilot-B）；
    - `READ_BGP_PEER_STATUS`：枚举邻居，是**发现**工具；
    - `READ_BGP_PEER`：读取一个已知邻居的会话状态，是**检验**工具；
    - `READ_DEVICE_CONFIG`：读取指定切片的设备运行配置（Step 2-a）；
    - `READ_LLDP_NEIGHBORS`：LLDP 邻接发现（Part-3；当前 FRR 镜像未集成
      lldpd，命令成功与否由传输层如实上报，空表不作"无链路"）；
    - `READ_VRRP_STATUS`：VRRP 实例表读取（Part-3；未运行时命令显式失败，
      空实例表不作"无 VRRP"）。
    """
    return CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version=PARSER_VERSION,
                semantic_model_version=SEMANTIC_MODEL_VERSION,
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            ),
            IpRouteCapability(
                parser_version=IP_ROUTE_PARSER_VERSION,
                semantic_model_version=IP_ROUTE_SEMANTIC_MODEL_VERSION,
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            ),
            BgpPeerStatusCapability(
                parser_version=PARSER_VERSION,
                semantic_model_version=PEER_SEMANTIC_MODEL_VERSION,
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            ),
            BgpPeerReadCapability(
                parser_version=PARSER_VERSION,
                semantic_model_version=PEER_SESSION_SEMANTIC_MODEL_VERSION,
            ),
            DeviceConfigCapability(
                parser_version=CONFIG_PARSER_VERSION,
                semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
            ),
            LldpNeighborsCapability(
                parser_version=LLDP_PARSER_VERSION,
                semantic_model_version=LLDP_SEMANTIC_MODEL_VERSION,
            ),
            VrrpStatusCapability(
                parser_version=VRRP_PARSER_VERSION,
                semantic_model_version=VRRP_SEMANTIC_MODEL_VERSION,
            ),
        ]
    )
