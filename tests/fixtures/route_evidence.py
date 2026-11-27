r"""Pilot-B 逐 Peer BGP 路由视图 + IP RIB / FIB 证据的共享测试原料。

本模块存的是 **真实实验回显**（f1v2 拓扑，FRR 8.4_git；2026-11-27 实测），
与 `tests/fixtures/config_evidence.py` 同一条纪律：能存真实回显就不手造。

来源：
- `received-routes`（CE ← ISP，soft-reconfig 已开启）：2026-11-27 直连实测，
  逐前缀值是**单对象**（``addrPrefix``/``prefixLen``/``network``/``nextHop``/
  ``path``/``appliedStatusSymbols``），无 vrf 头，``filteredPrefixCounter=1``
  ——10.10.10.0/24 已被入向策略过滤但**仍在收到的集合里**（这正是 pre-policy
  视图的价值：收到 ≠ 被受理）。
- `advertised-routes`、`routes`（accepted）、Loc-RIB：沿袭 B0 手工探针，同样实测。
- zebra ``show ip route json``：路径**没有** BGP 的 ``network`` 字段，用
  ``prefix``（完整 CIDR）+ ``prefixLen`` 标识路由；空对象 ``{}`` 是精确前缀查询
  的**权威缺失**信号。
- Linux FIB：``ip -j route show table main`` 顶层是 JSON **数组**，按 ``dst`` 判定
  是否安装进转发平面；主路由表的默认路由以 ``dst == "default"`` 出现，解析层归一化成
  ``0.0.0.0/0`` 后参与成员判定与枚举（与 zebra IP RIB 一致），不丢弃。

warning / 反例形状（同一次实测）：
- soft-reconfig 未开启时 stdout 只回 ``{ "warning": "Inbound soft reconfiguration
  not enabled" }``（``% Can't open configuration file...`` 走 stderr，不喂给解析器）
  ——这是“视图不可用”，绝不能解释成“前缀没被收到”。
- 查询不存在的邻居：``{ "warning": "No such neighbor in this view/vrf" }``。
"""

from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.capabilities import READ_BGP_ROUTE, READ_IP_ROUTE
from anthill.network.frr import compile_read, parse_read

# --------------------------------------------------------------------------- #
# 逐 Peer BGP 路由视图
# --------------------------------------------------------------------------- #

#: CE ← ISP 的 received-routes：两种前缀都以“单对象”形状出现（f1v2 实测），
#: filteredPrefixCounter=1 表示 10.10.10.0/24 已被人向策略过滤，但仍在 pre-policy 集合里。
RECEIVED_RAW = (
    b'{\n'
    b'  "bgpTableVersion": 2,\n'
    b'  "bgpLocalRouterId": "192.0.2.5",\n'
    b'  "defaultLocPrf": 100,\n'
    b'  "localAS": 65010,\n'
    b'  "receivedRoutes": {\n'
    b'    "10.10.10.0/24": {\n'
    b'      "addrPrefix": "10.10.10.0", "prefixLen": 24, "network": "10.10.10.0/24",\n'
    b'      "nextHop": "192.0.2.6", "weight": 0, "path": "65020 65030",\n'
    b'      "bgpOriginCode": "i", "appliedStatusSymbols": {"*": true, ">": true}\n'
    b'    },\n'
    b'    "10.20.20.0/24": {\n'
    b'      "addrPrefix": "10.20.20.0", "prefixLen": 24, "network": "10.20.20.0/24",\n'
    b'      "nextHop": "192.0.2.6", "weight": 0, "path": "65020 65030",\n'
    b'      "bgpOriginCode": "i", "appliedStatusSymbols": {"*": true, ">": true}\n'
    b'    }\n'
    b'  },\n'
    b'  "totalPrefixCounter": 2,\n'
    b'  "filteredPrefixCounter": 1\n'
    b'}'
)

#: received-routes 的**路径数组变体**（部分 FRR 发行按数组回显）。路径连同
#: `prefix`+`network` 一起给出（与 accepted 路径同构）；两种形状都表达“该前缀在
#: 收到的集合里”，解析层都接受；形状不能识别则整体失败，不猜。
RECEIVED_LIST_VARIANT_RAW = (
    b'{"receivedRoutes": {\n'
    b'  "10.10.10.0/24": [{\n'
    b'    "addrPrefix": "10.10.10.0", "prefix": "10.10.10.0", "prefixLen": 24,\n'
    b'    "network": "10.10.10.0/24", "nextHop": "192.0.2.6", "path": "65020 65030",\n'
    b'    "appliedStatusSymbols": {"*": true}\n'
    b'  }]\n'
    b'}}'
)

