r"""真实实验的可选验收测试。

默认跳过；只有显式设置 ``ANTHILL_LIVE_LAB=1`` 且 ``.env`` 指向一个已经部署并
运行的实验时才执行。它**不会部署或修改拓扑**，只做发现与只读查询。

    ANTHILL_LIVE_LAB=1 uv run pytest tests/e2e/test_live_containerlab.py -q

若失败，先运行 ``python -m anthill.network.lab_smoke`` 定位是 Engine、实验名、
容器状态还是 FRR 回显格式的问题。
"""

import os

import pytest

from anthill.contracts.enums import ObservationStatus
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.environment import LabEnvironment
from anthill.network.frr import READ_BGP_PEER_STATUS

pytestmark = pytest.mark.skipif(
    os.environ.get("ANTHILL_LIVE_LAB") != "1",
    reason="set ANTHILL_LIVE_LAB=1 with a deployed lab in .env",
)


async def test_live_lab_discovery() -> None:
    environment = LabEnvironment.from_env()

    session = await environment.connect()

    assert session.topology.devices, "no Containerlab nodes discovered"
    assert all(device == device.upper() for device in session.topology.devices)
    # 拓扑 YAML 中声明的节点必须全部出现（标签缺失会在这里暴露）。
    assert {"CE", "CLIENT", "ISP", "ORIGIN", "SERVER"} <= session.topology.devices


async def test_live_bgp_peer_summary() -> None:
    environment = LabEnvironment.from_env()
    session = await environment.connect()
    device = "CE" if "CE" in session.topology.devices else sorted(session.topology.devices)[0]

    observation = await session.adapter().read(
        ReadRequest(
            request_id="live:summary",
            case_id="live",
            device=device,
            operation=READ_BGP_PEER_STATUS,
            scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        )
    )

    assert observation.status is ObservationStatus.SUCCEEDED, observation.payload
    assert observation.payload["vrf"] == "default"
    assert isinstance(observation.payload["peers"], list)
    assert all(peer["state"] for peer in observation.payload["peers"])
