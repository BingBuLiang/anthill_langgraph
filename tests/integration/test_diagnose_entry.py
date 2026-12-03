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
import os
import signal
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep

import pytest
from gda_fixtures import validate_scripted_turn
from pydantic import BaseModel

from native_tool_fixture import ScriptedVerificationFixture

from anthill.case.application import VerificationCaseApplication
from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.case.discovery_persistence import SQLiteDiscoveryPersistence
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.goals import VerificationGoal
from anthill.contracts.case import CaseRecord
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.enums import BudgetResource, CaseStatus, TruthValue
from anthill.contracts.errors import ContractViolation
from anthill.contracts.scopes import InvestigationScope
from anthill.entrypoints.cli import main
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.adapters.containerlab import ContainerlabReadGateway
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteResponse
from anthill.network.environment import LabEnvironment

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


@pytest.fixture
def route_checker_input(monkeypatch):
    """Supply typed exact-prefix evidence at the adapter boundary for Checker tests.

    The production Containerlab adapter archives stdout. This fixture provides the
    separate typed input that formal route verification requires.
    """
    original = ContainerlabReadGateway.read

    async def read(adapter, request):
        observation = await original(adapter, request)
        if request.operation != READ_BGP_ROUTE or observation.status.value != "SUCCEEDED":
            return observation
        assert not observation.truncated
        assert request.scope.table == "loc_rib"
        assert request.args["prefix"] == PREFIX
        assert request.device == "CE"
        payload = BgpRouteResponse.model_validate({
            "scope": {"device": request.device, **request.scope.model_dump(exclude_none=True),
                      **request.args},
            "routes": [], "completeness": "COMPLETE",
            "config_epoch": observation.payload["config_epoch"],
            "state_epoch": observation.payload["state_epoch"],
        })
        return observation.model_copy(update={
            "normalization_status": "READY",
            "payload": payload.model_dump(mode="json"),
        })

    monkeypatch.setattr(ContainerlabReadGateway, "read", read)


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


_DEFAULT_QUESTION = "Destination 10.9.9.9 is unreachable from CE."


def write_scenario(tmp_path: Path, question: str = _DEFAULT_QUESTION) -> Path:
    # 注意文件名不能与假 Docker CLI 的 scenario.json 冲突。
    path = tmp_path / "case.json"
    path.write_text(
        json.dumps({"scenario_id": "scenario:f1", "task": {"id": 1, "question": question}}),
        encoding="utf-8",
    )
    return path


def write_plan(tmp_path: Path, *, device: str = "CE", prefix: str = PREFIX) -> Path:
    path = tmp_path / "plan.json"
    path.write_text(
        json.dumps(
            [
                {"action": {
                    "kind": "EVALUATE",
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
                }}
            ]
        ),
        encoding="utf-8",
    )
    return path


def diagnose_args(
    tmp_path: Path,
    dotenv: Path,
    *,
    plan: Path | None = None,
    devices=("CE",),
    question: str = _DEFAULT_QUESTION,
):
    args = [
        "diagnose",
        "--input",
        str(write_scenario(tmp_path, question)),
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
            "--exclude-fault-target",
            "ISP",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "PREVIEW_ONLY"
    assert payload["command"]["requested_read_devices"] == ["CE"]
    assert payload["command"]["excluded_fault_targets"] == ["ISP"]
    assert payload["interpretation"]["goal"]["symptoms"]
    assert "verification_plan" not in payload


@pytest.mark.parametrize("devices", [(), ("CE",)])
def test_execute_without_a_plan_only_initializes_the_case(
    tmp_path, capsys, fake_docker, monkeypatch, devices,
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv, devices=devices))

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == CaseStatus.CREATED.value
    assert result["diagnosis_ref"] is None
    pack = result["context_pack"]
    assert set(pack["task_constraints"]["readable_devices"]) == (
        set(devices) if devices else {node.upper() for node in NODES}
    )
    assert pack["investigation_scope"]["observation_targets"] == ["CE"]
    answer = result["rendered_answer"]
    # 只完成了任务解释、策略核定与初始范围初始化。
    assert "task contract: case:entry-test" in answer
    assert "goal: ROOT_CAUSE_ANALYSIS @ CONFIGURATION_LEVEL" in answer
    assert "observation: CE" in answer
    assert "General Diagnosis" in answer
    # 没有 Claim Plan 就不应发生任何设备读取。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs == ["info", "ps"]


