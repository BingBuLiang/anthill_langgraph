r"""手工冒烟：连接已部署的 Containerlab 实验并做一次只读查询。

用法（实验必须已经部署并运行，本命令不会部署或修改拓扑）::

    uv run python -m anthill.network.lab_smoke
    uv run python -m anthill.network.lab_smoke --summary
    uv run python -m anthill.network.lab_smoke --device CE --route 10.10.10.0/24

输出为 JSON，便于在真实环境（Colima 或 ``ssh://server4``）里逐项核对：
Engine、实验名、发现的节点，以及 FRR 查询的观测状态。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.environment import DEFAULT_DOTENV_PATH, LabConfigurationError, LabEnvironment
from anthill.network.frr import READ_BGP_PEER_STATUS, READ_BGP_ROUTE


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m anthill.network.lab_smoke",
        description="Connect to an already deployed Containerlab lab (read-only).",
    )
    parser.add_argument("--dotenv", default=str(DEFAULT_DOTENV_PATH), help="path to .env")
    parser.add_argument("--device", help="device id, e.g. CE; default: every discovered node")
    parser.add_argument("--summary", action="store_true", help="read the BGP neighbour summary")
    parser.add_argument(
        "--route", metavar="PREFIX", help="read the BGP Loc-RIB for one CIDR prefix"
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
    if not (args.summary or args.route):
        return 0

    devices = [args.device] if args.device else discovered
    adapter = session.adapter()
    for device in devices:
        requests = []
        if args.summary:
            requests.append(
                ReadRequest(
                    request_id=f"smoke:{device}:summary",
                    case_id="smoke",
                    device=device,
                    operation=READ_BGP_PEER_STATUS,
                    scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc-rib"),
                )
            )
        if args.route:
            requests.append(
                ReadRequest(
                    request_id=f"smoke:{device}:route",
                    case_id="smoke",
                    device=device,
                    operation=READ_BGP_ROUTE,
                    scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc-rib"),
                    args={"prefix": args.route},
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
