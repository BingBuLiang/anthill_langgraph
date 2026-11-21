r"""Containerlab 内 FRR CLI 的只读命令模板与回显解析。

本模块是“设备命令执行”的白名单层：

1. **命令由模板生成**：调用方只能提供已注册的 ``operation`` 与结构化参数
   （VRF、表、前缀），不能提交任意 CLI 文本；
2. **参数严格校验**：VRF、AFI/SAFI、表与 CIDR 前缀必须显式且符合模板能力，
   ``None`` 不被当作通配符，主机位未清零的前缀直接拒绝；
3. **回显归一化**：把 FRR JSON 回显转换成与现有能力契约一致的载荷
   （``READ_BGP_ROUTE`` 对齐 ``BgpRouteResponse``），无法确认作用域时
   抛错而不是伪造“不存在”。

**当前支持的读操作**

============ ================================================================
operation    Containerlab 内执行的命令（固定 argv）
============ ================================================================
``READ_BGP_PEER_STATUS``  ``show bgp vrf default ipv4 unicast summary json``
``READ_BGP_ROUTE``        ``show bgp vrf default ipv4 unicast <prefix> longer-prefixes json``
============ ================================================================

两条命令都通过 ``vtysh -d bgpd -c <command>`` 在目标容器内执行。

**作用域维度按视图区分**

邻居摘要枚举的是“这台设备在该 VRF / AFI-SAFI 下配置的邻居”，不按表划分，因此
``table`` 不是该操作的必需维度；路由前缀视图则必须声明 ``table``（当前只有
Loc-RIB）。两者的 `ReadScope` 形状相同，但“可以省略的维度”不同。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Network, ip_network
from typing import Any, Final

from anthill.contracts.enums import BgpPeerState, CoverageCompleteness
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.network import ReadRequest

READ_BGP_PEER_STATUS: Final = "READ_BGP_PEER_STATUS"
READ_BGP_ROUTE: Final = "READ_BGP_ROUTE"

SUPPORTED_OPERATIONS: Final = frozenset({READ_BGP_PEER_STATUS, READ_BGP_ROUTE})

# 能力声明使用的版本标识：前者约束回显解析，后者约束语义解释。
# 修改任何回显字段映射时都必须同步提升 PARSER_VERSION，否则旧证据会被错误复用。
PARSER_VERSION: Final = "containerlab-frr-v1"
SEMANTIC_MODEL_VERSION: Final = "bgp-route-v1"
PEER_SEMANTIC_MODEL_VERSION: Final = "bgp-peer-v1"

_PEER_STATES: Final = frozenset(state.value for state in BgpPeerState)
# 单一定义源：适配器接受的会话状态与能力层解析共用同一个枚举，避免两处漂移。
_DEFAULT_VRF: Final = "default"
_SUPPORTED_TABLE: Final = "loc_rib"


@dataclass(frozen=True, slots=True)
class FrrCommand:
    r"""一条已编译的只读 FRR CLI 命令。

    Attributes:
        operation: 生成该命令的已注册操作标识。
        daemon: ``vtysh -d`` 的目标守护进程（``bgpd``）。
        command: 完整 CLI 文本；由固定模板与已校验参数拼装，不接受外部自由文本。
        device: 目标设备标识，用于构造与请求作用域一致的结果载荷。
        prefix: 路由查询的精确前缀；邻居摘要查询为 ``None``。
    """

    operation: str
    daemon: str
    command: str
    device: str
    prefix: IPv4Network | None = None

    def argv(self) -> tuple[str, ...]:
        r"""返回容器内执行的固定 argv。"""
        return ("vtysh", "-d", self.daemon, "-c", self.command)


def compile_read(request: ReadRequest) -> FrrCommand:
    r"""把只读请求编译为白名单内的 FRR 命令。

    Args:
        request: 已通过权限与能力校验的只读请求。

    Returns:
        可直接交给 `DockerExecTransport.exec_read_only` 的命令。

    Raises:
        UnsupportedCapability: 操作未注册，或作用域超出当前模板（非 default VRF、
            非 IPv4 unicast、非 Loc-RIB）。
        ContractViolation: 必需参数缺失、类型不符或前缀非规范 CIDR。
    """
    scope = request.scope
    if scope.vrf is None:
        raise ContractViolation("BGP reads require an explicit VRF in scope")
    if scope.vrf != _DEFAULT_VRF:
        raise UnsupportedCapability(
            f"Containerlab FRR templates only cover VRF {_DEFAULT_VRF}, got {scope.vrf}"
        )
    if scope.afi_safi is None:
        raise ContractViolation("BGP reads require an explicit AFI/SAFI in scope")
    if scope.afi_safi != "ipv4":
        raise UnsupportedCapability(
            f"Containerlab FRR templates only cover ipv4 unicast, got {scope.afi_safi}"
        )

    if request.operation == READ_BGP_PEER_STATUS:
        if request.args:
            raise ContractViolation(f"{READ_BGP_PEER_STATUS} does not accept arguments")
        # 邻居摘要不按表划分：作用域里的 table 不参与该操作，也不会被用来解释结果。
        return FrrCommand(
            READ_BGP_PEER_STATUS,
            "bgpd",
            "show bgp vrf default ipv4 unicast summary json",
            request.device,
        )

    if request.operation == READ_BGP_ROUTE:
        table = "loc_rib" if scope.table == "loc-rib" else scope.table
        if table is None:
            raise ContractViolation("BGP route reads require an explicit table in scope")
        if table != _SUPPORTED_TABLE:
            raise ContractViolation(f"only {_SUPPORTED_TABLE} is supported, got {scope.table}")
        if set(request.args) != {"prefix"}:
            raise ContractViolation(f"{READ_BGP_ROUTE} accepts only the prefix argument")
        prefix = _exact_ipv4_prefix(request.args["prefix"])
        return FrrCommand(
            READ_BGP_ROUTE,
            "bgpd",
            f"show bgp vrf default ipv4 unicast {prefix} longer-prefixes json",
            request.device,
            prefix,
        )

    raise UnsupportedCapability(f"{request.operation} has no Containerlab FRR template")


def parse_read(command: FrrCommand, raw: bytes) -> dict[str, Any]:
    r"""把 FRR JSON 回显解释为能力载荷。

    Args:
        command: 产生该回显的命令。
        raw: 容器内命令的标准输出。

    Returns:
        - ``READ_BGP_PEER_STATUS``：邻居摘要载荷；
        - ``READ_BGP_ROUTE``：与 ``BgpRouteResponse`` 对齐的路由载荷。

    Raises:
        ValueError: 回显不是 JSON 对象、作用域头无法确认或字段不符合设备契约。
            调用方必须把它记为“设备回显不可识别”，不能解释为“不存在”。
    """
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("device output is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("device output is not a JSON object")

    if command.operation == READ_BGP_PEER_STATUS:
        return _parse_peer_summary(payload)
    if command.operation == READ_BGP_ROUTE:
        if command.prefix is None:
            raise ValueError("BGP route command has no compiled prefix")
        return _parse_bgp_route(command, payload)
    raise ValueError(f"no parser for {command.operation}")


def _exact_ipv4_prefix(value: object) -> IPv4Network:
    r"""校验并返回规范化的精确 IPv4 前缀。"""
    if not isinstance(value, str) or "/" not in value:
        raise ContractViolation("READ_BGP_ROUTE requires a CIDR prefix argument")
    try:
        network = ip_network(value, strict=True)
    except ValueError as exc:
        raise ContractViolation(f"invalid CIDR prefix: {value!r}") from exc
    if isinstance(network, IPv6Network):
        raise UnsupportedCapability("Containerlab FRR templates only cover IPv4 prefixes")
    if str(network) != value:
        # 例如 192.0.2.1/24：主机位未清零，不能静默改写成 192.0.2.0/24。
        raise ContractViolation(f"prefix must be canonical and have clear host bits: {value!r}")
    return network


def _prefix_from_command(command: FrrCommand) -> IPv4Network:
    if command.prefix is None:
        raise ValueError("BGP route command has no compiled prefix")
    return command.prefix


def _parse_peer_summary(payload: dict[str, Any]) -> dict[str, Any]:
    r"""解析 ``show bgp ... summary json``。

    FRR 在不同版本中可能省略计数器字段，因此：

    - 计数器齐全且与 ``peers`` 数量一致 → ``COMPLETE``；
    - 计数器齐全但与 ``peers`` 数量不一致 → ``PARTIAL``（集合不完整）；
    - 计数器缺失 → ``UNKNOWN``（不能声称覆盖完整）。

    VRF 头（``vrfName``/``vrfId``）必须确认，否则无法证明读的是 default VRF。
    """
    _require_default_vrf_header(payload, "BGP summary")
    peers = payload.get("peers")
    if not isinstance(peers, dict):
        raise ValueError("BGP summary does not contain a peer collection")

    rows: list[dict[str, Any]] = []
    for address, row in peers.items():
        if not isinstance(address, str) or str(IPv4Address(address)) != address:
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
        "vrf": _DEFAULT_VRF,
        "afi_safi": "ipv4-unicast",
        "router_id": router_id,
        "local_as": local_as,
        "peers": sorted(rows, key=lambda item: item["peer"]),
        "total_peers": total,
        "displayed_peers": displayed,
        "completeness": str(completeness),
    }


def _parse_bgp_route(command: FrrCommand, payload: dict[str, Any]) -> dict[str, Any]:
    r"""解析 ``show bgp ... <prefix> longer-prefixes json``。

    只保留与请求完全一致的前缀（能力契约要求结果作用域不越界）。该前缀视图
    在 Loc-RIB 中对该前缀是权威的：没有对应 ``routes`` 键即“无该前缀路由”，
    因此覆盖完整度声明为 ``COMPLETE``；但“选中路径”只由 ``bestpath`` 标记
    确认为 ``true`` 的路径给出，不推断、不补默认值。
    """
    prefix = _prefix_from_command(command)
    _require_default_vrf_header(payload, "BGP prefix view")
    routes = payload.get("routes")
    if not isinstance(routes, dict):
        raise ValueError("BGP prefix view does not contain a route collection")

    selected: list[dict[str, Any]] = []
    for key, paths in routes.items():
        network = _canonical_network(key)
        if not network.subnet_of(prefix):
            raise ValueError("BGP prefix view returned a route outside the requested subtree")
        if not isinstance(paths, list) or not paths:
            raise ValueError(f"BGP prefix view route {key} has no paths")
        for path in paths:
            if (
                not isinstance(path, dict)
                or path.get("network") != str(network.network_address)
                or type(path.get("prefixLen")) is not int
                or path["prefixLen"] != network.prefixlen
                or ("bestpath" in path and type(path["bestpath"]) is not bool)
            ):
                raise ValueError(f"BGP prefix view path for {key} is not recognisable")
            if network != prefix or path.get("bestpath") is not True:
                continue
            if path.get("valid") is not True:
                raise ValueError("selected BGP path is not valid; refusing to report it")
            selected.append({"prefix": str(prefix)})

    return {
        "scope": {
            "device": command.device,
            "vrf": _DEFAULT_VRF,
            "afi_safi": "ipv4",
            "table": _SUPPORTED_TABLE,
            "prefix": str(prefix),
        },
        "selection": "selected",
        "routes": selected,
        "completeness": str(CoverageCompleteness.COMPLETE),
    }


def _require_default_vrf_header(payload: dict[str, Any], label: str) -> None:
    r"""确认回显确实来自 default VRF。"""
    if payload.get("vrfName") != _DEFAULT_VRF or type(payload.get("vrfId")) is not int:
        raise ValueError(f"{label} does not confirm the default VRF")
    if payload["vrfId"] != 0:
        raise ValueError(f"{label} reports a non-default VRF id")


# --------------------------------------------------------------------------
# 截断回显的“可证明完整单条记录”打捞
# --------------------------------------------------------------------------

#: 单次打捞最多接受的路径条目数。截断回显本应是短前缀视图；上限只用于防止
#: 病态输入把解析拖成无界循环，不参与语义判断。
_MAX_SALVAGED_PATHS: Final = 64

_VRF_NAME_PATTERN: Final = re.compile(r'"vrfName"\s*:\s*"([^"]*)"')
_VRF_ID_PATTERN: Final = re.compile(r'"vrfId"\s*:\s*(-?\d+)')


def salvage_truncated_read(command: FrrCommand, raw: bytes) -> dict[str, Any] | None:
    r"""从**被截断**的回显中打捞“能证明自身完整”的单条记录。

    **为什么不能直接失败，也不能当成成功**

    截断只说明“后面还有没读到的内容”，它既不是“什么都没读到”，也不是
    “读到了全部”。因此本函数只做一件事：找出**恰好完整落在保留前缀内**的目标条目，
    产出一个 `completeness=PARTIAL` 的载荷。它不推断缺失、不补默认值。

    **安全边界**

    1. 只接受**与请求精确匹配**的条目：`network` + `prefixLen` 必须等于请求前缀，
       且该路径被标为 `bestpath` 与 `valid`；任何一条完整对象形状异常即整体放弃，
       不做“跳过坏记录继续用好的”。
    2. 必须能在保留文本中确认 default VRF 头（`vrfName` / `vrfId`）；确认不了就放弃，
       因为无法证明这段回显来自被请求的表。
    3. 一条完整条目都没有 → 返回 `None`，由调用方保持失败（`OUTPUT_TRUNCATED`）。
       绝不能返回空 `routes`：那会被下游读成“没有这条路由”。
    4. 载荷的 `completeness` 固定为 `PARTIAL`，于是
       `can_prove_absence` 恒为 `False`——截断输出永远不能构成负向证明。

    目前只实现 `READ_BGP_ROUTE`：它的响应里每个前缀键对应一个独立数组，
    可以逐对象用 `raw_decode` 判定“这个对象收全了没有”。邻居摘要的
    `peers` 是“地址 → 对象”的映射，逐个打捞需要同时确认键与值，留作后续能力。

    Args:
        command: 产生该回显的命令（含已校验的精确前缀）。
        raw: 受 `max_stream_bytes` 限制后保留下来的标准输出原始字节。

    Returns:
        可交给能力层解释的载荷；无法安全打捞时返回 `None`。
    """
    if command.operation != READ_BGP_ROUTE or command.prefix is None:
        return None
    prefix = command.prefix
    text = raw.decode("utf-8", errors="ignore")
    if not _truncated_confirms_default_vrf(text):
        return None

    paths = _decode_complete_paths(text, prefix)
    if paths is None or not paths:
        return None

    selected: list[dict[str, Any]] = []
    for path in paths:
        if (
            path.get("network") != str(prefix.network_address)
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
            "vrf": _DEFAULT_VRF,
            "afi_safi": "ipv4",
            "table": _SUPPORTED_TABLE,
            "prefix": str(prefix),
        },
        "selection": "selected",
        "routes": selected,
        "completeness": str(CoverageCompleteness.PARTIAL),
    }


def _truncated_confirms_default_vrf(text: str) -> bool:
    r"""在截断文本里确认 default VRF 头。

    VRF 头在回显开头，正常截断不会切掉它；切掉了就说明保留部分不足以证明来源，
    直接放弃打捞。
    """
    name = _VRF_NAME_PATTERN.search(text)
    ident = _VRF_ID_PATTERN.search(text)
    if name is None or ident is None:
        return False
    return name.group(1) == _DEFAULT_VRF and ident.group(1) == "0"


def _decode_complete_paths(text: str, prefix: IPv4Network) -> list[dict[str, Any]] | None:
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


def _canonical_network(key: object) -> IPv4Network:
    r"""把 FRR 路由键解析为规范化 IPv4 网络。"""
    if not isinstance(key, str):
        raise ValueError("BGP route key is not a string")
    try:
        network = IPv4Network(key, strict=True)
    except ValueError as exc:
        raise ValueError(f"BGP route key is not a canonical IPv4 network: {key!r}") from exc
    if str(network) != key:
        raise ValueError(f"BGP route key is not canonical: {key!r}")
    return network