def test_reported_topology_becomes_a_local_network_context(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    question = json.loads(
        (Path(__file__).resolve().parents[2] / "examples" / "ebgp_evidence_p0_f1.json").read_text(
            encoding="utf-8"
        )
    )["task"]["question"]

    code = main(diagnose_args(tmp_path, dotenv, question=question))

    assert code == 0, capsys.readouterr().err
    answer = json.loads(capsys.readouterr().out)["rendered_answer"]
    # 节点清单里的五台设备不会自动连成一条链；只有 η 里的连接陈述才成边。
    # 设备级报告只得到 REPORTED_CONNECTIVITY，不是接口级 PHYSICAL_LINK。
    assert "network-context (local relations rev 4" in answer
    assert (
        "REPORTED_CONNECTIVITY [USER_REPORTED] DEVICE(device=CLIENT) — DEVICE(device=CE)"
        in answer
    )
    _assert_only_model_expressible("PHYSICAL_LINK", answer)
    assert "refs: reported-context:0 | epoch: none" in answer
    assert "gaps: (none)" in answer
    # 这只是初始化：没有设备读取，也没有任何结论。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs == ["info", "ps"]


def test_empty_scope_is_reported_instead_of_reading_every_device(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    # 只说“不可达”，没有任何设备名：症状合法，但还没有可定位的对象。
    code = main(diagnose_args(tmp_path, dotenv, question="Destination is unreachable."))

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == CaseStatus.CREATED.value
    answer = result["rendered_answer"]
    assert "readiness: DISCOVERY_REQUIRED" in answer
    assert "observation: (none)" in answer
    # 绑定不上对象时一个设备也不读：不能把“不知道”当成“全都能读”。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs == ["info", "ps"]


def test_empty_scope_refuses_device_level_verification(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(
        diagnose_args(
            tmp_path,
            dotenv,
            plan=write_plan(tmp_path),
            question="Destination is unreachable.",
        )
    )

    assert code == 2
    assert "SCOPE_NOT_READY" in capsys.readouterr().err
    # 计划不能替范围补出目标：仍然只做了 Engine 核对与节点发现。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs == ["info", "ps"]


def test_cli_exclusion_reaches_the_contract_without_blocking_reads(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv) + ["--exclude-fault-target", "CE"])

    assert code == 0, capsys.readouterr().err
    answer = json.loads(capsys.readouterr().out)["rendered_answer"]
    assert "readable: CE" in answer
    assert "excluded-fault-targets: CE" in answer
    # 排除归因不禁止读取；但没有任何设备还能被认定为故障根因。
    assert "fault-search: (none)" in answer


def test_output_spec_shapes_the_presentation_without_inventing_a_conclusion(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    question = (
        "Destination 10.10.10.0/24 is unreachable from CE. "
        "Output format: fault-node;destination-IP;fault-reason. "
        "Choose fault-reason from these categories: route-advertisement, forwarding."
    )

    code = main(diagnose_args(tmp_path, dotenv, plan=write_plan(tmp_path), question=question))

    assert code == 0, capsys.readouterr().err
    answer = json.loads(capsys.readouterr().out)["rendered_answer"]
    assert "answer format: format=LINE_RECORDS" in answer
    assert "fields=fault-node;destination-IP;fault-reason" in answer
    assert "reasons=route-advertisement,forwarding" in answer
    # 没有 L5 结论时不得为了凑格式编造 fault-node / fault-reason。
    assert "不臆造 fault-node / fault-reason 取值" in answer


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


# --------------------------------------------------------------- scoping agent

_FAKE_AGENT_MODULE = '''\
"""Test double for a natural-language Scoping Agent."""

from anthill.case.interpretation import UserTaskConstraints
from anthill.contracts.case import DiagnosisGoal
from anthill.contracts.scopes import (
    CandidateDomain,
    CandidateDomainProposal,
    ContextNeedKind,
    ContextNeedProposal,
    ScopePrior,
)
from anthill.diagnosis.scoping import ScopingAgentProposal


class FixedAgent:
    async def interpret(self, request):
        return ScopingAgentProposal(
            goal=DiagnosisGoal.single_symptom(
                "operator reports traffic to 10.10.10.0/24 never arrives",
                object_hints=("CE", "10.10.10.0/24"),
            ),
            requested_constraints=UserTaskConstraints(),
            scope_prior=ScopePrior(
                observation_targets=("CE", "ISP"),
                fault_search_targets=("CE",),
                protocol_domains=("bgp",),
                candidate_domains=(
                    CandidateDomainProposal(
                        domain=CandidateDomain.CONNECTIVITY,
                        rationale="the operator only reports that traffic never arrives",
                        related_symptom_indices=(0,),
                    ),
                ),
                context_need_proposals=(
                    ContextNeedProposal(
                        kind=ContextNeedKind.PROTOCOL_CONTEXT,
                        question="Which forwarding or routing context is relevant here?",
                        purpose="decide which network behaviour to investigate",
                        related_object_hints=("CE",),
                        related_symptom_indices=(0,),
                    ),
                ),
                rationale="agent reading of the operator wording",
            ),
            confidence_notes=("gaps=" + ",".join(gap.value for gap in request.gaps),),
        )


def build():
    return FixedAgent()
'''

_UNCLEAR_QUESTION = "Traffic from the client to 10.10.10.0/24 never arrives; please take a look."


def test_preview_reports_deterministic_gaps_without_a_lab(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)

    code = main(
        [
            "diagnose",
            "--input",
            str(write_scenario(tmp_path, "Output format: fault-node;fault-reason.")),
            "--request-device",
            "CE",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["interpretation"]["goal"] is None
    assert payload["interpretation_state"] == "DETERMINISTIC_ONLY"
    assert payload["gaps"] == ["NO_SYMPTOM"]
    # 预览不连接实验，因此生效策略仍待核定。
    assert payload["effective_policy"] == "PENDING_HOST_RESOLUTION"


def test_question_without_a_symptom_is_refused_when_no_agent_is_configured(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv, question=_UNCLEAR_QUESTION))

    assert code == 2
    err = capsys.readouterr().err
    assert "no identifiable fault symptom" in err
    assert "NO_SYMPTOM" in err


def test_scoping_agent_fills_what_the_deterministic_rules_cannot_read(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    (tmp_path / "demo_scoping_agent.py").write_text(_FAKE_AGENT_MODULE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    code = main(
        diagnose_args(tmp_path, dotenv, question=_UNCLEAR_QUESTION)
        + ["--scoping-agent", "demo_scoping_agent:build"]
    )

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == CaseStatus.CREATED.value
    answer = result["rendered_answer"]
    assert "note: scoping agent resolved gaps: NO_SYMPTOM" in answer
    assert "note: scoping agent: gaps=NO_SYMPTOM" in answer
    # Agent 的候选走的是普通策略核定：只有 CE 被授权读取。
    assert "readable: CE" in answer
    assert "observation: CE" in answer
    # prior 里的 ISP 没有读取授权，只能进入 frontier，不能凭空扩权。
    assert "frontier: ISP" in answer
    # Agent 的候选域与上下文需求只作为“待调查方向 / 开放问题”出现，不是结论。
    assert "candidate-domains (unverified investigation directions):" in answer
    assert "CONNECTIVITY (symptoms: 0)" in answer
    # 需求在 Case Context 里获得身份与状态：提议退化为不可变快照。
    assert "context-needs (case context rev" in answer
    assert "readiness: READY" in answer
    assert "PROTOCOL_CONTEXT (symptoms: 0)" in answer

    pack = result["context_pack"]
    (need,) = pack["context_needs"]["open"]
    assert need["kind"] == "PROTOCOL_CONTEXT"
    assert not pack["context_needs"]["blocked"]
    assert pack["discovery_feedback"]["reads"] == 0


# ------------------------------------------------- P3-B 端到端接线（发现真的会跑）


_DISCOVERY_AGENT_MODULE = '''\
"""Test double: an agent that leaves one answerable LOGICAL_RELATION need open."""

from anthill.case.interpretation import UserTaskConstraints
from anthill.contracts.case import DiagnosisGoal
from anthill.contracts.scopes import ContextNeedKind, ContextNeedProposal, ScopePrior
from anthill.diagnosis.scoping import ScopingAgentProposal


class PeerNeedAgent:
    async def interpret(self, request):
        return ScopingAgentProposal(
            goal=DiagnosisGoal.single_symptom(
                "traffic from the client to 10.10.10.0/24 never arrives",
                object_hints=("CE",),
            ),
            requested_constraints=UserTaskConstraints(),
            scope_prior=ScopePrior(
                observation_targets=("CE",),
                fault_search_targets=("CE",),
                # 需求问的是 BGP 邻居；能力选择要求范围已确立该协议域，
                # 所以这里必须由提议方声明，而不是让规划层从问句里猜。
                protocol_domains=("bgp",),
                context_need_proposals=(
                    ContextNeedProposal(
                        kind=ContextNeedKind.LOGICAL_RELATION,
                        question="Which BGP peers are configured on CE?",
                        purpose="find the logical BGP adjacencies to investigate",
                        related_object_hints=("CE",),
                        related_symptom_indices=(0,),
                    ),
                ),
                rationale="the operator wording points at CE BGP peering",
            ),
        )


def build():
    return PeerNeedAgent()
'''

_UNSCOPED_NEED_AGENT_MODULE = '''\
"""Test double: the same need, but the proposal never names a protocol domain."""

from anthill.case.interpretation import UserTaskConstraints
from anthill.contracts.case import DiagnosisGoal
from anthill.contracts.scopes import ContextNeedKind, ContextNeedProposal, ScopePrior
from anthill.diagnosis.scoping import ScopingAgentProposal


class UnscopedNeedAgent:
    async def interpret(self, request):
        return ScopingAgentProposal(
            goal=DiagnosisGoal.single_symptom(
                "traffic from the client to 10.10.10.0/24 never arrives",
                object_hints=("CE",),
            ),
            requested_constraints=UserTaskConstraints(),
            scope_prior=ScopePrior(
                observation_targets=("CE",),
                fault_search_targets=("CE",),
                context_need_proposals=(
                    ContextNeedProposal(
                        kind=ContextNeedKind.LOGICAL_RELATION,
                        question="Which BGP peers are configured on CE?",
                        purpose="find the logical BGP adjacencies to investigate",
                        related_object_hints=("CE",),
                        related_symptom_indices=(0,),
                    ),
                ),
                rationale="the operator wording points at CE peering",
            ),
        )


def build():
    return UnscopedNeedAgent()
'''


def _need_of_kind(needs, kind: str):
    """按类型取需求摘要；快照有两条来源后，条数不再恒为 1。"""
    matched = [need for need in needs if need["kind"] == kind]
    assert len(matched) == 1, f"expected exactly one {kind} need, got {len(matched)}"
    return matched[0]


def _assert_only_model_expressible(term: str, answer: str) -> None:
    r"""P0-3：某关系类型只能出现在“模型可表达”面，绝不能出现在“已观察到”面。

    能力透明投影把“模型能表达”与“本案例已观察到”分成两行：模型能表达
    `PHYSICAL_LINK` ≠ 本案例观察到了物理链路。该断言锁定这一点。
    """
    lines = answer.splitlines()
    model = [
        line for line in lines
        if line.lstrip().startswith("model-expressible relation-types:")
    ]
    observed = [
        line for line in lines if line.lstrip().startswith("observed relation-types:")
    ]
    assert model and any(term in line for line in model), f"{term} should be expressible"
    assert all(term not in line for line in observed), f"{term} must not be listed as observed"


def _peer_summary(total_peers: int = 1) -> str:
    r"""READ_BGP_PEER_STATUS 的合法回显；让发现读取能 SUCCEEDED。"""
    return json.dumps(
        {
            "vrfId": 0,
            "vrfName": "default",
            "routerId": "10.10.10.1",
            "localAS": 65000,
            "peers": {"192.0.2.2": {"remoteAs": 65001, "state": "Established"}},
            "totalPeers": total_peers,
            "displayedPeers": 1,
        }
    )


def test_without_an_answerable_need_discovery_reads_nothing(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    r"""没有 BGP 提示时不产生协议级需求，也不读设备：方向不能靠猜。"""
    scenario_data = scenario(present=False)
    scenario_data["exec"] = {"stdout": _peer_summary()}
    fake_docker.configure(scenario_data)
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv))

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    pack = result["context_pack"]
    assert pack["investigation_scope"]["protocol_domains"] == []
    assert pack["context_needs"]["resolved"] == []
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs.count("exec") == 0
    assert not pack["context_needs"]["blocked"]
    assert not pack["context_needs"]["open"]


def test_a_need_without_an_established_protocol_domain_reads_nothing(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    r"""P3 的“不可读场景”：意图相同不等于同一个问题，没有协议域就不读。

    这里的需求问句同样写着 “BGP peers”，提议却没有声明 `protocol_domains`，
    任务原文也只说“流量到不了”。此时 `READ_BGP_PEER_STATUS` 虽然提供了
    `LOGICAL_BINDING_LISTING`，但它无法证明与当前已确立的协议域相关：派发一次
    邻居枚举等于把“某处不通”偷偷换成“去看看 BGP”。合法结果是结构化阻塞，
    读取数为 0，也不产生任何伪证据。
    """
    scenario_data = scenario(present=False)
    scenario_data["exec"] = {"stdout": _peer_summary()}
    fake_docker.configure(scenario_data)
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    (tmp_path / "unscoped_discovery_agent.py").write_text(
        _UNSCOPED_NEED_AGENT_MODULE, encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    code = main(
        diagnose_args(tmp_path, dotenv, question=_UNCLEAR_QUESTION)
        + [
            "--scoping-agent",
            "unscoped_discovery_agent:build",
            "--state-db",
            str(tmp_path / "unscoped.sqlite3"),
        ]
    )

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    pack = result["context_pack"]
    assert pack["investigation_scope"]["protocol_domains"] == []
    feedback = pack["discovery_feedback"]
    assert feedback["reads"] == 0
    assert feedback["new_evidence_refs"] == feedback["new_relation_refs"] == []
    needs = pack["context_needs"]
    logical = _need_of_kind([*needs["open"], *needs["blocked"]], "LOGICAL_RELATION")
    gap = next(
        item for item in feedback["remaining_gaps"] if item["need_id"] == logical["need_id"]
    )
    assert gap["code"] == "NO_SUPPORTED_CAPABILITY"
    assert "established by the task (none)" in gap["detail"]
    assert "READ_BGP_PEER_STATUS(bgp)" in gap["detail"]
    # 需求被明确阻塞，而不是静默留在 PENDING 里等待下一轮。
    assert logical["status"] == "BLOCKED"
    assert logical["block_code"] == "NO_SUPPORTED_CAPABILITY"
    assert "context-discovery (read-only pass; 0 read(s)" in result["rendered_answer"]
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert "exec" not in verbs
    with SQLiteDomainStore(tmp_path / "unscoped.sqlite3").transaction(write=False) as tx:
        assert tx.evidence(result["case_id"]) == ()
        assert tx.observations(result["case_id"]) == ()
        assert tx.network_view(result["case_id"]).relations == ()


def test_resume_releases_undelivered_attempt_then_continues_original_case(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    scenario_data = scenario(present=False)
    scenario_data["exec"] = {"stdout": _peer_summary()}
    fake_docker.configure(scenario_data)
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    (tmp_path / "demo_discovery_agent.py").write_text(_DISCOVERY_AGENT_MODULE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    database = tmp_path / "state.sqlite3"

    def lose_process_before_dispatch(self, attempt):
        assert attempt.lease_expires_at <= datetime.now(UTC)
        raise ContractViolation("interrupted after reserve")

    # Use an expired clock for the initial worker, without touching SQLite rows by hand.
    original_init = SQLiteDiscoveryPersistence.__init__

    def init_with_past_clock(self, *args, **kwargs):
        original_init(self, *args, **kwargs, now=lambda: datetime.now(UTC) - timedelta(minutes=5))

    with monkeypatch.context() as crash:
        crash.setattr(SQLiteDiscoveryPersistence, "__init__", init_with_past_clock)
        crash.setattr(SQLiteDiscoveryPersistence, "_start_attempt", lose_process_before_dispatch)
        code = main(
            diagnose_args(tmp_path, dotenv, question=_UNCLEAR_QUESTION)
            + ["--scoping-agent", "demo_discovery_agent:build", "--state-db", str(database)]
        )
    assert code == 2
    assert "interrupted after reserve" in capsys.readouterr().err
    calls_before_resume = fake_docker.calls()
    assert all("exec" not in call for call in calls_before_resume)

    resume = ["resume", "--case-id", "case:entry-test", "--state-db", str(database)]
    assert main(resume) == 0
    offline = json.loads(capsys.readouterr().out)
    (released,) = offline["attempts"]
    assert released["status"] == "RELEASED"
    assert not offline["budget"]["used"]
    assert not offline["events"]
    assert fake_docker.calls() == calls_before_resume

    assert main(resume + ["--execute", "--dotenv", str(dotenv)]) == 0
    continued = json.loads(capsys.readouterr().out)
    old, committed = continued["attempts"]
    assert old["status"] == "RELEASED"
    assert committed["status"] == "COMMITTED"
    assert committed["action_id"] == released["action_id"]
    assert committed["attempt_id"] != released["attempt_id"]
    assert continued["budget"]["used"] == {"NETWORK_READ": 1}
    assert any(
        need["kind"] == "LOGICAL_RELATION" and need["status"] == "RESOLVED"
        for need in continued["context"]["needs"]
    )
    assert len(continued["events"]) == 1
    calls_after_commit = fake_docker.calls()
    assert len([call for call in calls_after_commit if "exec" in call]) == 1

    assert main(resume + ["--execute", "--dotenv", str(dotenv)]) == 0
    resumed = json.loads(capsys.readouterr().out)
    for key in ("attempts", "budget", "evidence", "events", "executions"):
        assert resumed[key] == continued[key]
    assert not any("exec" in call for call in fake_docker.calls()[len(calls_after_commit):])


_CRASH_WORKER = """
import sys
from pathlib import Path
from threading import Event

from anthill.case.discovery_persistence import SQLiteDiscoveryPersistence
from anthill.case.discovery_state import DiscoveryAttemptStatus
from anthill.case.sqlite_store import DomainTransaction
from anthill.entrypoints.cli import main
from anthill.network.adapters.containerlab import ContainerlabReadGateway
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteResponse
from anthill.network.environment import LabEnvironment

phase, marker, *arguments = sys.argv[1:]


def pause():
    Path(marker).touch()
    Event().wait()


if phase == "before_reserve":
    SQLiteDiscoveryPersistence._reserve_attempt = lambda *args: pause()
elif phase == "after_reserve":
    SQLiteDiscoveryPersistence._start_attempt = lambda *args: pause()
elif phase == "after_gateway":
    SQLiteDiscoveryPersistence._commit_attempt = lambda *args: pause()
elif phase == "scope_conflict":
    commit = SQLiteDiscoveryPersistence._commit_attempt

    def wait_and_commit(self, *args):
        checkpoint = Path(marker)
        checkpoint.touch()
        while not checkpoint.with_suffix(".continue").exists():
            Event().wait(0.02)
        return commit(self, *args)

    SQLiteDiscoveryPersistence._commit_attempt = wait_and_commit
elif phase == "inside_commit":
    advance = DomainTransaction.transition_discovery_attempt

    def transition(tx, attempt, status):
        advance(tx, attempt, status)
        if status is DiscoveryAttemptStatus.COMMITTED:
            pause()

    DomainTransaction.transition_discovery_attempt = transition
elif phase == "after_commit":
    commit = SQLiteDiscoveryPersistence.commit_attempt

    async def commit_and_pause(self, *args, **kwargs):
        await commit(self, *args, **kwargs)
        pause()

    SQLiteDiscoveryPersistence.commit_attempt = commit_and_pause

raise SystemExit(main(arguments))
"""

_RESUME_AFTER_EXPIRY = """
import sys
from datetime import UTC, datetime, timedelta
from anthill.entrypoints import cli

recover = cli.recover_discovery
cli.recover_discovery = lambda store, case: recover(
    store, case, now=datetime.now(UTC) + timedelta(minutes=10)
)
raise SystemExit(cli.main(sys.argv[1:]))
"""

_CONSUMER_WORKER = """
import json
import sys
from pathlib import Path
from threading import Event

from anthill.case.discovery_events import consume_discovery_events
from anthill.case.sqlite_store import SQLiteDomainStore

database, case_id, consumer, mode, marker, start = sys.argv[1:]
store = SQLiteDomainStore(database)
if mode == "compete":
    Path(marker).touch()
    while not Path(start).exists():
        Event().wait(0.02)

def apply(tx, event):
    case = tx.get(case_id)
    tx.replace(case.model_copy(update={"revision": case.revision + 1}), case.revision)
    if mode == "interrupt":
        Path(marker).touch()
        Event().wait()

print(json.dumps(consume_discovery_events(store, case_id, consumer, apply)))
"""


@contextmanager
def _child_process(source: str, *arguments: str):
    with subprocess.Popen(
        [sys.executable, "-c", source, *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)


def _wait_for_marker(proc: subprocess.Popen[str], marker: Path) -> None:
    deadline = monotonic() + 10
    while not marker.exists():
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            pytest.fail(f"worker exited before its checkpoint\n{out}\n{err}")
        if monotonic() >= deadline:
            pytest.fail(f"worker did not reach {marker.name}")
        sleep(0.02)


def _run_child(arguments: list[str]):
    return subprocess.run(
        [sys.executable, *arguments],
        text=True,
        capture_output=True,
        timeout=15,
    )


def _crash_case(tmp_path, fake_docker, monkeypatch):
    scenario_data = scenario(present=False)
    scenario_data["exec"] = {"stdout": _peer_summary()}
    fake_docker.configure(scenario_data)
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    (tmp_path / "crash_discovery_agent.py").write_text(_DISCOVERY_AGENT_MODULE, encoding="utf-8")
    pythonpath = os.environ.get("PYTHONPATH")
    pythonpath = os.pathsep.join(part for part in (str(tmp_path), pythonpath) if part)
    monkeypatch.setenv("PYTHONPATH", pythonpath)
    path = tmp_path / "case.sqlite3"
    args = diagnose_args(tmp_path, dotenv, question=_UNCLEAR_QUESTION) + [
        "--scoping-agent", "crash_discovery_agent:build", "--state-db", str(path),
    ]
    resume = ["resume", "--case-id", "case:entry-test", "--state-db", str(path)]
    return path, args, resume


@pytest.mark.skipif(os.name != "posix", reason="requires SIGKILL")
@pytest.mark.parametrize(
    ("phase", "status", "reads", "charged"),
    [
        ("before_reserve", None, 0, 0),
        ("after_reserve", "RELEASED", 0, 0),
        ("after_gateway", "UNCERTAIN", 1, 1),
        ("inside_commit", "UNCERTAIN", 1, 1),
        ("after_commit", "COMMITTED", 1, 1),
    ],
)
def test_discovery_recovers_after_sigkill(
    tmp_path, fake_docker, monkeypatch, phase, status, reads, charged
) -> None:
    path, diagnose, resume = _crash_case(tmp_path, fake_docker, monkeypatch)
    marker = tmp_path / "checkpoint"
    with _child_process(_CRASH_WORKER, phase, str(marker), *diagnose) as proc:
        _wait_for_marker(proc, marker)
        if phase == "after_gateway":
            # Another process can inspect the lease but cannot start another query.
            blocked = _run_child(
                ["-m", "anthill", *resume, "--execute", "--dotenv", str(tmp_path / ".env")]
            )
            assert blocked.returncode == 2
            assert "DISCOVERY_LEASE_ACTIVE" in blocked.stderr
        proc.kill()
        out, err = proc.communicate(timeout=10)
        assert proc.returncode == -signal.SIGKILL, (out, err)
        assert not out

    calls_after_kill = fake_docker.calls()
    assert sum("exec" in call for call in calls_after_kill) == reads
    restored = _run_child(["-c", _RESUME_AFTER_EXPIRY, *resume])
    assert restored.returncode == 0, restored.stderr
    state = json.loads(restored.stdout)
    assert fake_docker.calls() == calls_after_kill
    assert [item["status"] for item in state["attempts"]] == ([] if status is None else [status])
    assert state["budget"]["used"] == ({"NETWORK_READ": charged} if charged else {})
    assert state["budget"]["reservations"] == {}

    case_id = state["case"]["case_id"]
    with SQLiteDomainStore(path).transaction(write=False) as tx:
        budget_revision, _ = tx.budget(case_id, "DISCOVERY")
        assert tx.discovery_rounds(case_id) == ()
        assert len(tx.observations(case_id)) == int(status == "COMMITTED")
    rebuilt = state["context_pack"]
    assert rebuilt["investigation_scope"]["revision"] == 0
    assert rebuilt["remaining_budget"] == {"NETWORK_READ": 2 - charged}
    if status == "COMMITTED":
        (observation_result,) = state["executions"]
        (event,) = state["events"]
        (observation,) = rebuilt["observation_summary"]
        assert state["attempts"][0]["attempt_id"] == event["request_id"]
        assert observation_result["observation"]["observation_id"] == observation["observation_id"]
        assert observation["normalization_status"] == "READY"
        assert observation["raw_output_refs"]
        assert rebuilt["network_context"]["revision"] == 1
        assert any(
            need["kind"] == "LOGICAL_RELATION"
            for need in rebuilt["context_needs"]["resolved"]
        )
    else:
        assert state["evidence"] == state["executions"] == state["events"] == []
        assert rebuilt["context_needs"]["open"][0]["status"] == "PENDING"
        assert rebuilt["network_context"]["revision"] == 0
        assert rebuilt["discovery_feedback"] is None

    repeated = _run_child(["-m", "anthill", *resume])
    assert repeated.returncode == 0, repeated.stderr
    again = json.loads(repeated.stdout)
    # JSON arrays representing sets can be ordered differently in separate Python processes.
    assert CaseRecord.model_validate(again.pop("case")) == CaseRecord.model_validate(
        state.pop("case")
    )
    assert InvestigationScope.model_validate(again.pop("scope")) == (
        InvestigationScope.model_validate(state.pop("scope"))
    )
    assert again == state
    with SQLiteDomainStore(path).transaction(write=False) as tx:
        assert tx.budget(case_id, "DISCOVERY")[0] == budget_revision


@pytest.mark.skipif(os.name != "posix", reason="requires SIGKILL")
def test_progress_consumption_survives_crash_and_competing_processes(
    tmp_path, fake_docker, monkeypatch
) -> None:
    path, diagnose, _ = _crash_case(tmp_path, fake_docker, monkeypatch)
    completed = _run_child(["-m", "anthill", *diagnose])
    assert completed.returncode == 0, completed.stderr
    case_id = "case:entry-test"
    consumer_id = "diagnosis"
    common = (str(path), case_id, consumer_id)
    marker = tmp_path / "consumer-checkpoint"
    start = tmp_path / "start-consumers"

    with _child_process(_CONSUMER_WORKER, *common, "interrupt", str(marker), str(start)) as proc:
        _wait_for_marker(proc, marker)
        proc.kill()
        proc.communicate(timeout=10)
        assert proc.returncode == -signal.SIGKILL

    store = SQLiteDomainStore(path)
    with store.transaction(write=False) as tx:
        assert tx.get(case_id).revision == 0
        (pending,) = tx.pending_discovery_events(case_id, consumer_id, limit=10)

    first, second = tmp_path / "consumer-1-ready", tmp_path / "consumer-2-ready"
    with (
        _child_process(_CONSUMER_WORKER, *common, "compete", str(first), str(start)) as proc_a,
        _child_process(_CONSUMER_WORKER, *common, "compete", str(second), str(start)) as proc_b,
    ):
        _wait_for_marker(proc_a, first)
        _wait_for_marker(proc_b, second)
        start.touch()
        delivered = []
        for proc in (proc_a, proc_b):
            out, err = proc.communicate(timeout=10)
            assert proc.returncode == 0, err
            delivered.extend(json.loads(out))
    assert delivered == [pending.request_id]

    with SQLiteDomainStore(path).transaction(write=False) as tx:
        assert tx.get(case_id).revision == 1
        assert tx.discovery_events(case_id) == (pending,)
        assert tx.pending_discovery_events(case_id, consumer_id, limit=10) == ()
        assert tx.pending_discovery_events(case_id, "another-consumer", limit=10) == (pending,)
        assert tx.budget(case_id, "DISCOVERY")[1].used == {BudgetResource.NETWORK_READ: 1}


def test_stale_discovery_worker_cannot_commit_after_another_scope_update(
    tmp_path, fake_docker, monkeypatch
) -> None:
    path, diagnose, resume = _crash_case(tmp_path, fake_docker, monkeypatch)
    case_id = "case:entry-test"
    marker = tmp_path / "checkpoint"
    with _child_process(_CRASH_WORKER, "scope_conflict", str(marker), *diagnose) as proc:
        _wait_for_marker(proc, marker)
        with SQLiteDomainStore(path).transaction() as tx:
            scope = tx.scope(case_id)
            revised = scope.model_copy(update={"revision": 1, "rationale": "updated by Host"})
            tx.replace_scope(revised, expected_revision=scope.revision)
        marker.with_suffix(".continue").touch()
        _, err = proc.communicate(timeout=10)
        assert proc.returncode == 2, err
        assert "SCOPE_REVISION_CONFLICT" in err

    restored = _run_child(["-c", _RESUME_AFTER_EXPIRY, *resume])
    assert restored.returncode == 0, restored.stderr
    state = json.loads(restored.stdout)
    assert state["scope"]["revision"] == 1
    assert state["scope"]["rationale"] == "updated by Host"
    assert state["context_pack"]["network_context"]["revision"] == 0
    assert state["executions"] == state["events"] == state["evidence"] == []
    assert state["attempts"][0]["status"] == "UNCERTAIN"
    assert state["budget"]["used"] == {"NETWORK_READ": 1}


@pytest.mark.parametrize(
    ("try_invalid_assessment", "force_no_progress"),
    [(False, False), (True, False), (False, True)],
)
async def test_supervisor_tool_keeps_scope_and_returns_committed_findings(
    tmp_path: Path,
    fake_docker,
    route_checker_input,
    monkeypatch: pytest.MonkeyPatch,
    try_invalid_assessment: bool,
    force_no_progress: bool,
) -> None:
    fake_docker.configure(scenario(present=False))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    store = SQLiteDomainStore(tmp_path / "diagnosis.sqlite")
    case_id = "case:supervisor"
    selector = {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib", "prefix": PREFIX}

    class Model(ScriptedVerificationFixture):
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T]
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                # ISP is installed; the proposal cannot bypass the operator's read ceiling.
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["ISP"]}})
            if role == "diagnosis.verifier":
                return validate_scripted_turn(schema, payload,
                    {"action": {
                        "kind": "EVALUATE",
                        "claims": [
                            {
                                "claim": {
                                    "subject": {
                                        "object_type": "BGP_ROUTE",
                                        "identity": {"device": "CE", **selector},
                                    },
                                    "predicate": "EXISTS",
                                    "scope": {"device": "CE"},
                                },
                                "role": "DECISIVE",
                                "relevance": "Tests the CE selected route.",
                            }
                        ],
                    }}
                )

            revision = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            hypothesis = {
                "ref": "H1",
                "mechanism": "CE has no selected route",
                "rationale": "The symptom is consistent with a missing route.",
            }
            if revision == 0 and try_invalid_assessment:
                return validate_scripted_turn(schema, payload,
                    {
                        "hypotheses": [
                            {
                                **hypothesis,
                                "supports": [{"meaning": "The invented finding supports this hypothesis.",
                                              "basis_ids": ["finding:invented"]}],
                            }
                        ],
                        "critical_unknowns": [],
                        "action": {"kind": "ABSTAIN", "reason": "A fabricated reference must not be accepted."},
                    }
                )
            step = revision - int(try_invalid_assessment)
            if step == 0 and try_invalid_assessment:
                assert payload["admission_feedback"]["code"] == "INVALID_HYPOTHESIS_BASIS"
            if force_no_progress:
                assert payload["required_stop"] == ("NO_PROGRESS" if revision == 4 else None)
            if step == 3 and not force_no_progress:
                finding = context.finding_summary[0].finding
                assert finding.assertion_truth is TruthValue.FALSE
                assert finding.finding_id in payload["feedback"].finding_refs
                with store.transaction(write=False) as tx:
                    assert finding in tx.findings(case_id)
                return validate_scripted_turn(schema, payload,
                    {
                        "hypotheses": [
                            {
                                **hypothesis,
                                "supports": [{"meaning": "The route is absent.",
                                              "basis_ids": [finding.finding_id]}],
                            }
                        ],
                        "critical_unknowns": [],
                        "action": {"kind": "ABSTAIN", "reason": "The cause of the missing route is unknown."},
                    }
                )
            if step in {1, 2}:
                expected = (
                    "ASSIGNMENT_REJECTED" if step == 1 and not force_no_progress else "UNSUPPORTED"
                )
                assert payload["feedback"].stop_reason == expected
                assert not payload["feedback"].observation_refs
            return validate_scripted_turn(schema, payload,
                {
                    "hypotheses": [hypothesis],
                    "critical_unknowns": [
                        {
                            "ref": "U1",
                            "question": "Does the selected route exist?",
                            "hypothesis_refs": ["H1"],
                        }
                    ],
                    "action": {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": (
                            "READ_BGP_PRE_POLICY"
                            if step == 1 or force_no_progress
                            else "READ_BGP_ROUTE"
                        ),
                        "question": "Does the selected route exist?",
                        "purpose": "RESOLVE_CAUSAL_LINK",
                        "hypothesis_refs": ["H1"],
                        "question_ref": "U1",
                        "targets": [{"device": "ISP" if step == 0 else "CE", **selector}],
                    },
                }
            )

    app = VerificationCaseApplication(
        environment=environment,
        domain_store=store,
        model_factory=lambda _: Model(),
    )
    outcome = await app.start(
        StartDiagnosisCommand(
            case_id=case_id,
            scenario_id="scenario:supervisor",
            question=f"Destination {PREFIX} is unreachable from CE.",
            requested_read_devices={"CE"},
        )
    )

    assert outcome.status is CaseStatus.ABSTAINED
    assert outcome.context_pack is not None
    assert len([argv for argv in fake_docker.calls() if argv[2] == "exec"]) == int(
        not force_no_progress
    )
    recovered = recover_diagnosis_trace(store, case_id)
    assert recovered["checkpoint_status"] == "COMPLETE"
    assert recovered["events"] == list(outcome.diagnosis_trace)
    accepted = [
        event["payload"] for event in outcome.diagnosis_trace if event["kind"] == "diagnosis_turn"
    ]
    assert isinstance(accepted[-1], dict)
    assert recovered["hypothesis_state"] == accepted[-1]
    if force_no_progress:
        assert accepted[-1]["diagnosis_revision"] == 3
        reports = [
            event for event in outcome.diagnosis_trace if event["kind"] == "verification_report"
        ]
        assert len(reports) == 4
        progress = [
            event["payload"]
            for event in outcome.diagnosis_trace
            if event["kind"] == "diagnosis_progress"
        ]
        assert isinstance(progress[0], dict)
        assert progress[0]["changes"] == ["NEW_CAPABILITY_GAP"]
        assert isinstance(progress[1], dict)
        assert progress[1]["changes"] == []
        stopped = outcome.diagnosis_trace[-1]["payload"]
        assert isinstance(stopped, dict)
        assert stopped["stop_code"] == "NO_PROGRESS"
        assert stopped["consecutive_no_progress"] == 3
    else:
        assert accepted[-1]["diagnosis_revision"] == 3 + int(try_invalid_assessment)
        assert outcome.rendered_answer.startswith("ABSTAINED [ABSTAIN]")


@pytest.mark.parametrize(
    ("invalidate_before_reuse", "invalid_goal_field"),
    [
        (False, "basis"),
        (True, "basis"),
        (False, "hypothesis"),
        (False, "question"),
    ],
)
async def test_goal_reference_repair_and_result_reuse(
    tmp_path: Path,
    fake_docker,
    route_checker_input,
    monkeypatch: pytest.MonkeyPatch,
    invalidate_before_reuse: bool,
    invalid_goal_field: str,
) -> None:
    fake_docker.configure(scenario(present=False))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    store = SQLiteDomainStore(tmp_path / "diagnosis.sqlite")
    case_id = "case:reference-repair"
    selector = {
        "device": "CE",
        "vrf": "default",
        "afi_safi": "ipv4",
        "table": "loc_rib",
        "prefix": PREFIX,
    }
    verifier_calls: list[str] = []
    ledger = InMemoryEvidenceLedger()
    monkeypatch.setattr("anthill.case.application.InMemoryEvidenceLedger", lambda: ledger)

    class Model(ScriptedVerificationFixture):
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T]
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            if role == "diagnosis.verifier":
                wire_goal = payload["goal"]
                assert "goal_id" not in wire_goal and "diagnosis_revision" not in wire_goal
                events = recover_diagnosis_trace(store, case_id)["events"]
                assert isinstance(events, list)
                bound_goal = next(event["payload"]["goal"] for event in reversed(events)
                                  if event["kind"] == "verification_assignment")
                goal = VerificationGoal.model_validate(bound_goal)
                verifier_calls.append(goal.goal_id)
                assert tuple(wire_goal["hypothesis_refs"]) == (
                    ("H1",) if goal.diagnosis_revision == 1 else ("H2",)
                )
                assert tuple(wire_goal["critical_unknown_refs"]) == (
                    ("U1",) if goal.diagnosis_revision == 1 else ("U2",)
                )
                if goal.diagnosis_revision == 1:
                    assert not wire_goal["finding_refs"] and not wire_goal["evidence_refs"]
                else:
                    assert not wire_goal["finding_refs"] and wire_goal["evidence_refs"]
                refs = list(wire_goal["critical_unknown_refs"])
                assert payload["allowed_addresses_refs"] == sorted(goal.plan_addressable_refs)
                assert any(
                    event["kind"] == "diagnosis_turn"
                    and event["payload"]["diagnosis_revision"] == goal.diagnosis_revision
                    for event in events
                )
                if goal.diagnosis_revision == 2:
                    evidence_ref = wire_goal["evidence_refs"][0]
                    if verifier_calls.count(goal.goal_id) == 1:
                        refs.append(evidence_ref)
                    else:
                        (issue,) = payload["progress"]["reference_issues"]
                        assert issue["field"] == "action.claims[0].addresses_refs"
                        assert issue["invalid_refs"] == [evidence_ref]
                        assert issue["retryable"] and "allowed_addresses_refs" in issue["reference_source"]
                        assert len([call for call in fake_docker.calls() if call[2] == "exec"]) == 1
                return validate_scripted_turn(schema, payload,
                    {"action": {
                        "kind": "EVALUATE",
                        "claims": [
                            {
                                "claim": {
                                    "subject": {"object_type": "BGP_ROUTE", "identity": selector},
                                    "predicate": "EXISTS",
                                    "scope": {"device": "CE"},
                                },
                                "role": "DECISIVE",
                                "relevance": "Tests selected route presence.",
                                "addresses_refs": refs,
                            }
                        ],
                    }}
                )

            assert "initial audit report" not in instructions
            assert set(payload["formal_verification_operations"]) <= {
                "READ_BGP_ROUTE", "READ_IP_ROUTE", "READ_BGP_PEER",
                "READ_DEVICE_CONFIG", "READ_VRRP_STATUS",
            }
            revision = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            unknown = "U1" if revision < 2 else "U2"
            hypothesis = "H1" if revision < 2 else "H2"
            turn = {
                "hypotheses": [
                    {
                        "ref": hypothesis,
                        "mechanism": "The selected route may be missing.",
                        "rationale": "The symptom is consistent with a missing route.",
                    }
                ],
                "critical_unknowns": [
                    {
                        "ref": unknown,
                        "question": "Does the selected route exist?",
                        "hypothesis_refs": [hypothesis],
                        "observation_operation": (
                            "READ_BGP_PEER"
                            if revision == 0 and invalid_goal_field == "critical_unknown_refs"
                            else "READ_BGP_ROUTE"
                        ),
                    }
                ],
            }
            if revision == 1:
                feedback = payload["admission_feedback"]
                assert feedback["code"] == {
                    "basis": "INVALID_HYPOTHESIS_BASIS",
                    "hypothesis": "UNKNOWN_VERIFICATION_HYPOTHESIS",
                    "question": "UNKNOWN_VERIFICATION_QUESTION",
                }[invalid_goal_field]
                assert not verifier_calls
                assert all(call[2] != "exec" for call in fake_docker.calls())
            if revision == 3:
                assert payload["feedback"].stop_reason == "GOAL_ANSWERED"
                assert len(payload["feedback"].reference_issues) == 1
                if invalidate_before_reuse:
                    finding = context.finding_summary[0].finding
                    ledger.mark_invalid(finding.evidence_refs[0], "test invalidation")
                    turn["hypotheses"][0]["supports"] = [{
                        "meaning": "Rely on invalidated support",
                        "basis_ids": [finding.finding_id],
                    }]
                    return validate_scripted_turn(schema, payload,
                        {**turn, "action": {"kind": "ABSTAIN", "reason": "Rely on invalidated support."}}
                    )
            if revision == 4:
                if invalidate_before_reuse:
                    assert not context.finding_summary
                    assert payload["unavailable_hypothesis_basis"]["H2"]
                    assert payload["admission_feedback"]["code"] == "INVALID_HYPOTHESIS_BASIS"
                else:
                    assert payload["feedback"].stop_reason == "REUSED_RESULT"
                return validate_scripted_turn(schema, payload, {**turn, "action": {"kind": "ABSTAIN", "reason": "Route absence has many causes."}})
            if revision == 0 and invalid_goal_field == "basis":
                turn["hypotheses"][0]["supports"] = [{"meaning": "Alleged finding", "basis_ids": ["invented"]}]
            if revision == 2:
                turn["hypotheses"][0]["supports"] = [{
                    "meaning": "Route absence",
                    "basis_ids": [context.finding_summary[0].finding.finding_id],
                }]
            return validate_scripted_turn(schema, payload,
                {
                    **turn,
                    "action": {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": "READ_BGP_ROUTE",
                        "targets": [selector],
                        "question": "Does the selected route exist?",
                        "purpose": "RESOLVE_CAUSAL_LINK",
                        "hypothesis_refs": ["invented" if revision == 0 and invalid_goal_field == "hypothesis" else hypothesis],
                        "question_ref": "invented" if revision == 0 and invalid_goal_field == "question" else unknown,
                    },
                }
            )

    outcome = await VerificationCaseApplication(
        environment=environment,
        domain_store=store,
        model_factory=lambda _: Model(),
    ).start(
        StartDiagnosisCommand(
            case_id=case_id,
            scenario_id="scenario:reference-repair",
            question=f"Destination {PREFIX} is unreachable from CE.",
            requested_read_devices={"CE"},
        )
    )
    assert outcome.status is CaseStatus.ABSTAINED, outcome.rendered_answer
    assert len(verifier_calls) == 3
    assert verifier_calls[0] != verifier_calls[1]
    assert verifier_calls[1] == verifier_calls[2]
    assert len([call for call in fake_docker.calls() if call[2] == "exec"]) == 1
    if invalidate_before_reuse:
        recovered = recover_diagnosis_trace(store, case_id)
        invalidations = recovered["evidence_invalidations"]
        assert isinstance(invalidations, list)
        assert len(invalidations) == 1
        obligation_rows = recovered["verification_obligations"]
        assert isinstance(obligation_rows, list)
        assert any(
            isinstance(row, dict) and row.get("status") == "INVALIDATED"
            for row in obligation_rows
        )
        assert not outcome.context_pack or not outcome.context_pack.finding_summary
        return
    progress = [
        event["payload"]
        for event in outcome.diagnosis_trace
        if event["kind"] == "diagnosis_progress"
    ]
    assert isinstance(progress[-1], dict)
    assert progress[-1]["outcome"] == "REUSED_RESULT"
    assert progress[-1]["changes"] == []
    assert (
        sum(
            isinstance(step, dict)
            and isinstance(step["changes"], list)
            and "FORMAL_RESULT_AVAILABLE" in step["changes"]
            for step in progress
        )
        == 1
    )


async def test_excluded_fault_target_gate_blocks_l4_attribution_and_allows_revision(
    tmp_path: Path,
    fake_docker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r"""P0-1 端到端：真实 L4 循环里，$E$ 设备不能成为根因归因目标。

    模型先越过范围把被排除的 ISP 提为 fault_target；Host 准入返回结构化
    `EXCLUDED_FAULT_TARGET`（含被拒对象与约束）并记入 `DiagnosisTrace`，
    诊断不终止；模型下一轮修复后继续，最终 `ABSTAIN`。被拒假设从不进入
    权威假设集，也不触发任何验证义务。
    """
    fake_docker.configure(scenario(present=False))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    store = SQLiteDomainStore(tmp_path / "diagnosis.sqlite")
    case_id = "case:fault-target"

    class Model(ScriptedVerificationFixture):
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T]
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["ISP"]}})
            if role == "diagnosis.verifier":
                raise AssertionError("rejected hypothesis must never reach verification")

            revision = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            assert context.task_constraints.excluded_fault_targets == ("ISP",)
            if revision == 0:
                # 越过范围：把被排除的 ISP 作为根因归因目标提议。
                return validate_scripted_turn(schema, payload,
                    {
                        "hypotheses": [
                            {
                                "ref": "H1",
                                "mechanism": "ISP withdraws the route",
                                "rationale": "over-reach to test the E gate",
                                "fault_targets": ["ISP"],
                            }
                        ],
                        "critical_unknowns": [],
                        "action": {"kind": "ABSTAIN", "reason": "suspect ISP attribution"},
                    }
                )
            # 拒绝不应终止诊断：模型在下一轮看到结构化反馈并修复。
            feedback = payload["admission_feedback"]
            assert isinstance(feedback, dict)
            assert feedback["code"] == "EXCLUDED_FAULT_TARGET"
            assert feedback["rejected_fault_targets"] == ["ISP"]
            assert feedback["constraints"] == ["ISP"]
            return validate_scripted_turn(schema, payload,
                {
                    "hypotheses": [
                        {
                            "ref": "H1",
                            "mechanism": "CE loses the selected route",
                            "rationale": "repair after admission rejection",
                            "fault_targets": ["CE"],
                        }
                    ],
                    "critical_unknowns": [],
                    "action": {"kind": "ABSTAIN", "reason": "CE attribution kept, ISP dropped"},
                }
            )

    outcome = await VerificationCaseApplication(
        environment=environment,
        domain_store=store,
        model_factory=lambda _: Model(),
    ).start(
        StartDiagnosisCommand(
            case_id=case_id,
            scenario_id="scenario:fault-target",
            question=f"Destination {PREFIX} is unreachable from CE. Exclude ISP from fault lookup.",
            requested_read_devices={"CE", "ISP"},
        )
    )

    assert outcome.status is CaseStatus.ABSTAINED
    assert outcome.rendered_answer == "ABSTAINED [ABSTAIN]"

    rejected = [
        event["payload"]
        for event in outcome.diagnosis_trace
        if event["kind"] == "diagnosis_turn_rejected"
    ]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "EXCLUDED_FAULT_TARGET"
    assert rejected[0]["rejected_hypothesis_refs"] == ["H1"]
    assert rejected[0]["rejected_fault_targets"] == ["ISP"]
    assert rejected[0]["constraints"] == ["ISP"]
    assert rejected[0]["admission_issue"]["code"] == "EXCLUDED_FAULT_TARGET"

    accepted = [
        event["payload"]
        for event in outcome.diagnosis_trace
        if event["kind"] == "diagnosis_turn"
    ]
    assert len(accepted) == 1
    assert accepted[0]["hypotheses"][0]["ref"] == "H1"
    assert accepted[0]["hypotheses"][0]["fault_targets"] == ["CE"]
    # 被拒假设的行为（ISP 归因）从未进入权威假设集。
    assert all("ISP" not in h["fault_targets"] for h in accepted[0]["hypotheses"])

    # 被拒的假设不产生任何验证义务：既没有委派，也没有报告。
    assert not [
        event for event in outcome.diagnosis_trace if event["kind"] == "verification_assignment"
    ]
    assert not [
        event for event in outcome.diagnosis_trace if event["kind"] == "verification_report"
    ]

    recovered = recover_diagnosis_trace(store, case_id)
    assert recovered["checkpoint_status"] == "COMPLETE"
    assert recovered["hypothesis_state"] == accepted[0]


@pytest.mark.parametrize("restrict", [False, True])
async def test_diagnosis_can_pivot_to_a_device_outside_initial_scope(
    tmp_path, fake_docker, monkeypatch, restrict,
) -> None:
    data = scenario(present=True)
    fake_docker.configure(data)
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "pivot.sqlite")
    case_id = "case:scope-pivot"
    selectors = {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib", "prefix": PREFIX}
    calls = []

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            assert isinstance(payload, dict)
            calls.append(role)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})

            assert role == "diagnosis.general"
            revision = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            scope = context.investigation_scope
            assert not scope.protocol_domains
            state = {
                "hypotheses": [{
                    "ref": "H1", "mechanism": "The selected route depends on its next hop.",
                    "rationale": "Compare routes across the upstream dependency.",
                }],
                "critical_unknowns": [{
                    "ref": "U1", "question": "Is a selected route present at this hop?",
                    "hypothesis_refs": ["H1"], "observation_operation": "READ_BGP_ROUTE",
                }],
            }
            if revision in {1, 3, 4}:
                evidence_refs = [summary.evidence_id for summary in context.evidence_summary]
                if revision != 4:
                    assert evidence_refs
                dependency = {1: "ISP", 3: "ORIGIN", 4: "CLIENT"}[revision]
                return validate_scripted_turn(schema, payload, {**state, "action": {
                    "kind": "REVISE_SCOPE",
                    "base_revision": scope.revision,
                    "proposed_targets": [{"device": dependency}],
                    "rationale": "Compare the selected route with the upstream hop.",
                    "supporting_evidence_refs": evidence_refs,
                }})
            if revision == 2 and restrict:
                assert "OUTSIDE_AUTHORIZED_SCOPE" in payload["feedback"]
                return validate_scripted_turn(schema, payload, {**state, "action": {"kind": "ABSTAIN", "reason": "Upstream access is restricted."}})
            if revision == 5:
                assert "SCOPE_PIVOT" in payload["feedback"]
                return validate_scripted_turn(schema, payload, {**state, "action": {"kind": "ABSTAIN", "reason": "Pivot budget is exhausted."}})
            device = "CE" if revision == 0 else "ISP"
            if device == "ISP":
                assert set(scope.observation_targets) == {"CE", "ISP"}
                data["inspect"] = {"stdout": inspect_row("isp")}
                fake_docker.scenario_path.write_text(json.dumps(data), encoding="utf-8")
            else:
                assert scope.observation_targets == ("CE",)
            return validate_scripted_turn(schema, payload, {**state, "action": {
                "kind": "READ_NETWORK",
                "request": {
                    "device": device, "operation": "READ_BGP_ROUTE",
                    "scope": {key: selectors[key] for key in ("vrf", "afi_safi", "table")},
                    "args": {"prefix": PREFIX},
                    "purpose": "Compare the selected route at this hop.",
                },
            }})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
        gate_gda_reads_until_first_handoff=False,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="scope-pivot",
        question=f"Destination {PREFIX} is unreachable from CE.",
        requested_read_devices={"CE"} if restrict else set(),
    ))
    trace = recover_diagnosis_trace(store, case_id)
    assert result.status is CaseStatus.ABSTAINED
    assert calls.count("diagnosis.scoping") == 1
    observed = {item["device"] for item in trace["observations"]}
    assert observed == ({"CE"} if restrict else {"CE", "ISP"})
    budget = trace["budgets"]["VERIFICATION"]
    assert budget["limits"]["SCOPE_PIVOT"] == 2
    assert budget["used"].get("SCOPE_PIVOT", 0) == (0 if restrict else 2)


