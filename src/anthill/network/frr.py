r"""Containerlab 内 FRR CLI 的只读命令模板与回显解析。

本模块是“设备命令执行”的白名单层：

1. **命令由模板生成**：调用方只能提供已注册的 ``operation`` 与结构化参数
   （VRF、表、前缀），不能提交任意 CLI 文本；
2. **参数严格校验**：VRF、AFI/SAFI、表与 CIDR 前缀必须显式且符合模板能力，
   ``None`` 不被当作通配符，主机位未清零的前缀直接拒绝；
3. **回显归一化**：把 FRR JSON 回显转换成与现有能力契约一致的载荷
   （``READ_BGP_ROUTE`` 对齐 ``BgpRouteResponse``），无法确认作用域时
   抛错而不是伪造“不存在”。

**当前支持的读操作（作用域参数化）**

================= =================================================================
operation         Containerlab 内执行的命令（固定 argv，``<vrf>`` 与 ``<afi>`` 由请求作用域决定）
================= =================================================================
``READ_BGP_PEER_STATUS``  ``show bgp vrf <vrf> <afi> unicast summary json``
``READ_BGP_ROUTE``        ``show bgp vrf <vrf> <afi> unicast <prefix> longer-prefixes json``
``READ_BGP_PEER``         ``show bgp neighbors <peer> json``（default VRF）
``READ_BGP_PEER``         ``show bgp vrf <vrf> neighbors <peer> json``（非默认 VRF）
``READ_LLDP_NEIGHBORS``   ``show lldp neighbor json``（设备级，无 VRF/AFI 维度）
``READ_VRRP_STATUS``      ``show vrrp json``（设备级，无 VRF/AFI 维度）
================= =================================================================

- ``<vrf>`` 保留显式写法（含 ``default``）：``vrf default`` 是合法且受支持的
  作用域，不依赖“把默认 VRF 省略掉”的方言；
- ``<afi>`` 取 ``ipv4`` / ``ipv6``；路由查询的前缀地址族必须与 AFI 一致；
- 实验环境“默认只读 default VRF / IPv4”是**部署层**的默认作用域
  （``anthill.case.application.LAB_QUERY_SCOPE``），不是本模板的系统级硬限制：
  本模板接受任意合法 VRF 标识符与两种地址族，能不能读仍由授权与预算决定。

以上命令都通过 ``vtysh -d bgpd -c <command>`` 在目标容器内执行。

**作用域维度按视图区分**

邻居摘要枚举的是“这台设备在该 VRF / AFI-SAFI 下配置的邻居”，不按表划分，因此
``table`` 不是该操作的必需维度；路由前缀视图则必须声明 ``table``（当前只有
Loc-RIB）。单邻居详情同样是“会话视图”，没有表维度。三者的 `ReadScope` 形状相同，
但“可以省略的维度”不同。

**单邻居详情为什么按 VRF 分两种写法**

FRRouting 文档给出的是 ``show bgp neighbors <peer> json``，带 VRF 时使用显式选择器
``show bgp vrf <vrf> neighbors <peer> json``。不强制所有版本都接受
``vrf default`` 这种统一写法：默认 VRF 用已文档化的简写，非默认 VRF 用显式选择器。
命令串属于适配器知识，通用契约只记 ``READ_BGP_PEER`` + ``{"peer": ...}``。

**AFI/SAFI 与单邻居详情的关系**

``show bgp neighbors <peer> json`` 读的是 BGP 会话状态，CLI 不接受 AFI/SAFI 选择器。
因此作用域里的 ``afi_safi`` 只是 Claim 上下文，不构成“该地址族已使能/正在交换路由”
的证据。这一点写在能力与 Checker 的文档里，不靠命令名暗示。

**运行前必须在目标镜像上验证（已实测）**

命令语法有文档依据，但**不等于**目标 FRR 版本一定接受、也不等于 JSON 字段名与形状
符合本模块的假设。上线前须在真实 Containerlab 镜像上跑
``python -m anthill.network.lab_smoke --peer <ip>`` 逐项核对；解析器遇到任何不符
一律失败（``DEVICE_OUTPUT_UNRECOGNISED``），不猜字段、不补默认值。

2026-11-22 在已部署的 ``ebgp-evidence-p0`` / ``frrouting/frr`` 上实测：

- ``show bgp neighbors 192.0.2.6 json`` **被接受**，但回显是**以邻居地址为顶层键**
  的对象 ``{"192.0.2.6": {"bgpState": "Active", ..., "lastResetDueTo": "Waiting for NHT"}}``，
  既没有顶层 ``peer`` 字段，也没有 ``lastResetReason``。最初按“``peer`` 字段回显”写的
  解析器因此如实报了 ``DEVICE_OUTPUT_UNRECOGNISED``，现已按实测形状修正。
- ``show bgp vrf default neighbors 192.0.2.6 json`` 在该镜像上也被接受、形状相同；
  但默认 VRF 仍用文档化简写，不依赖所有版本都接受 ``vrf default``。
- ``show bgp vrf blue neighbors 192.0.2.6 json``（不存在的 VRF）返回 ``{}``，
  解析器以“无 Peer 身份”失败关闭，**不会静默回落到 default VRF 的数据**。
  作用域由 argv 保证这件事，因此在真实设备上得到了验证。

这正是本节要求先跑一次冒烟的原因：**文档里的命令语法不等于回显结构**。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network
from typing import Any, Final

from anthill.contracts.enums import (
    BgpPeerState,
    ConfigSection,
    CoverageCompleteness,
    PrefixQuerySemantics,
)
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.network import (
    BGP_PRE_POLICY_TABLE,
    ReadRequest,
    ReadScope,
    bgp_route_selection,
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

# 能力声明使用的版本标识：前者约束回显解析，后者约束语义解释。
# 修改规范化结果的语义契约（输入集合收窄、字段含义变更、字段增删改、缺值语义变化）时
# 必须同步提升 PARSER_VERSION，否则旧证据会被错误复用；单纯新增兼容输入形态且
# 归一化后字段与含义不变时不升级（参见《开发规范：版本语义与语义模型装配》§1）。
#
# v2：引入前缀查询语义维度（PrefixQuerySemantics）并把它纳入覆盖域。宿主前缀
# （/32、/128）的读取从“退化精确查询”改为“覆盖前缀语义”，空结果的语义发生
# 实质变化，故两个版本号都必须提升——旧证据（v1、无语义域）不得被复用。
#
# v3（Pilot-B）：`READ_BGP_ROUTE` 由 Loc-RIB 扩展到全部四种 `RouteView`——逐 Peer
# 的 `adj_rib_out`（advertised-routes）、`adj_rib_in_pre_policy`（received-routes，
# 依赖 inbound soft-reconfiguration）与 `adj_rib_in_post_policy`（routes / accepted）。
# 新增 `READ_IP_ROUTE`（zebra IP RIB / Linux FIB）。逐 Peer 视图的规范化结果现在携带
# Peer 选择子并进入覆盖域，且出现整集合枚举形状（``advertisedRoutes`` /
# ``receivedRoutes``），因此 PARSER_VERSION 与 SEMANTIC_MODEL_VERSION 必须提升——
# 旧证据（无 Peer 段、仅 Loc-RIB）不得在视图语义变化后被复用。设备侧无法提供某视图
# （如 inbound soft-reconfiguration 未开启）时，解析层显式归类为不支持
# （`RouteViewUnsupported`），绝不解释成“路由未收到”。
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

_PEER_STATES: Final = frozenset(state.value for state in BgpPeerState)
# 单一定义源：适配器接受的会话状态与能力层解析共用同一个枚举，避免两处漂移。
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
#: 每种 `RouteView` 的 FRR JSON 集合键。`adj_rib_in_post_policy` 与 `loc_rib` 都叫
#: ``routes``，但前者是“该 Peer 被受理的路径”，后者是“本机最优路径”，二者靠
#: `command.table` 区分，绝不含混。
_VIEW_COLLECTION_KEYS: Final = {
    "loc_rib": "routes",
    "adj_rib_out": "advertisedRoutes",
    "adj_rib_in_pre_policy": "receivedRoutes",
    "adj_rib_in_post_policy": "routes",
}
#: 逐 Peer 视图支持精确、覆盖、更具体三种语义：`advertised-routes` / `received-routes` /
#: `routes` 返回的是“该邻居方向的完整集合”，本地按查询语义过滤后回答“目标前缀是否在该
#: 集合里 / 是否有覆盖 / 是否有更具体”。这与 Loc-RIB 的 ``longer-prefixes`` 子树查询不同，
#: 没有“/32 退化查询”陷阱。`COVERING_PREFIXES` 让“目标主机是否在某条已通告/已受理
#: 覆盖路由里”（如 10.10.10.10/32 ⊆ 10.10.10.0/24）可以直接取证，避免把“精确 /32 不在
#: 集合”误读成“没人通告该地址”。`FULL_TABLE` 会让“整集合非空”被误读成“目标存在”，
#: 不纳入 Pilot-B 支持面（见 `_parse_route_view` 文档）。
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
_AFI_LABEL: Final = {"ipv4": "ipv4-unicast", "ipv6": "ipv6-unicast"}

#: 设备侧无法提供某个 BGP 路由视图时的显式异常（如 inbound soft-reconfiguration
#: 未开启导致 ``received-routes`` 不可用）。它**不是**“没有路由”：适配器据此把
#: 观测归类为 `UNSUPPORTED` / BLOCKED，解释器不生成任何存在性事实。
class PeerNotFound(Exception):
    """FRR explicitly reports that the requested peer is absent in this view/VRF."""


class RouteViewUnsupported(Exception):
    r"""该视图在当前设备/配置下不可用；绝不能解释为“路由未收到”。"""

    def __init__(self, reason: str) -> None:
        super().__init__(f"BGP route view unavailable: {reason}")
        self.reason = reason

#: 允许进入 vtysh 命令串的 VRF 名。
#:
#: 命令是固定模板拼装后交给 ``vtysh -c`` 的单参数，不经过 shell；但仍不能让
#: 空格、引号或控制字符进入 CLI 文本——那会把“一个只读查询”变成“客户端自己
#: 拼了一条命令”。因此只接受标识符字符集，长度设上限，且必须以字母或数字开头。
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
        vrf: 本次命令实际作用到的 VRF；解析器据此复核回显作用域。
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


def parse_read(command: FrrCommand, raw: bytes) -> dict[str, Any]:
    r"""把 FRR 回显解释为能力载荷。

    - ``READ_DEVICE_CONFIG``：通过文本解析通道提取规范化配置正文与摘要；
    - 其他操作：通过 JSON 解析通道提取对应结构化载荷。

    Args:
        command: 产生该回显的命令。
        raw: 容器内命令的标准输出。

    Returns:
        - ``READ_DEVICE_CONFIG``：与 ``ConfigSnapshotResponse`` 对齐的配置载荷；
        - ``READ_BGP_PEER_STATUS``：邻居摘要载荷；
        - ``READ_BGP_ROUTE``：与 ``BgpRouteResponse`` 对齐的路由载荷；
        - ``READ_BGP_PEER``：与 ``BgpPeerDetailResponse`` 对齐的单邻居载荷。

    Raises:
        ValueError: 回显格式不合法、作用域头无法确认或字段不符合设备契约。
            调用方必须把它记为“设备回显不可识别”，不能解释为“不存在”。
    """
    if command.operation == READ_DEVICE_CONFIG:
        return parse_device_config(command, raw)

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("device output is not valid JSON") from exc

    if command.operation == READ_VRRP_STATUS:
        # `show vrrp json` 的顶层形状是实例数组，不是对象；在“必须为 JSON 对象”
        # 检查之前分派，避免合法数组被当成不可识别的回显。
        return _parse_vrrp_status(command, payload)

    if command.operation == READ_IP_ROUTE and command.table == "fib":
        # `ip -j route show table main` 的顶层形状也是 JSON **数组**；同样必须
        # 在“必须为 JSON 对象”检查之前分派，否则 FIB 全表回显永远不可识别。
        return _parse_fib(command, payload)

    if not isinstance(payload, dict):
        raise ValueError("device output is not a JSON object")

    # Only the explicit FRR warning for an individually requested peer is conclusive.
    # Empty objects can also indicate an absent VRF, and arbitrary warnings are errors.
    if (
        command.peer is not None
        and command.operation in {READ_BGP_PEER, READ_BGP_ROUTE}
        and set(payload) == {"warning"}
        and isinstance(payload["warning"], str)
        and payload["warning"].strip().casefold() == "no such neighbor in this view/vrf"
    ):
        raise PeerNotFound()

    if command.operation == READ_BGP_PEER_STATUS:
        return _parse_peer_summary(command, payload)
    if command.operation == READ_BGP_ROUTE:
        if command.prefix is None:
            raise ValueError("BGP route command has no compiled prefix")
        _reject_route_view_warnings(payload)
        if command.peer is not None:
            return _parse_route_view(command, payload)
        return _parse_bgp_route(command, payload)
    if command.operation == READ_IP_ROUTE:
        if command.prefix is None:
            raise ValueError("IP route command has no compiled prefix")
        return _parse_ip_rib(command, payload)
    if command.operation == READ_BGP_PEER:
        if command.peer is None:
            raise ValueError("BGP peer command has no compiled peer")
        return _parse_peer_detail(command, payload)
    if command.operation == READ_LLDP_NEIGHBORS:
        return _parse_lldp_neighbors(command, payload)
    raise ValueError(f"no parser for {command.operation}")


def config_body_digest(raw_lines: tuple[str, ...]) -> str:
    """Hash the normalized config body shared by the parser and capability."""
    return "sha256:" + hashlib.sha256("\n".join(raw_lines).encode("utf-8")).hexdigest()


def parse_device_config(command: FrrCommand, raw: bytes) -> dict[str, Any]:
    r"""把 FRR 文本配置回显解释为 ConfigSnapshotResponse 载荷。

    处理步骤（§5.4 - §5.6）：
    1. 解码 UTF-8，异常时抛出 ValueError（上层转为 DEVICE_OUTPUT_UNRECOGNISED）；
    2. 寻找 banner 分隔符 'Current configuration:'；
       若未找到，说明回显格式不合预期或 banner 无法识别，报 ValueError；
    3. 分隔前为 banner（含可能混入的 stderr 警告与 vtysh 提示），
       banner 之后的行为规范化配置正文 raw_lines；
       banner_offset 严格为 banner 包含的行数（满足 raw_line == line + banner_offset）；
    4. 检查正文完整性：以 end 结尾标 COMPLETE，否则标 PARTIAL；
    5. 计算 source_config_digest: sha256:<64hex>，对齐规范化正文；
    6. 提取 platform_version（如包含 frr version）；
    7. 确定 view: daemon 为 bgpd 时为 'bgpd'，否则为 'integrated-vtysh'。
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("device output is not valid UTF-8 text") from exc

    lines = text.splitlines()
    marker = "Current configuration:"
    marker_idx = None
    for i, line in enumerate(lines):
        if line.strip() == marker:
            marker_idx = i
            break

    if marker_idx is None:
        raise ValueError(f"device output has unrecognised banner: '{marker}' not found")

    banner_offset = marker_idx + 1
    raw_lines = tuple(lines[banner_offset:])

    has_end = False
    for line in reversed(raw_lines):
        s = line.strip()
        if not s or s == "!":
            continue
        if s == "end":
            has_end = True
        break

    completeness = (
        CoverageCompleteness.COMPLETE
        if (has_end and raw_lines)
        else CoverageCompleteness.PARTIAL
    )

    digest = config_body_digest(raw_lines)

    versions = {
        line.removeprefix("frr version ").strip()
        for raw_line in raw_lines
        if (line := raw_line.strip()).startswith("frr version ")
    }
    platform_version = next(iter(versions)) if len(versions) == 1 else None

    view = "bgpd" if command.daemon == "bgpd" else "integrated-vtysh"
    section_val = (
        command.section.value
        if command.section is not None
        else ("bgp" if command.daemon == "bgpd" else "all")
    )

    return {
        "section": section_val,
        "view": view,
        "daemon": command.daemon,
        "command": " ".join(command.argv()),
        "raw_lines": raw_lines,
        "banner_offset": banner_offset,
        "source_config_digest": digest,
        "completeness": completeness.value,
        "config_epoch": None,
        "platform_version": platform_version,
        "diagnostics": (),
    }