#: CE → ISP 的 advertised-routes：单对象形状，192.0.2.0/30 被通告（无 10.x 前缀）。
ADVERTISED_RAW = (
    b'{\n'
    b'  "bgpTableVersion": 2, "bgpLocalRouterId": "192.0.2.5",\n'
    b'  "defaultLocPrf": 100, "localAS": 65010,\n'
    b'  "advertisedRoutes": {\n'
    b'    "192.0.2.0/30": {\n'
    b'      "addrPrefix": "192.0.2.0", "prefixLen": 30, "network": "192.0.2.0/30",\n'
    b'      "nextHop": "0.0.0.0", "metric": 0, "weight": 32768, "path": "",\n'
    b'      "bgpOriginCode": "i", "appliedStatusSymbols": {"*": true, ">": true}\n'
    b'    }\n'
    b'  },\n'
    b'  "totalPrefixCounter": 1, "filteredPrefixCounter": 0\n'
    b'}'
)

#: accepted（post-policy，``neighbors <peer> routes json``）：路径数组，要求
#: valid+bestpath 的“被受理”路径。10.20.20.0/24 被受理，10.10.10.0/24 被拒（缺席）。
ACCEPTED_Q_RAW = (
    b'{\n'
    b' "vrfId": 0, "vrfName": "default", "tableVersion": 2,\n'
    b' "routerId": "192.0.2.5", "defaultLocPrf": 100, "localAS": 65010,\n'
    b' "routes": { "10.20.20.0/24": [\n'
    b'  {\n'
    b'    "valid": true, "bestpath": true, "selectionReason": "First path received",\n'
    b'    "pathFrom": "external", "prefix": "10.20.20.0", "prefixLen": 24,\n'
    b'    "network": "10.20.20.0/24", "version": 2, "weight": 0,\n'
    b'    "peerId": "192.0.2.6", "path": "65020 65030", "origin": "IGP",\n'
    b'    "nexthops": [{"ip": "192.0.2.6", "hostname": "isp", "afi": "ipv4", "used": true}]\n'
    b'  }\n'
    b'] }\n'
    b'}'
)

#: Loc-RIB（历史行为不变）：10.20.20.0/24与本地 192.0.2.0/30 在列，10.10.10.0/24 缺席。
LOC_RIB_RAW = (
    b'{\n'
    b' "vrfId": 0, "vrfName": "default", "tableVersion": 2,\n'
    b' "routerId": "192.0.2.5", "defaultLocPrf": 100, "localAS": 65010,\n'
    b' "routes": {\n'
    b'  "10.20.20.0/24": [{\n'
    b'    "valid": true, "bestpath": true, "selectionReason": "First path received",\n'
    b'    "pathFrom": "external", "prefix": "10.20.20.0", "prefixLen": 24,\n'
    b'    "network": "10.20.20.0/24", "version": 2, "weight": 0,\n'
    b'    "peerId": "192.0.2.6", "path": "65020 65030", "origin": "IGP",\n'
    b'    "nexthops": [{"ip": "192.0.2.6", "hostname": "isp", "afi": "ipv4", "used": true}]\n'
    b'  }],\n'
    b'  "192.0.2.0/30": [{\n'
    b'    "valid": true, "bestpath": true, "selectionReason": "First path received",\n'
    b'    "pathFrom": "external", "prefix": "192.0.2.0", "prefixLen": 30,\n'
    b'    "network": "192.0.2.0/30", "version": 1, "metric": 0, "weight": 32768,\n'
    b'    "peerId": "(unspec)", "path": "", "origin": "IGP",\n'
    b'    "nexthops": [{"ip": "0.0.0.0", "hostname": "ce", "afi": "ipv4", "used": true}]\n'
    b'  }]\n'
    b' }\n'
    b'}'
)

# --------------------------------------------------------------------------- #
# IP RIB（zebra）与 FIB（Linux）
# --------------------------------------------------------------------------- #

#: `show ip route <prefix> json` 的权威缺席：空对象不是解析失败，是“该前缀不在 RIB”。
IP_RIB_ABSENT_RAW = b"{}"

#: zebra 路径用 `prefix`（完整 CIDR）标识，没有 BGP 的 `network` 字段。
IP_RIB_Q_PRESENT_RAW = (
    b'{\n'
    b'  "10.20.20.0/24": [{\n'
    b'    "prefix": "10.20.20.0/24", "prefixLen": 24, "protocol": "bgp",\n'
    b'    "vrfId": 0, "vrfName": "default", "selected": true, "destSelected": true,\n'
    b'    "distance": 20, "metric": 0, "installed": true, "table": 254,\n'
    b'    "uptime": "00:17:59",\n'
    b'    "nexthops": [{\n'
    b'      "flags": 3, "fib": true, "ip": "192.0.2.6", "afi": "ipv4",\n'
    b'      "interfaceIndex": 55, "interfaceName": "eth2", "active": true, "weight": 1\n'
    b'    }]\n'
    b'  }]\n'
    b'}'
)

