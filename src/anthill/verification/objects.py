r"""网络对象身份架构与作用域一致性校验（L3 Object Schema Registry）。

本模块实现了设计文档 4.3 节所述的 Object Schema Catalog（$\mathcal S_O$），
负责将未校验的原始字典对象引用（`ObjectRef`）转换为强类型的确定性网络对象身份（`ObjectIdentity`），
并严格校验 `ObjectRef` 与断言作用域 `ClaimScope` 之间的语义一致性与细化约束。
"""

import json
from collections.abc import Mapping
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, IPvAnyAddress, ValidationError, model_validator

from anthill.contracts.addressing import RoutePrefix
from anthill.contracts.base import StrictModel
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.errors import ContractViolation

type IPFamily = Literal["ipv4", "ipv6"]


def _require_name(value: object) -> str:
    r"""校验标识名称必须为无首尾空格的非空字符串。"""
    if isinstance(value, str) and value and value == value.strip():
        return value
    raise ValueError("name must be non-empty with no surrounding whitespace")


def _require_ip(value: object) -> object:
    r"""校验 IP 地址输入必须为无首尾空格的合法字符串或 IP 地址对象。"""
    if isinstance(value, (IPv4Address, IPv6Address)):
        return value
    if isinstance(value, str) and value and value == value.strip():
        return value
    raise ValueError("expected a valid IP address")


def _parse_decimal(value: object) -> int:
    r"""将十进制纯数字字符串或整数转换为合法整型值。"""
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    if type(value) is int:
        return value
    raise ValueError("expected a decimal integer")


def _normalize_family(value: object) -> object:
    r"""将常见的地址族名称归一化为标准的 'ipv4' 或 'ipv6'。"""
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_")
        if normalized in ("ipv4_unicast", "ipv6_unicast"):
            return normalized[:4]
        return normalized
    return value


def _normalize_table(value: object) -> object:
    r"""将路由表名称归一化（如 'loc-rib' 转换为 'loc_rib'）。"""
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_")
        return "loc_rib" if normalized == "loc_rib" else value
    return value


type IdentityName = Annotated[str, BeforeValidator(_require_name)]
r"""规范化的非空设备、VRF、接口或策略标识名称。"""

type IdentityNumber = Annotated[int, BeforeValidator(_parse_decimal)]
r"""规范化的整型数字标识（支持纯数字字符串与整数输入）。"""

type BgpFamily = Annotated[IPFamily, BeforeValidator(_normalize_family)]
r"""归一化后的 BGP 单播地址族（'ipv4' 或 'ipv6'）。"""

type LocRib = Annotated[Literal["loc_rib"], BeforeValidator(_normalize_table)]
r"""归一化后的 Loc-RIB 路由表类型。"""


class ObjectIdentity(StrictModel):
    r"""网络实体对象类型化身份的抽象基类。

    所有受管网络实体必须至少归属于一台明确的宿主设备（`device`）。
    不同实体类型在此基础上定义各自不可或缺的必需身份键集合。
    """

    device: IdentityName


class DeviceIdentity(ObjectIdentity):
    r"""一台具体网络设备的确定性身份。

    \[
    \iota_{\mathrm{device}} = d \in \Sigma^{+}
    \]

    **设备不是接口**

    `DEVICE` 的身份键只有 `device`，它标识“这台设备”，**不**标识它的任何端口。
    接口必须用 `INTERFACE` 身份（`device` + 接口名）表达：

    \[
    \iota_{\mathrm{device}}\neq\iota_{\mathrm{interface}} .
    \]

    否则同一个 `ObjectType` 会同时承担两种身份语义：在 L1 里是“某台设备”，
    在 L3 Checker 里又变成“需要接口名的具体端口”。用户报告“CE 与 ISP 相连”时
    确实没有接口信息，正确的表达是设备级连接（`REPORTED_CONNECTIVITY`），
    而不是一个缺接口名的 `INTERFACE`。

    **它不证明什么**

    设备身份不说明设备上存在哪些接口、也不说明它与谁相连；设备级关系只能说明
    “某来源报告这两台设备之间存在某种连接”，不能升级成接口级物理链路。
    """