def salvage_truncated_config(command: FrrCommand, raw: bytes) -> dict[str, Any] | None:
    r"""从被截断的配置回显中打捞完整闭合的配置块（§5.5）。

    规则：
    - 只保留完整闭合的配置块（块头到 exit / end 都在保留文本内）与顶层独立单行配置；
    - 未闭合块一律丢弃，标 PARTIAL；
    - 若未找到 banner 或一条完整语句都没有，返回 None。
    """
    try:
        text = raw.decode("utf-8", errors="ignore")
    except Exception:
        return None

    lines = text.splitlines()
    marker = "Current configuration:"
    marker_idx = None
    for i, line in enumerate(lines):
        if line.strip() == marker:
            marker_idx = i
            break

    if marker_idx is None:
        return None

    banner_offset = marker_idx + 1
    config_lines = lines[banner_offset:]
    if not config_lines:
        return None

    salvaged: list[str] = []
    current_block: list[str] = []
    in_block = False

    for line in config_lines:
        s = line.strip()
        if not s:
            if in_block:
                current_block.append(line)
            continue

        if s == "!":
            if in_block:
                current_block.append(line)
            else:
                salvaged.append(line)
            continue

        if line.startswith(" ") or line.startswith("\t"):
            if in_block:
                current_block.append(line)
            continue

        if s.startswith(("router bgp", "route-map ", "interface ")):
            in_block = True
            current_block = [line]
            continue

        if in_block:
            current_block.append(line)
            if s == "exit":
                salvaged.extend(current_block)
                current_block = []
                in_block = False
            continue

        if s == "end":
            salvaged.append(line)
        else:
            salvaged.append(line)

    if not salvaged:
        return None

    raw_lines = tuple(salvaged)
    digest = config_body_digest(raw_lines)
    view = "bgpd" if command.daemon == "bgpd" else "integrated-vtysh"
    section_val = (
        command.section.value
        if command.section is not None
        else ("bgp" if command.daemon == "bgpd" else "all")
    )

    return {
        "section": section_val,
        "view": view,
        "daemon": command.daemon,
        "command": " ".join(command.argv()),
        "raw_lines": raw_lines,
        "banner_offset": banner_offset,
        "source_config_digest": digest,
        "completeness": CoverageCompleteness.PARTIAL.value,
        "config_epoch": None,
        "platform_version": None,
        "diagnostics": ("salvaged_from_truncated_output",),
    }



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


