r"""诊断入口（CLI -> Case Application -> Verification Agent）的端到端测试。

链路：

``.env`` -> `LabEnvironment` -> 运行时节点发现 -> Host 授权
-> `TaskContract` / `InvestigationScope` -> `VerificationAssignment`
-> `HypothesisVerificationAgent` -> `GatekeepingReadGateway` -> 假 Docker CLI
-> `ObservationRecord` -> `EvidenceRecord` -> `VerificationFinding` -> `CaseRunResult`

假 CLI 只替换 Docker 进程；argv 组装、超时、解析、授权、预算与判定都是真实代码。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.contracts.enums import CaseStatus
from anthill.entrypoints.cli import main

LAB = "ebgp-evidence-p0"
ENDPOINT = "ssh://server4"
ENGINE_ID = "engine-abc"
CONTAINER_ID = "b" * 64
PREFIX = "10.10.10.0/24"
NODES = ("client", "ce", "isp", "origin", "server")


def ps_row(node: str) -> str:
    return json.dumps([f"clab-{LAB}-{node}", LAB, node])


def inspect_row(node: str = "ce", *, state: str = "running") -> str:
    return json.dumps(
        [
            CONTAINER_ID,
            f"/clab-{LAB}-{node}",
            "frrouting/frr@sha256:990e83490108b686fd6df3b1cafa6bdbb2714acb00eedb9a89693946f46f45ce",
            state,
            LAB,
            node,
        ]
    )


def route_json(*, present: bool) -> str:
    routes: dict[str, list[dict[str, object]]] = {}
    if present:
        routes[PREFIX] = [
            {
                "valid": True,
                "bestpath": True,
                "network": PREFIX.split("/")[0],
                "prefixLen": int(PREFIX.split("/")[1]),
                "nexthops": [{"ip": "192.0.2.1"}],
            }
        ]
    return json.dumps(
        {
            "vrfId": 0,
            "vrfName": "default",
            "tableVersion": 7,
            "routerId": "10.10.10.1",
            "localAS": 65010,
            "routes": routes,
        }
    )


def scenario(*, present: bool) -> dict[str, object]:
    return {
        "endpoint": ENDPOINT,
        "info": {"stdout": json.dumps(ENGINE_ID)},
        "ps": {"stdout": "\n".join(ps_row(node) for node in NODES) + "\n"},
        "inspect": {"stdout": inspect_row()},
        "exec": {"stdout": route_json(present=present)},
    }


def write_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_cli: Path) -> Path:
    for key in (
        "ANTHILL_NETWORK_MODE",
        "ANTHILL_CONTAINERLAB_NAME",
        "ANTHILL_DOCKER_ENDPOINT",
        "ANTHILL_DOCKER_ENGINE_ID",
        "ANTHILL_DOCKER_CLI",
    ):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    path.write_text(
        "ANTHILL_NETWORK_MODE=containerlab\n"
        f"ANTHILL_CONTAINERLAB_NAME={LAB}\n"
        f"ANTHILL_DOCKER_ENDPOINT={ENDPOINT}\n"
        f"ANTHILL_DOCKER_ENGINE_ID={ENGINE_ID}\n"
        f"ANTHILL_DOCKER_CLI={docker_cli}\n",
        encoding="utf-8",
    )
    return path


def write_scenario(tmp_path: Path) -> Path:
    # 注意文件名不能与假 Docker CLI 的 scenario.json 冲突。
    path = tmp_path / "case.json"
    path.write_text(
        json.dumps(
            {
                "scenario_id": "scenario:f1",
                "task": {"id": 1, "question": "Destination is unreachable."},
            }
        ),
        encoding="utf-8",
    )
    return path


def write_plan(tmp_path: Path, *, device: str = "CE", prefix: str = PREFIX) -> Path:
    path = tmp_path / "plan.json"
    path.write_text(
        json.dumps(
            [
                {
                    "goal_id": "goal:pending",
                    "claims": [
                        {
                            "role": "DECISIVE",
                            "relevance": "Decide whether the destination is in the Loc-RIB.",
                            "claim": {
                                "predicate": "EXISTS",
                                "subject": {
                                    "object_type": "BGP_ROUTE",
                                    "identity": {
                                        "device": device,
                                        "vrf": "default",
                                        "afi_safi": "ipv4",
                                        "table": "loc_rib",
                                        "prefix": prefix,
                                    },
                                },
                                "scope": {"device": device},
                            },
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    return path


def diagnose_args(tmp_path: Path, dotenv: Path, *, plan: Path | None = None, devices=("CE",)):
    args = [
        "diagnose",
        "--input",
        str(write_scenario(tmp_path)),
        "--dotenv",
        str(dotenv),
        "--execute",
        "--case-id",
        "case:entry-test",
    ]
    if plan is not None:
        args += ["--plan", str(plan)]
    for device in devices:
        args += ["--request-device", device]
    return args


def test_preview_needs_no_lab_or_plan(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)

    code = main(
        [
            "diagnose",
            "--input",
            str(write_scenario(tmp_path)),
            "--request-device",
            "CE",
            "--scope-seed",
            "CE",
            "--exclude-fault-target",
            "ISP",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "PREVIEW_ONLY"
    assert payload["command"]["requested_read_devices"] == ["CE"]
    assert payload["command"]["excluded_fault_targets"] == ["ISP"]
    assert "verification_plan" not in payload


def test_execute_requires_a_plan(tmp_path, capsys, fake_docker, monkeypatch) -> None:
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv))

    assert code == 2
    assert "--plan is required with --execute" in capsys.readouterr().err


def test_absent_prefix_becomes_a_committed_false_finding(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv, plan=write_plan(tmp_path)))

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    assert result["case_id"] == "case:entry-test"
    assert result["status"] == CaseStatus.ABSTAINED.value
    assert result["diagnosis_ref"] == "verification-report:assignment:case:entry-test"
    answer = result["rendered_answer"]
    assert f"lab={LAB}" in answer
    assert "status: ANSWERED" in answer
    assert "predicate=FALSE" in answer

    # Engine 核对 -> ps 发现 -> inspect 核对 -> exec 白名单命令；不部署、不重建。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs == ["info", "ps", "inspect", "exec"]
    assert fake_docker.calls()[-1][-2:] == [
        "-c",
        f"show bgp vrf default ipv4 unicast {PREFIX} longer-prefixes json",
    ]


def test_present_prefix_becomes_true_with_positive_evidence(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=True))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv, plan=write_plan(tmp_path)))

    assert code == 0, capsys.readouterr().err
    answer = json.loads(capsys.readouterr().out)["rendered_answer"]
    assert "predicate=TRUE" in answer
    assert "evidence: ev:obs:" in answer


def test_device_outside_the_deployed_lab_is_refused_before_exec(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    plan = write_plan(tmp_path, device="RR1")

    code = main(diagnose_args(tmp_path, dotenv, plan=plan, devices=("RR1",)))

    assert code == 2
    assert "not deployed in this lab: RR1" in capsys.readouterr().err
    # 只做了 Engine 核对与节点发现，没有 inspect/exec，也没有创建 Case。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs == ["info", "ps"]