class InterfaceIdentity(ObjectIdentity):
    r"""某台设备上的一个具体接口。

    \[
    \iota_{\mathrm{interface}}=(d,n)
    \]

    其中 $d$ 是宿主设备、$n$ 是接口名（`name`）。**设备不是接口**，接口也**不是**
    “设备上的所有接口”：缺少 `name` 的 `INTERFACE` 是对象**选择器**，不是完整身份，
    不能用于宣称某个确定对象的结论。

    **为什么不接受“只有 device 的 INTERFACE”**

    设备级连接线索应写成 `DEVICE` 端点 + `REPORTED_CONNECTIVITY`；若把它写成缺接口名
    的 `INTERFACE`，同一个类型就会同时表示“某台设备”和“某个端口”。本 Schema 因此把
    `name` 设为必需；缺键由 `ObjectSchemaRegistry` 报 `IncompleteObjectIdentity`，
    让调用方走对象发现，而不是把模糊引用升级成具体对象。
    """

    name: IdentityName


class BgpRouteIdentity(ObjectIdentity):
    r"""BGP Loc-RIB 路由条目的确定性唯一身份。

    **形式化定义**

    设 BGP 路由条目身份为五元组：

    \[
    \iota_{\mathrm{route}} = (d, v, \alpha, \theta, \mathrm{prefix})
    \in \Sigma^{+} \times \Sigma^{+} \times \{\mathrm{ipv4}, \mathrm{ipv6}\}
    \times \{\mathrm{loc\_rib}\} \times \mathcal P_{\mathrm{prefix}}
    \]

    其中：
    - $d$ 为宿主设备名称（`device`）；
    - $v$ 为 VRF 实例名称（`vrf`）；
    - $\alpha$ 为路由单播地址族（`afi_safi`）；
    - $\theta$ 为路由表类型（`table`，固定为 `loc_rib`）；
    - $\mathrm{prefix}$ 为严格对齐地址族且经过 CIDR 校验的路由网络前缀（`prefix`）。

    **不变量**
    1. **地址族严格匹配**：$\mathrm{prefix}$ 的 IP 版本（4 或 6）必须与 $\alpha$ 严格一致。
    2. **身份与状态解耦**：本身份模型只包含确定“断言哪条路由”所必须的键，
       不包含路由下一跳、AS_PATH、Local Preference 等可变状态属性。
    """

    vrf: IdentityName
    afi_safi: BgpFamily
    table: LocRib
    prefix: RoutePrefix

    @model_validator(mode="after")
    def validate_prefix_family(self) -> "BgpRouteIdentity":
        if self.afi_safi != f"ipv{self.prefix.version}":
            raise ValueError("prefix address family does not match afi_safi")
        return self

    @property
    def domain(self) -> str:
        r"""生成与 L2 BGP 路由覆盖域完全一致的规范化 JSON 域标识。

        格式严格对齐 `BgpRouteScope.domain`：
        `["BGP_ROUTE", device, vrf, afi_safi, table, prefix]`
        """
        parts = ["BGP_ROUTE", self.device, self.vrf, self.afi_safi, self.table, str(self.prefix)]
        return json.dumps(parts, separators=(",", ":"))


