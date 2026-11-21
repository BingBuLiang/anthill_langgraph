r"""运行可达性：无 Agent、无 ``--plan`` 时 L1 发现通路到底走了多远。

这是一条**运行可达性**测试：无 Agent、无 ``--plan`` 时，L1 到底走到哪一步。

- **T00（本文件建立）**：Need 数为 0、DiscoveryPass 数为 0、真实设备读取为 0。
  Case 只完成了解释 / 策略核定 / 初始范围初始化。
- **T07（本文件按新语义改写）**：内置播种让同一场景产生一条带来源的
  `PROTOCOL_CONTEXT` 需求，发现通路因此真的启动了一轮。这一轮**不读设备**，
  并把需求如实阻塞为 `UNSUPPORTED_SEMANTICS`：不可达报告只说明“某处不通”，
  没有任何已注册能力能凭它确定一个协议上下文。

两个事实必须分开：**“发现通路启动了”不等于“发了设备读取”**。本文件末尾的
``device_verbs == []`` 就是后者。

“真实设备读取”指 ``inspect`` / ``exec`` 这类会触及设备状态的调用；
``info`` / ``ps`` 属于 Engine 核对与节点发现，不计入读取。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.context import ContextBlockReason, ContextNeedOrigin, ContextNeedStatus
from anthill.contracts.enums import CaseStatus
from anthill.contracts.scopes import CandidateDomain, ContextNeedKind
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


def test_without_agent_or_plan_a_seeded_need_starts_one_bounded_pass(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    """T07：无 Agent 也有 Φ₀/N₀，发现通路因此跑一轮，但仍不读设备。"""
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
        # 1) Need：内置播种（T07）给了 Φ₀/N₀，不再依赖 Scoping Agent。
        (need,) = context.needs
        assert need.kind is ContextNeedKind.PROTOCOL_CONTEXT
        assert need.origin is ContextNeedOrigin.INITIAL_SCOPE
        assert need.source_refs == (f"{tx.scope(case_id).scope_id}#context-need[0]",)
        # 2) DiscoveryPass：通路启动了一轮，并把这条需求明确阻塞，而不是静默跳过。
        (round_record,) = tx.discovery_rounds(case_id)
        assert round_record.round_number == 1
        assert need.status is ContextNeedStatus.BLOCKED
        assert need.block_code is ContextBlockReason.UNSUPPORTED_SEMANTICS
        # 3) 没有任何设备读取尝试：阻塞发生在规划层，不是执行失败。
        assert tx.discovery_attempts(case_id) == ()
        assert case.status is CaseStatus.CREATED
        # 范围只做了初始化，足迹来自症状与已报告上下文。
        scope = tx.scope(case_id)
        assert scope.revision == 0
        assert scope.observation_targets == frozenset({"CE"})
        assert {proposal.domain for proposal in scope.candidate_domains} == {
            CandidateDomain.CONNECTIVITY,
            CandidateDomain.FORWARDING,
        }

    # 3) 真实 Gateway 调用：只有 Engine 核对与节点发现，没有设备读取。
    assert device_verbs(fake_docker.calls()) == []


def test_builtin_seeding_supplies_phi_and_need_without_a_scope_prior(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    """Φ₀/N₀ 有两条来源；内置播种这条不需要 Agent。

    本测试固定“无 Agent ⇒ 仍然有候选域与上下文需求”这一新事实，并检查来源
    标记写进了范围理由，避免以后又把“播种”和“Agent 提案”混成一件事。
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
    # 已经完成“任务解释 → 策略核定 → 初始范围”，所以不是空范围。
    assert "readiness: READY" in answer
    assert "observation: CE" in answer
    # 范围理由里带着来源分界：内置播种负责一个最小方向集合，没有 Agent 参与。
    assert "DETERMINISTIC_SEED: 2 candidate domain(s) and 1 context need(s)" in answer
    assert "AGENT_PROPOSED" not in answer
    # 需求已经获得身份与状态，因此角色从“范围里的提议快照”变成 Case Context 记录。
    assert "context-needs (case context rev" in answer
    assert "PROTOCOL_CONTEXT" in answer
    assert "context-need-seeds" not in answer
