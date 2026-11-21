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
from collections.abc import Iterable, Mapping
from typing import Any, ClassVar, Literal, Protocol

from pydantic import Field, ValidationError, field_validator, model_validator

from anthill.contracts.addressing import RoutePrefix as RoutePrefix
from anthill.contracts.base import StrictModel
from anthill.contracts.discovery import DiscoveryIntent
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    EvidenceReadStatus,
    NegativeProofStatus,
)
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence import Coverage
from anthill.contracts.network import ReadRequest
from anthill.evidence.coverage import can_prove_absence

READ_BGP_ROUTE = "READ_BGP_ROUTE"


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
    """

    subject_key: str = Field(min_length=1)
    fact: dict[str, Any] = Field(default_factory=dict)
    coverage: Coverage
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)
    origin: EvidenceOrigin


class CapabilityReadResult(StrictModel):
    r"""能力对一次成功观测载荷的完整解释结果。

    与 `EvidenceReadStatus` 对齐：即使载荷解析成功，也可能因为覆盖不完整或
    无法建立闭域缺失证明而返回 `INCOMPLETE`。此时 `evidence` 可以为空，
    但 `coverage` 仍应尽量保留，供上层决定是否继续取证。

    Attributes:
        status: 面向本次目标读取的取证状态。
        coverage: 本次观测的覆盖声明；解析失败或未产生覆盖时可为 `None`。
        evidence: 可提升为 `EvidenceRecord` 的事实草稿；无法形成确定事实时为空。
    """

    status: EvidenceReadStatus
    coverage: Coverage | None = None
    evidence: CapabilityEvidenceDraft | None = None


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

    required_parameters: ClassVar[tuple[str, ...]]
    # 执行前必须补齐的操作参数名（不含设备与作用域）。
    # 规划层据此判断能否发出请求；缺参数时不得猜测取值。

    parser_version: str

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
            self._operations[operation] = capability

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

    当前操作只接受一个精确 CIDR 前缀：

    \[
    a=(\mathrm{prefix}),
    \qquad
    \mathrm{prefix}\in\mathcal P_{\mathrm{CIDR}}.
    \]

    **参数不是作用域**

    - `prefix` 是被查询的目标路由条件，属于操作参数 `args`；
    - VRF、AFI/SAFI 与表种类属于 `ReadScope`，由 `BgpRouteScope` 与
      参数合并后统一校验。

    两者不能互相替代：只给前缀而缺少 VRF/AFI/表，无法确定查询的
    精确作用域；只给作用域而缺少前缀，也无法表达本次精确前缀查询。

    **不变量**

    1. **显式 CIDR**：`prefix` 必须带斜杠前缀长度；裸 IP 不会被静默
       推导为 `/32`，以免破坏路由身份与覆盖域的精确性。
    2. **封闭参数**：`StrictModel` 拒绝未声明的额外键，防止把自由文本
       或猜测字段传入适配器。
    3. **参数合法不等于覆盖完整**：本模型只校验请求形状，不证明查询
       结果完整或具备负向证明能力。

    Attributes:
        prefix: 待查询的目标精确网络前缀（如 `192.0.2.0/24`）。
    """

    prefix: RoutePrefix