class BgpPeerIdentity(ObjectIdentity):
    r"""BGP 对等体（Neighbor 会话）的确定性唯一身份。

    **形式化定义**

    设 BGP Peer 身份为四元组：

    \[
    \iota_{\mathrm{peer}} = (d, v, \alpha, \mathrm{peer})
    \in \Sigma^{+} \times \Sigma^{+} \times \{\mathrm{ipv4}, \mathrm{ipv6}\}
    \times \mathcal A_{\mathrm{ip}}
    \]

    其中：
    - $d$ 为宿主设备名称（`device`）；
    - $v$ 为所属 VRF（`vrf`）；
    - $\alpha$ 为该邻居会话协商/使能的路由地址族（`afi_safi`）；
    - $\mathrm{peer}$ 为对等体 IP 地址（`peer`）。

    **关键语义（RFC 8950 / Transport 解耦）**
    BGP 对等体的底层传输层 IP 地址（`peer`）与会话承载的路由地址族（`afi_safi`）是正交的。
    例如可以通过 IPv4 对等体传输 IPv6 路由（IPv6 over IPv4 BGP），因此不强制要求
    `peer` 的 IP 版本与 `afi_safi` 相同。
    """

    vrf: IdentityName
    afi_safi: BgpFamily
    # The neighbor transport can use a different address family.
    peer: Annotated[IPvAnyAddress, BeforeValidator(_require_ip)]


class RoutingPolicyIdentity(ObjectIdentity):
    """A whole routing policy in one explicit evaluation scope.

    A policy identity is NOT the identity of any one route-map entry.
    """

    vrf: IdentityName
    afi_safi: BgpFamily
    stage: IdentityName
    policy_name: IdentityName

    @property
    def domain(self) -> str:
        return json.dumps(
            ["ROUTING_POLICY", self.device, self.vrf, self.afi_safi, self.stage, self.policy_name],
            separators=(",", ":"),
        )


class RouteMapEntryIdentity(ObjectIdentity):
    r"""路由策略节点（Route-Map / Policy-Statement 条目）的确定性唯一身份。

    由宿主设备、策略名称与条目序号（Sequence Number）唯一确定：

    \[
    \iota_{\mathrm{rule}} = (d, \mathrm{policy\_name}, \mathrm{sequence})
    \in \Sigma^{+} \times \Sigma^{+} \times \mathbb N^{+}
    \]

    序号必须为严格大于 0 的正整数（`gt=0`）。
    """

    policy_name: IdentityName
    sequence: IdentityNumber = Field(gt=0)


class VrrpInstanceIdentity(ObjectIdentity):
    r"""VRRP 虚拟路由器冗余协议实例的确定性唯一身份。

    由宿主设备、绑定接口、VRID 虚拟路由器 ID 与 IP 地址族确定：

    \[
    \iota_{\mathrm{vrrp}} = (d, \mathrm{interface}, \mathrm{vrid}, \mathrm{family})
    \in \Sigma^{+} \times \Sigma^{+} \times [1, 255] \times \{\mathrm{ipv4}, \mathrm{ipv6}\}
    \]

    VRID 必须落在标准协议合法取值区间 $[1, 255]$。
    """

    interface: IdentityName
    vrid: IdentityNumber = Field(ge=1, le=255)
    family: IPFamily


class BgpSessionState(StrEnum):
    r"""BGP 对等体会话状态枚举（RFC 4271 BGP Finite State Machine）。

    定义 BGP 邻居连接生命周期中的规范化会话状态：
    - `Idle`：初始状态，拒绝所有入向连接；
    - `Connect`：等待 TCP 连接建立；
    - `Active`：TCP 连接未能建立，尝试重试；
    - `OpenSent`：TCP 连接已建立，已发送 OPEN 报文；
    - `OpenConfirm`：已收到对端 OPEN 报文并发送 KEEPALIVE；
    - `Established`：BGP 会话正式建立，可正常交换 UPDATE 报文。

    **这是断言属性域，不是观测域**：设备还可能报告 `Deleted` 这类非 FSM 的短暂
    标记，它属于观测（`anthill.contracts.enums.BgpPeerState`），不进本枚举。
    把观测状态直接当属性取值，会让“邻居正在消失”变成一个合法断言值。
    """

    IDLE = "Idle"
    CONNECT = "Connect"
    ACTIVE = "Active"
    OPEN_SENT = "OpenSent"
    OPEN_CONFIRM = "OpenConfirm"
    ESTABLISHED = "Established"