@pytest.mark.parametrize("mode", ["repeated", "distinct", "repaired", "budget"])
async def test_diagnosis_correction_is_bounded_and_recovered(
    tmp_path, fake_docker, monkeypatch, mode,
) -> None:
    from anthill.diagnosis.agents.exceptions import ModelCallFailed

    fake_docker.configure(scenario(present=False))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "correction.sqlite")
    case_id = "case:correction"
    attempts = []

    class Model:
        def remaining_calls(self):
            return (0 if attempts else 1) if mode == "budget" else 14 - len(attempts)

        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {})
            assert role == "diagnosis.general"
            attempt = len(attempts)
            attempts.append(attempt)
            if mode == "budget":
                assert payload["remaining_llm_calls"] == 1
            if attempt == 0 and mode in {"distinct", "repaired"}:
                raise ModelCallFailed("INVALID_MODEL_OUTPUT: action.kind:union_tag_invalid",
                                      detail=({"stage": "MODEL_SCHEMA_VALIDATION",
                                               "error_type": "union_tag_invalid",
                                               "field_path": "action.kind"},))
            if attempt:
                assert payload["admission_correction"]["consecutive_rejections"] == attempt
                assert payload["committed_hypothesis_refs"] == []
            ref = f"new-{attempt}" if mode == "distinct" else "new"
            return validate_scripted_turn(schema, payload, {
                "hypotheses": [{
                    "ref": ref, "mechanism": "Possible path failure.",
                    "supports": [] if mode == "repaired" else [{
                        "meaning": "The proposed finding supports the candidate.",
                        "basis_ids": [f"finding:{ref}"],
                    }],
                    "rationale": f"Attempt {attempt}",
                }],
                "critical_unknowns": [],
                "action": {"kind": "ABSTAIN", "reason": "Insufficient proof."},
            })

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="correction",
        requested_read_devices={"CE"},
        question="Destination 10.10.10.10 is unreachable from CE.",
    ))
    trace = recover_diagnosis_trace(store, case_id)
    stopped = result.diagnosis_trace[-1]["payload"]
    expected = {"repeated": 2, "distinct": 6, "repaired": 2, "budget": 1}[mode]
    assert len(attempts) == expected
    assert stopped["consecutive_no_progress"] == 0
    assert stopped["consecutive_rejections"] == (0 if mode == "repaired" else expected)
    assert trace["diagnosis_admission"]["consecutive_rejections"] == stopped[
        "consecutive_rejections"
    ]
    assert stopped["stop_code"] == {
        "repaired": "ABSTAIN", "budget": "LLM_CALL_BUDGET_EXHAUSTED",
    }.get(mode, "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED")
    assert (trace["hypothesis_state"] is not None) == (mode == "repaired")
    assert not trace["observations"] and not trace["findings"]
    assert not any(event["kind"] == "verification_assignment" for event in trace["events"])


