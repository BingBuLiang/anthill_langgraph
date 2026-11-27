r"""真实实验的可选验收测试。

默认跳过；只有显式设置 ``ANTHILL_LIVE_LAB=1`` 且 ``.env`` 指向一个已经部署并
运行的实验时才执行。它**不会部署或修改拓扑**，只做发现与只读查询。

    ANTHILL_LIVE_LAB=1 uv run pytest tests/e2e/test_live_containerlab.py -q

若失败，先运行 ``python -m anthill.network.lab_smoke`` 定位是 Engine、实验名、
容器状态还是 FRR 回显格式的问题。
"""

import os

import pytest

from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import CaseStatus, CoverageCompleteness, ObservationStatus
from anthill.contracts.goals import VerificationTurnProposal
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.entrypoints.bootstrap import build_application
from anthill.network.environment import LabEnvironment
from anthill.network.frr import READ_BGP_PEER_STATUS, READ_DEVICE_CONFIG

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


async def test_live_diagnose_entry_returns_a_verification_report() -> None:
    r"""CLI 装配出的应用在真实实验上跑完一次验证（只读，不部署）。"""
    plan = VerificationTurnProposal.model_validate(
        {"action": {
            "kind": "EVALUATE",
            "claims": [
                {
                    "role": "DECISIVE",
                    "relevance": "Decide whether the destination is in the CE Loc-RIB.",
                    "claim": {
                        "predicate": "EXISTS",
                        "subject": {
                            "object_type": "BGP_ROUTE",
                            "identity": {
                                "device": "CE",
                                "vrf": "default",
                                "afi_safi": "ipv4",
                                "table": "loc_rib",
                                "prefix": "10.10.10.0/24",
                            },
                        },
                        "scope": {"device": "CE"},
                    },
                }
            ],
        }}
    )
    app = build_application(plans=[plan])

    result = await app.start(
        StartDiagnosisCommand(
            case_id="case:live-entry",
            scenario_id="scenario:live",
            question="Destination 10.10.10.0/24 is unreachable from CE.",
            requested_read_devices={"CE"},
        )
    )

    assert result.status is CaseStatus.ABSTAINED
    assert result.rendered_answer is not None
    assert "predicate=" in result.rendered_answer
    # 真实验证至少要有一次成功取证，否则应显式写出 read statuses 为失败。
    assert "read statuses:" in result.rendered_answer


async def test_live_read_device_config() -> None:
    r"""真实 Containerlab 容器上读取运行配置（READ_DEVICE_CONFIG 实测）。"""
    environment = LabEnvironment.from_env()
    session = await environment.connect()
    device = "CE"

    # 1. 测试 section=bgp（daemon 视图：stdout 41 行，含 3 行 banner，剥离后 38 行规范化正文）
    obs_bgp = await session.adapter().read(
        ReadRequest(
            request_id="live:cfg:bgp",
            case_id="live",
            device=device,
            operation=READ_DEVICE_CONFIG,
            args={"section": "bgp"},
        )
    )
    assert obs_bgp.status is ObservationStatus.SUCCEEDED, obs_bgp.payload
    assert obs_bgp.payload["section"] == "bgp"
    assert obs_bgp.payload["view"] == "bgpd"
    assert obs_bgp.payload["daemon"] == "bgpd"
    assert obs_bgp.payload["command"] == "vtysh -d bgpd -c show running-config bgp"
    assert obs_bgp.payload["completeness"] == CoverageCompleteness.COMPLETE.value
    assert obs_bgp.payload["platform_version"] == "8.4_git"
    assert obs_bgp.payload["banner_offset"] == 3
    assert len(obs_bgp.payload["raw_lines"]) == 38
    assert any("router bgp 65010" in line for line in obs_bgp.payload["raw_lines"])
    assert any("route-map FROM-ISP deny 5" in line for line in obs_bgp.payload["raw_lines"])

    # 2. 测试 section=all（集成视图：stdout 50 行，含 3 行 banner，剥离后 47 行规范化正文）
    obs_all = await session.adapter().read(
        ReadRequest(
            request_id="live:cfg:all",
            case_id="live",
            device=device,
            operation=READ_DEVICE_CONFIG,
            args={"section": "all"},
        )
    )
    assert obs_all.status is ObservationStatus.SUCCEEDED, obs_all.payload
    assert obs_all.payload["section"] == "all"
    assert obs_all.payload["view"] == "integrated-vtysh"
    assert obs_all.payload["daemon"] is None
    assert obs_all.payload["command"] == "vtysh -c show running-config"
    assert obs_all.payload["completeness"] == CoverageCompleteness.COMPLETE.value
    assert obs_all.payload["banner_offset"] == 3
    assert len(obs_all.payload["raw_lines"]) == 47
    assert any("interface eth1" in line for line in obs_all.payload["raw_lines"])