#: 整张 zebra RIB：0.0.0.0/0 + Q + 直连段。
IP_RIB_FULL_RAW = (
    b'{\n'
    b'  "0.0.0.0/0": [{"prefix": "0.0.0.0/0", "prefixLen": 0, "protocol": "kernel",\n'
    b'                "vrfId": 0, "vrfName": "default", "selected": true,\n'
    b'                "installed": true}],\n'
    b'  "10.20.20.0/24": [{"prefix": "10.20.20.0/24", "prefixLen": 24,\n'
    b'                     "protocol": "bgp", "vrfId": 0, "vrfName": "default",\n'
    b'                     "selected": true, "installed": true}],\n'
    b'  "172.20.20.0/24": [{"prefix": "172.20.20.0/24", "prefixLen": 24,\n'
    b'                      "protocol": "connected", "vrfId": 0, "vrfName": "default",\n'
    b'                      "selected": true, "installed": true}],\n'
    b'  "192.0.2.0/30": [{"prefix": "192.0.2.0/30", "prefixLen": 30,\n'
    b'                    "protocol": "connected", "vrfId": 0, "vrfName": "default",\n'
    b'                    "selected": true, "installed": true}],\n'
    b'  "192.0.2.4/30": [{"prefix": "192.0.2.4/30", "prefixLen": 30,\n'
    b'                    "protocol": "connected", "vrfId": 0, "vrfName": "default",\n'
    b'                    "selected": true, "installed": true}]\n'
    b'}'
)

#: Linux 主路由表 FIB：JSON **数组**，按 `dst` 判定成员；10.10.10.0/24 缺席。
#: 默认路由以 ``dst == "default"`` 出现，解析层归一化为 ``0.0.0.0/0``。
FIB_MAIN_RAW = (
    b'['
    b'{"dst": "default", "gateway": "172.20.20.1", "dev": "eth0", "flags": []},'
    b'{"dst": "10.20.20.0/24", "nhid": 15, "gateway": "192.0.2.6", "dev": "eth2",'
    b' "protocol": "bgp", "metric": 20, "flags": []},'
    b'{"dst": "172.20.20.0/24", "dev": "eth0", "protocol": "kernel", "scope": "link",'
    b' "prefsrc": "172.20.20.11", "flags": []},'
    b'{"dst": "192.0.2.0/30", "dev": "eth1", "protocol": "kernel", "scope": "link",'
    b' "prefsrc": "192.0.2.1", "flags": []},'
    b'{"dst": "192.0.2.4/30", "dev": "eth2", "protocol": "kernel", "scope": "link",'
    b' "prefsrc": "192.0.2.5", "flags": []}'
    b']'
)

# --------------------------------------------------------------------------- #
# warning / 不可用形状（反例）
# --------------------------------------------------------------------------- #

#: stdout 只含 soft-reconfig warning（stderr 的 vtysh 提示不喂给解析器）。
#: 解析层抛 `RouteViewUnsupported`，适配器归为 UNSUPPORTED，绝不做“没有路由”。
SOFT_RECONFIG_WARNING_RAW = b'{ "warning": "Inbound soft reconfiguration not enabled" }'

#: 查询不存在的邻居：不能当成空集合，整体归类 DEVICE_OUTPUT_UNRECOGNISED。
BAD_PEER_WARNING_RAW = b'{ "warning": "No such neighbor in this view/vrf" }'


def route_request(
    device: str,
    table: str,
    prefix: str,
    *,
    peer: str | None = None,
    semantics: str | None = None,
    vrf: str = "default",
    afi_safi: str = "ipv4",
) -> ReadRequest:
    r"""构造一次 BGP 路由视图读取请求（表进 scope，peer/语义进 args）。"""
    args: dict[str, str] = {"prefix": prefix}
    if semantics is not None:
        args["semantics"] = semantics
    if peer is not None:
        args["peer"] = peer
    return ReadRequest(
        request_id="req-route-view",
        case_id="case",
        device=device,
        operation=READ_BGP_ROUTE,
        scope=ReadScope(vrf=vrf, afi_safi=afi_safi, table=table),
        args=args,
    )


def ip_route_request(
    device: str,
    table: str,
    prefix: str,
    semantics: str,
    *,
    vrf: str = "default",
    afi_safi: str = "ipv4",
) -> ReadRequest:
    r"""构造一次 `READ_IP_ROUTE` 读取请求。"""
    return ReadRequest(
        request_id="req-ip-route",
        case_id="case",
        device=device,
        operation=READ_IP_ROUTE,
        scope=ReadScope(vrf=vrf, afi_safi=afi_safi, table=table),
        args={"prefix": prefix, "semantics": semantics},
    )


def parse_route_fixture(request: ReadRequest, raw: bytes) -> dict:
    r"""真实生产解析器：编译请求 → 解释回显载荷（不手造事实）。"""
    return parse_read(compile_read(request), raw)
