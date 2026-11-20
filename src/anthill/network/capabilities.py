"""Read operations and the semantics their adapters guarantee."""

import json
from collections.abc import Iterable
from typing import Annotated, ClassVar, Literal, Protocol

from pydantic import BeforeValidator, Field, IPvAnyNetwork, ValidationError, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import NegativeProofStatus
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.network import ReadRequest

READ_BGP_ROUTE = "READ_BGP_ROUTE"


class ReadCapability(Protocol):
    r"""已注册只读网络能力的协议接口（$\mathcal C_t$）。

    定义特定网络查询操作的操作标识以及该操作请求参数的校验规则。
    """

    @property
    def operation(self) -> str:
        r"""该能力对应的唯一操作标识符 $o \in \Sigma^{+}$。"""
        ...

    def validate_request(self, request: ReadRequest) -> None:
        r"""验证给定请求的作用域与参数是否满足本能力的 Schema 契约。

        Args:
            request: 待校验的读取请求。

        Raises:
            ContractViolation: 当请求参数缺失、类型不符或超出限定范围时。
        """
        ...


class CapabilityRegistry:
    r"""系统只读能力注册表（$\mathcal C_t$ 与 $\mathcal Q_t$ 约束载体）。

    维护系统中受支持的工具能力集合 $\mathcal C_t$。所有进入网关的请求必须
    在注册表中存在匹配的能力实现，以此保证查询的合法性与只读确定性。

    **不变量**

    1. **操作标识唯一**：不允许注册具有重复 `operation` 标识的能力。
    2. **封闭能力集**：未在注册表中的操作标识将被直接拒绝（抛出 `UnsupportedCapability`）。
    """

    def __init__(self, capabilities: Iterable[ReadCapability]) -> None:
        self._operations: dict[str, ReadCapability] = {}
        for capability in capabilities:
            if capability.operation in self._operations:
                raise ContractViolation(f"duplicate operation: {capability.operation}")
            self._operations[capability.operation] = capability

    @property
    def operations(self) -> frozenset[str]:
        r"""获取所有已注册的操作标识集合。"""
        return frozenset(self._operations)

    def get(self, operation: str) -> ReadCapability:
        r"""查找指定操作的能力对象。

        Args:
            operation: 操作标识字符串。

        Returns:
            对应的 `ReadCapability` 实例。

        Raises:
            UnsupportedCapability: 当该操作未在注册表中时。
        """
        try:
            return self._operations[operation]
        except KeyError:
            raise UnsupportedCapability(operation) from None


def _require_cidr(value: object) -> str:
    r"""强制校验字符串包含显式 CIDR 前缀长度斜杠。"""
    if isinstance(value, str):
        _, separator, length = value.partition("/")
        if separator and length.isascii() and length.isdecimal():
            return value
    raise ValueError("prefix must be a CIDR string")


type RoutePrefix = Annotated[IPvAnyNetwork, BeforeValidator(_require_cidr)]
"""严格要求显式 CIDR 斜杠表示法的 IP 网络前缀类型。"""


class BgpRouteArgs(StrictModel):
    r"""BGP 路由查询操作的操作参数（`args`）。

    Attributes:
        prefix: 待查询的目标精确网络前缀（如 `192.0.2.0/24`）。
    """

    prefix: RoutePrefix


class BgpRouteScope(BgpRouteArgs):
    r"""BGP 路由查询规范化后的完整多维确定性作用域。

    形式化表达为五元组：

    \[
    \sigma_{\mathrm{bgp}} = (d, v, \alpha, \theta, \mathrm{prefix})
    \]

    其中：
    - $d$ 为目标设备；
    - $v$ 为 VRF 标识；
    - $\alpha$ 为地址族（`ipv4` 或 `ipv6`）；
    - $\theta$ 为表类型（固定为 `loc_rib`）；
    - $\mathrm{prefix}$ 为严格对齐地址族的网络前缀。

    Attributes:
        device: 目标设备标识。
        vrf: VRF 标识。
        afi_safi: 地址族标识（`ipv4` 或 `ipv6`）。
        table: 表类型，当前固定为 `loc_rib`。
    """

    device: str = Field(min_length=1)
    vrf: str = Field(min_length=1)
    afi_safi: Literal["ipv4", "ipv6"]
    table: Literal["loc_rib"]

    @model_validator(mode="after")
    def validate_address_family(self) -> "BgpRouteScope":
        if self.afi_safi != f"ipv{self.prefix.version}":
            raise ValueError("prefix address family does not match afi_safi")
        return self

    @property
    def domain(self) -> str:
        r"""生成无歧义、规范化的证据覆盖域（Coverage Domain）唯一字符串。

        格式为标准紧凑 JSON 数组字符串：
        `["BGP_ROUTE", device, vrf, afi_safi, table, prefix]`
        """
        # Encode each dimension unambiguously, including the exact prefix.
        parts = ["BGP_ROUTE", self.device, self.vrf, self.afi_safi, self.table, str(self.prefix)]
        return json.dumps(parts, separators=(",", ":"))


class BgpRouteCapability(StrictModel):
    r"""BGP Loc-RIB 路由精确只读查询能力模型。

    定义 `READ_BGP_ROUTE` 操作的请求校验规则、解析器与语义版本契约、
    以及底层适配器所承诺的负向证明能力（`negative_proof`）。

    Attributes:
        parser_version: 该能力绑定的适配器回显解析器版本。
        semantic_model_version: 该能力关联的网络语义模型版本。
        negative_proof: 该能力适配器支持的否定证明状态（`CLOSED_WORLD`、`OPEN_WORLD`、`UNKNOWN`）。
    """

    operation: ClassVar[str] = READ_BGP_ROUTE
    selection: ClassVar[str] = "selected"
    parser_version: str = Field(min_length=1)
    semantic_model_version: str = Field(min_length=1)
    negative_proof: NegativeProofStatus = NegativeProofStatus.UNKNOWN

    def requested_scope(self, request: ReadRequest) -> BgpRouteScope:
        r"""从原始读取请求中提取并校验规范化的 `BgpRouteScope`。

        Args:
            request: 发起的网络只读请求。

        Returns:
            校验通过的 `BgpRouteScope` 规范化作用域。

        Raises:
            ContractViolation: 请求的参数或作用域无法满足 BGP 路由 Schema。
        """
        try:
            args = BgpRouteArgs.model_validate(request.args)
            table = request.scope.table
            return BgpRouteScope.model_validate(
                {
                    "prefix": str(args.prefix),
                    "device": request.device,
                    "vrf": request.scope.vrf,
                    "afi_safi": request.scope.afi_safi,
                    "table": "loc_rib" if table == "loc-rib" else table,
                }
            )
        except ValidationError as exc:
            raise ContractViolation(f"invalid {self.operation} request parameters") from exc

    def validate_request(self, request: ReadRequest) -> None:
        r"""校验读取请求参数合法性。"""
        self.requested_scope(request)