def _prefix_from_command(command: FrrCommand) -> IPv4Network | IPv6Network:
    if command.prefix is None:
        raise ValueError("BGP route command has no compiled prefix")
    return command.prefix


def _parse_peer_summary(command: FrrCommand, payload: dict[str, Any]) -> dict[str, Any]:
    r"""解析 ``show bgp vrf <vrf> <afi> unicast summary json``。

    FRR 在不同版本中可能省略计数器字段，因此：

    - 计数器齐全且与 ``peers`` 数量一致 → ``COMPLETE``；
    - 计数器齐全但与 ``peers`` 数量不一致 → ``PARTIAL``（集合不完整）；
    - 计数器缺失 → ``UNKNOWN``（不能声称覆盖完整）。

    VRF / AFI 身份与 `_parse_peer_detail` 同一条纪律：回显给出 ``vrfName`` 时
    必须等于编译命令的 VRF（``command.vrf``）；未给出时不伪造“已确认”，作用域由
    已校验的 argv 保证。AFI 标签按 ``command.afi_safi`` 输出，peer 地址按地址族
    校验为规范 IPv4 或 IPv6。
    """
    _recheck_vrf_header(payload, "BGP summary", command.vrf)
    peers = payload.get("peers")
    if not isinstance(peers, dict):
        raise ValueError("BGP summary does not contain a peer collection")

    rows: list[dict[str, Any]] = []
    for address, row in peers.items():
        if not _canonical_peer_key(address):
            raise ValueError("BGP summary contains a non-canonical peer address")
        if (
            not isinstance(row, dict)
            or row.get("state") not in _PEER_STATES
            or type(row.get("remoteAs")) is not int
        ):
            raise ValueError(f"BGP summary peer {address} has an unexpected shape")
        rows.append({"peer": address, "remote_as": row["remoteAs"], "state": row["state"]})

    total = payload.get("totalPeers")
    displayed = payload.get("displayedPeers")
    if type(total) is int and type(displayed) is int:
        completeness = (
            CoverageCompleteness.COMPLETE
            if total == displayed == len(peers)
            else CoverageCompleteness.PARTIAL
        )
    else:
        total = displayed = None
        completeness = CoverageCompleteness.UNKNOWN

    router_id = payload.get("routerId")
    if router_id is not None and (
        not isinstance(router_id, str) or str(IPv4Address(router_id)) != router_id
    ):
        raise ValueError("BGP summary routerId is not a canonical IPv4 address")
    local_as = payload.get("localAS")
    if local_as is not None and type(local_as) is not int:
        raise ValueError("BGP summary localAS is not an integer")

    return {
        "vrf": command.vrf,
        "afi_safi": _AFI_LABEL[command.afi_safi],
        "router_id": router_id,
        "local_as": local_as,
        "peers": sorted(rows, key=lambda item: item["peer"]),
        "total_peers": total,
        "displayed_peers": displayed,
        "completeness": str(completeness),
    }


def _canonical_peer_key(address: object) -> bool:
    r"""邻居地址回显必须是**规范**的 IPv4 或 IPv6 地址（不带前缀长度）。

    规范化与 `_exact_ip_address` 同义，但这里是解析回显，不抛 `ContractViolation`：
    调用方用返回值决定是否整体拒绝这次回显。
    """
    if not isinstance(address, str) or not address:
        return False
    try:
        return str(ip_address(address)) == address
    except ValueError:
        return False


def _parse_peer_detail(command: FrrCommand, payload: dict[str, Any]) -> dict[str, Any]:
    r"""解析 ``show bgp [vrf <vrf>] neighbors <peer> json``。

    **回显形状以目标镜像实测为准**

    已部署的 Containerlab FRR 返回的是**以邻居地址为顶层键**的对象：

    ```json
    {"192.0.2.6": {"bgpState": "Active", "remoteAs": 65020,
                   "localAs": 65010, "lastResetDueTo": "Waiting for NHT", ...}}
    ```

    它没有 ``peer`` 字段，身份来自**唯一的顶层键**；重置原因字段叫
    ``lastResetDueTo``，不是 ``lastResetReason``。顶层对象里其余几十个计时器、
    统计与地址族字段一律忽略——它们不是本轮的事实契约，忽略不等于否认。

    另接受一种**显式回显身份**的兼容形态（``peer`` 字段 + 同层其它字段），供其它
    FRR 版本使用；两种形态都要求身份逐字等于被请求的地址。这不是按前缀猜字段：
    别名表是封闭的，改字段名必须显式改代码并评估版本影响。

    **三条不可放宽的复核**

    1. **Peer 身份对齐**：顶层键 / ``peer`` 字段必须存在且等于请求的地址。
       查询指定 Peer 却返回另一个 Peer 的状态，不能形成任何有效证据——
       这正是“精确查询”相对于“枚举后挑一条”的全部价值。顶层出现两个邻居键
       同样拒绝：那已经不是单 Peer 查询的回显了。
    2. **会话状态封闭**：``bgpState`` 必须存在且属于 `BgpPeerState`；
       缺失或未知取值一律失败，不能补成 ``Idle``。
    3. **VRF 仅在回显给出时复核**：单邻居详情不一定回显 ``vrfName``。
       给出时必须与编译命令使用的 VRF 一致；未给出时不伪造“已确认”，
       作用域由**已校验的 argv** 保证，而不是由回显文字保证。

    **为什么本次不提升 `PARSER_VERSION`**

    本次是**新增**对实测形状的识别，并为重置原因补一个显式别名；所有旧形状
    （``peer`` 回显 + ``lastResetReason``）的解释完全没变，归一化载荷的字段与
    语义也没变。旧证据不会被重新解释成别的意思。若将来**删除**某个形状，或
    让同一字段指向不同含义，就必须提升版本号，让旧证据因版本不符而停用。

    计数器与覆盖：单条详情就是本次请求的完整目标，解析成功即 ``COMPLETE``；
    截断回显由 `salvage_truncated_read` 产出 ``PARTIAL``，不经过本函数。
    """
    if command.peer is None:
        raise ValueError("BGP peer command has no compiled peer")
    peer, body = _peer_detail_body(command, payload)

    vrf = body.get("vrfName")
    if vrf is not None:
        if not isinstance(vrf, str) or vrf != command.vrf:
            raise ValueError("BGP peer detail echoes a different VRF")
    vrf_id = body.get("vrfId")
    if vrf_id is not None and type(vrf_id) is not int:
        raise ValueError("BGP peer detail vrfId is not an integer")

    state = body.get("bgpState")
    if not isinstance(state, str) or state not in _PEER_STATES:
        # 状态是封闭枚举；缺失或自由文本都说明这次回显不能形成状态事实。
        raise ValueError("BGP peer detail does not report a recognised bgpState")

    remote_as = _optional_as(body, "remoteAs")
    local_as = _optional_as(body, "localAs")
    reason = _peer_reset_reason(body)

    return {
        "vrf": command.vrf,
        "afi_safi": _AFI_LABEL[command.afi_safi],
        "peer": peer,
        "bgp_state": state,
        "remote_as": remote_as,
        "local_as": local_as,
        # 空字符串不是“原因”，等价于设备没报告。
        "last_reset_reason": reason,
        "completeness": str(CoverageCompleteness.COMPLETE),
    }


