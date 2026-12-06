r"""核对无模型且无显式验证计划时的 Case 初始化和设备读取边界。

“真实设备读取”指 ``inspect`` / ``exec`` 这类会触及设备状态的调用；
``info`` / ``ps`` 属于 Engine 核对与节点发现，不计入读取。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.entrypoints.cli import main

LAB = "ebgp-evidence-p0"
ENDPOINT = "ssh://server4"
ENGINE_ID = "engine-abc"
CONTAINER_ID = "b" * 64
NODES = ("client", "ce", "isp", "origin", "server")
QUESTION = "Destination 10.9.9.9 is unreachable from CE."

#: ``info`` / ``ps`` 是 Engine 与节点发现，不是设备读取。
ENVIRONMENT_VERBS = frozenset({"info", "ps"})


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


def scenario() -> dict[str, object]:
    return {
        "endpoint": ENDPOINT,
        "info": {"stdout": json.dumps(ENGINE_ID)},
        "ps": {"stdout": "\n".join(ps_row(node) for node in NODES) + "\n"},
        "inspect": {"stdout": inspect_row()},
        # 故意不提供 exec：本测试要证明当前不会发起设备读取。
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


def write_case_input(tmp_path: Path, question: str = QUESTION) -> Path:
    path = tmp_path / "case_input.json"
    path.write_text(
        json.dumps({"scenario_id": "scenario:f1", "task": {"id": 1, "question": question}}),
        encoding="utf-8",
    )
    return path


def device_verbs(calls: list[list[str]]) -> list[str]:
    verbs = [call[2] if call[0] == "--host" else call[0] for call in calls]
    return [verb for verb in verbs if verb not in ENVIRONMENT_VERBS]


def test_builtin_seeding_supplies_directions_without_automatic_reads(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario())
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    state_db = tmp_path / "state.sqlite3"

    code = main(
        [
            "diagnose",
            "--input",
            str(write_case_input(tmp_path)),
            "--dotenv",
            str(dotenv),
            "--execute",
            "--case-id",
            "case:reachability-seeds",
            "--request-device",
            "CE",
            "--state-db",
            str(state_db),
        ]
    )

    assert code == 0, capsys.readouterr().err
    answer = json.loads(capsys.readouterr().out)["rendered_answer"]
    # 已经完成“任务解释 → 策略核定 → 初始范围”，所以不是空范围。
    assert "readiness: READY" in answer
    assert "observation: CE" in answer
    # 范围理由里带着来源分界：内置播种负责一个最小方向集合，没有 Agent 参与。
    assert "DETERMINISTIC_SEED: 2 candidate domain(s) from symptoms and protocol context" in answer
    assert "AGENT_PROPOSED" not in answer
    assert "PROTOCOL_CONTEXT" not in answer
    assert device_verbs(fake_docker.calls()) == []