def test_diagnosis_schema_audit_reports_paths_without_raw_output() -> None:
    from pydantic import ValidationError

    from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal, DiagnosisTurn
    from anthill.infrastructure.agent_backends.structured_openai import _validation_detail

    schema = DiagnosisProposal.model_json_schema()
    proposal = {
        "hypotheses": [{
            "ref": "H1", "mechanism": "Test mechanism", "rationale": "Sensitive payload",
        }],
        "critical_unknowns": [],
    }
    with pytest.raises(ValidationError) as exc:
        DiagnosisTurn.model_validate(proposal)
    (detail,) = _validation_detail(exc.value, schema)
    assert detail["field_path"] == "action"
    assert detail["error_type"] == "missing"
    assert "Sensitive payload" not in str(detail)

    with pytest.raises(ValidationError) as exc:
        DiagnosisProposal.model_validate(proposal | {
            "action": {"kind": "private-invalid-tag"},
        })
    (tag_detail,) = _validation_detail(exc.value, schema)
    assert tag_detail["field_path"] == "action.kind"
    assert tag_detail["error_type"] == "union_tag_invalid"
    assert "READ_NETWORK" in str(tag_detail["message"])
    assert "private-invalid-tag" not in str(tag_detail)

    proposal["hypotheses"][0]["assessment"] = "SENSITIVE_INVALID_VALUE"
    with pytest.raises(ValidationError) as exc:
        DiagnosisTurn.model_validate(proposal | {"action": {"kind": "ABSTAIN", "reason": "Stop."}})
    detail = next(
        issue for issue in _validation_detail(exc.value)
        if issue["field_path"] == "hypotheses[0].assessment"
    )
    assert detail["error_type"] == "literal_error"
    assert "SENSITIVE_INVALID_VALUE" not in str(detail)

    proposal["hypotheses"][0].update(assessment="PROPOSED", rationale="secret" * 150)
    with pytest.raises(ValidationError) as exc:
        DiagnosisTurn.model_validate(proposal | {"action": {"kind": "ABSTAIN", "reason": "Stop."}})
    detail = next(
        issue for issue in _validation_detail(exc.value)
        if issue["field_path"] == "hypotheses[0].rationale"
    )
    assert detail["constraint"] == "max_length=800"
    assert detail["message"] == "Supply at most 800 characters."
    assert "secret" not in str(detail)