_ATTRIBUTE_TYPES: Mapping[ObjectType, Mapping[str, type[StrEnum]]] = {
    ObjectType.BGP_PEER: {"session_state": BgpSessionState},
}


_DEFAULT_SCHEMAS: Mapping[ObjectType, type[ObjectIdentity]] = {
    ObjectType.DEVICE: DeviceIdentity,
    ObjectType.INTERFACE: InterfaceIdentity,
    ObjectType.BGP_ROUTE: BgpRouteIdentity,
    ObjectType.BGP_PEER: BgpPeerIdentity,
    ObjectType.ROUTE_MAP_ENTRY: RouteMapEntryIdentity,
    ObjectType.ROUTING_POLICY: RoutingPolicyIdentity,
    ObjectType.VRRP_INSTANCE: VrrpInstanceIdentity,
}
_SCOPE_FIELDS = ("device", "vrf", "afi_safi", "table")

#: 对象身份键 → `InvestigationTarget` 字段名的**显式**映射。
#:
#: 只有这里列出的键会被投影到目标上，键名不会跨对象类型复用：`INTERFACE.name`
#: 在这里改名为 `interface`，而 `ROUTE_MAP_ENTRY` 的 `name`（如果有）不会被
#: 误当成接口名，因为映射是按 `ObjectType` 查表的。
_TARGET_SELECTOR_FIELDS: Mapping[ObjectType, Mapping[str, str]] = {
    ObjectType.DEVICE: {},
    ObjectType.INTERFACE: {"name": "interface"},
    ObjectType.BGP_ROUTE: {
        "vrf": "vrf",
        "afi_safi": "afi_safi",
        "table": "table",
        "prefix": "prefix",
    },
    ObjectType.BGP_PEER: {"vrf": "vrf", "afi_safi": "afi_safi", "peer": "peer"},
    ObjectType.ROUTING_POLICY: {
        "vrf": "vrf",
        "afi_safi": "afi_safi",
        "stage": "stage",
        "policy_name": "policy_name",
    },
    ObjectType.ROUTE_MAP_ENTRY: {"policy_name": "policy_name", "sequence": "sequence"},
    ObjectType.VRRP_INSTANCE: {"interface": "interface", "vrid": "vrid", "family": "family"},
}


def investigation_selectors(
    object_type: ObjectType, identity: ObjectIdentity | Mapping[str, object]
) -> dict[str, object] | None:
    r"""把对象身份投影成 `InvestigationTarget` 的字段映射。

    投影只改字段名、不改语义：`vrid` / `sequence` 的取值交给
    `InvestigationTarget` 按与身份一致的约束（`vrid ∈ [1,255]`、`sequence > 0`）
    校验，不补默认值也不猜。

    Args:
        object_type: 对象所属类型。
        identity: 类型化身份，或已规范化的身份映射（`Claim.subject.identity`）。

    Returns:
        `{"device": ..., <目标字段>: <值>, ...}`；对象类型未登记投影规则时返回
        `None`，由调用方拒绝该目标，而不是猜一套默认映射。
    """
    fields = _TARGET_SELECTOR_FIELDS.get(object_type)
    if fields is None:
        return None
    dumped = (
        dict(identity.model_dump(mode="json"))
        if isinstance(identity, ObjectIdentity)
        else dict(identity)
    )
    if not isinstance(dumped.get("device"), str) or not dumped["device"]:
        # 没有宿主设备就构造不出精确目标；不猜设备，交由调用方走对象发现。
        return None
    selectors: dict[str, object] = {"device": dumped["device"]}
    for source, target_field in fields.items():
        if source not in dumped:
            # 身份模型与映射表不一致：这是开发期契约错误，不是“缺字段”。
            raise ContractViolation(
                f"{object_type.value}: identity has no selector key {source!r}"
            )
        selectors[target_field] = dumped[source]
    return selectors


