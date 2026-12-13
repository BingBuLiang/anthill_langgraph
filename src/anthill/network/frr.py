r"""Compile authorized network reads into fixed FRR and Linux command arguments."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network
from typing import Final

from anthill.network.read_types import (
    ConfigSection,
    PrefixQuerySemantics,
)
from anthill.contracts.errors import ContractViolation
from anthill.network.errors import UnsupportedCapability
from anthill.network.reads import (
    ReadRequest,
    ReadScope,
)

READ_BGP_PEER_STATUS: Final = "READ_BGP_PEER_STATUS"
READ_BGP_ROUTE: Final = "READ_BGP_ROUTE"
READ_BGP_PEER: Final = "READ_BGP_PEER"
READ_DEVICE_CONFIG: Final = "READ_DEVICE_CONFIG"
READ_LLDP_NEIGHBORS: Final = "READ_LLDP_NEIGHBORS"
READ_VRRP_STATUS: Final = "READ_VRRP_STATUS"
READ_IP_ROUTE: Final = "READ_IP_ROUTE"

SUPPORTED_OPERATIONS: Final = frozenset(
    {
        READ_BGP_PEER_STATUS,
        READ_BGP_ROUTE,
        READ_BGP_PEER,
        READ_DEVICE_CONFIG,
        READ_LLDP_NEIGHBORS,
        READ_VRRP_STATUS,
        READ_IP_ROUTE,
    }
)

# Version identifiers for previously recorded structured evidence.
PARSER_VERSION: Final = "containerlab-frr-v3"
SEMANTIC_MODEL_VERSION: Final = "bgp-route-v4"
IP_ROUTE_PARSER_VERSION: Final = "containerlab-frr-iproute-v1"
IP_ROUTE_SEMANTIC_MODEL_VERSION: Final = "ip-route-v1"
PEER_SEMANTIC_MODEL_VERSION: Final = "bgp-peer-v1"
PEER_SESSION_SEMANTIC_MODEL_VERSION: Final = "bgp-peer-session-v1"
CONFIG_PARSER_VERSION: Final = "containerlab-frr-config-v1"
CONFIG_SEMANTIC_MODEL_VERSION: Final = "frr-config-v1"
LLDP_PARSER_VERSION: Final = "containerlab-frr-lldp-v1"
LLDP_SEMANTIC_MODEL_VERSION: Final = "lldp-adjacency-v1"
VRRP_PARSER_VERSION: Final = "containerlab-frr-vrrp-v1"
VRRP_SEMANTIC_MODEL_VERSION: Final = "vrrp-instance-v1"

_DEFAULT_VRF: Final = "default"
_SUPPORTED_TABLE: Final = "loc_rib"
#: `READ_BGP_ROUTE` 在 Pilot-B 支持的四种 `RouteView`。`loc_rib` 是历史唯一视图；
#: 三种逐 Peer 视图（advertised-routes / received-routes / routes）各自读取**某个邻居**
#: 在该方向的完整集合，本地按查询语义过滤，因此必须携带 `args.peer`。
_BGP_ROUTE_TABLES: Final = frozenset(
    {"loc_rib", "adj_rib_out", "adj_rib_in_pre_policy", "adj_rib_in_post_policy"}
)
#: 实际要在 bgpd 里执行的 CLI 名词片段（在 ``neighbors <peer> …`` 之后、``json`` 之前）。
_VIEW_COMMANDS: Final = {
    "adj_rib_out": "advertised-routes",
    "adj_rib_in_pre_policy": "received-routes",
    "adj_rib_in_post_policy": "routes",
}
_PER_PEER_SEMANTICS: Final = frozenset(
    {
        PrefixQuerySemantics.EXACT_PREFIX,
        PrefixQuerySemantics.COVERING_PREFIXES,
        PrefixQuerySemantics.MORE_SPECIFIC_PREFIXES,
    }
)
#: `READ_IP_ROUTE` 支持的表种类：zebra IP RIB 与 Linux 主路由表（FIB）。
_IP_ROUTE_TABLES: Final = frozenset({"ip_rib", "fib"})
_IP_ROUTE_SEMANTICS: Final = frozenset(
    {PrefixQuerySemantics.EXACT_PREFIX, PrefixQuerySemantics.FULL_TABLE}
)
_PEER_AFI: Final = frozenset({"ipv4", "ipv6"})
_CLI_TOKEN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
@dataclass(frozen=True, slots=True)
class FrrCommand:
    r"""一条已编译的只读 FRR CLI 命令。

    Attributes:
        operation: 生成该命令的已注册操作标识。
        daemon: ``vtysh -d`` 的目标守护进程（如 ``bgpd``）；整机配置时为 ``None``。
        command: 完整 CLI 文本；由固定模板与已校验参数拼装，不接受外部自由文本。
        device: 目标设备标识，用于构造与请求作用域一致的结果载荷。
        prefix: 路由查询的精确前缀；非路由查询为 ``None``。
        vrf: 本次命令指定的 VRF。
            始终保留显式写法（含 ``default``），不依赖“省略即默认”的方言。
        afi_safi: 请求声明的地址族（``ipv4`` / ``ipv6``）。
            对单邻居详情它只是 Claim 上下文，不是 CLI 选择器。
        peer: 单邻居详情查询的目标邻居地址；其他操作为 ``None``。
        section: 配置查询的切片范围；非配置读取为 ``None``。
        semantics: 路由查询的前缀查询语义（``EXACT_PREFIX`` / ``COVERING_PREFIXES`` /
            ``MORE_SPECIFIC_PREFIXES`` / ``LONGEST_PREFIX_MATCH`` / ``FULL_TABLE``）；
            非路由查询为 ``EXACT_PREFIX``。解析器据此决定保留哪些前缀。
    """

    operation: str
    daemon: str | None
    command: str
    device: str
    prefix: IPv4Network | IPv6Network | None = None
    vrf: str = _DEFAULT_VRF
    afi_safi: str = "ipv4"
    peer: IPv4Address | IPv6Address | None = None
    section: ConfigSection | None = None
    semantics: PrefixQuerySemantics = PrefixQuerySemantics.EXACT_PREFIX
    #: 本次命令对应的 BGP 路由视图（`loc_rib` / `adj_rib_out` / …）或 `READ_IP_ROUTE`
    #: 的表种类（`ip_rib` / `fib`）。非路由类操作为 ``"loc_rib"``（不参与解释）。
    table: str = _SUPPORTED_TABLE
    #: 直接执行模式：为 ``True`` 时 `argv()` 返回命令字符串按空白切分后的原始参数
    #: （供 ``ip -j route …`` 这类非 vtysh 命令使用）。命令串来自固定模板，不含
    #: 任何用户自由文本，因此按空白切分是安全的。
    direct: bool = False

    def capture_scope(self) -> dict[str, str | None]:
        """Describe the source view separately from the requested prefix filter."""
        prefix = str(self.prefix) if self.prefix is not None else None
        if self.operation == READ_BGP_ROUTE:
            coverage = (
                "PEER_VIEW" if self.peer is not None else
                "PREFIX_AND_MORE_SPECIFICS" if " longer-prefixes " in self.command else
                "TABLE"
            )
        else:
            coverage = "TABLE" if self.direct or self.semantics is PrefixQuerySemantics.FULL_TABLE else "LOOKUP"
        return {
            "view": self.table, "vrf": self.vrf, "afi_safi": self.afi_safi,
            "peer": str(self.peer) if self.peer is not None else None,
            "capture": coverage,
            "capture_prefix": prefix if coverage in {"LOOKUP", "PREFIX_AND_MORE_SPECIFICS"} else None,
            "requested_prefix": prefix, "requested_semantics": self.semantics.value,
        }

    def argv(self) -> tuple[str, ...]:
        r"""返回容器内执行的固定 argv。

        - `direct` 为 True 时（如 ``ip -j route show table main``）：不经 vtysh，
          命令字符串按空白切分后原样执行；
        - daemon 为 None 时（如 show running-config 整机配置）：省略 -d 参数；
        - daemon 非 None 时（如 show running-config bgp）：带 -d <daemon>。
        """
        if self.direct:
            return tuple(self.command.split())
        if self.daemon is None:
            return ("vtysh", "-c", self.command)
        return ("vtysh", "-d", self.daemon, "-c", self.command)


def compile_read(request: ReadRequest) -> FrrCommand:
    r"""把只读请求编译为白名单内的 FRR 命令。

    Args:
        request: 已通过权限与能力校验的只读请求。

    Returns:
        可直接交给 `DockerExecTransport.exec_read_only` 的命令。

    Raises:
        UnsupportedCapability: 操作未注册，或作用域超出当前模板（非 Loc-RIB 表）。
        ContractViolation: 必需参数缺失、类型不符、VRF 名不是合法 CLI 标识符、
            AFI/SAFI 不合法、前缀地址族与 AFI 不一致，或前缀/邻居地址非规范形式。
    """
    if request.operation == READ_DEVICE_CONFIG:
        return _compile_device_config(request)

    if request.operation == READ_BGP_PEER:
        return _compile_peer(request)

    if request.operation == READ_LLDP_NEIGHBORS:
        if request.args:
            raise ContractViolation(f"{READ_LLDP_NEIGHBORS} does not accept arguments")
        # 命令串来自固定模板；`show lldp neighbor json` 由 vtysh 分发给已集成的
        # lldpd。作用域只有“设备”一个维度（无 VRF / AFI 维度）。镜像未启 lldpd
        # 时该命令回显不可识别，由解析层如实报错，不把“LLDP 不可用”当成“无链路”。
        return FrrCommand(
            READ_LLDP_NEIGHBORS,
            None,
            "show lldp neighbor json",
            request.device,
        )

    if request.operation == READ_VRRP_STATUS:
        if request.args:
            raise ContractViolation(f"{READ_VRRP_STATUS} does not accept arguments")
        # VRRP 只按设备读整张实例表（device + vrid + interface 维度在实例身份里）。
        # 镜像未启 vrrpd 时同样由解析层如实报错。
        return FrrCommand(
            READ_VRRP_STATUS,
            None,
            "show vrrp json",
            request.device,
        )

    scope = request.scope
    if scope.vrf is None:
        raise ContractViolation("BGP reads require an explicit VRF in scope")
    vrf = _cli_token(scope.vrf, "VRF")
    if scope.afi_safi is None:
        raise ContractViolation("BGP reads require an explicit AFI/SAFI in scope")
    if scope.afi_safi not in _PEER_AFI:
        raise ContractViolation(
            f"unsupported AFI/SAFI for BGP reads: {scope.afi_safi}"
        )

    if request.operation == READ_BGP_PEER_STATUS:
        if request.args:
            raise ContractViolation(f"{READ_BGP_PEER_STATUS} does not accept arguments")
        # 邻居摘要不按表划分：作用域里的 table 不参与该操作，也不会被用来解释结果。
        # VRF 保留显式写法（含 default）：作用域由已校验的 argv 决定，不依赖后退默认值。
        return FrrCommand(
            READ_BGP_PEER_STATUS,
            "bgpd",
            f"show bgp vrf {vrf} {scope.afi_safi} unicast summary json",
            request.device,
            vrf=vrf,
            afi_safi=scope.afi_safi,
        )

    if request.operation == READ_BGP_ROUTE:
        return _compile_bgp_route(request, vrf, scope)

    if request.operation == READ_IP_ROUTE:
        return _compile_ip_route(request, vrf, scope)

    raise UnsupportedCapability(f"{request.operation} has no Containerlab FRR template")


def _compile_bgp_route(
    request: ReadRequest, vrf: str, scope: ReadScope
) -> FrrCommand:
    r"""编译 `READ_BGP_ROUTE`：四种 `RouteView` 的只读命令。

    - `loc_rib`：读本机最优路由视图（历史行为不变）；
    - `adj_rib_out`：``neighbors <peer> advertised-routes json``；
    - `adj_rib_in_pre_policy`：``neighbors <peer> received-routes json``
      （设备需开启 inbound soft-reconfiguration，否则回显 warning，解析层归类为不支持）；
    - `adj_rib_in_post_policy`：``neighbors <peer> routes json``。

    逐 Peer 视图必须携带 `args.peer`；`loc_rib` 禁止携带。逐 Peer 视图统一读回
    该邻居方向的完整集合并用 `EXACT_PREFIX` 做本地成员判定（见 `_PER_PEER_SEMANTICS`）。

    Raises:
        ContractViolation: 表不在支持面、peer 缺失/多余、参数非法、
            前缀地址族与 AFI 不一致，或邻居地址非规范形式。
    """
    table = "loc_rib" if scope.table == "loc-rib" else scope.table
    if table is None:
        raise ContractViolation("BGP route reads require an explicit table in scope")
    if table not in _BGP_ROUTE_TABLES:
        raise ContractViolation(
            f"unsupported BGP route view {scope.table!r}; expected one of "
            + ", ".join(sorted(_BGP_ROUTE_TABLES))
        )
    # `compile_read` 入口已要求显式 AFI/SAFI；子函数内再窄化一次类型，
    # 避免把 ``str | None`` 喂进命令模板或 `_exact_prefix`。
    afi_safi = scope.afi_safi
    if afi_safi is None:
        raise ContractViolation("BGP reads require an explicit AFI/SAFI in scope")
    if set(request.args) not in (
        {"prefix"},
        {"prefix", "semantics"},
        {"prefix", "peer"},
        {"prefix", "semantics", "peer"},
    ):
        raise ContractViolation(
            f"{READ_BGP_ROUTE} accepts only the prefix, semantics and peer arguments"
        )
    prefix = _exact_prefix(request.args["prefix"], afi_safi)
    semantics = _route_semantics_arg(request.args.get("semantics"))

    if table == _SUPPORTED_TABLE:
        if "peer" in request.args:
            raise ContractViolation(
                f"{table} is the best-path selection result, not a per-peer view; "
                "the peer argument is not allowed"
            )
        if semantics in (
            PrefixQuerySemantics.COVERING_PREFIXES,
            PrefixQuerySemantics.LONGEST_PREFIX_MATCH,
            PrefixQuerySemantics.FULL_TABLE,
        ):
            # 覆盖 / 最长匹配 / 整表：读回整张 Loc-RIB 表，解析层按语义局部过滤。
            command = f"show bgp vrf {vrf} {afi_safi} unicast json"
        else:
            # 精确 / 更具体：读“<prefix> 及其更具体子前缀”视图，解析层按语义过滤。
            # 注意：`longer-prefixes` 只枚举更具体前缀，对 /32 退化为只含 /32 本身，
            # 因此除非请求语义就是 EXACT/MORE_SPECIFIC，否则宿主查询不能走此命令。
            command = (
                f"show bgp vrf {vrf} {afi_safi} unicast {prefix} longer-prefixes json"
            )
        return FrrCommand(
            READ_BGP_ROUTE,
            "bgpd",
            command,
            request.device,
            prefix,
            vrf,
            afi_safi,
            semantics=semantics,
            table=table,
        )

    if "peer" not in request.args:
        raise ContractViolation(
            f"{table} is a per-peer view; the peer argument is required"
        )
    peer = _exact_ip_address(request.args["peer"])
    if semantics not in _PER_PEER_SEMANTICS:
        raise ContractViolation(
            f"{table} reads the peer's full view; only these semantics are supported: "
            + ", ".join(sorted(semantics.value for semantics in _PER_PEER_SEMANTICS))
        )
    command = (
        f"show bgp vrf {vrf} {afi_safi} unicast neighbors {peer} "
        f"{_VIEW_COMMANDS[table]} json"
    )
    return FrrCommand(
        READ_BGP_ROUTE,
        "bgpd",
        command,
        request.device,
        prefix,
        vrf,
        afi_safi,
        peer,
        semantics=semantics,
        table=table,
    )


def _compile_ip_route(request: ReadRequest, vrf: str, scope: ReadScope) -> FrrCommand:
    r"""编译 `READ_IP_ROUTE`：zebra IP RIB / Linux FIB 的只读命令。

    - `ip_rib` + `EXACT_PREFIX`：`vtysh -d zebra -c "show ip route <prefix> json"`；
    - `ip_rib` + `FULL_TABLE`：`vtysh -d zebra -c "show ip route json"`；
    - `fib`：`ip -j route show table main`（全表枚举，恒为 `FULL_TABLE` 语义）。

    Pilot-B 只支持默认（IPv4）主 VRF / 主路由表，其他 VRF 显式拒绝而不是猜默认。
    `fib` 等价于“该前缀是否已安装进 Linux 转发平面”，与 BGP 视图无关。

    Raises:
        ContractViolation: 表种类或语义不支持、VRF 不是 default、参数非法、
            前缀地址族与 AFI 不一致。
    """
    if vrf != _DEFAULT_VRF:
        raise ContractViolation(
            f"{READ_IP_ROUTE} currently only reads the default VRF / main table, got {vrf!r}"
        )
    table = scope.table
    if table == "ip-rib":
        table = "ip_rib"
    if table is None:
        raise ContractViolation("IP route reads require an explicit table in scope")
    if table not in _IP_ROUTE_TABLES:
        raise ContractViolation(
            f"unsupported IP route table {scope.table!r}; expected one of "
            + ", ".join(sorted(_IP_ROUTE_TABLES))
        )
    # `compile_read` 入口已要求显式 AFI/SAFI；子函数内再窄化一次类型。
    afi_safi = scope.afi_safi
    if afi_safi is None:
        raise ContractViolation("BGP reads require an explicit AFI/SAFI in scope")
    if set(request.args) not in ({"prefix"}, {"prefix", "semantics"}):
        raise ContractViolation(
            f"{READ_IP_ROUTE} accepts only the prefix and semantics arguments"
        )
    prefix = _exact_prefix(request.args["prefix"], afi_safi)
    semantics = _route_semantics_arg(request.args.get("semantics"))
    if semantics not in _IP_ROUTE_SEMANTICS:
        raise ContractViolation(
            f"{READ_IP_ROUTE} for {table} supports only these semantics: "
            + ", ".join(sorted(semantics.value for semantics in _IP_ROUTE_SEMANTICS))
        )
    if table == "fib":
        # 全表喂给解析层做 dst 成员判定。`ip -j route get` 对缺席前缀会回退到默认
        # 路由，绝不能用来证明“没有路由”，因此 FIB 只支持全表枚举。
        return FrrCommand(
            READ_IP_ROUTE,
            None,
            "ip -j route show table main",
            request.device,
            prefix,
            vrf,
            afi_safi,
            semantics=semantics,
            table=table,
            direct=True,
        )
    if semantics is PrefixQuerySemantics.FULL_TABLE:
        command = "show ip route json"
    else:
        command = f"show ip route {prefix} json"
    return FrrCommand(
        READ_IP_ROUTE,
        "zebra",
        command,
        request.device,
        prefix,
        vrf,
        afi_safi,
        semantics=semantics,
        table=table,
    )


def _compile_device_config(request: ReadRequest) -> FrrCommand:
    r"""编译设备配置读取命令（READ_DEVICE_CONFIG）。

    - section='bgp' → vtysh -d bgpd -c "show running-config bgp"（daemon 视图，41 行）
    - section='all' → vtysh -c "show running-config"（集成视图，51 行）
    - 参数严格校验：section 必填且必须为 ConfigSection，禁止多余参数。
    """
    if not isinstance(request.args, dict):
        raise ContractViolation(f"{READ_DEVICE_CONFIG} args must be a dictionary")
    raw_section = request.args.get("section")
    if raw_section is None:
        raise ContractViolation(f"{READ_DEVICE_CONFIG} requires 'section' parameter")
    try:
        section = ConfigSection(raw_section)
    except (ValueError, TypeError) as exc:
        raise ContractViolation(f"invalid {READ_DEVICE_CONFIG} section: {raw_section!r}") from exc

    if set(request.args.keys()) != {"section"}:
        raise ContractViolation(f"{READ_DEVICE_CONFIG} accepts only the 'section' parameter")

    if section is ConfigSection.BGP:
        return FrrCommand(
            operation=READ_DEVICE_CONFIG,
            daemon="bgpd",
            command="show running-config bgp",
            device=request.device,
            section=section,
        )
    elif section is ConfigSection.ALL:
        return FrrCommand(
            operation=READ_DEVICE_CONFIG,
            daemon=None,
            command="show running-config",
            device=request.device,
            section=section,
        )
    raise UnsupportedCapability(f"unsupported config section: {section}")


def _compile_peer(request: ReadRequest) -> FrrCommand:
    r"""编译“精确读取某个邻居会话状态”的命令。

    **为什么不能复用邻居摘要**

    摘要回答“有哪些邻居”，不回答“这个邻居现在是什么状态”。用一次摘要命中某条
    记录去顶替精确查询，会把“集合里出现过它”偷换成“它现在处于该状态”。
    因此这是一个独立操作，必须带 ``peer`` 参数。

    **默认 VRF 用简写，非默认 VRF 用显式选择器**

    两种写法都来自 FRR 文档；不要求所有版本都接受 ``vrf default`` 统一写法。
    ``table`` 不参与：会话视图没有 RIB 维度。

    Raises:
        ContractViolation: 缺 VRF/AFI-SAFI、参数不是**恰好**一个 ``peer``、
            VRF 名不是合法 CLI 标识符，或邻居地址不是单个 IP。
    """
    scope = request.scope
    if scope.vrf is None:
        raise ContractViolation("BGP peer reads require an explicit VRF in scope")
    vrf = _cli_token(scope.vrf, "VRF")
    if scope.afi_safi is None:
        raise ContractViolation("BGP peer reads require an explicit AFI/SAFI in scope")
    if scope.afi_safi not in _PEER_AFI:
        raise ContractViolation(f"unsupported AFI/SAFI for {READ_BGP_PEER}: {scope.afi_safi}")
    if set(request.args) != {"peer"}:
        raise ContractViolation(f"{READ_BGP_PEER} requires exactly the peer argument")
    peer = _exact_ip_address(request.args["peer"])
    command = (
        f"show bgp neighbors {peer} json"
        if vrf == _DEFAULT_VRF
        else f"show bgp vrf {vrf} neighbors {peer} json"
    )
    return FrrCommand(
        READ_BGP_PEER,
        "bgpd",
        command,
        request.device,
        None,
        vrf,
        scope.afi_safi,
        peer,
    )


def config_body_digest(raw_lines: tuple[str, ...]) -> str:
    """Hash the normalized config body shared by the parser and capability."""
    return "sha256:" + hashlib.sha256("\n".join(raw_lines).encode("utf-8")).hexdigest()


def _cli_token(value: object, label: str) -> str:
    r"""校验一个将进入 CLI 命令串的标识符。

    命令虽然不经过 shell，但仍不能让空格、引号或分号进入 ``vtysh -c`` 的文本：
    那等于允许调用方在固定模板之后追加自己的命令片段。这里只放行标识符字符集。
    """
    if not isinstance(value, str) or _CLI_TOKEN.fullmatch(value) is None:
        raise ContractViolation(f"{label} is not a valid CLI identifier: {value!r}")
    return value


def _exact_ip_address(value: object) -> IPv4Address | IPv6Address:
    r"""校验并返回单个规范化 IP 地址（不接受前缀长度或掩码写法）。"""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ContractViolation("READ_BGP_PEER requires a single peer IP address")
    try:
        address = ip_address(value)
    except ValueError as exc:
        raise ContractViolation(f"invalid peer address: {value!r}") from exc
    if str(address) != value:
        # 例如 "192.000.002.001"：不静默改写成另一个地址，避免请求与回显对不上。
        raise ContractViolation(f"peer address is not canonical: {value!r}")
    return address



def _exact_prefix(value: object, afi_safi: str) -> IPv4Network | IPv6Network:
    r"""校验并返回规范化精确前缀；地址族必须与 `afi_safi` 严格一致。

    `afi_safi` 决定前缀的合法地址族：IPv6 前缀配 `ipv4`（或反之）是作用域自相矛盾，
    直接拒绝，避免“声明 ipv4 却拿 ipv6 前缀”这类越界请求进入命令模板。
    """
    if not isinstance(value, str) or "/" not in value:
        raise ContractViolation("READ_BGP_ROUTE requires a CIDR prefix argument")
    try:
        network = ip_network(value, strict=True)
    except ValueError as exc:
        raise ContractViolation(f"invalid CIDR prefix: {value!r}") from exc
    if afi_safi != f"ipv{network.version}":
        raise ContractViolation(
            f"prefix address family {network.version} does not match afi_safi "
            f"{afi_safi}: {value!r}"
        )
    if str(network) != value:
        # 例如 192.0.2.1/24：主机位未清零，不能静默改写成 192.0.2.0/24。
        raise ContractViolation(f"prefix must be canonical and have clear host bits: {value!r}")
    return network


def _route_semantics_arg(value: object) -> PrefixQuerySemantics:
    r"""规范化 `READ_BGP_ROUTE` 请求中的查询语义参数。

    Args:
        value: `request.args["semantics"]` 的原始值；缺省为 `EXACT_PREFIX`，
            收到 `PrefixQuerySemantics` 枚举成员或规范化字符串均可。

    Returns:
        规范化的 `PrefixQuerySemantics`。

    Raises:
        ContractViolation: 值不是已知语义时。绝不把未知语义静默降级成精确查询——
            那会把一次“应该查覆盖”的请求错当成“只查精确”，重现退化查询陷阱。
    """
    if value is None:
        return PrefixQuerySemantics.EXACT_PREFIX
    if isinstance(value, PrefixQuerySemantics):
        return value
    if isinstance(value, str):
        try:
            return PrefixQuerySemantics(value)
        except ValueError as exc:
            raise ContractViolation(f"unknown prefix query semantics: {value!r}") from exc
    raise ContractViolation(f"invalid prefix query semantics: {value!r}")