@pytest.mark.parametrize(("mode", "reason"), [
    ("unauthorized", "READ_NOT_AUTHORIZED"),
    ("unregistered", "UNSUPPORTED_OPERATION"),
    ("parameters", "invalid READ_BGP_ROUTE request parameters"),
    ("shell", "UNSUPPORTED_OPERATION"),
    ("denied-operation", "READ_NOT_AUTHORIZED"),
    ("foreign-evidence", "DIAGNOSIS_READ_INVALID_EVIDENCE_REF"),
    ("stale", "DECISION_CASE_REVISION_MISMATCH"),
    ("deadline", "DIAGNOSIS_READ_DEADLINE"),
    ("no-network-budget", "NETWORK_READ_BUDGET_EXHAUSTED"),
    ("out-of-focus-excluded", None),
    ("question-invalid-hypothesis", "EXCLUDED_FAULT_TARGET"),
    ("invalidated-resample", None),
    ("commit-failure", None),
    ("admission-commit-failure", None),
    ("no-hypothesis-conclude", "UNKNOWN_SELECTED_HYPOTHESIS"),
    ("unreachable", "CONNECTION_FAILED"),
    ("timeout", "COMMAND_TIMEOUT"),
])
async def test_p0a_direct_read_guards_and_feedback(
    tmp_path, monkeypatch, fake_docker, mode, reason,
) -> None:
    from anthill.case.application import DEFAULT_QUOTAS
    from anthill.case.policies.resolution import HostPolicy
    from anthill.case.sqlite_store import DomainTransaction
    from anthill.network.containerlab import DockerExecTransport

    case_id = "case:p0a-guards"
    concurrent_revisions: list[int] = []
    device = "ISP" if mode == "out-of-focus-excluded" else "CE"
    raw = scenario(present=True) | {"inspect": {"stdout": inspect_row(device.lower())}}
    if mode == "unreachable":
        raw["exec"] = {"code": 1, "stderr": "failed to connect to the docker API"}
    if mode == "timeout":
        raw["exec"] = {"delay": 3}
    fake_docker.configure(raw)
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    if mode == "timeout":
        exec_read_only = DockerExecTransport.exec_read_only

        async def time_out_read(transport, container_id, command):
            original_timeout = transport.timeout
            transport.timeout = 1
            try:
                return await exec_read_only(transport, container_id, command)
            finally:
                transport.timeout = original_timeout

        monkeypatch.setattr(DockerExecTransport, "exec_read_only", time_out_read)
    store = SQLiteDomainStore(tmp_path / "p0a-guards.sqlite")
    ledger = InMemoryEvidenceLedger()
    monkeypatch.setattr("anthill.case.application.InMemoryEvidenceLedger", lambda: ledger)
    if mode == "commit-failure":
        original = DomainTransaction.append_evidence

        def fail(tx, record):
            if record.initiator == "diagnosis.general":
                raise ContractViolation("injected read material transaction failure")
            original(tx, record)

        monkeypatch.setattr(DomainTransaction, "append_evidence", fail)

    if mode == "admission-commit-failure":
        original_event = DomainTransaction.append_diagnosis_event

        def fail_admission(tx, case_id, sequence, event):
            if event.get("kind") == "diagnosis_turn":
                raise RuntimeError("injected admission journal failure")
            original_event(tx, case_id, sequence, event)

        monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_admission)

    read = {
        "device": device, "operation": "READ_BGP_ROUTE",
        "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"},
        "args": {"prefix": PREFIX, "semantics": "exact_prefix"},
        "purpose": "Determine whether the reported route is present in the local RIB.",
    }
    modifications = {
        "unauthorized": {"device": "SERVER"},
        "unregistered": {"operation": "READ_UNKNOWN"},
        "parameters": {"args": {"prefix": "broken"}},
        "shell": {"operation": "show running-config; configure terminal"},
        "foreign-evidence": {"evidence_refs": ["ev:other-case"]},
    }
    read.update(modifications.get(mode, {}))
    roles: list[str] = []

    class Model:
        deadline_expired = False

        def remaining_seconds(self) -> float | None:
            return 0 if self.deadline_expired else None

        async def propose[T: BaseModel](
            self, role: str, _instructions: str, payload: object, schema: type[T],
        ) -> T:
            assert isinstance(payload, dict)
            roles.append(role)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            assert role == "diagnosis.general"
            rev = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            turn = {"hypotheses": [], "critical_unknowns": []}
            if rev == 0:
                if mode == "question-invalid-hypothesis":
                    turn.update(
                        hypotheses=[{"ref": "H1", "mechanism": "The target route is absent.",
                                     "rationale": "The symptom warrants a local RIB check."}],
                        critical_unknowns=[{"ref": "q-route", "question": "Does the RIB contain the route?",
                                            "hypothesis_refs": ["H1"]}],
                    )
                if mode == "out-of-focus-excluded":
                    assert device not in context.investigation_scope.observation_targets
                    assert device in context.task_constraints.excluded_fault_targets
                    assert device in context.task_constraints.readable_devices
                if mode == "stale":
                    with store.transaction() as tx:
                        current = tx.get(case_id)
                        tx.replace(current.advance(CaseStatus.RUNNING), current.revision)
                        concurrent_revisions.append(current.revision + 1)
                    return validate_scripted_turn(schema, payload, turn | {
                        "action": {
                            "kind": "CONCLUDE",
                            "selected_hypotheses": ["missing"],
                            "explained_symptoms": ["symptom:1"],
                            "causal_adequacy": {"rationale": "No grounded basis.", "evidence_refs": ["f"]},
                            "anchors": [{
                                "hypothesis_ref": "missing", "device": "CE", "localization": "Observed device state",
                                "evidence_ref": "e", "kind": "NON_CONFIGURATION",
                                "contribution": "Unproven.",
                            }],
                        },
                    })
                if mode == "no-hypothesis-conclude":
                    return validate_scripted_turn(schema, payload, turn | {"action": {
                        "kind": "CONCLUDE", "selected_hypotheses": ["missing"],
                        "explained_symptoms": ["symptom:1"],
                        "causal_adequacy": {
                            "rationale": "No grounded basis.", "evidence_refs": ["f"],
                        },
                        "anchors": [{
                            "hypothesis_ref": "missing", "device": "CE", "localization": "Observed device state",
                            "evidence_ref": "e", "kind": "NON_CONFIGURATION",
                            "contribution": "Unproven.",
                        }],
                    }})
                if mode == "invalidated-resample":
                    turn["hypotheses"] = [{
                        "ref": "H1", "mechanism": "The entry might have been withdrawn.",
                        "rationale": "The symptom warrants checking the Loc-RIB.",
                    }]
                if mode == "deadline":
                    self.deadline_expired = True
                action_payload = {"kind": "READ_NETWORK", "request": read}
                return validate_scripted_turn(schema, payload, turn | {"action": action_payload})

            if mode in {"invalidated-resample", "question-invalid-hypothesis"} and rev == 1:
                assert context.read_feedback is not None
                action_payload = {"kind": "READ_NETWORK", "request": read}
                if mode == "question-invalid-hypothesis":
                    assert context.question_result is None
                    turn["question_dispositions"] = [{
                        "question_ref": "q-route", "outcome": "DROPPED",
                        "reason": "The candidate no longer needs this question.",
                    }]
                if mode == "question-invalid-hypothesis":
                    turn["hypotheses"] = [{"ref": "H2", "mechanism": "Excluded device failed.",
                                           "rationale": "Candidate cause.", "fault_targets": ["ISP"]}]
                if mode == "invalidated-resample":
                    assert context.epistemic_state.hypotheses[0].ref == "H1"
                    for ref in context.read_feedback.evidence_refs:
                        ledger.mark_invalid(ref, "source version superseded")
                    action_payload["request"] = {
                        **action_payload["request"], "refresh_reason": "The prior capture was invalidated.",
                    }
                return validate_scripted_turn(schema, payload, turn | {"action": action_payload})
            if mode == "invalidated-resample":
                assert context.epistemic_state.hypotheses[0].ref == "H1"
                assert context.read_feedback is not None
                turn["hypotheses"] = [{
                    "ref": "H1", "mechanism": "The entry might have been withdrawn earlier.",
                    "assessment": "RETAINED",
                    "rationale": "The resample shows the entry is present now.",
                }]
            if mode in {"unreachable", "timeout"}:
                assert context.read_feedback is not None
                expected_execution = "TIMED_OUT" if mode == "timeout" else "FAILED"
                assert context.read_feedback.status == expected_execution
                assert context.read_feedback.error_code == reason
                assert not context.read_feedback.evidence_refs and not context.finding_summary
            if mode == "question-invalid-hypothesis":
                assert payload["admission_feedback"]["code"] == "EXCLUDED_FAULT_TARGET"
                assert [row.ref for row in context.epistemic_state.hypotheses] == ["H1"]
                assert context.epistemic_state.critical_unknowns[0].disposition == "OPEN"
            return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "ABSTAIN", "reason": "The remaining cause is unknown."}})

    allowed_ops = {"READ_BGP_ROUTE"} if mode != "denied-operation" else {"READ_DEVICE_CONFIG"}
    policy = HostPolicy(
        readable_devices={"CE", "ISP"}, denied_read_devices={"SERVER"},
        allowed_operations=allowed_ops,
        denied_operations={"READ_BGP_ROUTE"} if mode == "denied-operation" else set(),
    )
    quotas = dict(DEFAULT_QUOTAS)
    if mode == "no-network-budget":
        quotas[BudgetResource.NETWORK_READ] = 0
    app = VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
        discovery_reads=0, quotas=quotas, host_policy=policy,
        gate_gda_reads_until_first_handoff=mode not in {
            "question-invalid-hypothesis", "invalidated-resample",
        },
    )
    result = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p0a-guards",
        question=f"Destination {PREFIX} is unreachable from CE.",
        excluded_fault_targets=({device} if mode == "out-of-focus-excluded" else
                                {"ISP"} if mode == "question-invalid-hypothesis" else set()),
    ))
    reads = [call for call in fake_docker.calls() if "vtysh" in call]
    with store.transaction(write=False) as tx:
        observations = tx.observations(case_id)
        evidence = tx.evidence(case_id)
        assert not tx.findings(case_id)
        _, budget = tx.budget(case_id, "VERIFICATION")
        if mode == "stale":
            assert len(concurrent_revisions) == 1
            committed = tx.get(case_id)
            assert committed.revision > concurrent_revisions[0]
            assert committed.status is CaseStatus.ABSTAINED
            assert committed.diagnosis_result is None
    assert "diagnosis.verifier" not in roles
    if mode == "admission-commit-failure":
        assert result.status is CaseStatus.FAILED
        assert not reads and not observations and not evidence
        assert not budget.reservations
        assert all(BudgetResource.NETWORK_READ not in amounts for amounts in budget.planned.values())
        assert budget.used.get(BudgetResource.NETWORK_READ, 0) == 0
        assert budget.used[BudgetResource.LLM_CALL] == 2
        assert not any(e["kind"] == "diagnosis_turn" for e in result.diagnosis_trace)
        return
    if mode == "commit-failure":
        assert result.status is CaseStatus.FAILED
        assert len(reads) == 1 and not budget.reservations
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert not observations and not evidence and not ledger.active_for_case(case_id)
        assert store.orphan_raw_digests(case_id) == store.raw_outputs(case_id).digests()
        assert store.orphan_raw_digests(case_id)
        assert roles.count("diagnosis.general") == 1
        failed = next(e["payload"] for e in result.diagnosis_trace
                      if e["kind"] == "diagnosis_failed")
        assert failed["read_commit"] == "ROLLED_BACK" and failed["physical_reads"] == 1
        return
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    failures = {"unreachable", "timeout"}
    if mode in {"out-of-focus-excluded", "question-invalid-hypothesis", "invalidated-resample"} | failures:
        expected = {"invalidated-resample": 2}.get(mode, 1)
        assert len(observations) == len(reads) == expected
        assert budget.used[BudgetResource.NETWORK_READ] == expected
        assert all(row.device == device for row in observations)
        if mode == "invalidated-resample":
            assert len(evidence) == 1
            assert {row.evidence_id for row in ledger.active_for_case(case_id)} == {
                evidence[0].evidence_id
            }
            assert len(ledger.all_for_case(case_id)) == 2
            assert not [event for event in result.diagnosis_trace
                        if event["kind"] == "diagnosis_turn_rejected"]
        if mode in failures:
            assert not evidence
        else:
            assert evidence and all(row.initiator == "diagnosis.general" for row in evidence)
    else:
        assert not observations and not reads and not evidence
        assert budget.used.get(BudgetResource.NETWORK_READ, 0) == 0
    if mode not in failures and reason:
        (rejected,) = [
            event["payload"] for event in result.diagnosis_trace
            if event["kind"] == "diagnosis_turn_rejected"
        ]
        assert str(rejected["reason"]).startswith(reason)
    if mode == "question-invalid-hypothesis":
        recovered = await app.recover_diagnosis(case_id)
        current = recovered["current_epistemic"]["epistemic_state"]
        assert [row["ref"] for row in current["hypotheses"]] == ["H1"]
        assert current["critical_unknowns"][0]["disposition"] == "OPEN"
        assert not current["critical_unknowns"][0]["answer_basis_refs"]
        assert any(event["kind"] == "diagnosis_turn_rejected" for event in recovered["events"])


