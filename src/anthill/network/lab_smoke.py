r"""手工冒烟：连接已部署的 Containerlab 实验并做一次只读查询。

用法（实验必须已经部署并运行，本命令不会部署或修改拓扑）::

    uv run python -m anthill.network.lab_smoke
    uv run python -m anthill.network.lab_smoke --summary
    uv run python -m anthill.network.lab_smoke --device CE --route 10.10.10.0/24
    uv run python -m anthill.network.lab_smoke --device CE --peer 192.0.2.2 --vrf blue
    uv run python -m anthill.network.lab_smoke --device CE --lldp --vrrp

Pilot-B（逐 Peer 路由视图 + IP RIB / FIB）::

    uv run python -m anthill.network.lab_smoke --route 10.10.10.0/24 \\
        --route-view adj_rib_in_pre_policy --route-peer 192.0.2.6
    uv run python -m anthill.network.lab_smoke --route 10.20.20.0/24 \\
        --route-view adj_rib_in_post_policy --route-peer 192.0.2.6
    uv run python -m anthill.network.lab_smoke --route 10.10.10.0/24 \\
        --route-view adj_rib_out --route-peer 192.0.2.6
    uv run python -m anthill.network.lab_smoke --ip-rib 10.20.20.0/24
    uv run python -m anthill.network.lab_smoke --ip-rib-full 10.20.20.0/24
    uv run python -m anthill.network.lab_smoke --fib 10.20.20.0/24

输出为 JSON，便于在真实环境（Colima 或 ``ssh://server4``）里逐项核对：
Engine、实验名、发现的节点，以及 FRR 查询的观测状态。

``--peer`` 是**上线前必须跑一次**的核对项：单邻居详情的命令语法有文档依据，
但目标镜像是否接受、JSON 是否为预期结构，只能由真实回显回答。2026-11-22 的实测
已经证明这一步不能省：命令被接受，但回显是**以邻居地址为顶层键**的对象
（``{"192.0.2.6": {"bgpState": ..., "lastResetDueTo": ...}}``），并没有顶层
``peer`` 字段、也不叫 ``lastResetReason``。字段不符时适配器会明确失败
（``DEVICE_OUTPUT_UNRECOGNISED``），不会猜字段；解析器随后按实测形状修正。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.environment import DEFAULT_DOTENV_PATH, LabConfigurationError, LabEnvironment
from anthill.network.frr import (
    READ_BGP_PEER,
    READ_BGP_PEER_STATUS,
    READ_BGP_ROUTE,
    READ_IP_ROUTE,
    READ_LLDP_NEIGHBORS,
    READ_VRRP_STATUS,
)

_ROUTE_VIEWS = (
    "loc_rib",
    "adj_rib_out",
    "adj_rib_in_pre_policy",
    "adj_rib_in_post_policy",
)
_PER_PEER_VIEWS = frozenset(
    {"adj_rib_out", "adj_rib_in_pre_policy", "adj_rib_in_post_policy"}
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m anthill.network.lab_smoke",
        description="Connect to an already deployed Containerlab lab (read-only).",
    )
    parser.add_argument("--dotenv", default=str(DEFAULT_DOTENV_PATH), help="path to .env")
    parser.add_argument("--device", help="device id, e.g. CE; default: every discovered node")
    parser.add_argument("--summary", action="store_true", help="read the BGP neighbour summary")
    parser.add_argument(
        "--route", metavar="PREFIX", help="read one BGP route view for a CIDR prefix"
    )
    parser.add_argument(
        "--route-view",
        choices=_ROUTE_VIEWS,
        default="loc_rib",
        help="BGP route view to read for --route (default: loc_rib)",
    )
    parser.add_argument(
        "--route-peer",
        metavar="ADDRESS",
        help="peer address for per-peer --route-view (required for "
        "adj_rib_out / adj_rib_in_pre_policy / adj_rib_in_post_policy)",
    )
    parser.add_argument(
        "--ip-rib",
        metavar="PREFIX",
        help="read the zebra IP RIB for one exact CIDR prefix (READ_IP_ROUTE, ip_rib)",
    )
    parser.add_argument(
        "--ip-rib-full",
        metavar="PREFIX",
        help="enumerate the full zebra IP RIB and check membership of PREFIX "
        "(READ_IP_ROUTE, ip_rib, FULL_TABLE)",
    )
    parser.add_argument(
        "--fib",
        metavar="PREFIX",
        help="enumerate the Linux FIB (`ip -j route show table main`) and check "
        "membership of PREFIX (READ_IP_ROUTE, fib, FULL_TABLE)",
    )
    parser.add_argument(
        "--peer",
        metavar="ADDRESS",
        help="read one BGP neighbour's session state (READ_BGP_PEER)",
    )
    parser.add_argument(
        "--vrf", default="default", help="VRF for --peer (default: default)"
    )
    parser.add_argument(
        "--afi",
        default="ipv4",
        choices=("ipv4", "ipv6"),
        help="address-family context for --peer (default: ipv4)",
    )
    parser.add_argument(
        "--lldp",
        action="store_true",
        help="read LLDP neighbours (READ_LLDP_NEIGHBORS); the stock FRR image has no "
        "lldpd, so this is expected to surface COMMAND_FAILED rather than an empty table",
    )
    parser.add_argument(
        "--vrrp",
        action="store_true",
        help="read VRRP instance state (READ_VRRP_STATUS); with vrrpd not running this "
        "is expected to surface an explicit failure (COMMAND_FAILED / CONNECTION_FAILED), "
        "never an empty instance list",
    )
    return parser


async def _run(args: argparse.Namespace) -> int:
    environment = LabEnvironment.from_env(dotenv_path=args.dotenv)
    session = await environment.connect()
    discovered = sorted(session.topology.devices)
    print(
        json.dumps(
            {
                "endpoint": session.transport.endpoint,
                "lab": session.topology.lab_name,
                "engine_id": session.engine_id,
                "devices": discovered,
            },
            ensure_ascii=False,
        )
    )
    if not (
        args.summary or args.route or args.peer or args.lldp or args.vrrp
        or args.ip_rib or args.ip_rib_full or args.fib
    ):
        return 0

    devices = [args.device] if args.device else discovered
    adapter = session.adapter()
    base_scope = ReadScope(vrf="default", afi_safi="ipv4", table="loc-rib")
    for device in devices:
        requests = []
        if args.summary:
            requests.append(
                ReadRequest(
                    request_id=f"smoke:{device}:summary",
                    case_id="smoke",
                    device=device,
                    operation=READ_BGP_PEER_STATUS,
                    scope=base_scope,
                )
            )
        if args.route:
            if args.route_view in _PER_PEER_VIEWS:
                if not args.route_peer:
                    print(
                        json.dumps(
                            {
                                "device": device,
                                "operation": READ_BGP_ROUTE,
                                "status": "ERROR",
                                "error_code": "SMOKE_ARGUMENT",
                                "payload": f"--route-view {args.route_view} requires --route-peer",
                            },
                            ensure_ascii=False,
                        )
                    )
                    return 1
                requests.append(
                    ReadRequest(
                        request_id=f"smoke:{device}:route",
                        case_id="smoke",
                        device=device,
                        operation=READ_BGP_ROUTE,
                        scope=ReadScope(
                            vrf="default", afi_safi="ipv4", table=args.route_view
                        ),
                        args={
                            "prefix": args.route,
                            "peer": args.route_peer,
                            "semantics": "exact_prefix",
                        },
                    )
                )
            else:
                requests.append(
                    ReadRequest(
                        request_id=f"smoke:{device}:route",
                        case_id="smoke",
                        device=device,
                        operation=READ_BGP_ROUTE,
                        scope=base_scope,
                        args={"prefix": args.route},
                    )
                )
        if args.ip_rib:
            requests.append(
                ReadRequest(
                    request_id=f"smoke:{device}:ip-rib",
                    case_id="smoke",
                    device=device,
                    operation=READ_IP_ROUTE,
                    scope=ReadScope(vrf="default", afi_safi="ipv4", table="ip_rib"),
                    args={"prefix": args.ip_rib, "semantics": "exact_prefix"},
                )
            )
        if args.ip_rib_full:
            requests.append(
                ReadRequest(
                    request_id=f"smoke:{device}:ip-rib-full",
                    case_id="smoke",
                    device=device,
                    operation=READ_IP_ROUTE,
                    scope=ReadScope(vrf="default", afi_safi="ipv4", table="ip_rib"),
                    args={"prefix": args.ip_rib_full, "semantics": "full_table"},
                )
            )
        if args.fib:
            requests.append(
                ReadRequest(
                    request_id=f"smoke:{device}:fib",
                    case_id="smoke",
                    device=device,
                    operation=READ_IP_ROUTE,
                    scope=ReadScope(vrf="default", afi_safi="ipv4", table="fib"),
                    args={"prefix": args.fib, "semantics": "full_table"},
                )
            )
        if args.peer:
            requests.append(
                ReadRequest(
                    request_id=f"smoke:{device}:peer",
                    case_id="smoke",
                    device=device,
                    operation=READ_BGP_PEER,
                    scope=ReadScope(vrf=args.vrf, afi_safi=args.afi),
                    args={"peer": args.peer},
                )
            )
        if args.lldp:
            requests.append(
                ReadRequest(
                    request_id=f"smoke:{device}:lldp",
                    case_id="smoke",
                    device=device,
                    operation=READ_LLDP_NEIGHBORS,
                )
            )
        if args.vrrp:
            requests.append(
                ReadRequest(
                    request_id=f"smoke:{device}:vrrp",
                    case_id="smoke",
                    device=device,
                    operation=READ_VRRP_STATUS,
                )
            )
        for request in requests:
            record = await adapter.read(request)
            print(
                json.dumps(
                    {
                        "device": record.device,
                        "operation": record.operation,
                        "status": record.status.value,
                        "error_code": record.error_code,
                        "payload": record.payload,
                    },
                    ensure_ascii=False,
                )
            )
    return 0


def main() -> None:
    args = _parser().parse_args()
    try:
        raise SystemExit(asyncio.run(_run(args)))
    except LabConfigurationError as exc:
        print(f"lab unavailable: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
