r"""运行可达性：无 Agent、无 ``--plan`` 时 L1 发现通路到底走了多远。

这不是一条“功能正确”的测试，而是一条**基线快照**测试。它把当前的真实表现
钉下来，供后续任务修改预期：

- **T00（本文件建立）**：无 Agent 时 Need 数为 0、DiscoveryPass 数为 0、
  真实设备读取次数为 0。Case 只完成了解释 / 策略核定 / 初始范围初始化。
- **T07 之后**：同一场景应当产生真实可执行的 Need，并至少走一次有界发现
  （或给出明确的阻塞结论）。届时本文件的期望值需要按新语义改写，而不是
  把新行为包回旧断言里。

“真实设备读取”指 ``inspect`` / ``exec`` 这类会触及设备状态的调用；
``info`` / ``ps`` 属于 Engine 核对与节点发现，不计入读取。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.enums import CaseStatus
from anthill.entrypoints.cli import main

LAB = "ebgp-evidence-p0"
ENDPOINT = "ssh://server4"
ENGINE_ID = "engine-abc"
CONTAINER_ID = "b" * 64
NODES = ("client", "ce", "isp", "origin", "server")
QUESTION = "Destination 10.9.9.9 is unreachable from CE."

#: ``info`` / ``ps`` 是 Engine 与节点发现，不是设备读取。
DISCOVERY_VERBS = frozenset({"info", "ps"})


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
    return [verb for verb in verbs if verb not in DISCOVERY_VERBS]


def test_without_agent_or_plan_the_case_stops_after_initialization(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    """T00 基线：无 Agent、无 ``--plan`` 时，发现通路一次都没有启动。"""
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
            "case:reachability",
            "--request-device",
            "CE",
            "--state-db",
            str(state_db),
        ]
    )

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == CaseStatus.CREATED.value
    assert result["diagnosis_ref"] is None

    case_id = result["case_id"]
    with SQLiteDomainStore(state_db).transaction(write=False) as tx:
        case: CaseRecord = tx.get(case_id)
        context = tx.context(case_id)
        # --- 以下三项即本测试要钉住的“可达性”指标 ---
        # 1) Need：没有任何被跟踪的上下文需求，因为 Φ₀/N₀ 只在 Scoping Agent
        #    给出 ScopePrior 时才被播种（见 case/scoping.py）。
        assert context.needs == ()
        # 2) DiscoveryPass：一次都没有提交过，说明发现通路未启动。
        assert tx.discovery_rounds(case_id) == ()
        assert tx.discovery_attempts(case_id) == ()
        assert case.status is CaseStatus.CREATED
        # 范围只做了初始化，足迹来自症状与已报告上下文。
        scope = tx.scope(case_id)
        assert scope.revision == 0
        assert scope.observation_targets == frozenset({"CE"})

    # 3) 真实 Gateway 调用：只有 Engine 核对与节点发现，没有设备读取。
    assert device_verbs(fake_docker.calls()) == []


def test_context_need_seeds_are_empty_without_a_scope_prior(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    """Φ₀/N₀ 的来源目前唯一：Scoping Agent 的 ``ScopePrior``。

    本测试固定“无 Agent ⇒ 无候选域 / 无上下文需求提议”这一事实，
    避免在 T07 之前误以为播种已经可达。
    """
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
    # 已经完成“任务解释 → 策略核定 → 初始范围”，所以不是空范围；
    # 但需求与候选域仍然是空的。
    assert "readiness: READY" in answer
    assert "observation: CE" in answer
    assert "context-need-seeds" not in answer