@pytest.mark.parametrize("mode", ["available", "archive-failure", "ephemeral"])
async def test_p0b_raw_config_observation_without_normalized_evidence(
    tmp_path, monkeypatch, fake_docker, mode,
) -> None:
    from hashlib import sha256

    from anthill.network.raw_outputs import RawOutputError, RawOutputStore

    stdout = b"\r\n\x1b[31m" + "interface Vlanif120 备注\r\n".encode() + b" ip address \xff\r\n"
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout_hex": stdout.hex()}})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    if mode == "archive-failure":
        def fail(*_args):
            raise RawOutputError("RAW_OUTPUT_WRITE_FAILED")

        monkeypatch.setattr(RawOutputStore, "put", fail)

    store = SQLiteDomainStore(tmp_path / "p0b.sqlite")
    case_id = "case:p0b"
    normalization = "NOT_ATTEMPTED"
    archive = (
        "FAILED" if mode == "archive-failure"
        else "EPHEMERAL" if mode == "ephemeral" else "AVAILABLE"
    )

    class Model:
        async def propose[T: BaseModel](
            self, role: str, _instructions: str, payload: object, schema: type[T],
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            assert role == "diagnosis.general"
            empty = {"hypotheses": [], "critical_unknowns": []}
            if payload["diagnosis_revision"] == 0:
                return validate_scripted_turn(schema, payload, empty | {
                    "action": {
                        "kind": "READ_NETWORK",
                        "request": {
                            "device": "CE", "operation": "READ_DEVICE_CONFIG",
                            "args": {"section": "bgp"}, "purpose": "Inspect the reported device.",
                        },
                    },
                })

            context = ContextPack.model_validate(payload["context_pack"])
            assert context.read_feedback is not None
            assert context.read_feedback.status == "SUCCEEDED"
            assert not context.finding_summary
            assert all(item.fact["kind"] == "raw_cli" for item in context.evidence_summary)
            (summary,) = context.observation_summary
            assert summary.observation_id == context.read_feedback.observation_id
            assert summary.status == "SUCCEEDED" and summary.error_code is None
            assert summary.normalization_status == normalization
            assert summary.raw_archive_status == archive
            if mode == "archive-failure":
                assert payload["required_stop"] == "RAW_OUTPUT_ARCHIVE_FAILED"
                assert not summary.raw_output_refs
                assert summary.raw_archive_error == "RAW_OUTPUT_WRITE_FAILED"
            else:
                out, err = summary.raw_output_refs
                assert out.digest == sha256(stdout).hexdigest()
                assert err.digest == sha256(b"").hexdigest() and err.captured_bytes == 0
                assert out.capture_complete and err.capture_complete
            assert "Vlanif" not in json.dumps(payload["context_pack"])
            return validate_scripted_turn(schema, payload, empty | {"action": {"kind": "ABSTAIN", "reason": "No applicable semantic evidence."}})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store if mode != "ephemeral" else None,
        model_factory=lambda _: Model(), discovery_reads=0,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p0b",
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert len([call for call in fake_docker.calls() if "vtysh" in call]) == 1
    if mode == "ephemeral":
        with store.transaction(write=False) as tx:
            assert not tx.observations(case_id)
        return

    reopened = SQLiteDomainStore(store.path)
    with reopened.transaction(write=False) as tx:
        case = tx.get(case_id)
        (observation,) = tx.observations(case_id)
        _, budget = tx.budget(case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert not tx.findings(case_id)
        assert all(row.fact["kind"] == "raw_cli" for row in tx.evidence(case_id))
    assert observation.exit_code == 0 and observation.normalization_status == normalization
    if mode == "archive-failure":
        with pytest.raises(RawOutputError, match="RAW_OUTPUT_UNAVAILABLE"):
            reopened.read_raw_output(case, observation.observation_id, "stdout", byte_range=(0, 0))
    else:
        window = reopened.read_raw_output(
            case, observation.observation_id, "stdout", byte_range=(0, len(stdout)),
        )
        assert window.data == stdout and window.scanned_bytes == len(stdout)
        assert window.ref == observation.raw_output_refs[0]
        assert not reopened.orphan_raw_digests(case_id)


async def test_p0c_raw_only_evidence_is_retained_and_inspected_by_diagnosis(
    tmp_path, monkeypatch, fake_docker,
) -> None:

    from anthill.case.application import DEFAULT_QUOTAS
    raw = (
        "! header for this experiment\r\n"
        "interface Vlanif120\r\n ip address 10.1.120.2 255.255.255.0\r\n"
        " vrrp vrid 1 virtual-ip 10.1.120.1\r\n! end\r\n"
    )
    data = scenario(present=False)
    data["inspect"] = {"by_target": {
        f"clab-{LAB}-{device}": {"stdout": inspect_row(device)}
        for device in ("ce", "isp")
    }}
    data["exec"] = {"stdout": raw}
    fake_docker.configure(data)
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p0c.sqlite")
    case_id = "case:p0c"
    obs: list[str] = []
    spans: list[str] = []
    receipt = cursor = None

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal receipt, cursor
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE", "ISP"]}})

            assert role == "diagnosis.general"
            rev = payload["diagnosis_revision"]
            ctx = ContextPack.model_validate(payload["context_pack"])
            turn = {"hypotheses": [], "critical_unknowns": []}
            reply = ctx.evidence_access_feedback
            def inspect(**action):
                return validate_scripted_turn(schema, payload, turn | {
                    "action": {"kind": "INSPECT_EVIDENCE", "request": action},
                })

            if rev in {0, 1, 2}:
                if rev == 2:
                    assert payload.get("admission_feedback") is None
                    assert ctx.read_feedback is not None and ctx.read_feedback.reused
                return validate_scripted_turn(schema, payload, turn | {
                    "action": {
                        "kind": "READ_NETWORK",
                        "request": {
                            "device": "CE" if rev < 2 else "ISP",
                            "operation": "READ_DEVICE_CONFIG",
                            "args": {"section": "bgp"},
                            "purpose": "Compare the interface configuration.",
                        },
                    },
                })
            if rev == 3:
                assert ctx.remaining_budget[BudgetResource.NETWORK_READ] == 0
                return inspect(operation="list_observations", capability="READ_DEVICE_CONFIG")
            if rev == 4:
                assert reply is not None and not reply["normalized_evidence_refs"]
                obs.extend(row["observation_id"] for row in reply["observations"])
                assert [row["device"] for row in reply["observations"]] == ["CE", "ISP"]
                assert all(row["normalization_status"] == "NOT_ATTEMPTED"
                           for row in reply["observations"])
                return inspect(operation="search", query="Vlanif120", observation_ids=obs,
                               stream="stdout")
            if rev == 5:
                (window,) = reply["windows"]
                assert window["match_start"] == raw.encode().index(b"Vlanif120")
                assert window["observation_id"] == obs[0]
                cursor = reply["next_cursor"]
                return inspect(operation="read", observation_ids=[obs[0]], stream="stdout",
                               line=2, after=2)
            if rev == 6:
                (window,) = reply["windows"]
                assert window["text"].startswith("interface Vlanif120\r\n")
                receipt = window["receipt_id"]
                return inspect(operation="retain", receipt_id=receipt)
            if rev == 7:
                spans.append(reply["span"]["span_id"])
                return inspect(operation="search", query="Vlanif120", observation_ids=obs,
                               stream="stdout", cursor=cursor)
            if rev == 8:
                (window,) = reply["windows"]
                assert window["observation_id"] == obs[1]
                return inspect(operation="read", observation_ids=[obs[1]], stream="stdout",
                               line=2, after=2)
            if rev == 9:
                (window,) = reply["windows"]
                return inspect(operation="retain", receipt_id=window["receipt_id"],
                               byte_range=(window["start_byte"], window["end_byte"] - 2))
            if rev == 10:
                spans.append(reply["span"]["span_id"])
                assert len(set(spans)) == 2 and not ctx.finding_summary
                return inspect(operation="inspect", ref=spans[0])
            if rev == 11:
                assert reply["windows"][0]["observation_id"] == obs[0]
                assert "10.1.120.2" in reply["windows"][0]["text"]
                return inspect(operation="inspect", ref=spans[1])
            if rev == 12:
                assert reply["windows"][0]["observation_id"] == obs[1]
                return inspect(operation="read", observation_ids=[obs[1]], stream="stdout",
                               line=2, before=1, after=2)
            assert rev == 13
            assert "header for this experiment" in reply["windows"][0]["text"]
            return validate_scripted_turn(schema, payload, turn | {
                "action": {"kind": "ABSTAIN", "reason": "The actual broadcast domain and conflict remain unknown."},
            })

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0,
        allow_model_raw_output=True, model_factory=lambda _: Model(),
        quotas=dict(DEFAULT_QUOTAS) | {BudgetResource.NETWORK_READ: 2},
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p0c",
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert len([call for call in fake_docker.calls() if "vtysh" in call]) == 2
    reopened = SQLiteDomainStore(store.path)
    with reopened.transaction(write=False) as tx:
        assert not tx.findings(case_id)
        assert len(tx.evidence(case_id)) == 2
        assert all(row.fact["kind"] == "raw_cli" for row in tx.evidence(case_id))
        retained = tx.spans(case_id)
        assert {span.span_id for span in retained} == set(spans)
        assert {span.observation_id for span in retained} == set(obs)
        assert len({span.blob_digest for span in retained}) == 1
        _, budget = tx.budget(case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 2
        assert budget.used[BudgetResource.ARCHIVE_SCAN_BYTES] > len(raw) * 4
        assert budget.used.get(BudgetResource.VERIFY_STEP, 0) == 0
    events = [e for e in result.diagnosis_trace if e["kind"].startswith("evidence_")]
    assert any(e["kind"] == "evidence_window_delivered" for e in events)
    assert "10.1.120.2" not in json.dumps(events)
    assert not [e for e in result.diagnosis_trace if e["kind"] == "verification_plan"]
    assert "10.1.120.2" not in json.dumps(result.diagnosis_trace)



@pytest.mark.parametrize("mode", [
    "invalid-hypothesis", "foreign-span", "forbidden-boundary", "bad-parameters",
    "unsupported-operation", "bad-relation", "raw-disabled", "empty-lldp",
    "reserve-diagnosis", "deadline", "advice-only",
])
async def test_p1a_scoping_host_admission_and_partial_stops(
    mode, tmp_path, monkeypatch, fake_docker,
) -> None:
    from anthill.case.application import DEFAULT_QUOTAS

    data = scenario(present=False)
    data["inspect"] = {"by_target": {f"clab-{LAB}-isp": {"stdout": inspect_row("isp")}}}
    data["exec"] = {"stdout": '{"lldp":{"interface":{}}}'}
    fake_docker.configure(data)
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p1a-bounds.sqlite")
    case_id = f"case:p1a:{mode}"
    goal = {
        "objective": "Investigate a possible neighboring switch.",
        "known_objects": [{"object_type": "DEVICE", "identity": {"device": "ISP"}}],
        "structural_unknowns": ["Is there a relevant directly reported adjacency?"],
        "boundary_devices": ["ISP"],
    }
    rejections = {
        "invalid-hypothesis": "SCOPING_UNKNOWN_HYPOTHESIS",
        "foreign-span": "SCOPING_INVALID_SPAN_REF",
        "forbidden-boundary": "SCOPING_BOUNDARY_NOT_AUTHORIZED",
    }
    if mode == "invalid-hypothesis":
        goal["hypothesis_refs"] = ["H-from-other-case"]
    elif mode == "foreign-span":
        goal["span_refs"] = ["span:from-other-case"]
    elif mode == "forbidden-boundary":
        goal["boundary_devices"] = ["OUTSIDE"]
    calls = child_rounds = 0

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            from json import loads, dumps
            payload = loads(messages[-1]["content"])
            self.tool_feedback = next((loads(row["content"]).get("evidence_access_feedback")
                for row in reversed(messages[:-1]) if row.get("role") == "tool"
                and loads(row["content"]).get("evidence_access_feedback") is not None), None)
            if role == "diagnosis.general":
                from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal
                if not getattr(self, "pending_general", None):
                    scripted_payload = {**payload, "diagnosis_revision": payload["diagnosis_revision"]
                                        - getattr(self, "semantic_turns", 0)}
                    proposal = await self.propose(role, instructions, scripted_payload, DiagnosisProposal)
                    result = proposal.model_dump(mode="json", exclude_none=True)
                    action = result.pop("action")
                    self.pending_general = [
                        (name, {field: result[field]}) for field, name in (
                            ("hypotheses", "update_hypotheses"),
                            ("critical_unknowns", "update_critical_unknowns"),
                            ("candidate_interpretations", "update_interpretations"),
                            ("question_dispositions", "update_question_dispositions"),
                        ) if result.get(field)
                    ]
                    name = action.pop("kind").lower()
                    self.pending_general.append((name, action))
                name, data = self.pending_general.pop(0)
                if name in {"read_network", "load_skill"}:
                    data = data["request"]
                if name.startswith("update_"):
                    self.semantic_turns = getattr(self, "semantic_turns", 0) + 1
            else:
                result = await self.propose(role, instructions, payload, dict)
                name, data = next(iter(result.items()))
            if name == "inspect_evidence":
                data = {"request": data}
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"call-{child_rounds}", "type": "function",
                "function": {"name": name, "arguments": dumps(data)},
            }]}

        def remaining_calls(self) -> int:
            return (4 if mode == "reserve-diagnosis" else 50) - calls

        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal calls, child_rounds
            calls += 1
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping" and schema is not dict:
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            if role == "diagnosis.scoping":
                ctx = payload["context_pack"]
                assert "budget_stage" not in ctx
                assert "ISP" not in ctx["investigation_scope"]["observation_targets"]
                assert payload["authorized_boundary_devices"] == ["ISP"]
                child_rounds += 1
                assert "ISP" in ctx["authorized_investigation"]["network_read_operations_by_device"]
                if mode == "advice-only":
                    return validate_scripted_turn(schema, payload, {"return_result": {
                        "summary": "The link is reported and still needs corroboration.",
                        "unresolved": goal["structural_unknowns"],
                        "suggested_next_steps": ["Check an authorized LLDP snapshot."],
                    }})
                read = {
                    "device": "ISP", "operation": "READ_LLDP_NEIGHBORS",
                    "purpose": "Check which local adjacencies are reported.",
                }
                if mode == "raw-disabled":
                    assert payload["remaining_network_reads"] == 0
                    assert ctx["evidence_access_options"]["raw_text_authorized"] is False
                    if child_rounds == 1:
                        return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                            "operation": "search", "observation_ids": ["obs:guessed"],
                            "stream": "stdout", "query": "secret",
                        }})
                    assert self.tool_feedback["code"] == "MODEL_RAW_OUTPUT_NOT_AUTHORIZED"
                    assert "windows" not in self.tool_feedback
                elif mode == "bad-relation":
                    if child_rounds == 2:
                        issue = payload["admission_feedback"]
                        assert issue["code"] == "SCOPING_RELATION_NOT_CURRENT_IN_CONTEXT"
                        assert "r:guessed" in issue["invalid_refs"]
                    return validate_scripted_turn(schema, payload, {"return_result": {
                        "summary": "An uncommitted link.",
                        "relation_refs": ["r:guessed"], "answered": True, "unresolved": [],
                    }})
                elif mode == "reserve-diagnosis":
                    assert payload["remaining_model_turns"] == 0
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "list_observations",
                    }})
                elif mode in {"bad-parameters", "unsupported-operation"}:
                    if mode == "bad-parameters":
                        read["args"] = {"unsafe": "show version"}
                    else:
                        read["operation"] = "show version"
                    return validate_scripted_turn(schema, payload, {"read_network": read})
                elif mode == "empty-lldp":
                    if child_rounds == 1:
                        return validate_scripted_turn(schema, payload, {"read_network": read})
                    assert ctx["read_feedback"]["physical_reads"] == 1
                    assert not ctx["network_context"]["relevant_relations"]
                    assert not ctx["finding_summary"]
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "No trustworthy conclusion about adjacency or isolation.",
                    "unresolved": goal["structural_unknowns"],
                }})
            assert role == "diagnosis.general"
            ctx = ContextPack.model_validate(payload["context_pack"])
            empty = {"hypotheses": [], "critical_unknowns": []}
            revision = payload["diagnosis_revision"]
            if revision == 0 and mode in {"invalid-hypothesis", "foreign-span"}:
                from pydantic import ValidationError

                with pytest.raises(ValidationError) as exc:
                    validate_scripted_turn(schema, payload, empty | {"action": {
                        "kind": "DELEGATE_SCOPING", "goal": goal,
                    }})
                field = "hypothesis_refs" if mode == "invalid-hypothesis" else "span_refs"
                assert any(error["type"] == "extra_forbidden" and error["loc"][-1] == field
                           for error in exc.value.errors())
                return validate_scripted_turn(schema, payload, empty | {"action": {
                    "kind": "ABSTAIN", "reason": "The model cannot supply foreign references.",
                }})
            if revision == 0:
                return validate_scripted_turn(schema, payload, empty | {"action": {"kind": "DELEGATE_SCOPING", "goal": goal}})
            assert revision == 1
            if mode in rejections:
                assert ctx.scoping_result is None
                assert payload["admission_feedback"]["code"] == rejections[mode]
            else:
                assert ctx.scoping_result is not None
                stop = {
                    "reserve-diagnosis": "DIAGNOSIS_MODEL_CALL_RESERVED",
                    "deadline": "SCOPING_DEADLINE",
                    "bad-relation": "SCOPING_RELATION_NOT_CURRENT_IN_CONTEXT",
                }.get(mode)
                if stop:
                    assert ctx.scoping_result.stop_reason == stop
                assert ctx.scoping_result.outcome != "ANSWERED"
                assert ctx.scoping_result.unresolved == tuple(goal["structural_unknowns"])
                assert not ctx.scoping_result.relations
                if mode == "advice-only":
                    assert ctx.scoping_result.summary.startswith("The link is reported")
                    assert ctx.scoping_result.suggested_next_steps == ("Check an authorized LLDP snapshot.",)
            return validate_scripted_turn(schema, payload, empty | {"action": {"kind": "ABSTAIN", "reason": "Relevant structure remains unknown."}})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0,
        allow_model_raw_output=mode == "foreign-span", model_factory=lambda _: Model(),
        quotas=dict(DEFAULT_QUOTAS) | {
            BudgetResource.NETWORK_READ: int(mode != "raw-disabled"),
        },
        delegated_scoping_seconds=0 if mode == "deadline" else 60,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p1a-bounds", requested_read_devices=("CE", "ISP"),
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    physical = int(mode == "empty-lldp")
    assert sum("vtysh" in call for call in fake_docker.calls()) == physical
    assert child_rounds == (
        0 if mode in {*rejections, "deadline"}
        else 1 if mode in {"reserve-diagnosis", "advice-only"} else 2
    )
    with store.transaction(write=False) as tx:
        assert len(tx.observations(case_id)) == physical
        assert not tx.findings(case_id)
        assert not tx.network_view(case_id).relations