class BgpRouteScope(BgpRouteArgs):
    r"""BGP 路由查询规范化后的完整多维确定性作用域。

    形式化表达为五元组：

    \[
    \sigma_{\mathrm{bgp}} = (d, v, \alpha, \theta, \mathrm{prefix})
    \in
    \Sigma^{+}\times\Sigma^{+}\times\{\mathrm{ipv4},\mathrm{ipv6}\}
    \times\{\mathrm{loc\_rib}\}\times\mathcal P_{\mathrm{CIDR}},
    \]

    其中：
    - $d$ 为目标设备；
    - $v$ 为 VRF 标识；
    - $\alpha$ 为地址族（`ipv4` 或 `ipv6`）；
    - $\theta$ 为表类型（当前固定为 `loc_rib`）；
    - $\mathrm{prefix}$ 为严格对齐地址族的网络前缀。

    **作用域语义**

    1. **五个维度共同确定查询范围**：缺少设备、VRF、AFI/SAFI 或表种类
       都不是“查所有”，而是无法构成一个合法的 `READ_BGP_ROUTE` 请求。
    2. **`None` 不是通配符**：`ReadScope` 中未声明的维度会在本模型校验时
       失败，而不是被 Gateway 猜测为默认 VRF 或默认表。
    3. **地址族严格匹配**：$\mathrm{prefix}$ 的 IP 版本必须与 $\alpha$
       一致；IPv4 前缀不能配 `ipv6`，反之亦然。
    4. **当前表类型封闭**：本版只支持 `loc_rib`；`requested_scope` 接受
       `loc-rib` 作为规范化别名，其他表（如 Adj-RIB-In）尚未声明。
    5. **域标识不是真值**：`domain` 只用于对齐 Claim/证据的覆盖作用域，
       不证明该作用域内一定存在或不存在路由。

    Attributes:
        device: 目标设备标识 $d$，必须非空。
        vrf: VRF 标识 $v$，必须非空。
        afi_safi: 地址族标识 $\alpha$，当前只允许 `ipv4` 或 `ipv6`。
        table: 表类型 $\theta$，当前固定为 `loc_rib`。
        prefix: 精确 CIDR 前缀，必须与 `afi_safi` 的地址族一致。
    """

    device: str = Field(min_length=1)
    vrf: str = Field(min_length=1)
    afi_safi: Literal["ipv4", "ipv6"]
    table: Literal["loc_rib"]

    @model_validator(mode="after")
    def validate_address_family(self) -> "BgpRouteScope":
        r"""校验前缀地址族与 `afi_safi` 严格一致。

        Raises:
            ValueError: 当前缀版本与 `afi_safi` 不匹配时；由 Pydantic
                转换为 `ValidationError`，再由能力层转为 `ContractViolation`。
        """
        if self.afi_safi != f"ipv{self.prefix.version}":
            raise ValueError("prefix address family does not match afi_safi")
        return self

    @property
    def domain(self) -> str:
        r"""生成无歧义、规范化的证据覆盖域（Coverage Domain）唯一字符串。

        格式为标准紧凑 JSON 数组字符串：

        ```text
        ["BGP_ROUTE", device, vrf, afi_safi, table, prefix]
        ```

        固定的字段顺序与紧凑编码使同一作用域在不同组件中产生完全相同的
        域标识，从而支持 `Coverage.domain`、`EvidenceRecord.subject_key`
        与 Claim 身份之间的精确对齐。

        Returns:
            规范化后的覆盖域字符串。

        Note:
            该字符串是作用域身份，不是“路由存在/不存在”的结论。
        """
        # 逐维编码并固定顺序，避免字符串拼接在设备/VRF 含分隔符时产生歧义。
        parts = ["BGP_ROUTE", self.device, self.vrf, self.afi_safi, self.table, str(self.prefix)]
        return json.dumps(parts, separators=(",", ":"))


class BgpRouteEntry(StrictModel):
    r"""`READ_BGP_ROUTE` 结果中的单条路由条目。

    **selected 响应契约**

    当前能力只承诺读取 Loc-RIB 中被优选（best/selected）的路由。因此：

    1. 适配器返回的每个条目都必须对应一条 selected 路由；
    2. `selected` 显式为 `False` 的条目不是本能力允许的结果，构造时直接失败；
    3. 该字段缺省为 `True`，表示“在该能力契约下，返回条目按定义就是 selected”。

    第 3 点不是把任意路径偷换成 selected，而是把“本操作只返回 selected”
    写成能力契约。若要读取任意候选路径，必须新增能力声明与相应证据语义。

    Attributes:
        prefix: 匹配的网络前缀。
        selected: 是否为 Loc-RIB 优选路径；本能力只接受 `True`。
    """

    prefix: RoutePrefix
    selected: Literal[True] = True

    @field_validator("selected", mode="before")
    @classmethod
    def require_selected_route(cls, value: object) -> object:
        r"""拒绝任何非 `True` 的选路标记，包括 `False`、`0`/`1` 与字符串。

        使用 `is True` 而不是真值判断，避免适配器把“非优选路径”或
        数值型标志混入 selected 结果。
        """
        if value is not True:
            raise ValueError("only selected routes are supported")
        return value