class IncompleteObjectIdentity(ContractViolation):
    r"""对象身份缺失关键必需键异常（触发对象发现流程）。

    **核心设计原则（Section 4.3）**：
    “如果 Agent 尚不知 VRID，它应使用 ObjectSelector 先发现实例，不能随意猜一个主键补齐 Schema。”
    当提议的 `ObjectRef` 缺少必需身份键（如缺少 peer 或 vrid）时抛出此异常，
    其中保留了明确的 `missing_keys`，
    使调用方或上层编排器能明确发起对应的对象发现（Object Discovery）任务。

    Attributes:
        object_type: 发生缺失的对象类型。
        missing_keys: 缺失的必需身份键集合。
    """

    def __init__(self, object_type: ObjectType, missing_keys: frozenset[str]) -> None:
        self.object_type = object_type
        self.missing_keys = missing_keys
        keys = ", ".join(sorted(missing_keys))
        super().__init__(
            f"{object_type.value}: missing object identity keys: {keys}. Discover the object first."
        )


class ObjectSchemaRegistry:
    r"""网络对象身份规范注册表（L3 Object Schema Catalog，$\mathcal S_O$）。

    负责维护受支持网络实体对象的类型化 Schema，并提供权威的类型安全校验与作用域约束检查。

    **不变量与关键原则**

    1. **必需身份键完备性**：
       引用的对象必须包含对应 Schema 声明的所有必填身份键，缺失时抛出 `IncompleteObjectIdentity`；
       禁止 Agent 自行猜测未知的关键键值。

    2. **身份与可变状态严格分离**：
       `ObjectRef.identity` 中若包含 Schema 声明之外的额外键
       （如可变状态属性 `session_state`、`oper_status` 等），
       将被作为非法输入直接拒绝（抛出 `ContractViolation`）。

    3. **Claim Scope 细化与一致性约束（$\sigma_1 \sqsubseteq \sigma_2$）**：
       当断言附带 `ClaimScope` 时，Scope 声明的维度（若非空）必须与对象身份中的对应字段严格一致。
       两者在设备、VRF、地址族或表类型上发生冲突属于非法 Claim。
    """

    def __init__(self) -> None:
        self._schemas = dict(_DEFAULT_SCHEMAS)

    def register(self, object_type: ObjectType, schema: type[ObjectIdentity]) -> None:
        r"""注册新的对象类型身份 Schema。

        Args:
            object_type: 对象类型枚举标识。
            schema: 继承自 `ObjectIdentity` 的强类型模型类。

        Raises:
            ContractViolation: 当该对象类型已注册时。
        """
        if object_type in self._schemas:
            raise ContractViolation(f"duplicate object schema: {object_type.value}")
        self._schemas[object_type] = schema

    def validate_object(self, ref: ObjectRef, scope: ClaimScope | None = None) -> ObjectIdentity:
        r"""校验未结构化的对象引用 `ObjectRef`，并可选校验断言作用域的一致性。

        Args:
            ref: 待验证的对象引用实例。
            scope: 可选关联的断言作用域 `ClaimScope`。

        Returns:
            类型化、已完成规范化与值域检验的 `ObjectIdentity` 实例。

        Raises:
            IncompleteObjectIdentity: 当缺少必需身份键时。
            ContractViolation: 当存在未定义额外键、字段取值非法、或作用域发生冲突时。
        """
        schema = self._schemas.get(ref.object_type)
        if schema is None:
            raise ContractViolation(f"object type not registered: {ref.object_type.value}")

        required = {name for name, field in schema.model_fields.items() if field.is_required()}
        missing = required - ref.identity.keys()
        if missing:
            raise IncompleteObjectIdentity(ref.object_type, frozenset(missing))
        extra = ref.identity.keys() - schema.model_fields.keys()
        if extra:
            raise ContractViolation(f"unexpected object identity keys: {', '.join(sorted(extra))}")

        try:
            identity = schema.model_validate(ref.identity)
        except ValidationError as exc:
            details = ", ".join(
                f"{'.'.join(map(str, error['loc'])) or 'identity'}: {error['msg']}"
                for error in exc.errors()
            )
            raise ContractViolation(f"{ref.object_type.value}: {details}") from exc
        if scope is not None:
            self._validate_scope(identity, scope)
        return identity

    def validate_claim(self, claim: AtomicClaim) -> ObjectIdentity:
        r"""在谓词校验前，对 AtomicClaim 的主题（subject）与作用域（scope）执行一致性校验。

        Args:
            claim: 待校验的原子断言对象。

        Returns:
            校验通过的类型化对象身份。
        """
        return self.validate_object(claim.subject, claim.scope)

    def validate_attribute_value(self, object_type: ObjectType, attribute: str, value: str) -> str:
        r"""根据 Object Schema 校验目标对象的属性名及其预期取值合法性，并返回规范化字符串。

        **契约设计（Section 4.3 & 练习要求）**
        等值断言谓词（`EQUALS`）不能直接把用户/Agent 提供的任意属性和字符串盲目传给 Checker。
        必须经由本方法验证：
        1. 该对象类型是否确实拥有该属性
           （如 `BGP_PEER` 拥有 `session_state`，而 `BGP_ROUTE` 无此属性）；
        2. 传入的预期值是否属于该属性严格限定的值域（如 `BgpSessionState`）。
        3. 对合法输入执行大小写不敏感归一化（如 `"ESTABLISHED"` 归一化为 `"Established"`）。

        Args:
            object_type: 对象类型枚举。
            attribute: 待检查的属性名。
            value: 待检验的目标属性值字符串。

        Returns:
            归一化后的规范化属性值。

        Raises:
            ContractViolation: 当属性未知或属性值超出合法值域时。
        """
        value_type = _ATTRIBUTE_TYPES.get(object_type, {}).get(attribute)
        if value_type is None:
            raise ContractViolation(f"unknown attribute {attribute!r} for {object_type.value}")

        token = value.casefold()
        for member in value_type:
            if token in (member.name.casefold(), member.value.casefold()):
                return member.value
        raise ContractViolation(f"invalid value for {object_type.value}.{attribute}")

    @staticmethod
    def normalized_scope(identity: ObjectIdentity, scope: ClaimScope) -> ClaimScope:
        """Canonicalize a validated scope using only dimensions proven by the identity."""
        fields = identity.model_dump()
        values = scope.model_dump()
        for name in ("vrf", "afi_safi", "table"):
            if values[name] is None:
                values[name] = fields.get(name)
        if values["afi_safi"] is None and isinstance(identity, VrrpInstanceIdentity):
            values["afi_safi"] = identity.family
        values["afi_safi"] = _normalize_family(values["afi_safi"])
        values["table"] = _normalize_table(values["table"])
        return ClaimScope.model_validate(values)

    @staticmethod
    def _validate_scope(identity: ObjectIdentity, scope: ClaimScope) -> None:
        fields = identity.model_dump()
        for name in _SCOPE_FIELDS:
            supplied = getattr(scope, name)
            if supplied is None:
                continue
            try:
                _require_name(supplied)
            except ValueError as exc:
                raise ContractViolation(f"invalid claim scope {name}: {exc}") from exc

            expected = fields.get(name)
            if name == "afi_safi":
                supplied = _normalize_family(supplied)
                if isinstance(identity, VrrpInstanceIdentity):
                    expected = identity.family
            elif name == "table":
                supplied = _normalize_table(supplied)

            if expected is not None and supplied != expected:
                raise ContractViolation(f"claim scope {name} conflicts with object identity")


_DEFAULT_REGISTRY = ObjectSchemaRegistry()


def validate_object(ref: ObjectRef, scope: ClaimScope | None = None) -> ObjectIdentity:
    r"""使用内置全局注册表校验对象引用及作用域兼容性的快捷函数。

    Args:
        ref: 待验证的对象引用实例。
        scope: 可选关联的断言作用域。

    Returns:
        转换后的强类型 `ObjectIdentity` 实例。
    """
    return _DEFAULT_REGISTRY.validate_object(ref, scope)