async def test_p1a_corrupt_archive_allows_justified_refresh_and_new_data_redelegation(
    tmp_path, monkeypatch, fake_docker,
) -> None:

    from anthill.case.application import DEFAULT_QUOTAS

    old = "interface eth1\n! original sample\n"
    fresh = "interface eth1\n! refreshed sample\n"
    data = scenario(present=False)
    data["inspect"] = {"by_target": {
        f"clab-{LAB}-{device}": {"stdout": inspect_row(device)} for device in ("ce", "isp")
    }}
    data["exec"] = {"stdout": old}
    fake_docker.configure(data)
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p1a-refresh.sqlite")
    case_id = "case:p1a:refresh"
    old_observation = None
    invocations = {}
    goal = {
        "objective": "Identify the local interface related to the reported path.",
        "known_objects": [{"object_type": "DEVICE", "identity": {"device": "CE"}}],
        "structural_unknowns": ["Which interface leads to the peer?"],
        "boundary_devices": ["CE"],
    }
    read = {
        "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
        "purpose": "Inspect configured local interfaces.",
    }

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            from json import loads, dumps
            payload = loads(messages[-1]["content"])
            self.tool_feedback = next((loads(row["content"]).get("evidence_access_feedback")
                for row in reversed(messages[:-1]) if row.get("role") == "tool"
                and loads(row["content"]).get("evidence_access_feedback") is not None), None)
            if role == "diagnosis.general":
                from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal
                if not getattr(self, "pending_general", None):
                    scripted_payload = {**payload, "diagnosis_revision": payload["diagnosis_revision"]
                                        - getattr(self, "semantic_turns", 0)}
                    proposal = await self.propose(role, instructions, scripted_payload, DiagnosisProposal)
                    result = proposal.model_dump(mode="json", exclude_none=True)
                    action = result.pop("action")
                    self.pending_general = [
                        (name, {field: result[field]}) for field, name in (
                            ("hypotheses", "update_hypotheses"),
                            ("critical_unknowns", "update_critical_unknowns"),
                            ("candidate_interpretations", "update_interpretations"),
                            ("question_dispositions", "update_question_dispositions"),
                        ) if result.get(field)
                    ]
                    name = action.pop("kind").lower()
                    self.pending_general.append((name, action))
                name, data = self.pending_general.pop(0)
                if name in {"read_network", "load_skill"}:
                    data = data["request"]
                if name.startswith("update_"):
                    self.semantic_turns = getattr(self, "semantic_turns", 0) + 1
            else:
                result = await self.propose(role, instructions, payload, dict)
                name, data = next(iter(result.items()))
            if name == "inspect_evidence":
                data = {"request": data}
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"call-{sum(invocations.values())}", "type": "function",
                "function": {"name": name, "arguments": dumps(data)},
            }]}

        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal old_observation
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping" and schema is not dict:
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            if role == "diagnosis.scoping":
                ctx = payload["context_pack"]
                assert "budget_stage" not in ctx
                assert [row["ref"] for row in ctx["epistemic_state"]["hypotheses"]] == ["H1"]
                assert payload["scoping_goal"].get("hypothesis_refs") == ["H1"]
                identity = payload["delegation_id"]
                invocations[identity] = current = invocations.get(identity, 0) + 1
                if len(invocations) == 1 and current == 1:
                    (source,) = ctx["observation_summary"]
                    assert source["observation_id"] == old_observation
                    (blob,) = tmp_path.rglob(source["raw_output_refs"][0]["digest"])
                    blob.write_text("damaged".ljust(len(old)), encoding="utf-8")
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "search", "query": "interface",
                        "observation_ids": [old_observation], "stream": "stdout",
                    }})
                if len(invocations) == 1 and current == 2:
                    assert self.tool_feedback["code"] == "RAW_OUTPUT_DIGEST_MISMATCH"
                    data["exec"] = {"stdout": fresh}
                    fake_docker.scenario_path.write_text(json.dumps(data), encoding="utf-8")
                    return validate_scripted_turn(schema, payload, {"read_network": read | {
                        "refresh_reason": "The original retained output failed integrity checks.",
                        "hypothesis_refs": ["H1"],
                    }})
                if len(invocations) == 1:
                    assert current == 3
                    assert ctx["read_feedback"]["observation_id"] != old_observation
                    assert ctx["read_feedback"]["physical_reads"] == 1
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "The current material leaves the relationship open.",
                    "unresolved": goal["structural_unknowns"],
                }})

            assert role == "diagnosis.general"
            ctx = payload["context_pack"]
            turn = {"hypotheses": [], "critical_unknowns": []}
            rev = payload["diagnosis_revision"]
            if rev == 0:
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "READ_NETWORK", "request": read}})
            if rev == 1:
                old_observation = ctx["read_feedback"]["observation_id"]
                return validate_scripted_turn(schema, payload, turn | {
                    "hypotheses": [{
                        "ref": "H1",
                        "mechanism": "The reported path may leave by another interface.",
                        "rationale": "The relevant forwarding context has not been established.",
                    }],
                    "action": {"kind": "DELEGATE_SCOPING", "goal": goal},
                })
            if rev == 2:
                assert ctx["scoping_result"]["physical_reads"] == 1
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "READ_NETWORK", "request": read | {
                    "device": "ISP", "purpose": "Find new structural material at the peer.",
                }}})
            if rev == 3:
                assert ctx["read_feedback"]["request"]["device"] == "ISP"
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "DELEGATE_SCOPING", "goal": goal}})
            assert rev == 4 and ctx["scoping_result"]["physical_reads"] == 0
            return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "ABSTAIN", "reason": "The structural premise remains open."}})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0, allow_model_raw_output=True,
        model_factory=lambda _: Model(),
        quotas=dict(DEFAULT_QUOTAS) | {BudgetResource.NETWORK_READ: 3},
        gate_gda_reads_until_first_handoff=False,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p1a-refresh", requested_read_devices=("CE", "ISP"),
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert list(invocations.values()) == [3, 1]
    assert sum("vtysh" in call for call in fake_docker.calls()) == 3
    with store.transaction(write=False) as tx:
        assert len(tx.observations(case_id)) == 3 and not tx.findings(case_id)