class BgpRouteResponse(StrictModel):
    r"""`READ_BGP_ROUTE` 适配器成功回显的规范化结果载荷契约。

    该模型是能力结果 Schema 的一部分，从解释器中收回能力层，确保
    “结果形状 + 查询语义”由同一声明拥有。

    **不变量**

    1. 实际采集作用域必须与请求作用域完全一致；
    2. `selection` 只能是 `selected`；本能力不支持 `any`；
    3. 每条路由条目都必须是 selected 路径；
    4. `completeness` 只描述本次覆盖，不自动等于闭域负向证明能力；
    5. Epoch 允许未知，但未知不能解释为与任意版本兼容。

    Attributes:
        scope: 适配器实际采集的 BGP 路由多维作用域。
        selection: 结果对应的选路语义；当前只允许 `selected`。
        routes: 采集到的路由条目列表。
        completeness: 覆盖完整度（`COMPLETE`、`PARTIAL`、`UNKNOWN`）。
        config_epoch: 设备当前的配置 Epoch 标识。
        state_epoch: 设备当前的运行状态 Epoch 标识。
    """

    scope: BgpRouteScope
    selection: Literal["selected"] = "selected"
    routes: list[BgpRouteEntry]
    completeness: CoverageCompleteness = CoverageCompleteness.UNKNOWN
    config_epoch: str | None = Field(default=None, min_length=1)
    state_epoch: str | None = Field(default=None, min_length=1)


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
    5. **当前只支持优选路由**：`selection = selected` 表示本能力只承诺读取
       Loc-RIB 中被优选的最佳路由；结果载荷也必须声明 `selection=selected`
       且每条路由为 selected。若要支持 `EXISTS(..., selection="any")`，
       需要新的能力声明与证据语义，不能直接复用本类。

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
    # 当前能力只承诺读取 Loc-RIB 中被优选（selected）的路由；
    # "any" 需要新的能力声明与相应证据语义。
    selection: ClassVar[str] = "selected"
    response_model: ClassVar[type[StrictModel]] = BgpRouteResponse
    evidence_kind: ClassVar[str] = "bgp-route"
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset()
    # 本能力不能用于发现：它必须知道精确前缀才能发出请求。
    # 因此“CE 上有哪些 BGP 邻居”不能靠重复调用 READ_BGP_ROUTE 来回答，
    # 也不能解释为“没有邻居”——那需要另一项枚举能力（P3-B）。
    required_parameters: ClassVar[tuple[str, ...]] = ("prefix",)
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
        (d,v,\alpha,\theta,\mathrm{prefix}),
        \]

        其中设备、VRF、AFI/SAFI 与表来自 `request.scope`，精确前缀来自
        `request.args`。任一必需维度缺失或类型不符都会失败，而不是被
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
        2. 结果作用域必须与请求作用域完全一致，且所有条目前缀必须等于请求前缀；
        3. `selection` 必须是 `selected`，路由条目必须是 selected 路径；
        4. 有路由 = 正向存在见证；无路由只有在
           `can_prove_absence(coverage, scope.domain)` 成立时才形成负向事实；
        5. 覆盖不完整时，即使工具执行成功，也返回 `INCOMPLETE`，不伪造缺失。

        Args:
            request: 原始 `READ_BGP_ROUTE` 请求。
            payload: 适配器上报的规范化结果载荷。

        Returns:
            包含取证状态、Coverage 与可选事实草稿的能力结果。

        Raises:
            ContractViolation: 请求作用域非法、载荷不符合结果 Schema、
                响应越界或选路语义不是 `selected` 时。
        """
        scope = self.requested_scope(request)
        try:
            body = BgpRouteResponse.model_validate(payload)
        except ValidationError as exc:
            raise ContractViolation("invalid BGP route response or request") from exc
        if body.selection != self.selection:
            raise ContractViolation(
                f"invalid BGP route response or request: selection must be {self.selection}"
            )
        if body.scope != scope or any(route.prefix != scope.prefix for route in body.routes):
            raise ContractViolation("response outside the exact route scope")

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
            evidence=CapabilityEvidenceDraft(
                subject_key=scope.domain,
                fact={"prefix": str(scope.prefix), "present": present},
                coverage=coverage,
                config_epoch=body.config_epoch,
                state_epoch=body.state_epoch,
                origin=EvidenceOrigin.OBSERVED_STATE,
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
        self.requested_scope(request)