#: 重置原因在不同 FRR 版本里的两个显式字段名。实测镜像用 ``lastResetDueTo``。
#: 这是一张封闭别名表，不是前缀匹配；两个字段同时出现且不一致时拒绝解析。
_PEER_RESET_KEYS: Final = ("lastResetDueTo", "lastResetReason")


def _peer_detail_body(command: FrrCommand, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    r"""把单邻居回显拆成 ``(peer, body)``，并在这一步完成身份对齐。

    优先按实测的键控形状解包；只有顶层显式带 ``peer`` 字段时才走兼容形态。
    任何“身份不唯一 / 身份不是字符串 / 身份不等于请求 / 记录体不是对象”的情况
    都失败，绝不从状态字段里反推身份。
    """
    requested = str(command.peer)
    if "peer" in payload:
        peer, body = payload["peer"], payload
    else:
        if len(payload) != 1:
            raise ValueError("BGP peer detail does not echo the peer identity")
        peer, body = next(iter(payload.items()))
        if not isinstance(body, dict):
            raise ValueError("BGP peer detail neighbour record is not an object")
    if not isinstance(peer, str) or peer == "":
        raise ValueError("BGP peer detail does not echo the peer identity")
    if peer != requested:
        raise ValueError(
            f"BGP peer detail reports {peer}, which is not the requested peer {command.peer}"
        )
    return peer, body


def _peer_reset_reason(body: dict[str, Any]) -> str | None:
    r"""读取重置原因：显式别名、封闭校验；空串与 ``None`` 都表示“没报告”。"""
    found: list[str | None] = []
    for key in _PEER_RESET_KEYS:
        if key not in body:
            continue
        value = body[key]
        if value is not None and not isinstance(value, str):
            raise ValueError(f"BGP peer detail {key} is not a string")
        found.append(value)
    if not found:
        return None
    if any(value != found[0] for value in found[1:]):
        raise ValueError("BGP peer detail reports conflicting reset reason fields")
    return found[0] or None


def _optional_as(payload: dict[str, Any], key: str) -> int | None:
    r"""读取可选 AS 号：缺失允许，出现则必须是 1..2^32-1 的整数。"""
    value = payload.get(key)
    if value is None:
        return None
    if type(value) is not int or not 1 <= value < 2**32:
        raise ValueError(f"BGP peer detail {key} is not a valid AS number")
    return value


def _route_in_semantics(
    semantics: PrefixQuerySemantics,
    target: IPv4Network | IPv6Network,
    network: IPv4Network | IPv6Network,
) -> bool:
    r"""判断路由键 `network` 是否属于请求语义要求的相对位置集合。

    Args:
        semantics: 本次查询的语义。
        target: 请求的目标前缀。
        network: 回显中的一条路由键。

    Returns:
        该路由是否应被纳入本语义的结果集合。整表视图里与目标无关的前缀
        返回 `False`（跳过而不是报错）；关系判断只在同族内良定义，跨族
        由调用方先以“回显不可识别”处理。
    """
    if semantics is PrefixQuerySemantics.EXACT_PREFIX:
        return network == target
    if semantics is PrefixQuerySemantics.MORE_SPECIFIC_PREFIXES:
        return network != target and _same_family_subnet(network, target)
    if semantics in (
        PrefixQuerySemantics.COVERING_PREFIXES,
        PrefixQuerySemantics.LONGEST_PREFIX_MATCH,
    ):
        # 覆盖语义：目标 ⊆ 路由（目标自身如 /32 被 /32 覆盖亦合法）。
        return _same_family_subnet(target, network)
    if semantics is PrefixQuerySemantics.FULL_TABLE:
        return True
    return False


def _parse_bgp_route(command: FrrCommand, payload: dict[str, Any]) -> dict[str, Any]:
    r"""解析 ``READ_BGP_ROUTE`` 回显并按查询语义过滤。

    两种命令形态（按请求语义选择）都返回 ``{vrfId, vrfName, ..., routes: {...}}``：

    - ``... unicast <prefix> longer-prefixes json``（`EXACT_PREFIX` & `MORE_SPECIFIC_PREFIXES`）
    - ``... unicast json``（`COVERING_PREFIXES`、`LONGEST_PREFIX_MATCH`、`FULL_TABLE`）

    **语义过滤**：只保留落在 `_route_in_semantics` 相对位置集合里的路由键做
    bestpath 校验。整表视图里的无关前缀被跳过而不是报错；`EXACT_PREFIX` 空结果
    在该前缀子树上权威（``COMPLETE``），`COVERING`/`FULL_TABLE` 空结果在整表上
    权威（表已全量读回时 ``COMPLETE``）。“选中路径”只由 ``bestpath`` 标记确认为
    ``true`` 的路径给出，不推断、不补默认值。

    VRF 身份沿用“回显给出才复核”的纪律：给出 ``vrfName`` 时须等于
    ``command.vrf``，未给出时不伪造确认；地址族由 ``command.afi_safi``
    决定，路由键的地址族必须与之一致（跨族回显直接拒绝）。
    """
    prefix = _prefix_from_command(command)
    _recheck_vrf_header(payload, "BGP prefix view", command.vrf)
    routes = payload.get("routes")
    if not isinstance(routes, dict):
        raise ValueError("BGP prefix view does not contain a route collection")

    # 子树视图（EXACT / MORE_SPECIFIC）读的是“<前缀> 及其更具体子前缀”：
    # 回显若出现目标子树之外的前缀，说明读到了错误的表/VRF，必须整体拒绝。
    # 整表视图（COVERING / LONGEST / FULL_TABLE）天然包含无关前缀，按语义跳过。
    subtree_scope = command.semantics in (
        PrefixQuerySemantics.EXACT_PREFIX,
        PrefixQuerySemantics.MORE_SPECIFIC_PREFIXES,
    )

    matched: list[IPv4Network | IPv6Network] = []
    for key, paths in routes.items():
        network = _canonical_network(key)
        if network.version != prefix.version:
            raise ValueError(
                "BGP prefix view returned a route of a different address family"
            )
        if subtree_scope and network != prefix and not _same_family_subnet(network, prefix):
            raise ValueError("BGP prefix view returned a route outside the requested subtree")
        if not _route_in_semantics(command.semantics, prefix, network):
            # 整表/覆盖视图里与目标相对位置无关的前缀：跳过，不属于本语义结果。
            continue
        if not isinstance(paths, list) or not paths:
            raise ValueError(f"BGP prefix view route {key} has no paths")
        for path in paths:
            if (
                not isinstance(path, dict)
                or not _route_network_matches(path, network)
                or type(path.get("prefixLen")) is not int
                or path["prefixLen"] != network.prefixlen
                or ("bestpath" in path and type(path["bestpath"]) is not bool)
            ):
                raise ValueError(f"BGP prefix view path for {key} is not recognisable")
            if path.get("bestpath") is not True:
                continue
            if path.get("valid") is not True:
                raise ValueError("selected BGP path is not valid; refusing to report it")
            matched.append(network)
            break

    if (
        command.semantics is PrefixQuerySemantics.LONGEST_PREFIX_MATCH
        and matched
    ):
        # 最长匹配语义只保留最具体（prefixlen 最大）的覆盖前缀。
        longest = max(network.prefixlen for network in matched)
        matched = [network for network in matched if network.prefixlen == longest]

    return {
        "scope": {
            "device": command.device,
            "vrf": command.vrf,
            "afi_safi": command.afi_safi,
            "table": command.table,
            "prefix": str(prefix),
            "semantics": command.semantics.value,
        },
        "selection": "selected",
        "routes": [{"prefix": str(network)} for network in matched],
        "completeness": str(CoverageCompleteness.COMPLETE),
    }


def _reject_route_view_warnings(payload: dict[str, Any]) -> None:
    r"""把 BGP 路由视图回显里的 ``warning`` 显式归类，绝不解释成“没有路由”。

    - ``warning`` 提到 inbound soft-reconfiguration：`received-routes` 需要设备开启
      inbound soft-reconfiguration；未开启时 FRR 返回该 warning。这不是“该前缀没被
      收到”，而是“该视图不可用”——抛 `RouteViewUnsupported`，适配器把它归为
      `UNSUPPORTED` / BLOCKED，不生成任何存在性事实。
    - 其他任何 warning（如 ``No such neighbor in this view/vrf``，即查询一个不在本
      VRF 或已消失的邻居）：同样不能当作空集合。抛 `ValueError`，整体归类为
      `DEVICE_OUTPUT_UNRECOGNISED`，由调用方按“这次读取失败”处理。
    """
    warning = payload.get("warning")
    if not isinstance(warning, str) or not warning:
        return
    lowered = warning.casefold()
    if "soft reconfiguration" in lowered:
        raise RouteViewUnsupported(lowered)
    raise ValueError(f"BGP route view warning: {warning}")


def _parse_route_view(command: FrrCommand, payload: dict[str, Any]) -> dict[str, Any]:
    r"""解析逐 Peer 的 BGP 路由视图（`adj_rib_out` / `adj_rib_in_pre_policy` /
    `adj_rib_in_post_policy`）。

    三种命令都返回“该邻居方向上的**完整集合**”：

    - `advertised-routes`：``{"advertisedRoutes": {...}}``（无 vrf 头）；
    - `received-routes`：``{"receivedRoutes": {...}}``（无 vrf 头）；
    - `routes`（accepted）：``{"routes": {...}}``（带 vrf 头）。

    语义是本地成员过滤（见 `_PER_PEER_SEMANTICS`），回答“目标前缀是否
    **在该集合里**（`EXACT_PREFIX`）／目标主机在某条覆盖路由里
    （`COVERING_PREFIXES`）／存在更具体的路由（`MORE_SPECIFIC_PREFIXES`）”。
    集合是整读，因此：

    - 匹配前缀出现在集合里 → 正向见证（``present=True``，返回所有匹配前缀）；
    - 没有任何匹配前缀 → 该方向上**确实没有（满足该语义的）前缀**，配 `COMPLETE`
      与 `CLOSED_WORLD` 能力即可构成负向证明；
    - 集合里与目标无关的其他前缀**不是错误**（逐 Peer 视图天然是完整集合），
      直接跳过，不做子树拒绝。

    `COVERING_PREFIXES` 尤其用于“邻居确实通告/受理了某条覆盖该主机的路由”
    （如 10.10.10.10/32 ⊆ 10.10.10.0/24）：它不会把“精确 /32 不在集合”误读成
    “没人通告该地址”。

    **为什么不像 Loc-RIB 那样逐路径校验 bestpath/valid**

    `advertised-routes` / `received-routes` 的条目只有 ``appliedStatusSymbols``，
    没有 ``bestpath`` / ``valid`` 布尔；`routes`（accepted）才有。集合键出现与否
    才是“是否在该视图”的判据。对 `adj_rib_in_post_policy` 我们仍要求至少存在一条
    `valid` 且 `bestpath` 的路径，因为“被受理”能力契约只承诺 selected 路径。

    Args:
        command: 编译后的逐 Peer 路由视图命令（`command.peer` / `command.table`
            均已设置）。
        payload: 已解析的 JSON 回显对象。

    Returns:
        与 `BgpRouteResponse` 对齐的载荷（`scope` 带 `peer` 段）。
    """
    table = command.table
    if command.peer is None:
        raise ValueError("BGP route view command has no compiled peer")
    collection_key = _VIEW_COLLECTION_KEYS.get(table)
    if collection_key is None or table == "loc_rib":
        raise ValueError(f"not a per-peer route view: {table}")
    _recheck_vrf_header(payload, f"BGP {table} view", command.vrf)
    routes = payload.get(collection_key)
    if not isinstance(routes, dict):
        raise ValueError(
            f"BGP {table} view does not contain a {collection_key!r} collection"
        )
    prefix = _prefix_from_command(command)
    prefix_str = str(prefix)

    matched: list[str] = []
    for key, value in routes.items():
        try:
            network = _canonical_network(key)
        except ValueError:
            if table == BGP_PRE_POLICY_TABLE:
                raise ValueError("unrecognised prefix in received-routes view") from None
            # 集合里一条畸形键不影响成员判定；跳过不整体失败。
            continue
        if network.version != prefix.version:
            # 异族前缀与目标无关，正常跳过。
            continue
        if not _route_view_key_matches(command.semantics, network, prefix):
            continue
        if not _recognised_route_view_entry(table, value, network):
            # 匹配前缀出现了，但条目形状不认识：不能猜，整体放弃这次回显。
            raise ValueError(f"BGP {table} view path for {key} is not recognisable")
        matched.append(str(network))

    selection = bgp_route_selection(table)
    route_fields = {"selected": None} if table == BGP_PRE_POLICY_TABLE else {}
    routes_out = [
        {"prefix": str(network), **route_fields} for network in sorted(set(matched))
    ]
    return {
        "scope": {
            "device": command.device,
            "vrf": command.vrf,
            "afi_safi": command.afi_safi,
            "table": table,
            "peer": str(command.peer),
            "prefix": prefix_str,
            "semantics": command.semantics.value,
        },
        "selection": selection,
        "routes": routes_out,
        "completeness": str(CoverageCompleteness.COMPLETE),
    }


def _route_view_key_matches(
    semantics: PrefixQuerySemantics,
    network: IPv4Network | IPv6Network,
    prefix: IPv4Network | IPv6Network,
) -> bool:
    r"""判断逐 Peer 视图集合中的单条前缀是否满足请求声明的相对位置语义。

    与能力层的 `_route_matches_semantics` 语义一致（本地过滤用途）：

    - `EXACT_PREFIX`：集合键 == 目标；
    - `COVERING_PREFIXES`：目标 ⊆ 集合键（目标主机在某条覆盖路由里）；
    - `MORE_SPECIFIC_PREFIXES`：集合键 ⊂ 目标（存在更具体路由）。
    """
    if semantics is PrefixQuerySemantics.EXACT_PREFIX:
        return network == prefix
    if semantics is PrefixQuerySemantics.MORE_SPECIFIC_PREFIXES:
        return network != prefix and _same_family_subnet(network, prefix)
    if semantics is PrefixQuerySemantics.COVERING_PREFIXES:
        return _same_family_subnet(prefix, network)
    return False


def _recognised_route_view_entry(
    table: str, value: Any, network: IPv4Network | IPv6Network
) -> bool:
    r"""判断逐 Peer 视图里某条前缀对应的值是否是已识别形状。

    - `adj_rib_out`：单对象；``prefixLen`` 为整数且等于网络前缀长度。
    - `adj_rib_in_pre_policy`：单对象**或**路径数组。FRR 对 ``received-routes``
      的形状随发行有差异——2026-11-27 在 f1v2 实测（FRR 8.4_git）是**单对象**
      （``addrPrefix``/``prefixLen``/``network``/``nextHop``/``path``/
      ``appliedStatusSymbols``，无 vrf 头）；早期 8.x 也有版本按路径数组回显。
      两种形状都表达“该前缀在收到的集合里”，都接受；形状不能识别则整体失败，
      不猜。目标前缀在集合里就是 pre-policy 存在见证，无需 valid/bestpath。
    - `adj_rib_in_post_policy`：路径数组；要求至少一条 ``valid`` 且 ``bestpath`` 的
      “被受理”路径，其 ``network`` 与键一致（能力契约只承诺 selected 路径）。
    """
    if table == "adj_rib_out":
        if not isinstance(value, dict):
            return False
        return (
            type(value.get("prefixLen")) is int
            and value["prefixLen"] == network.prefixlen
            and value.get("network") == str(network)
        )
    if table == "adj_rib_in_pre_policy":
        if isinstance(value, list):
            return any(
                isinstance(path, dict) and _route_network_matches(path, network)
                for path in value
            )
        if isinstance(value, dict):
            return (
                type(value.get("prefixLen")) is int
                and value["prefixLen"] == network.prefixlen
                and value.get("network") == str(network)
            )
        return False
    if table == "adj_rib_in_post_policy":
        if not isinstance(value, list) or not value:
            return False
        for path in value:
            if not isinstance(path, dict) or not _route_network_matches(path, network):
                continue
            if path.get("bestpath") is True and path.get("valid") is True:
                return True
        return False
    return False


def _parse_ip_rib(command: FrrCommand, payload: dict[str, Any]) -> dict[str, Any]:
    r"""解析 zebra IP RIB 回显（``show ip route [<prefix>] json``）。

    形状（2026-11-27 实测，CE）：

    ```json
    {}                                        # <prefix> 不存在的精确查询
    {"10.20.20.0/24": [ { "prefix":"10.20.20.0/24", "prefixLen":24,
                          "protocol":"bgp", "selected":true, "installed":true, ...} ]}
    ```

    **空对象 ≠ 查询失败**：`show ip route <prefix> json` 在没有该前缀时返回 ``{}``，
    对精确前缀查询是**权威的缺失信号**（zebra 只回显匹配的路由）。配合
    `COMPLETE` 覆盖与 `CLOSED_WORLD` 能力，可构成负向证明。

    - `EXACT_PREFIX`：回显键必须等于请求前缀（zebra 只回显精确匹配）；出现其它前缀
      说明读错了表，整体拒绝。
    - `FULL_TABLE`：回显是整张 RIB，键为所有前缀；逐键验证并全部纳入结果。
    """
    prefix = _prefix_from_command(command)
    _recheck_vrf_header(payload, "IP RIB", command.vrf)

    if command.semantics is PrefixQuerySemantics.EXACT_PREFIX:
        if not payload:
            routes_out: list[dict[str, Any]] = []
        else:
            if set(payload.keys()) != {str(prefix)}:
                raise ValueError("IP RIB exact-prefix query echoed a different prefix")
            paths = payload.get(str(prefix))
            if not _zebra_rib_paths_recognised(paths, prefix):
                raise ValueError(f"IP RIB path for {prefix} is not recognisable")
            routes_out = [{"prefix": str(prefix)}]
    elif command.semantics is PrefixQuerySemantics.FULL_TABLE:
        routes_out = []
        for key, paths in payload.items():
            network = _canonical_network(key)
            if network.version != prefix.version:
                raise ValueError("IP RIB full table returned a route of a different family")
            if not _zebra_rib_paths_recognised(paths, network):
                raise ValueError(f"IP RIB full table path for {key} is not recognisable")
            routes_out.append({"prefix": str(network)})
    else:
        raise ValueError(f"unsupported IP RIB semantics: {command.semantics.value}")

    return {
        "scope": {
            "device": command.device,
            "vrf": command.vrf,
            "afi_safi": command.afi_safi,
            "table": command.table,
            "prefix": str(prefix),
            "semantics": command.semantics.value,
        },
        "selection": "selected",
        "routes": routes_out,
        "completeness": str(CoverageCompleteness.COMPLETE),
    }


def _zebra_rib_paths_recognised(
    paths: Any, network: IPv4Network | IPv6Network
) -> bool:
    r"""zebra IP RIB 的一个前缀值必须是**非空**路径数组，且每条路径形状可识别。

    zebra 的 ``show ip route json`` 路径**没有** BGP 视图里的 ``network`` 字段，
    而是用 ``prefix``（完整 CIDR 字符串）+ ``prefixLen`` 标识路由（2026-11-27
    实测 CE）。因此这里用 zebra 自己的字段匹配，不复用 BGP 的 ``_route_network_matches``。

    只验证身份字段（``prefix`` 匹配 + ``prefixLen`` 为整数且等于前缀长度）。
    不要求显式 ``selected``：zebra 的 ``show ip route json`` 返回的就是最终 RIB
    （最优路径已收敛），前缀键出现即“该前缀在 RIB 里”。FIB 是否安装是
    `fib` 表（``ip -j route``）的管辖范围，不在这里推断。
    """
    if not isinstance(paths, list) or not paths:
        return False
    for path in paths:
        if (
            not isinstance(path, dict)
            or path.get("prefix") != str(network)
            or type(path.get("prefixLen")) is not int
            or path["prefixLen"] != network.prefixlen
        ):
            return False
    return True


def _parse_fib(command: FrrCommand, payload: Any) -> dict[str, Any]:
    r"""解析 Linux 主路由表 FIB（``ip -j route show table main``）。

    回显是一个 JSON **数组**：

    ```json
    [{"dst":"default","gateway":"172.20.20.1","dev":"eth0","flags":[]},
     {"dst":"10.20.20.0/24","nhid":15,"gateway":"192.0.2.6","dev":"eth2",
      "protocol":"bgp","metric":20,"flags":[]}, ...]
    ```

    **`ip route get` 不能用于证明缺失**：对缺席前缀它会回退到默认路由并成功退出，
    产生“可达”假象。因此 FIB 只支持全表枚举（``show table main``），由本函数做
    ``dst`` 成员判定。`EXACT_PREFIX` 空结果在整表上权威，配 `CLOSED_WORLD`
    可构成负向证明。

    主路由表的默认路由以 ``dst == "default"`` 出现（等价于 ``0.0.0.0/0``，与 zebra
    IP RIB 一致）；归一化成 ``0.0.0.0/0`` 后参与成员判定与枚举，不能被当成
    “无法识别”或直接丢弃——默认路由是否安装是转发平面的真实事实。
    """
    prefix = _prefix_from_command(command)
    if not isinstance(payload, list):
        raise ValueError("FIB output is not a JSON array of routes")
    dsts: list[str] = []
    for item in payload:
        if not isinstance(item, dict) or not isinstance(item.get("dst"), str):
            raise ValueError("FIB route entry is not recognisable")
        dst = item["dst"]
        dsts.append("0.0.0.0/0" if dst == "default" else dst)
    if command.semantics is PrefixQuerySemantics.EXACT_PREFIX:
        routes_out = [{"prefix": str(prefix)}] if str(prefix) in dsts else []
    elif command.semantics is PrefixQuerySemantics.FULL_TABLE:
        routes_out = []
        for dst in dsts:
            network = _canonical_network(dst)
            if network.version != prefix.version:
                raise ValueError("FIB full table returned a route of a different family")
            routes_out.append({"prefix": str(network)})
    else:
        raise ValueError(f"unsupported FIB semantics: {command.semantics.value}")

    return {
        "scope": {
            "device": command.device,
            "vrf": command.vrf,
            "afi_safi": command.afi_safi,
            "table": command.table,
            "prefix": str(prefix),
            "semantics": command.semantics.value,
        },
        "selection": "selected",
        "routes": routes_out,
        "completeness": str(CoverageCompleteness.COMPLETE),
    }


def _route_network_matches(
    path: dict[str, Any], network: IPv4Network | IPv6Network
) -> bool:
    address = str(network.network_address)
    # FRR 8.4 can echo the CIDR in network along with a separate bare prefix.
    return path.get("network") == address or (
        path.get("network") == str(network) and path.get("prefix") == address
    )


def _recheck_vrf_header(payload: dict[str, Any], label: str, vrf: str) -> None:
    r"""回显若给出 VRF 身份，必须与编译命令的 VRF 一致；未给出时不伪造确认。

    与 `_parse_peer_detail` 同一条纪律：单次回显不一定带 ``vrfName``，因此
    只在**给出**时复核是否等于编译命令的 VRF；``vrfId`` 出现则必须是整数。
    作用域由已校验的 argv 保证，而不是由回显文字保证。
    """
    echoed = payload.get("vrfName")
    if echoed is not None:
        if not isinstance(echoed, str) or echoed != vrf:
            raise ValueError(f"{label} reports a different VRF")
    id_echoed = payload.get("vrfId")
    if id_echoed is not None and type(id_echoed) is not int:
        raise ValueError(f"{label} vrfId is not an integer")


# --------------------------------------------------------------------------
# 截断回显的“可证明完整单条记录”打捞
# --------------------------------------------------------------------------

#: 单次打捞最多接受的路径条目数。截断回显本应是短前缀视图；上限只用于防止
#: 病态输入把解析拖成无界循环，不参与语义判断。
_MAX_SALVAGED_PATHS: Final = 64

_VRF_NAME_PATTERN: Final = re.compile(r'"vrfName"\s*:\s*"([^"]*)"')
_VRF_ID_PATTERN: Final = re.compile(r'"vrfId"\s*:\s*(-?\d+)')
# 单邻居详情的字段级打捞：只接受**被引号闭合**的字符串值。被截断的值不闭合，
# 因此不会匹配——这正是不用 `\d+` 打捞 AS 号的原因（`65001` 被切成 `650` 时
# 仍然“像个数字”，会被静默当成另一个 AS）。
# 实测 FRR 的顶层键就是 Peer 地址，且必须出现在保留文本的最前面：嵌套对象
# （`gracefulRestartInfo` / `messageStats` 等）也带 `{`，不能用行首缩进猜顶层。
_PEER_DETAIL_KEY_PATTERN: Final = re.compile(r'\A\s*\{\s*"([^"]+)"\s*:\s*\{')
_PEER_FIELD_PATTERN: Final = re.compile(r'"peer"\s*:\s*"([^"]*)"')
_PEER_STATE_FIELD_PATTERN: Final = re.compile(r'"bgpState"\s*:\s*"([^"]*)"')
_PEER_RESET_FIELD_PATTERN: Final = re.compile(
    r'"(?:lastResetDueTo|lastResetReason)"\s*:\s*"([^"]*)"'
)


def salvage_truncated_read(command: FrrCommand, raw: bytes) -> dict[str, Any] | None:
    r"""从**被截断**的回显中打捞“能证明自身完整”的单条记录。

    **为什么不能直接失败，也不能当成成功**

    截断只说明“后面还有没读到的内容”，它既不是“什么都没读到”，也不是
    “读到了全部”。因此本函数只做一件事：找出**恰好完整落在保留前缀内**的目标条目，
    产出一个 `completeness=PARTIAL` 的载荷。它不推断缺失、不补默认值。

    **安全边界**

    1. 只接受**与请求精确匹配**的条目：路由条目要求 `network` + `prefixLen` 等于
       请求前缀且被标为 `bestpath` 与 `valid`；邻居详情要求回显里能读到
       **唯一的** ``peer`` 字段且等于请求地址。任何一条完整对象形状异常即整体放弃，
       不做“跳过坏记录继续用好的”。
    2. 必须能在保留文本中确认作用域头（路由视图的 `vrfName` / `vrfId`）；
       确认不了就放弃，因为无法证明这段回显来自被请求的表。
    3. 一条完整条目都没有 → 返回 `None`，由调用方保持失败（`OUTPUT_TRUNCATED`）。
       绝不能返回空 `routes`：那会被下游读成“没有这条路由”。
    4. 载荷的 `completeness` 固定为 `PARTIAL`，于是
       `can_prove_absence` 恒为 `False`——截断输出永远不能构成负向证明。

    **单邻居详情的打捞边界更窄**

    只回收顶层 Peer 键 / ``peer`` 字段、``bgpState`` 与重置原因三个**闭合字符串**，
    AS 号一律留空：数字没有闭合分隔符，被截断的 `65001` 与 `650` 无法区分。
    “截断文本里出现了 Established”本身不够——必须同时读到属于目标 Peer 的身份。

    Args:
        command: 产生该回显的命令（含已校验的精确前缀或邻居地址）。
        raw: 受 `max_stream_bytes` 限制后保留下来的标准输出原始字节。

    Returns:
        可交给能力层解释的载荷；无法安全打捞时返回 `None`。
    """
    if command.operation == READ_DEVICE_CONFIG:
        return salvage_truncated_config(command, raw)
    if command.operation == READ_BGP_PEER:
        return _salvage_peer_detail(command, raw)
    if command.operation != READ_BGP_ROUTE or command.prefix is None:
        return None
    if command.peer is not None:
        # 逐 Peer 视图（advertised-routes / received-routes / routes）的集合键与路径
        # 形状各不相同，且没有“按前缀子树截断”的语义——截断文本无法证明该空结果是
        # 完整的集合。Pilot-B 不做逐 Peer 视图的截断打捞，一律保持 OUTPUT_TRUNCATED。
        return None
    if command.semantics is not PrefixQuerySemantics.EXACT_PREFIX:
        # 截断打捞只处理“恰好等于目标前缀”的单条记录；其余语义（覆盖/整表/
        # 更具体/最长匹配）要求整表或子树完整性，截断文本既不能证明“覆盖集合
        # 无缺失”，也不能证明“唯一最长”，因此一律保持失败（OUTPUT_TRUNCATED）。
        return None
    prefix = command.prefix
    text = raw.decode("utf-8", errors="ignore")
    if not _truncated_confirms_vrf(text, command.vrf):
        return None

    paths = _decode_complete_paths(text, prefix)
    if paths is None or not paths:
        return None

    selected: list[dict[str, Any]] = []
    for path in paths:
        if (
            not _route_network_matches(path, prefix)
            or type(path.get("prefixLen")) is not int
            or path["prefixLen"] != prefix.prefixlen
            or ("bestpath" in path and type(path["bestpath"]) is not bool)
            or ("valid" in path and type(path["valid"]) is not bool)
        ):
            # 收全了但形状不认识：不猜，整体放弃。
            return None
        if path.get("bestpath") is not True:
            continue
        if path.get("valid") is not True:
            # 与完整解析保持一致：被选中的路径不 valid 时拒绝上报。
            return None
        selected.append({"prefix": str(prefix)})

    return {
        "scope": {
            "device": command.device,
            "vrf": command.vrf,
            "afi_safi": command.afi_safi,
            "table": command.table,
            "prefix": str(prefix),
            "semantics": command.semantics.value,
        },
        "selection": "selected",
        "routes": selected,
        "completeness": str(CoverageCompleteness.PARTIAL),
    }


def _salvage_peer_detail(command: FrrCommand, raw: bytes) -> dict[str, Any] | None:
    r"""从截断文本里回收“属于目标 Peer 且状态值闭合”的那一条状态见证。

    实测 FRR 的回显以邻居地址为顶层键，没有 ``peer`` 字段；因此身份来源有两条：
    保留文本开头的顶层键，或兼容形态里的 ``peer`` 字段。两者都必须逐字等于
    被请求的地址，且不能互相冲突。``bgpState`` 同样必须唯一、被引号闭合且是
    已知状态。命中多个或不匹配都返回 `None`——宁可保持失败，也不把“别的 Peer
    的状态”当成目标 Peer 的见证。
    """
    if command.peer is None:
        return None
    requested = str(command.peer)
    text = raw.decode("utf-8", errors="ignore")
    keyed = _PEER_DETAIL_KEY_PATTERN.match(text)
    identities = ([keyed.group(1)] if keyed is not None else []) + _PEER_FIELD_PATTERN.findall(
        text
    )
    if not identities or any(identity != requested for identity in identities):
        return None
    states = _PEER_STATE_FIELD_PATTERN.findall(text)
    reasons = _PEER_RESET_FIELD_PATTERN.findall(text)
    if (
        len(states) != 1
        or states[0] not in _PEER_STATES
        # 多个原因字段说明保留文本里不止一条邻居记录：无法判断哪条属于目标 Peer。
        or len(reasons) > 1
    ):
        return None
    return {
        "vrf": command.vrf,
        "afi_safi": _AFI_LABEL[command.afi_safi],
        "peer": requested,
        "bgp_state": states[0],
        # 数字字段在截断文本里无法证明闭合，留空；未报告不是“值为空”。
        "remote_as": None,
        "local_as": None,
        "last_reset_reason": reasons[0] if reasons and reasons[0] else None,
        "completeness": str(CoverageCompleteness.PARTIAL),
    }



def _truncated_confirms_vrf(text: str, vrf: str) -> bool:
    r"""在截断文本里确认请求的 VRF 头。

    VRF 头在回显开头，正常截断不会切掉它；切掉了就说明保留部分不足以证明来源，
    直接放弃打捞。``vrfName`` 必须逐字等于请求的 VRF；``vrfId`` 必须出现且为整数
    （在截断文本里以字符串形式匹配）。default 的 VRF id 恒为 ``0``，因此对
    default 还要额外核对 ``vrfId == 0``。
    """
    name = _VRF_NAME_PATTERN.search(text)
    ident = _VRF_ID_PATTERN.search(text)
    if name is None or ident is None:
        return False
    if name.group(1) != vrf:
        return False
    if vrf == _DEFAULT_VRF and ident.group(1) != "0":
        return False
    return True


def _decode_complete_paths(
    text: str, prefix: IPv4Network | IPv6Network
) -> list[dict[str, Any]] | None:
    r"""从请求前缀对应的数组里解码出**完整的**路径对象。

    只解码能完整闭合的对象；遇到被切断的对象立即停止，返回此前已收全的部分。
    找不到该前缀的数组、或数组在第一个对象前就断了，返回 `None`。

    Args:
        text: 已按 UTF-8 宽松解码的保留输出。
        prefix: 请求的精确前缀。

    Returns:
        完整路径对象列表（可能为空列表）；无法定位数组时返回 `None`。
    """
    key = f'"{prefix}"'
    index = text.find(key)
    if index < 0:
        return None
    colon = text.find(":", index + len(key))
    if colon < 0:
        return None
    start = text.find("[", colon)
    if start < 0:
        return None

    decoder = json.JSONDecoder()
    paths: list[dict[str, Any]] = []
    position = start + 1
    while len(paths) < _MAX_SALVAGED_PATHS:
        while position < len(text) and text[position] in " \t\r\n,":
            position += 1
        if position >= len(text) or text[position] != "{":
            break
        try:
            obj, end = decoder.raw_decode(text, position)
        except json.JSONDecodeError:
            # 这个对象被截断了：它的字段可能缺一半，不能拿来用。
            break
        if not isinstance(obj, dict):
            return None
        paths.append(obj)
        position = end
    return paths


def _canonical_network(key: object) -> IPv4Network | IPv6Network:
    r"""把 FRR 路由键解析为规范化的 IPv4 / IPv6 网络。"""
    if not isinstance(key, str):
        raise ValueError("BGP route key is not a string")
    try:
        network = ip_network(key, strict=True)
    except ValueError as exc:
        raise ValueError(f"BGP route key is not a canonical network: {key!r}") from exc
    if str(network) != key:
        raise ValueError(f"BGP route key is not canonical: {key!r}")
    return network


def _same_family_subnet(
    network: IPv4Network | IPv6Network, prefix: IPv4Network | IPv6Network
) -> bool:
    r"""判断 `network` 是否被 `prefix` 包含（仅在同一地址族内良定义）。

    调用方必须先保证两者版本一致（`network.version == prefix.version`），跨族回显
    由调用方按“回显不可识别”处理。这里是纯类型问题：`ipaddress` 的
    ``subnet_of(Self)`` 要求两个实参是**同一具体类型**，而两个参数的静态类型都是
    ``IPv4Network | IPv6Network`` 的并集，检查器无法从“版本已相等”推知具体族。
    用 `isinstance` 把两侧同时收窄到同一具体类型再比较，运行期行为与直接调用
    ``subnet_of`` 完全一致。
    """
    if isinstance(network, IPv4Network):
        return isinstance(prefix, IPv4Network) and network.subnet_of(prefix)
    return isinstance(prefix, IPv6Network) and network.subnet_of(prefix)


# --------------------------------------------------------------------------
# LLDP / VRRP 观测解析（Part-3 纵向切片）
# --------------------------------------------------------------------------


def _parse_lldp_neighbors(command: FrrCommand, payload: dict[str, Any]) -> dict[str, Any]:
    r"""解析 ``show lldp neighbor json`` 并归一化为可复用 `PHYSICAL_LINK` 的载荷。

    **输入布局（尚未在本镜像实测，须冒烟核对）**

    FRR 自身不集成 lldpd（主仓库没有 ``lldpd`` 目录，本镜像的
    ``show lldp neighbor json`` 也是 Unknown command）。此处按独立 ``lldpd``
    项目的 ``lldpctl -f json show neighbors`` 布局校验：

    ```json
    {"lldp": {"interface": {"eth1": [
        {"chassis": {"name": "peer1", "id": {"value": "00:11:22:33:44:55"}, ...},
         "port": {"id": {"value": "eth2", ...}, "descr": "..."}, "ttl": 120}
    ]}}}
    ```

    **为什么要按实测形状逐项核对**

    解析器对任何未识别的形状一律抛 ``ValueError``（上层转
    ``DEVICE_OUTPUT_UNRECOGNISED``），不猜字段、不补默认值。在本镜像上该命令
    根本不可用（传输层按非零退出归类 ``COMMAND_FAILED``），因此本函数只在
    单元测试里被驱动；真正上线到带 lldpd 的镜像前必须按
    ``lab_smoke`` 的纪律把上面这段布局跟真实回显逐字段对齐。

    **为什么漏一条邻接就跳过而不是整体失败**

    一条邻居记录没有 ``chassis.name`` 时，两端接口身份凑不齐
    ``ObservedAdjacency``（remote_device 必须非空）。宁可不派生这条
    `NEIGHBOR_REPORTED`，也不把 chassis MAC 冒充成设备名——那会把“设备身份未知”
    悄悄变成“有个叫 MAC 的设备”。其余可表达的邻接照常派生。

    **空邻接表 ≠ 无链路**

    本函数只在命令确实成功且回显 JSON 时被调用。空 ``adjacencies`` 只说明
    这次没有列出邻居；它能否构成“没有链路”的负向证明由能力 Coverage 与
    `can_prove_absence` 决定，不由本函数宣布。镜像不支持该命令时根本走不到
    这里，传输层已按显式失败处理。

    Returns:
        ``{"device", "adjacencies", "completeness"}`` 载荷；`adjacencies` 里
        每项是 `ObservedAdjacency` 所需的四元组。
    """
    root = payload
    if isinstance(root.get("lldp"), dict):
        root = root["lldp"]
    interfaces = root.get("interface")
    if not isinstance(interfaces, dict):
        raise ValueError("LLDP output does not contain an interface collection")

    adjacencies: list[dict[str, Any]] = []
    complete = True
    for ordinal, (local_interface, records) in enumerate(interfaces.items()):
        if not isinstance(local_interface, str) or not local_interface:
            raise ValueError(f"LLDP interface key {ordinal} is not a non-empty name")
        if isinstance(records, dict):
            records = [records]
        if not isinstance(records, list):
            raise ValueError(f"LLDP neighbors of {local_interface} are not a list")
        for record in records:
            if not isinstance(record, dict):
                raise ValueError(f"LLDP neighbor of {local_interface} is not an object")
            chassis = record.get("chassis")
            port = record.get("port")
            if not isinstance(chassis, dict) or not isinstance(port, dict):
                raise ValueError(f"LLDP neighbor of {local_interface} lacks chassis/port")

            remote_device = chassis.get("name")
            if not isinstance(remote_device, str) or not remote_device:
                # 该条目未纳入规范化列表，因此列表不具有完整覆盖。
                complete = False
                continue

            port_id = port.get("id")
            remote_interface = (
                port_id.get("value") if isinstance(port_id, dict) else port_id
            )
            if not isinstance(remote_interface, str) or not remote_interface:
                raise ValueError(
                    f"LLDP neighbor of {local_interface} has no remote port id"
                )
            adjacencies.append(
                {
                    "local_device": command.device,
                    "local_interface": local_interface,
                    "remote_device": remote_device,
                    "remote_interface": remote_interface,
                }
            )

    return {
        "device": command.device,
        "adjacencies": adjacencies,
        "completeness": str(
            CoverageCompleteness.COMPLETE if complete else CoverageCompleteness.PARTIAL
        ),
    }


def _parse_vrrp_status(command: FrrCommand, payload: Any) -> dict[str, Any]:
    r"""解析 ``show vrrp json``（顶层为**实例数组**）。

    **实测形状（2026-11-24，本镜像开启 vrrpd 后捕获）**

    ```json
    [{"vrid": 1, "version": 3, "autoconfigured": false, "shutdown": false,
      "preemptMode": true, "acceptMode": false, "interface": "eth0",
      "advertisementInterval": 1000,
      "v4": {"interface": "eth0", "vmac": "00:00:5e:00:01:01",
             "primaryAddress": "192.0.2.254", "status": "Master",
             "effectivePriority": 100, "masterAdverInterval": 1000,
             "skewTime": 0, "masterDownInterval": 3000,
             "stats": {...}, "addresses": []},
      "v6": {...}}]
    ```

    业务语义：每个 ``(interface, vrid, family)`` 是 `VrrpInstanceIdentity` 的
    一个观测实例；``v4`` / ``v6`` 块存在与否决定这个实例承载哪个地址族的角色。
    解析不设默认角色：``status`` 缺失或非字符串即整体失败，不能补成 `Backup`。

    **执行失败不会走到这里**

    vrrpd 未运行时 ``show vrrp json`` 非零退出并回显 “vrrpd is not running”，
    由传输层按 ``COMMAND_FAILED`` 处理；只有命令成功且回显合法 JSON 才进入
    本函数。因此能到达这里的 ``[]`` 是“vrrpd 正在运行且没有实例”，而“vrrpd
    未启/命令不可用”绝对不能被解释为空实例表。

    Returns:
        ``{"device", "instances", "completeness"}`` 载荷；`instances` 里每项含
        ``vrid`` / ``interface`` / ``family`` / ``status`` /
        ``effective_priority`` / ``primary_address`` / ``addresses``。
    """
    if not isinstance(payload, list):
        raise ValueError("VRRP status is not a JSON array of instances")

    instances: list[dict[str, Any]] = []
    for ordinal, item in enumerate(payload):
        if not isinstance(item, dict):
            raise ValueError(f"VRRP instance {ordinal} is not an object")
        vrid = item.get("vrid")
        interface = item.get("interface")
        if type(vrid) is not int or not 1 <= vrid <= 255:
            raise ValueError(f"VRRP instance {ordinal} has an invalid vrid")
        if not isinstance(interface, str) or not interface:
            raise ValueError(f"VRRP instance {ordinal} has no interface name")
        version = item.get("version")
        if version is not None and type(version) is not int:
            raise ValueError(f"VRRP instance {ordinal} version is not an integer")

        for family_key, family in (("v4", "ipv4"), ("v6", "ipv6")):
            block = item.get(family_key)
            if block is None:
                continue
            if not isinstance(block, dict):
                raise ValueError(
                    f"VRRP instance {ordinal} {family_key} block is not an object"
                )
            status = block.get("status")
            if not isinstance(status, str) or not status:
                raise ValueError(
                    f"VRRP instance {ordinal} {family_key} has no status"
                )
            effective_priority = block.get("effectivePriority")
            if type(effective_priority) is not int:
                raise ValueError(
                    f"VRRP instance {ordinal} {family_key} has no integer priority"
                )
            primary = block.get("primaryAddress")
            addresses = block.get("addresses")
            if addresses is None:
                addresses = []
            if not isinstance(addresses, list) or any(
                not isinstance(address, str) for address in addresses
            ):
                raise ValueError(
                    f"VRRP instance {ordinal} {family_key} addresses are malformed"
                )
            instances.append(
                {
                    "vrid": vrid,
                    "interface": interface,
                    "family": family,
                    "status": status,
                    "effective_priority": effective_priority,
                    "primary_address": (
                        primary if isinstance(primary, str) and primary else None
                    ),
                    "addresses": tuple(addresses),
                }
            )

    return {
        "device": command.device,
        "instances": instances,
        "completeness": str(CoverageCompleteness.COMPLETE),
    }