async def test_span_rejection_persists_complete_issue_and_correction(tmp_path, fake_docker, monkeypatch):
    fake_docker.configure(scenario(present=False))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    store = SQLiteDomainStore(tmp_path / "span-rejection.sqlite")
    case_id = "case:span-rejection"
    payloads = []

    class Model:
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            assert role == "diagnosis.general"
            payloads.append(payload)
            if payload["diagnosis_revision"] == 0:
                return validate_scripted_turn(schema, payload, {
                    "candidate_interpretations": [
                        {"ref": "ci1", "claim_text": "First observation", "span_refs": ["bad:1", "bad:2"]},
                        {"ref": "ci2", "claim_text": "Second observation", "span_refs": ["bad:3"]},
                    ],
                    "action": {"kind": "ABSTAIN", "reason": "Not enough evidence"},
                })
            return validate_scripted_turn(schema, payload, {
                "action": {"kind": "ABSTAIN", "reason": "Not enough evidence"},
            })

    outcome = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0,
        model_factory=lambda _: Model(),
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="scenario:span-rejection",
        question=f"Destination {PREFIX} is unreachable from CE.", requested_read_devices={"CE"},
    ))
    rejected = next(e["payload"] for e in outcome.diagnosis_trace if e["kind"] == "diagnosis_turn_rejected")
    issue = rejected["admission_issue"]
    assert issue["committed"] is False
    assert [field["invalid_refs"] for field in issue["invalid_fields"]] == [["bad:1", "bad:2"], ["bad:3"]]
    correction = next(e["payload"] for e in outcome.diagnosis_trace if e["kind"] == "diagnosis_correction")
    assert correction["detail"][0]["invalid_fields"] == issue["invalid_fields"]
    assert correction["detail"][0]["committed"] is False
    feedback = payloads[1]["admission_feedback"]
    assert {key: feedback[key] for key in issue} == issue
    assert feedback["committed_hypothesis_refs"] == []
    recovered = recover_diagnosis_trace(store, case_id)
    stored = next(e["payload"] for e in recovered["events"] if e["kind"] == "diagnosis_turn_rejected")
    assert stored["admission_issue"] == issue
    stored_correction = next(e["payload"] for e in recovered["events"] if e["kind"] == "diagnosis_correction")
    assert stored_correction == correction
    logged_outcome = json.loads(outcome.model_dump_json(indent=2))
    logged_issue = next(e["payload"]["admission_issue"] for e in logged_outcome["diagnosis_trace"]
                        if e["kind"] == "diagnosis_turn_rejected")
    assert logged_issue == issue
    assert json.loads(json.dumps(recovered))["events"] == recovered["events"]


@pytest.mark.parametrize("kind", ["READ_NETWORK", "READ_CLI"])
async def test_gda_gate_rejects_read_in_same_turn_as_first_hypothesis(
    tmp_path, fake_docker, monkeypatch, kind,
):
    fake_docker.configure(scenario(present=False))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "gda-gate.sqlite")
    read = ({"device": "CE", "operation": "READ_BGP_ROUTE",
             "args": {"prefix": PREFIX}, "purpose": "Inspect the route."}
            if kind == "READ_NETWORK" else
            {"device": "CE", "command": "show ip route", "purpose": "Inspect the route."})

    class Model:
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {
                    "scope_prior": {"observation_targets": ["CE"]},
                })
            if payload["diagnosis_revision"] == 0:
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [{"ref": "H1", "mechanism": "Route missing",
                                    "rationale": "Investigate reported loss."}],
                    "critical_unknowns": [], "action": {"kind": kind, "request": read},
                })
            return validate_scripted_turn(schema, payload, {
                "hypotheses": [], "critical_unknowns": [],
                "action": {"kind": "ABSTAIN", "reason": "No verified result."},
            })

    outcome = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0,
        model_factory=lambda _: Model(),
    ).start(StartDiagnosisCommand(
        case_id=f"case:gate-{kind}", scenario_id="gate",
        requested_read_devices=("CE",), question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert any(event["kind"] == "diagnosis_turn_rejected"
               and event["payload"]["reason"] == "GDA_READS_AWAIT_FIRST_HANDOFF"
               for event in outcome.diagnosis_trace)
    assert not any("vtysh" in call for call in fake_docker.calls())

