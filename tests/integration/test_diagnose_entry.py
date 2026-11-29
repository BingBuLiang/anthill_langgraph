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

from anthill.case.application import VerificationCaseApplication
from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.case.discovery_persistence import SQLiteDiscoveryPersistence
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.enums import BudgetResource, CaseStatus, TruthValue
from anthill.contracts.errors import ContractViolation
from anthill.contracts.scopes import InvestigationScope
from anthill.entrypoints.cli import main
from anthill.evidence.ledger import InMemoryEvidenceLedger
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
    assert "readiness: BLOCKED" in answer
    # 空范围在发现穷尽后从 DISCOVERY_REQUIRED 变成 BLOCKED：这是“没有可执行路径”的
    # 明确结论（T08），而不是退化去读全部可读设备。
    assert "readiness-detail: no usable evidence, authorized frontier target" in answer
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


def test_absent_prefix_becomes_a_committed_false_finding(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    state_db = tmp_path / "state.sqlite3"
    code = main(
        diagnose_args(tmp_path, dotenv, plan=write_plan(tmp_path)) + ["--state-db", str(state_db)]
    )

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    assert result["case_id"] == "case:entry-test"
    assert result["status"] == CaseStatus.ABSTAINED.value
    assert result["diagnosis_ref"] == "verification-report:assignment:case:entry-test"
    answer = result["rendered_answer"]
    assert f"lab={LAB}" in answer
    assert "status: ANSWERED" in answer
    assert "predicate=FALSE" in answer

    pack = result["context_pack"]
    assert pack["budget_stage"] == "VERIFICATION"
    summary, *history = pack["finding_summary"]
    assert any(item["finding"]["assertion_truth"] == "UNKNOWN" for item in history)
    assert summary["claim"]["predicate"] == "EXISTS"
    assert summary["claim"]["subject"]["identity"]["prefix"] == PREFIX
    assert summary["finding"]["assertion_truth"] == "FALSE"
    assert summary["epoch_match"] == "MATCH"
    (evidence,) = pack["evidence_summary"]
    assert evidence["fact"] == {"prefix": PREFIX, "present": False}
    assert summary["finding"]["evidence_refs"] == [evidence["evidence_id"]]

    case_id = result["case_id"]
    with SQLiteDomainStore(state_db).transaction(write=False) as tx:
        assert tx.get(case_id).status is CaseStatus.ABSTAINED
        assert tx.get(case_id).revision == 2
        assert {finding.finding_id for finding in tx.findings(case_id)} == {
            item["finding"]["finding_id"] for item in pack["finding_summary"]
        }
        (record,) = tx.evidence(case_id)
        (observation,) = tx.observations(case_id)
        assert record.observation_id == observation.observation_id
        assert tx.budget(case_id, "VERIFICATION")[1].used[BudgetResource.NETWORK_READ] == 1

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
    assert "[BLOCKED]" in answer
    assert "blocked: [UNSUPPORTED_SEMANTICS]" in answer
    assert "readiness: READY" in answer
    assert "PROTOCOL_CONTEXT (symptoms: 0)" in answer

    pack = result["context_pack"]
    # 快照里有两条来源的需求（内置播种的 PROTOCOL_CONTEXT 与 Agent 的提议），
    # 因此按类型定位，而不是假设只有一条。
    (blocked,) = [
        need for need in pack["context_needs"]["blocked"] if need["kind"] == "PROTOCOL_CONTEXT"
    ]
    gaps = {
        gap["need_id"]: gap for gap in pack["discovery_feedback"]["remaining_gaps"]
    }
    assert gaps[blocked["need_id"]]["code"] == "UNSUPPORTED_SEMANTICS"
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


@pytest.mark.parametrize("total_peers", [1, 2], ids=["complete", "partial"])
def test_open_need_triggers_one_authorized_discovery_read(
    tmp_path, capsys, fake_docker, monkeypatch, total_peers: int
) -> None:
    r"""一条可回答的未决需求会让 start() 真正跑一轮受控发现并提交增量。

    这是接线的端到端证明：Agent 注入的 LOGICAL_RELATION 需求经目录解析出 CE，
    匹配到 READ_BGP_PEER_STATUS，通过足迹 / 授权 / Schema / 预算准入后真的读了
    设备；回显被解释成证据，派生出 `BGP_PEER_ON_DEVICE`，需求只在评估为
    `SUFFICIENT` 后才变成 `RESOLVED`。
    """
    scenario_data = scenario(present=False)
    scenario_data["exec"] = {"stdout": _peer_summary(total_peers)}
    fake_docker.configure(scenario_data)
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    (tmp_path / "demo_discovery_agent.py").write_text(
        _DISCOVERY_AGENT_MODULE, encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    state_db = tmp_path / "state.sqlite3"
    code = main(
        diagnose_args(tmp_path, dotenv, question=_UNCLEAR_QUESTION)
        + ["--scoping-agent", "demo_discovery_agent:build", "--state-db", str(state_db)]
    )

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    answer = result["rendered_answer"]
    # 一轮发现确实发生，而且只发生一次：观测、目标作用域、计费都如实展示。
    assert "context-discovery (read-only pass; 1 read(s)" in answer
    assert "READ_BGP_PEER_STATUS @ CE (default/ipv4)" in answer
    assert "SUCCEEDED" in answer
    assert "charge: NETWORK_READ=1" in answer
    # 观测被提交为证据与关系；需求只在评估充分后才变成已回答。
    assert "BGP_PEER_ON_DEVICE" in answer
    assert "revisions: scope=rev 0 | network-view=rev 1" in answer
    if total_peers == 1:
        assert "evidence: ACQUIRED ev:" in answer
        assert "assessment: SUFFICIENT" in answer
        assert "[RESOLVED]" in answer
        assert "resolved-by: ev:" in answer
    else:
        assert "evidence: INCOMPLETE ev:" in answer
        assert "assessment: PARTIAL (INCOMPLETE_COVERAGE)" in answer
        assert "[ACTIVE]" in answer
    pack = result["context_pack"]
    (observation,) = pack["observation_summary"]
    assert observation["raw_archive_status"] == "AVAILABLE"
    assert observation["normalization_status"] == "READY"
    raw_store = SQLiteDomainStore(state_db)
    with raw_store.transaction(write=False) as tx:
        case = tx.get(result["case_id"])
    stdout = raw_store.read_raw_output(
        case, observation["observation_id"], "stdout",
        byte_range=(0, len(scenario_data["exec"]["stdout"].encode())),
    )
    assert stdout.data == scenario_data["exec"]["stdout"].encode()
    feedback = pack["discovery_feedback"]
    assert pack["budget_stage"] == "DISCOVERY"
    assert pack["remaining_budget"] == {"NETWORK_READ": 1}
    assert pack["investigation_scope"]["revision"] == 0
    assert pack["network_context"]["revision"] == 1
    (summary,) = pack["network_context"]["relevant_relations"]
    (evidence,) = pack["evidence_summary"]
    assert summary["relation"]["origin"] == "OBSERVATION_DERIVED"
    assert summary["relation"]["source_refs"] == [evidence["evidence_id"]]
    assert summary["epoch_match"] == evidence["epoch_match"] == "MATCH"
    assert evidence["fact"]["peers"][0]["peer"] == "192.0.2.2"
    assert feedback["new_relation_refs"] == [summary["relation"]["relation_id"]]
    assert feedback["new_evidence_refs"] == [evidence["evidence_id"]]
    assert feedback["scope_changed"] is False
    if total_peers == 1:
        # 快照里有两条来源：内置播种的 OBJECT_IDENTITY（设备目录即可回答）
        # 与 Agent 的 LOGICAL_RELATION（必须靠这次读取）。这里只钉后者。
        logical = _need_of_kind(pack["context_needs"]["resolved"], "LOGICAL_RELATION")
        assert logical["resolution_refs"] == [evidence["evidence_id"]]
        assert logical["need_id"] in feedback["resolved_need_ids"]
        assert feedback["remaining_gaps"] == []
    else:
        open_need = _need_of_kind(pack["context_needs"]["open"], "LOGICAL_RELATION")
        (gap,) = feedback["remaining_gaps"]
        assert gap["need_id"] == open_need["need_id"]
        assert gap["code"] == "INCOMPLETE_COVERAGE"
        assert gap["source_ref"] == evidence["observation_id"]
        # 只有靠这次读取才能回答的那条需求仍未解决；另一条不参与本断言。
        assert open_need["need_id"] not in feedback["resolved_need_ids"]

    case_id = result["case_id"]
    with SQLiteDomainStore(state_db).transaction(write=False) as tx:
        assert tx.get(case_id).status is CaseStatus.CREATED
        assert tx.scope(case_id).revision == pack["investigation_scope"]["revision"]
        stored = {
            need.kind.value: need for need in tx.context(case_id).needs
        }
        need = stored["LOGICAL_RELATION"]
        assert need.status.value == ("RESOLVED" if total_peers == 1 else "ACTIVE")
        (record,) = tx.evidence(case_id)
        (observation,) = tx.observations(case_id)
        assert record.observation_id == observation.observation_id
        assert need.resolution_refs == ((record.evidence_id,) if total_peers == 1 else ())
        view = tx.network_view(case_id)
        assert view.revision == 1
        assert view.relations[0].source_refs == (record.evidence_id,)
        revision, budget = tx.budget(case_id, "DISCOVERY")
        assert revision == 2
        assert budget.used == {BudgetResource.NETWORK_READ: 1}
        execution = tx.execution(case_id, observation.request_id)
        assert execution is not None and execution.observation == observation
        (round_record,) = tx.discovery_rounds(case_id)
        assert round_record.progress.new_evidence_refs == (record.evidence_id,)
        assert round_record.attempts
        (event,) = tx.discovery_events(case_id)
        assert event.request_id == observation.request_id
        assert event.round_number == round_record.round_number
        assert event.progress.new_evidence_refs == (record.evidence_id,)
        assert need.need_id in event.progress.changed_need_ids

    resume = ["resume", "--case-id", case_id, "--state-db", str(state_db)]
    assert main(resume) == 0
    assert json.loads(capsys.readouterr().out)["context_pack"] == pack
    if total_peers == 1:
        with SQLiteDomainStore(state_db).transaction() as tx:
            event = tx.mark_evidence_invalid(case_id, record.evidence_id, "epoch changed")
        with SQLiteDomainStore(state_db).transaction(write=False) as tx:
            assert tx.evidence(case_id) == ()
            assert tx.evidence(case_id, include_invalid=True) == (record,)
            assert tx.invalidations(case_id, record.evidence_id) == (event,)
        assert main(resume) == 0
        rebuilt = json.loads(capsys.readouterr().out)["context_pack"]
        (historical,) = rebuilt["evidence_summary"]
        assert historical["evidence_id"] == record.evidence_id
        assert historical["active"] is False
        assert rebuilt["context_needs"]["resolved"] == pack["context_needs"]["resolved"]

    # 邻居存在不等于物理直连，也不等于会话已被验证。
    _assert_only_model_expressible("PHYSICAL_LINK", answer)
    # 真的向设备发了一次 docker exec，而不是只在内存里规划。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs.count("exec") == 1
    assert any("-c" in call for call in fake_docker.calls())


def test_operator_protocol_hint_enables_one_bgp_peer_discovery(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    r"""没有 Agent，只有操作者的 BGP 提示：播种的需求会真的读一次邻居表。

    这条验收把三件事分开：

    1. **有方向就有一次有界发现**：`--protocol-domain bgp` 经范围核定后进入
       $\Pi_t$，内置播种为 CE 生成一条 `BGP_PEER_LEAD` 需求，规划匹配到
       `READ_BGP_PEER_STATUS` 并真的执行一次只读；
    2. **读到的是线索，不是状态**：产物是 `BGP_PEER_ON_DEVICE` 关系与证据，
       不是“邻居 `Established`”或“不可达根因”的结论；
    3. **没有 BGP 提示时不读**：同一问题不给提示，协议域为空，读取次数为 0。
    """
    scenario_data = scenario(present=False)
    scenario_data["exec"] = {"stdout": _peer_summary()}
    fake_docker.configure(scenario_data)
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv) + ["--protocol-domain", "bgp"])

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    answer = result["rendered_answer"]
    pack = result["context_pack"]

    # 一次真实读取：操作者的方向被用来选能力，而不是被记下来就丢掉。
    assert "READ_BGP_PEER_STATUS @ CE (default/ipv4)" in answer
    assert "charge: NETWORK_READ=1" in answer
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs.count("exec") == 1

    # 需求被回答，依据是这次观测产生的证据。
    logical = _need_of_kind(pack["context_needs"]["resolved"], "LOGICAL_RELATION")
    (evidence,) = pack["evidence_summary"]
    assert logical["resolution_refs"] == [evidence["evidence_id"]]
    (relation,) = pack["network_context"]["relevant_relations"]
    assert relation["relation"]["relation_type"] == "BGP_PEER_ON_DEVICE"
    assert relation["relation"]["source_refs"] == [evidence["evidence_id"]]

    # 播种的协议上下文需求仍然没有确定性判据：它不该被这次读取“顺带”回答。
    unresolved = _need_of_kind(pack["context_needs"]["blocked"], "PROTOCOL_CONTEXT")
    assert unresolved["status"] == "BLOCKED"
    assert unresolved["block_code"] == "UNSUPPORTED_SEMANTICS"

    # 发现邻居不等于验证邻居状态，也不等于给出根因。
    _assert_only_model_expressible("PHYSICAL_LINK", answer)
    assert "CONFIRMED" not in answer and "REFUTED" not in answer


def test_without_a_protocol_hint_the_seeded_need_reads_nothing(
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
    # 协议上下文需求仍被记录，只是没有被任何能力拿去读。
    protocol_context = _need_of_kind(pack["context_needs"]["blocked"], "PROTOCOL_CONTEXT")
    assert protocol_context["status"] == "BLOCKED"


def test_a_seeded_neighborship_need_blocks_before_any_read(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    r"""P1 之后 NEIGHBORSHIP_FAILURE 也进入内置播种，但仍在规划层被安全阻塞。

    T07 的“无规则症状类型”在 P1 里被收窄：`ROUTE_ABSENCE` / `NEIGHBORSHIP_FAILURE`
    / `INTERFACE_DOWN` 都有了最小方向与开放问题。但播种给的不是“可执行读取”：
    一段协议无关的邻接抖动报告没有确立任何协议域，其 `PROTOCOL_CONTEXT` 需求
    在规划层以 `UNSUPPORTED_SEMANTICS` 阻塞，**不触碰任何设备**。这保持了
    “接线不该凭空发生”的不变量：没有可裁决需求，就不发起设备读取。
    """
    scenario_data = scenario(present=False)
    scenario_data["exec"] = {"stdout": _peer_summary()}
    fake_docker.configure(scenario_data)
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(
        diagnose_args(
            tmp_path,
            dotenv,
            question="The adjacency between CE and ISP keeps flapping.",
        )
    )

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    answer = result["rendered_answer"]
    # 邻接症状现在会被播种：方向与开放需求推进到 Case Context（身份 + 状态），
    # 而不再停留在“提议快照”层面。
    assert "context-needs (case context rev" in answer
    assert "PROTOCOL_CONTEXT" in answer
    pack = result["context_pack"]
    # 需求被阻塞，而不是被当成“没有需求”或“网络里没有邻接”。
    protocol_context = _need_of_kind(pack["context_needs"]["blocked"], "PROTOCOL_CONTEXT")
    assert protocol_context["status"] == "BLOCKED"
    # 没有任何设备读取。
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert "exec" not in verbs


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
    assert continued["context"]["needs"][0]["status"] == "RESOLVED"
    assert len(continued["events"]) == 1
    calls_after_commit = fake_docker.calls()
    assert len([call for call in calls_after_commit if "exec" in call]) == 1

    assert main(resume + ["--execute", "--dotenv", str(dotenv)]) == 0
    assert json.loads(capsys.readouterr().out) == continued
    assert fake_docker.calls() == calls_after_commit


_CRASH_WORKER = """
import sys
from pathlib import Path
from threading import Event

from anthill.case.discovery_persistence import SQLiteDiscoveryPersistence
from anthill.case.discovery_state import DiscoveryAttemptStatus
from anthill.case.sqlite_store import DomainTransaction
from anthill.entrypoints.cli import main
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
        # 只有因为“这次读取”才被回答的需求是 LOGICAL_RELATION；
        # OBJECT_IDENTITY 由设备目录回答，与本次崩溃恢复无关。
        need = _need_of_kind(rebuilt["context_needs"]["resolved"], "LOGICAL_RELATION")
        (relation,) = rebuilt["network_context"]["relevant_relations"]
        (evidence,) = rebuilt["evidence_summary"]
        assert state["attempts"][0]["attempt_id"] == event["request_id"]
        assert observation_result["observation"]["observation_id"] == evidence["observation_id"]
        assert need["resolution_refs"] == relation["relation"]["source_refs"] == [
            evidence["evidence_id"]
        ]
        assert relation["epoch_match"] == evidence["epoch_match"] == "MATCH"
        assert rebuilt["network_context"]["revision"] == 1
        assert need["need_id"] in rebuilt["discovery_feedback"]["resolved_need_ids"]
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

    class Model:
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
                assert payload["previous_turn"] is None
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
                        "hypothesis_ref": "H1",
                        "investigate_question": "U1",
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

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T]
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            if role == "diagnosis.verifier":
                goal = payload["goal"]
                verifier_calls.append(goal.goal_id)
                assert tuple(goal.hypothesis_refs) == (("H1",) if goal.diagnosis_revision == 1 else ("H2",))
                assert tuple(goal.critical_unknown_refs) == (("U1",) if goal.diagnosis_revision == 1 else ("U2",))
                if goal.diagnosis_revision == 1:
                    assert not goal.finding_refs and not goal.evidence_refs
                else:
                    assert goal.finding_refs and goal.evidence_refs
                refs = list(goal.critical_unknown_refs)
                assert payload["allowed_addresses_refs"] == sorted(goal.plan_addressable_refs)
                events = recover_diagnosis_trace(store, case_id)["events"]
                assert isinstance(events, list)
                assert any(
                    isinstance(event, dict)
                    and event["kind"] == "diagnosis_turn"
                    and isinstance(event["payload"], dict)
                    and event["payload"]["diagnosis_revision"] == goal.diagnosis_revision
                    for event in events
                )
                if goal.diagnosis_revision == 2:
                    evidence_ref = goal.evidence_refs[0]
                    if verifier_calls.count(goal.goal_id) == 1:
                        refs.append(evidence_ref)
                    else:
                        (issue,) = payload["progress"].reference_issues
                        assert issue.field == "action.claims[0].addresses_refs"
                        assert issue.invalid_refs == (evidence_ref,)
                        assert (
                            issue.retryable and "allowed_addresses_refs" in issue.reference_source
                        )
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
            assert set(payload["verification_operations"]) <= {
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
                    assert payload["unavailable_hypothesis_findings"]["H2"]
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
                        "hypothesis_ref": "invented" if revision == 0 and invalid_goal_field == "hypothesis" else hypothesis,
                        "investigate_question": "invented" if revision == 0 and invalid_goal_field == "question" else unknown,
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
            and "CRITICAL_UNKNOWN_RESOLVED" in step["changes"]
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

    class Model:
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


@pytest.mark.parametrize(
    ("change", "prefix", "expected_action", "polarity", "truth", "reason"),
    [
        ("", PREFIX, "DENY", "POSITIVE", TruthValue.TRUE, None),
        ("shared", PREFIX, "DENY", "POSITIVE", TruthValue.TRUE, None),
        ("", "10.20.20.0/24", "PERMIT", "POSITIVE", TruthValue.TRUE, None),
        ("", "203.0.113.0/24", "DENY", "POSITIVE", TruthValue.TRUE, None),
        ("", PREFIX, "PERMIT", "NEGATIVE", TruthValue.TRUE, None),
        ("missing-list", PREFIX, "DENY", "POSITIVE", TruthValue.UNKNOWN, "MISSING_PREFIX_LIST"),
        ("unsupported", PREFIX, "DENY", "POSITIVE", TruthValue.UNKNOWN, "UNSUPPORTED_SEMANTICS"),
        ("partial", PREFIX, "DENY", "POSITIVE", TruthValue.UNKNOWN, "PLATFORM_VERSION_UNCONFIRMED"),
        ("wrong-version", PREFIX, "DENY", "POSITIVE", TruthValue.UNKNOWN, "UNSUPPORTED_SEMANTICS"),
        (
            "unknown-version", PREFIX, "DENY", "POSITIVE", TruthValue.UNKNOWN,
            "PLATFORM_VERSION_UNCONFIRMED",
        ),
        (
            "missing-profile", PREFIX, "DENY", "POSITIVE", TruthValue.UNKNOWN,
            "SEMANTIC_PROFILE_UNAVAILABLE",
        ),
        (
            "ambiguous-profile", PREFIX, "DENY", "POSITIVE", TruthValue.UNKNOWN,
            "AMBIGUOUS_SEMANTICS_PROFILE",
        ),
        ("profile-drift", PREFIX, "DENY", "POSITIVE", TruthValue.UNKNOWN, "PROFILE_PIN_MISMATCH"),
        ("denied", PREFIX, "DENY", "POSITIVE", TruthValue.UNKNOWN, None),
    ],
)
async def test_policy_verification_through_case_application(
    tmp_path, monkeypatch, fake_docker, change, prefix, expected_action, polarity, truth, reason
) -> None:
    from fixtures.config_evidence import SAMPLE_BGP_RAW

    from anthill.case.orchestration.verification_host import VerificationHost
    from anthill.case.policies.resolution import HostPolicy
    from anthill.contracts.goals import (
        ObligationStatus,
        VerificationObligation,
        VerificationTurnProposal,
    )
    from anthill.contracts.relations import NetworkRelationType
    from anthill.verification.semantics import SemanticsProfileRegistry

    _, raw = SAMPLE_BGP_RAW.decode().split("\n", 1)
    if change == "missing-list":
        raw = "\n".join(
            line for line in raw.splitlines() if not line.startswith("ip prefix-list Q")
        )
    elif change == "unsupported":
        raw = raw.replace(" match ip address prefix-list P", " match as-path 99", 1)
    elif change == "partial":
        raw = raw.removesuffix("\n").removesuffix("end")
    elif change == "wrong-version":
        raw = raw.replace("frr version 8.4_git", "frr version 999.0")
    elif change == "unknown-version":
        raw = raw.replace("frr version 8.4_git\n", "")
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout": raw}})
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    environment = LabEnvironment.from_env(dotenv_path=dotenv)
    store = SQLiteDomainStore(tmp_path / "policy.sqlite3")
    plan = VerificationTurnProposal.model_validate({"action": {
        "kind": "EVALUATE",
        "claims": [{
            "role": "DECISIVE",
            "relevance": "Evaluate the policy against the destination prefix.",
            "claim": {
                "predicate": "POLICY_EVALUATES_TO",
                "subject": {"object_type": "ROUTING_POLICY", "identity": {
                    "device": "CE", "vrf": "default", "afi_safi": "ipv4",
                    "stage": "bgp_import", "policy_name": "FROM-ISP",
                }},
                "args": {
                    "policy_name": "FROM-ISP", "input_prefix": prefix,
                    "expected_action": expected_action,
                },
                "scope": {"device": "CE"},
                "polarity": polarity,
            },
        }],
    }})
    app_options = {}
    if change == "shared":
        assert plan.action.kind == "EVALUATE"
        (first,) = plan.action.claims
        second = first.model_copy(update={
            "claim": first.claim.model_copy(update={"args": {
                **first.claim.args, "expected_action": "PERMIT",
            }})
        })
        plan = plan.model_copy(
            update={"action": plan.action.model_copy(update={"claims": [first, second]})}
        )
        app_options["quotas"] = {BudgetResource.NETWORK_READ: 1, BudgetResource.VERIFY_STEP: 6}
    policy = None
    if change == "denied":
        policy = HostPolicy(
            readable_devices={"CE"},
            allowed_operations={"READ_BGP_ROUTE"},
            denied_operations={"READ_DEVICE_CONFIG"},
        )
    semantics_directory = None
    if change in {"missing-profile", "ambiguous-profile"}:
        semantics_directory = tmp_path / "semantics"
        semantics_directory.mkdir()
        if change == "ambiguous-profile":
            shipped = Path(__file__).resolve().parents[2] / "config/semantics"
            content = next(shipped.glob("*.yaml")).read_text()
            (semantics_directory / "original.yaml").write_text(content)
            (semantics_directory / "alternate.yaml").write_text(
                content.replace('revision: "1"', 'revision: "2"')
            )
    if change == "profile-drift":
        verify = VerificationHost.verify

        def change_profile_before_execution(host, assignment, admitted):
            if admitted.evaluation.semantics_profile_id is not None:
                (profile,) = host.runtime.profiles.all_profiles()
                host.runtime.profiles = SemanticsProfileRegistry((
                    profile.model_copy(update={"revision": "2"}),
                ))
            return verify(host, assignment, admitted)

        monkeypatch.setattr(VerificationHost, "verify", change_profile_before_execution)

    result = await VerificationCaseApplication(
        environment=environment, plans=[plan], domain_store=store, host_policy=policy,
        semantics_directory=semantics_directory,
        **app_options,
    ).start(StartDiagnosisCommand(
        case_id="case:policy-test", scenario_id="policy-test",
        question=f"Destination {prefix.split('/')[0]} is unreachable from CE.",
        requested_read_devices={"CE"}, protocol_domains={"bgp"},
    ))

    assert result.context_pack is not None
    with store.transaction(write=False) as tx:
        records = tx.evidence(result.case_id)
        observations = tx.observations(result.case_id)
        findings = tx.findings(result.case_id)
        relations = tx.network_view(result.case_id).relations
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        reads = budget.used.get(BudgetResource.NETWORK_READ, 0)
    if change in {"denied", "missing-profile"}:
        assert not observations and not records and not relations and not findings and reads == 0
        assert (reason or "READ_NOT_AUTHORIZED") in (result.rendered_answer or "")
        return

    (observation,) = observations
    assert reads == 1
    assert observation.operation == "READ_DEVICE_CONFIG"
    assert fake_docker.calls()[-1][-2:] == ["-c", "show running-config bgp"]
    assert len(records) > 1
    assert {record.observation_id for record in records} == {observation.observation_id}
    assert {record.coverage.negative_proof.value for record in records} == {"OPEN_WORLD"}
    if change == "shared":
        assert len({finding.claim_id for finding in findings}) == 2
        resolved = {item.assertion_truth: item for item in findings
                    if item.assertion_truth is not TruthValue.UNKNOWN}
        assert set(resolved) == {TruthValue.TRUE, TruthValue.FALSE}
        assert resolved[TruthValue.TRUE].evidence_refs == resolved[TruthValue.FALSE].evidence_refs
        assert "status: ANSWERED" in (result.rendered_answer or "")
        recovered = recover_diagnosis_trace(
            SQLiteDomainStore(tmp_path / "policy.sqlite3"), result.case_id,
        )
        raw_obligations = recovered["verification_obligations"]
        assert isinstance(raw_obligations, list) and len(raw_obligations) == 2
        obligations = [VerificationObligation.model_validate(item) for item in raw_obligations]
        assert {item.finding_ref for item in obligations} == {
            item.finding_id for item in resolved.values()
        }
        for item in obligations:
            assert item.status is ObligationStatus.DISCHARGED
            assert item.evaluation.semantics_profile_digest
            transitions = [event.reason_code for event in item.transitions]
            assert transitions[0] == "ADMITTED"
            assert transitions[-1] == "CURRENT_FINDING"
            assert transitions.count("ACQUISITION_STARTED") == 1
            assert transitions.count("CONTEXT_REVISED") == 1
        return
    assert len({finding.claim_id for finding in findings}) == 1
    if truth is TruthValue.TRUE:
        (finding,) = [item for item in findings if item.assertion_truth is TruthValue.TRUE]
        assert finding.predicate_truth is (
            TruthValue.FALSE if polarity == "NEGATIVE" else TruthValue.TRUE
        )
        assert finding.evaluation.semantics_profile_id == "frr.bgp-import.prefix-exact"
        assert finding.evaluation.semantics_profile_digest
        assert finding.evaluation.semantic_model_version == records[0].semantic_model_version
        assert finding.evaluation.checker_model_version == "frr-route-map-prefix-v1"
        assert finding.checker_identity == "frr.route-map-prefix-exact.v1"
        assert finding.checker_implementation_version == "2"
        assert finding.policy_action == ("PERMIT" if prefix == "10.20.20.0/24" else "DENY")
        assert finding.policy_sequence == {PREFIX: 5, "10.20.20.0/24": 20}.get(prefix)
        assert set(finding.evidence_refs) <= {record.evidence_id for record in records}
        binding = [
            relation for relation in relations
            if relation.relation_type is NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER
        ]
        assert {relation.source_object.identity["stage"] for relation in binding} == {
            "bgp_import", "bgp_export",
        }
        assert {summary.relation.relation_id
                for summary in result.context_pack.network_context.relevant_relations} >= {
            relation.relation_id for relation in binding
        }
        for relation in binding:
            (evidence_ref,) = relation.source_refs
            source = next(record for record in records if record.evidence_id == evidence_ref)
            assert source.fact["kind"] == "peer_policy_binding"
            assert source.source_span is not None
            assert relation.version_anchor == source.version
    else:
        assert findings and all(item.assertion_truth is TruthValue.UNKNOWN for item in findings)
        assert reason in {item.reason_code for item in findings}
        assert all(item == next(row.finding for row in result.context_pack.finding_summary
                               if row.finding.finding_id == item.finding_id) for item in findings)
        if change == "missing-list":
            assert any("CHECKER.DEPENDENCY_MISSING" in item.evidence_reasons.values()
                       for item in findings)


@pytest.mark.parametrize(("binding", "polarity", "expected_dependency", "invalidate"), [
    (True, "POSITIVE", None, False),
    (True, "POSITIVE", None, True),
    (True, "NEGATIVE", "DEPENDENCY_NOT_TRUE", False),
    (False, "POSITIVE", "DEPENDENCY_PENDING", False),
])
@pytest.mark.parametrize("discover", [False, True])
async def test_p3_model_binding_activates_policy_from_one_config_read(
    tmp_path, monkeypatch, fake_docker, binding, polarity, expected_dependency,
    invalidate, discover,
) -> None:
    from fixtures.config_evidence import SAMPLE_BGP_RAW

    from anthill.contracts.goals import ObligationStatus, VerificationObligation, VerificationReport
    from anthill.contracts.relations import NetworkRelationType
    from anthill.evidence.ledger import InvalidationKind

    raw = SAMPLE_BGP_RAW.decode().split("\n", 1)[1]
    if not binding:
        raw = raw.replace("  neighbor 192.0.2.6 route-map FROM-ISP in\n", "")
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout": raw}})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p3-binding.sqlite")
    case_id = "case:p3-binding"
    ledger = InMemoryEvidenceLedger()
    monkeypatch.setattr("anthill.case.application.InMemoryEvidenceLedger", lambda: ledger)
    common = {"device": "CE", "vrf": "default", "afi_safi": "ipv4"}
    peer = common | {"peer": "192.0.2.6"}
    policy = common | {"policy_name": "FROM-ISP", "stage": "bgp_import"}
    target = peer | policy
    relation_claim = {
        "predicate": "RELATION_EXISTS", "polarity": polarity,
        "subject": {"object_type": "BGP_PEER", "identity": peer},
        "scope": {"device": "CE"},
        "args": {
            "relation_type": "ROUTE_MAP_BOUND_TO_PEER",
            "policy": {"object_type": "ROUTING_POLICY", "identity": policy},
        },
    }
    policy_claim = {
        "predicate": "POLICY_EVALUATES_TO",
        "subject": {"object_type": "ROUTING_POLICY", "identity": policy},
        "scope": {"device": "CE"},
        "args": {
            "policy_name": "FROM-ISP", "input_prefix": PREFIX, "expected_action": "DENY",
        },
    }
    verifier_rounds: list[int] = []

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {
                    "scope_prior": {"observation_targets": ["CE"]},
                })
            if role == "diagnosis.verifier":
                caps = {item["predicate"]: item for item in payload["verification_capabilities"]}
                assert caps["RELATION_EXISTS"]["authorized_operations"] == ["READ_DEVICE_CONFIG"]
                assert caps["IN_SET"]["checker_installed"]
                assert "SET_CONTAINS" not in caps
                progress = payload["progress"]
                verifier_rounds.append(progress.rounds)
                if discover and progress.rounds == 1:
                    (token,) = payload["binding_discovery"]
                    return validate_scripted_turn(schema, payload,
                        {"action": {"kind": "DISCOVER_BINDING", "token": token}}
                    )
                if discover and not binding:
                    assert not any(item.fact.get("kind") == "peer_policy_binding"
                                   and item.fact.get("direction") == "in"
                                   for item in progress.observed_evidence)
                    return validate_scripted_turn(schema, payload, {"action": {
                        "kind": "STOP", "reason": "No explicit binding observed.",
                    }})
                if not progress.obligations:
                    if discover:
                        (observed,) = [
                            item for item in progress.observed_evidence
                            if item.fact.get("kind") == "peer_policy_binding"
                            and item.fact["direction"] == "in"
                        ]
                        assert observed.fact["policy"] == policy["policy_name"]
                    return validate_scripted_turn(schema, payload, {"action": {
                        "kind": "EVALUATE",
                        "claims": [{
                            "role": "DEPENDENCY",
                            "relevance": "Confirm the explicit import binding.",
                            "claim": relation_claim,
                        }],
                    }})
                if len(progress.obligations) == 1:
                    (predecessor,) = progress.obligations
                    return validate_scripted_turn(schema, payload, {"action": {
                        "kind": "EVALUATE",
                        "claims": [{
                            "role": "DECISIVE", "relevance": "Evaluate the bound policy.",
                            "requires_true": [predecessor.obligation_id], "claim": policy_claim,
                        }],
                    }})
                assert expected_dependency is not None
                assert progress.obligations[-1].reason_code == expected_dependency
                return validate_scripted_turn(schema, payload, {"action": {
                    "kind": "STOP", "reason": "Binding is not confirmed true.",
                }})

            revision = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            state = {
                "hypotheses": [{
                    "ref": "H1", "mechanism": "Configured import policy might deny the prefix.",
                    "rationale": "Determine whether the exact binding and policy support this.",
                }],
                "critical_unknowns": [{
                    "ref": "U1", "question": "How does the bound import policy handle the prefix?",
                    "hypothesis_refs": ["H1"], "observation_operation": "READ_DEVICE_CONFIG",
                }],
            }
            if revision != 0:
                if invalidate and revision == 1:
                    (ref,) = [
                        ref for summary in context.finding_summary
                        if summary.finding.checker_id == "core.route-map-bound-to-peer.v1"
                        for ref in summary.finding.evidence_refs
                    ]
                    ledger.mark_invalid(ref, "binding superseded", kind=InvalidationKind.SUPERSEDED)
                return validate_scripted_turn(schema, payload, {**state, "action": {"kind": "ABSTAIN", "reason": "Root cause not established."}})
            return validate_scripted_turn(schema, payload, {
                **state,
                "action": {
                    "kind": "VERIFY_FORMAL",
                    "requested_operation": "READ_DEVICE_CONFIG",
                    "targets": (
                        [peer | {"stage": "bgp_import", "prefix": PREFIX}]
                        if discover else [target, policy | {"prefix": PREFIX}]
                    ),
                    "question": "What is the model action of the confirmed import binding?",
                    "purpose": "RESOLVE_CAUSAL_LINK",
                    "hypothesis_ref": "H1",
                    "investigate_question": "U1",
                },
            })

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p3-binding",
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED
    reports = [
        VerificationReport.model_validate(event["payload"])
        for event in result.diagnosis_trace if event["kind"] == "verification_report"
    ]
    (report,) = reports
    assert result.context_pack is not None
    assert set(result.context_pack.task_constraints.readable_devices) == {
        node.upper() for node in NODES
    }
    if discover and not binding:
        assert report.stop_reason == "PLANNER_STOP_SUGGESTED"
        assert len(report.observation_refs) == 1
        assert not report.finding_refs and not report.obligations
        return
    recovered = recover_diagnosis_trace(SQLiteDomainStore(tmp_path / "p3-binding.sqlite"), case_id)
    obligation_rows = recovered["verification_obligations"]
    assert isinstance(obligation_rows, list)
    first, second = report.obligations
    recovered_first, recovered_second = [
        VerificationObligation.model_validate(item) for item in obligation_rows
    ]
    if invalidate:
        assert recovered_first.status is recovered_second.status is ObligationStatus.INVALIDATED
        assert recovered_second.reason_code == "DEPENDENCY_PENDING"
        assert recovered_first.finding_ref is recovered_second.finding_ref is None
    else:
        assert (recovered_first, recovered_second) == (first, second)
    assert second.requires_true == (first.obligation_id,)
    assert len(verifier_rounds) >= 2
    assert len(report.observation_refs) == 1

    with store.transaction(write=False) as tx:
        stored = {finding.finding_id: finding for finding in tx.findings(case_id)}
        evidence = {
            record.evidence_id: record for record in tx.evidence(case_id, include_invalid=True)
        }
        relations = tx.network_view(case_id).relations
        observations = tx.observations(case_id)
    (obs,) = [item for item in observations if item.operation == "READ_DEVICE_CONFIG"]
    assert obs.observation_id == report.observation_refs[0]
    if binding:
        witness = stored[first.finding_ref or ""]
        assert witness.predicate_truth is TruthValue.TRUE
        assert witness.assertion_truth is (
            TruthValue.TRUE if polarity == "POSITIVE" else TruthValue.FALSE
        )
        (witness_ref,) = witness.evidence_refs
        assert evidence[witness_ref].source_span
        assert any(
            relation.relation_type is NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER
            and relation.source_refs == (witness_ref,) for relation in relations
        )
    else:
        assert first.finding_ref is None
        assert any(f.predicate_truth is TruthValue.UNKNOWN for f in stored.values())

    if expected_dependency is not None:
        assert report.stop_reason != "GOAL_ANSWERED"
        assert second.status is ObligationStatus.BLOCKED
        assert second.reason_code == expected_dependency
        assert second.finding_ref is None
    else:
        assert report.stop_reason == "GOAL_ANSWERED"
        assert first.status is second.status is ObligationStatus.DISCHARGED
        action = stored[second.finding_ref or ""]
        assert action.assertion_truth is TruthValue.TRUE
        assert action.evaluation.semantics_profile_digest
        assert all(
            evidence[ref].observation_id == obs.observation_id for ref in action.evidence_refs
        )


async def test_p3_peer_membership_and_equality_share_one_device_read(
    tmp_path, monkeypatch, fake_docker,
) -> None:
    from anthill.contracts.goals import VerificationTurnProposal

    peer = "192.0.2.6"
    raw = json.dumps({peer: {"bgpState": "Active"}})
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout": raw}})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p3-peer.sqlite")
    subject = {"object_type": "BGP_PEER", "identity": {
        "device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": peer,
    }}
    plan = VerificationTurnProposal.model_validate({"action": {
        "kind": "EVALUATE",
        "claims": [
            {"role": "DECISIVE", "relevance": "Check the observed FSM state.", "claim": {
                "subject": subject, "scope": {"device": "CE"},
                "predicate": predicate, "args": {"attribute": "session_state", **args},
            }}
            for predicate, args in (
                ("IN_SET", {"expected_values": ["IDLE", "Active", "Idle"]}),
                ("EQUALS", {"expected": "Established"}),
            )
        ],
    }})
    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, plans=[plan],
    ).start(StartDiagnosisCommand(
        case_id="case:p3-peer", scenario_id="p3-peer",
        question=f"BGP peer {peer} on CE is down.",
        requested_read_devices={"CE"}, protocol_domains=frozenset({"bgp"}),
    ))
    assert "status: ANSWERED" in (result.rendered_answer or "")
    with store.transaction(write=False) as tx:
        findings = {f.checker_id: f for f in tx.findings(result.case_id)
                    if f.assertion_truth is not TruthValue.UNKNOWN}
        assert findings["core.in-set.v1"].assertion_truth is TruthValue.TRUE
        assert findings["core.equals.v1"].assertion_truth is TruthValue.FALSE
        assert findings["core.in-set.v1"].evidence_refs == findings["core.equals.v1"].evidence_refs
        (obs,) = tx.observations(result.case_id)
        assert obs.operation == "READ_BGP_PEER"


async def test_p3_compare_observed_vrrp_priority_through_case_application(
    tmp_path, monkeypatch, fake_docker,
) -> None:
    from anthill.contracts.goals import VerificationTurnProposal

    raw = json.dumps([{
        "interface": "eth1", "vrid": 42, "version": 3,
        "v4": {"effectivePriority": 100, "status": "Backup"},
        "v6": {"effectivePriority": 200, "status": "Master"},
    }])
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout": raw}})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p3-vrrp.sqlite")
    plan = VerificationTurnProposal.model_validate({"action": {
        "kind": "EVALUATE",
        "claims": [
            {"role": "DECISIVE", "relevance": "Check VRRP effective priority.", "claim": {
                "predicate": "COMPARE",
                "subject": {"object_type": "VRRP_INSTANCE", "identity": {
                    "device": "CE", "interface": "eth1", "vrid": "42", "family": "ipv4",
                }},
                "scope": {"device": "CE"},
                "args": {"attribute": "effective_priority", "op": op, "value": 100},
            }}
            for op in ("LT", "LE")
        ],
    }})
    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, plans=[plan],
    ).start(StartDiagnosisCommand(
        case_id="case:p3-vrrp", scenario_id="p3-vrrp",
        question="VRRP dual-master on CE, group 42 on eth1.",
        requested_read_devices={"CE"}, protocol_domains=frozenset({"vrrp"}),
    ))
    assert "status: ANSWERED" in (result.rendered_answer or "")
    with store.transaction(write=False) as tx:
        results = [f for f in tx.findings(result.case_id)
                   if f.assertion_truth is not TruthValue.UNKNOWN]
        assert {f.assertion_truth for f in results} == {TruthValue.TRUE, TruthValue.FALSE}
        assert {tuple(f.evidence_refs) for f in results} == {
            (record.evidence_id,) for record in tx.evidence(result.case_id)
        }
        (obs,) = tx.observations(result.case_id)
        assert obs.operation == "READ_VRRP_STATUS"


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
            if role == "diagnosis.verifier":
                identity = payload["exact_targets"][0]
                return validate_scripted_turn(schema, payload, {"action": {
                    "kind": "EVALUATE",
                    "claims": [{
                        "role": "DECISIVE", "relevance": "Check the selected route.",
                        "claim": {
                            "predicate": "EXISTS",
                            "subject": {"object_type": "BGP_ROUTE", "identity": identity},
                            "scope": {"device": identity["device"]},
                        },
                    }],
                }})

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
                evidence_refs = [
                    ref for summary in context.finding_summary
                    for ref in summary.finding.evidence_refs
                ]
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
                "kind": "VERIFY_FORMAL",
                "requested_operation": "READ_BGP_ROUTE",
                "targets": [{"device": device, **selectors}],
                "question": "Is the selected route present?",
                "purpose": "RESOLVE_CAUSAL_LINK",
                "hypothesis_ref": "H1",
                "investigate_question": "U1",
            }})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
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


async def test_malformed_route_prefix_is_rejected_before_verifier_delegation(
    tmp_path, fake_docker, monkeypatch,
) -> None:
    fake_docker.configure(scenario(present=False))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    case_id = "case:prefix-repair"
    verifier_prefixes = []
    hypotheses = [{
        "ref": "H1", "mechanism": "CE may lack the selected route.",
        "rationale": "First verify the affected routing entry.",
    }]

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {})
            if role == "diagnosis.verifier":
                (target,) = payload["exact_targets"]
                verifier_prefixes.append(target["prefix"])
                return validate_scripted_turn(schema, payload, {"action": {
                    "kind": "EVALUATE", "claims": [{
                        "role": "DECISIVE", "relevance": "Check the selected route.",
                        "claim": {
                            "predicate": "EXISTS",
                            "subject": {"object_type": "BGP_ROUTE", "identity": target},
                            "scope": {"device": "CE"},
                        },
                    }],
                }})
            revision = payload["diagnosis_revision"]
            if revision == 2:
                assert payload["feedback"].stop_reason == "GOAL_ANSWERED"
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": hypotheses, "critical_unknowns": [],
                    "action": {"kind": "ABSTAIN", "reason": "Cause unknown."},
                })
            if revision == 1:
                report = payload["feedback"]
                assert report.stop_reason == "ASSIGNMENT_REJECTED"
                assert "INVALID_VERIFICATION_TARGET" in report.unresolved_conditions[0]
                assert "10.10.10.10/24" in report.unresolved_conditions[0]
            return validate_scripted_turn(schema, payload, {
                "hypotheses": hypotheses,
                "critical_unknowns": [{
                    "ref": "U1", "question": "Is the route selected?",
                    "hypothesis_refs": ["H1"], "observation_operation": "READ_BGP_ROUTE",
                }],
                "action": {
                    "kind": "VERIFY_FORMAL",
                    "question": "Is the route selected?",
                    "purpose": "DISCOVER_DEPENDENCY",
                    "hypothesis_ref": "H1",
                    "investigate_question": "U1",
                    "requested_operation": "READ_BGP_ROUTE",
                    "targets": [{
                        "device": "CE", "vrf": "default", "afi_safi": "ipv4",
                        "table": "loc_rib", "prefix": "10.10.10.10/24" if revision == 0 else PREFIX,
                    }],
                },
            })

    outcome = await VerificationCaseApplication(
        environment=environment, model_factory=lambda _: Model(),
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="prefix-repair",
        question="Destination 10.10.10.10 is unreachable from CE.",
    ))

    assert verifier_prefixes == [PREFIX]
    assert sum(event["kind"] == "verification_assignment" for event in outcome.diagnosis_trace) == 1
    assert sum(args[2] == "exec" for args in fake_docker.calls()) == 1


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


@pytest.mark.parametrize(
    ("mode", "expected_status", "reason_code"),
    [
        ("complete", CaseStatus.COMPLETED, None),
        ("multi", CaseStatus.COMPLETED, None),
        ("last-insufficient", CaseStatus.ABSTAINED, "C1_UNRESOLVED_PRECONDITION"),
        ("budget-exhausted", CaseStatus.ABSTAINED, None),
        ("unavailable-action", CaseStatus.ABSTAINED, "CONTINUE_MISSING_DECISION_DEPENDENCY"),
        ("atomic-write-failure", CaseStatus.FAILED, None),
        ("known-necessary", CaseStatus.ABSTAINED, "C1_NECESSARY_UNKNOWN_OPEN"),
        ("stale-revision", CaseStatus.ABSTAINED, "DECISION_CASE_REVISION_MISMATCH"),
        ("invalidated", CaseStatus.ABSTAINED, "DECISION_EVIDENCE_VERSION_MISMATCH"),
        ("unknown-ref", CaseStatus.ABSTAINED, "UNKNOWN_SELECTED_HYPOTHESIS"),
        ("unknown-finding", CaseStatus.ABSTAINED, "C2_INVALID_FINDING"),
        ("bad-anchor", CaseStatus.ABSTAINED, "C3_INVALID_FAULT_ANCHOR"),
        ("necessary", CaseStatus.ABSTAINED, "C1_UNRESOLVED_PRECONDITION"),
        ("alternative", CaseStatus.ABSTAINED, "C5_ALTERNATIVE_COULD_CHANGE_RCA"),
        ("decisive", CaseStatus.ABSTAINED, "C4_DECISIVE_OR_UNGROUNDED_CONTRADICTION"),
        ("excluded", CaseStatus.ABSTAINED, "EXCLUDED_FAULT_TARGET"),
        ("conflict-retry", CaseStatus.COMPLETED, "CASE_REVISION_CONFLICT"),
        ("engineering-failure", CaseStatus.FAILED, None),
    ],
)
async def test_l5_formal_decision_through_case_application(
    tmp_path, monkeypatch, fake_docker, mode, expected_status, reason_code,
) -> None:
    peer = "192.0.2.6"
    selector = {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": peer}
    fake_docker.configure(scenario(present=False) | {
        "exec": {"stdout": json.dumps({peer: {"bgpState": "Active"}})},
    })
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "l5.sqlite")
    case_id = "case:l5"
    concurrent_revisions: list[int] = []
    if mode == "conflict-retry":
        from anthill.case.sqlite_store import DomainTransaction

        original_complete = DomainTransaction.complete
        conflicts: list[int] = []

        def complete_with_conflict_once(self, *args, **kwargs):
            if not conflicts:
                conflicts.append(1)
                raise ContractViolation("CASE_REVISION_CONFLICT: synthetic concurrent write")
            return original_complete(self, *args, **kwargs)

        monkeypatch.setattr(DomainTransaction, "complete", complete_with_conflict_once)
    initial = {
        "ref": "H1",
        "mechanism": "The BGP session remains in Active and cannot exchange routes.",
        "rationale": "Verify the session state before accepting the operational localization.",
    }

    class Model:
        remaining: int | None = None

        def remaining_calls(self) -> int | None:
            return self.remaining

        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            if role == "diagnosis.verifier":
                if mode == "budget-exhausted":
                    self.remaining = 0
                return validate_scripted_turn(schema, payload, {"action": {
                    "kind": "EVALUATE",
                    "claims": [{
                        "role": "DECISIVE", "relevance": "Check the session state.",
                        "addresses_refs": ["U-state"],
                        "claim": {
                            "predicate": "EQUALS",
                            "subject": {"object_type": "BGP_PEER", "identity": selector},
                            "scope": {"device": "CE"},
                            "args": {"attribute": "session_state", "expected": expected},
                        },
                    } for expected in (("Established", "Active") if mode == "decisive"
                                       else ("Established",))],
                }})
            context = ContextPack.model_validate({
                key: value for key, value in payload["context_pack"].items()
                if key != "epistemic_state"
            })
            revision = payload["diagnosis_revision"]
            with store.transaction(write=False) as tx:
                assert tx.get(case_id).status is CaseStatus.RUNNING
            if revision == 0:
                if mode == "engineering-failure":
                    raise RuntimeError("synthetic engineering error")
                if mode in {"complete", "last-insufficient"}:
                    self.remaining = 1
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": ([] if mode == "unavailable-action" else [
                        initial | ({"unknowns": ["U-secondary"]} if mode == "known-necessary" else {})
                    ]), "critical_unknowns": ([] if mode == "unavailable-action" else [{
                        "ref": "U-state", "hypothesis_refs": ["H1"],
                        "question": "Is the BGP session Established?",
                    }]),
                    "action": {
                        "kind": "VERIFY_OPEN",
                        "targets": [selector],
                        "question": "Is the BGP session Established?",
                        "purpose": "DISCOVER_DEPENDENCY",
                    } if mode == "unavailable-action" else {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": "READ_BGP_PEER",
                        "targets": [selector],
                        "question": "Is the BGP session Established?",
                        "purpose": "RESOLVE_CAUSAL_LINK",
                        "hypothesis_ref": "H1", "investigate_question": "U-state",
                    },
                })
            if mode == "unavailable-action" or (
                revision > 1 and mode != "conflict-retry"
            ):
                assert payload["admission_feedback"] is not None
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [initial], "critical_unknowns": [],
                    "action": {
                        "kind": "ABSTAIN",
                        "reason": "Formal admission rejected the previous proposal.",
                    },
                })

            if mode in {"complete", "last-insufficient"}:
                assert payload["final_turn"]
                assert payload["required_stop"] == "LLM_LAST_CALL"
                self.remaining = 0
            assert context.finding_summary, payload["feedback"]
            finding = next(row.finding for row in context.finding_summary
                           if row.claim.args.get("expected") == "Established")
            assert finding.assertion_truth is TruthValue.FALSE
            evidence_ref = finding.evidence_refs[0]
            source = next(
                row for row in context.evidence_summary if row.evidence_id == evidence_ref
            )
            basis = {"finding_refs": [finding.finding_id], "rationale": "The session is Active."}
            proposal = {
                "kind": "CONCLUDE", "selected_hypotheses": ["H1"],
                "explained_symptoms": [
                    row.symptom_id for row in context.diagnosis_goal.symptoms
                ],
                "causal_adequacy": basis,
                "anchors": [{
                    "finding_refs": [finding.finding_id],
                    "hypothesis_ref": "H1", "kind": "NON_CONFIGURATION", "device": "CE",
                    "subject_key": source.subject_key, "evidence_ref": evidence_ref,
                    "contribution": "This session cannot carry BGP UPDATEs in Active state.",
                }],
            }
            hypothesis = {
                **initial,
                "supports": [{"meaning": "The session is Active.", "basis_ids": [finding.finding_id]}],
                "fault_targets": ["CE"],
            }
            if mode == "known-necessary":
                # Clear the current update while preserving the prior required question.
                hypothesis["unknowns"] = []
            turn = {"hypotheses": [hypothesis], "critical_unknowns": [], "action": proposal}
            if mode in {"complete", "known-necessary"}:
                turn["critical_unknowns"] = [{
                    "ref": "U-secondary", "hypothesis_refs": ["H1"],
                    "question": "How many times did the session attempt recovery?",
                }]
                turn["question_dispositions"] = [
                    {
                        "question_ref": "U-state",
                        "outcome": "ANSWERED",
                        "answer": "Session is Active.",
                        "reason": "Verified from formal session finding.",
                        "basis_refs": [finding.finding_id],
                    },
                    {
                        "question_ref": "U-secondary",
                        "outcome": "DROPPED",
                        "reason": "Secondary recovery count does not change the localization.",
                    },
                ]
            elif mode == "multi":
                turn["hypotheses"].append({**hypothesis, "ref": "H2"})
                proposal["selected_hypotheses"].append("H2")
                proposal["anchors"].append({**proposal["anchors"][0], "hypothesis_ref": "H2"})
            elif mode == "atomic-write-failure":
                import sqlite3
                from contextlib import closing

                with closing(sqlite3.connect(store.path)) as db:
                    db.execute("""
                        CREATE TRIGGER simulate_audit_failure BEFORE INSERT ON diagnosis_events
                        WHEN json_extract(NEW.payload, '$.payload.host_admission') IS NOT NULL
                        BEGIN
                            SELECT RAISE(ABORT, 'synthetic audit write failure');
                        END
                    """)
            elif mode == "stale-revision":
                turn["hypotheses"] = [initial]
                with store.transaction() as tx:
                    current = tx.get(case_id)
                    tx.replace(current.advance(CaseStatus.RUNNING), current.revision)
                    concurrent_revisions.append(current.revision + 1)
            elif mode == "invalidated":
                with store.transaction() as tx:
                    tx.mark_evidence_invalid(case_id, evidence_ref, "Synthetic invalidation")
            elif mode == "unknown-ref":
                proposal["selected_hypotheses"] = ["missing"]
            elif mode == "unknown-finding":
                proposal["anchors"][0]["finding_refs"] = ["missing"]
            elif mode == "bad-anchor":
                proposal["anchors"][0]["evidence_ref"] = "missing"
            elif mode in {"necessary", "last-insufficient"}:
                hypothesis["unknowns"] = ["Necessary peer exchange evidence"]
            elif mode == "alternative":
                turn["hypotheses"].append({
                    "ref": "H2", "mechanism": "A different peer is at fault.",
                    "rationale": "Current measurements leave another possible fault.",
                })
                proposal["alternatives"] = [{
                    **basis, "hypothesis_ref": "H2", "disposition": "CHANGES_RCA",
                }]
            elif mode == "decisive":
                prior = next(row.finding.finding_id for row in context.finding_summary
                             if row.claim.args.get("expected") == "Active")
                hypothesis["conflicts"] = [{"meaning": "The Active-state finding conflicts with the hypothesis.",
                                             "basis_ids": [prior]}]
                proposal["contradictions"] = [{
                    **basis, "finding_ref": prior, "disposition": "DECISIVE",
                }]
            return validate_scripted_turn(schema, payload, turn)

    outcome = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
        discovery_reads=0,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="l5-fixture", question=f"BGP peer {peer} on CE is down.",
        excluded_fault_targets={"CE"} if mode == "excluded" else set(),
        protocol_domains=frozenset({"bgp"}),
    ))
    assert outcome.status is expected_status
    if mode == "stale-revision":
        assert len(concurrent_revisions) == 1
        with store.transaction(write=False) as tx:
            committed = tx.get(case_id)
            assert committed.revision > concurrent_revisions[0]
            assert committed.status is CaseStatus.ABSTAINED
            assert committed.diagnosis_result is None
    recovered = recover_diagnosis_trace(SQLiteDomainStore(store.path), case_id)
    assert recovered["checkpoint_status"] == "COMPLETE"
    assert recovered["rendered_answer"] == outcome.rendered_answer
    assert sum(argv[2] == "exec" for argv in fake_docker.calls()) == (
        0 if mode in {"engineering-failure", "unavailable-action"} else 1
    )
    if reason_code:
        reasons = [event["payload"]["reason"] for event in outcome.diagnosis_trace
                   if event["kind"] == "diagnosis_turn_rejected"]
        assert any(reason.startswith(reason_code) for reason in reasons), reasons
    if expected_status is CaseStatus.COMPLETED:
        result = outcome.diagnosis_result
        assert result is not None
        assert recovered["diagnosis_result"] == result.model_dump(mode="json")
        if mode == "multi":
            assert result.proposal.selected_hypotheses == ("H1", "H2")
        assert recovered["result_applicability"] == "HISTORICAL_NETWORK_STATE_UNCHECKED"
        evidence_id = next(iter(result.evidence_versions))
        with store.transaction() as tx:
            committed = tx.get(case_id)
            with pytest.raises(ContractViolation, match="ILLEGAL_CASE_TRANSITION"):
                tx.replace(committed.advance(CaseStatus.ABSTAINED), committed.revision)
            tx.mark_evidence_invalid(case_id, evidence_id, "Later observation")
        stale = recover_diagnosis_trace(store, case_id)
        assert stale["diagnosis_result"] == recovered["diagnosis_result"]
        assert stale["result_applicability"] == "INVALIDATED"
    else:
        assert recovered["diagnosis_result"] is None
    if mode == "budget-exhausted":
        assert outcome.diagnosis_trace[-1]["payload"]["stop_code"] == "LLM_CALL_BUDGET_EXHAUSTED"
    if mode == "atomic-write-failure":
        assert "synthetic audit write failure" in outcome.rendered_answer
        assert not any(
            event["payload"].get("host_admission") for event in outcome.diagnosis_trace
        )


@pytest.mark.parametrize("mode", ["reuse", "invalidated", "verify-exhausted"])
async def test_p0a_diagnosis_reads_config_before_hypothesis(
    tmp_path, monkeypatch, fake_docker, mode,
) -> None:
    from fixtures.config_evidence import SAMPLE_BGP_RAW

    from anthill.case.application import DEFAULT_QUOTAS
    from anthill.contracts.goals import VerificationReport
    from anthill.evidence.ledger import InvalidationKind

    case_id = "case:p0a"
    raw = SAMPLE_BGP_RAW.decode().split("\n", 1)[1]
    warning = (
        "% Can't open configuration file /etc/frr/vtysh.conf due to 'No such file or directory'."
    )
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout": raw, "stderr": warning}})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p0a.sqlite")
    target = {"device": "CE", "vrf": "default", "afi_safi": "ipv4",
              "policy_name": "FROM-ISP", "stage": "bgp_import"}
    read = {
        "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
        "purpose": "Inspect the import binding and exact prefix filter for the reported route.",
    }
    ledger = InMemoryEvidenceLedger()
    monkeypatch.setattr("anthill.case.application.InMemoryEvidenceLedger", lambda: ledger)
    source: str | None = None
    cited: str | None = None
    roles: list[str] = []

    class Model:
        async def propose[T: BaseModel](
            self, role: str, _instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal source, cited
            assert isinstance(payload, dict)
            if mode == "invalidated" and role == "diagnosis.verifier" and role not in roles:
                for row in ledger.active_for_case(case_id):
                    ledger.mark_invalid(row.evidence_id, "configuration changed",
                                        kind=InvalidationKind.SUPERSEDED)
            roles.append(role)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            if role == "diagnosis.verifier":
                return validate_scripted_turn(schema, payload, {"action": {
                    "kind": "EVALUATE",
                    "claims": [{
                        "role": "DECISIVE",
                        "relevance": "Test the configured policy action for the reported prefix.",
                        "addresses_refs": ["U1"],
                        "claim": {
                            "predicate": "POLICY_EVALUATES_TO",
                            "subject": {"object_type": "ROUTING_POLICY", "identity": target},
                            "scope": {"device": "CE"},
                            "args": {
                                "policy_name": "FROM-ISP", "input_prefix": PREFIX,
                                "expected_action": "DENY",
                            },
                        },
                    }],
                }})

            rev = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            turn = {"hypotheses": [], "critical_unknowns": []}
            if rev == 0:
                assert not context.epistemic_state.hypotheses
                assert not context.read_feedback
                assert not payload["final_turn"]
                return validate_scripted_turn(schema, payload, turn | {
                    "action": {"kind": "READ_NETWORK", "request": read},
                })
            if rev == 1:
                feedback = context.read_feedback
                assert feedback is not None
                assert feedback.request.operation == "READ_DEVICE_CONFIG"
                assert feedback.request.args == {"section": "bgp"}
                assert feedback.request.task_ref is None
                assert feedback.physical_reads == feedback.adapter_calls == 1
                assert feedback.status == "SUCCEEDED" and feedback.evidence_status == "ACQUIRED"
                assert feedback.coverage is not None
                assert feedback.coverage.completeness == "COMPLETE"
                assert not context.epistemic_state.hypotheses
                assert not context.finding_summary
                source = feedback.observation_id
                with store.transaction(write=False) as tx:
                    (observation,) = tx.observations(case_id)
                    assert observation.observation_id == source
                    assert observation.initiator == "diagnosis.general"
                    case = tx.get(case_id)
                    assert observation.raw_archive_status == "AVAILABLE"
                    assert observation.normalization_status == "READY"
                    assert len(observation.raw_output_refs) == 2
                    for ref, expected in zip(observation.raw_output_refs,
                                             (raw.encode(), warning.encode()), strict=True):
                        assert ref.capture_complete is True
                        window = store.read_raw_output(
                            case, source, ref.stream, byte_range=(0, ref.captured_bytes),
                        )
                        assert window.data == expected and window.ref == ref
                (summary,) = context.observation_summary
                assert summary.observation_id == source
                assert summary.raw_archive_status == "AVAILABLE"
                with store.transaction(write=False) as tx:
                    assert {e.evidence_id for e in tx.evidence(case_id)} == set(
                        feedback.evidence_refs
                    )
                    _, budget = tx.budget(case_id, "VERIFICATION")
                    assert budget.used[BudgetResource.NETWORK_READ] == 1
                    assert budget.used[BudgetResource.LLM_CALL] == 2
                slices = [
                    item for item in context.evidence_summary if item.observation_id == source
                ]
                (sequence,) = [
                    row for row in slices if row.fact.get("kind") == "route_map_sequence"
                    and row.fact.get("route_map") == "FROM-ISP" and row.fact.get("sequence") == 5
                ]
                assert sequence.fact["action"] == "DENY"
                assert sequence.fact["match_name"]
                assert any(item.fact.get("kind") == "peer_policy_binding"
                           and item.fact.get("direction") == "in" for item in slices)
                assert any(item.fact.get("kind") == "prefix_list"
                           and item.fact.get("entries") for item in slices)
                cited = sequence.evidence_id
                if mode == "verify-exhausted":
                    assert context.remaining_budget[BudgetResource.VERIFY_STEP] == 0
                    return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "ABSTAIN", "reason": "Verification unavailable."}})
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [{
                        "ref": "H1", "mechanism": "The import policy could filter the prefix.",
                        "rationale": "Sequence 5 and its prefix list warrant a policy check.",
                    }],
                    "critical_unknowns": [{
                        "ref": "U1", "question": "Does the import policy deny the exact test prefix?",
                        "hypothesis_refs": ["H1"], "observation_operation": "READ_DEVICE_CONFIG",
                    }],
                    "action": {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": "READ_DEVICE_CONFIG",
                        "targets": [target | {"prefix": PREFIX}],
                        "question": "Does the import policy deny the exact test prefix?",
                        "purpose": "RESOLVE_CAUSAL_LINK",
                        "hypothesis_ref": "H1", "investigate_question": "U1",
                    },
                })
            assert rev == 2
            report = payload["feedback"]
            assert isinstance(report, VerificationReport), payload["admission_feedback"]
            assert report.stop_reason == "GOAL_ANSWERED"
            (hypothesis,) = context.epistemic_state.hypotheses
            assert not hypothesis.evidence_refs
            assert context.epistemic_state.critical_unknowns[0].status == "RESOLVED"
            (summary,) = context.finding_summary
            assert summary.finding.finding_id in report.finding_refs
            assert summary.finding.assertion_truth is TruthValue.TRUE
            return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "ABSTAIN", "reason": "Runtime causality is unresolved."}})

    quotas = dict(DEFAULT_QUOTAS)
    if mode == "reuse":
        quotas[BudgetResource.NETWORK_READ] = 1
    if mode == "verify-exhausted":
        quotas[BudgetResource.VERIFY_STEP] = 0
    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, model_factory=lambda _: Model(),
        discovery_reads=0, quotas=quotas,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p0a",
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert roles.count("diagnosis.scoping") == 1
    assert roles.count("diagnosis.general") == (2 if mode == "verify-exhausted" else 3)
    reads = [call for call in fake_docker.calls() if "vtysh" in call]
    assert len(reads) == (2 if mode == "invalidated" else 1)
    assert reads[0][-1] == "show running-config bgp"
    with store.transaction(write=False) as tx:
        final_case = tx.get(case_id)
        observation, *supplementary = tx.observations(case_id)
        evidence = {row.evidence_id: row for row in tx.evidence(case_id)}
        findings = tx.findings(case_id)
    assert observation.observation_id == source
    if mode == "verify-exhausted":
        assert not findings and "diagnosis.verifier" not in roles
        return
    (finding,) = [row for row in findings if row.assertion_truth is TruthValue.TRUE]
    assert finding.checker_identity == "frr.route-map-prefix-exact.v1"
    assert finding.evidence_refs
    witness = supplementary[0].observation_id if mode == "invalidated" else source
    assert all(evidence[ref].observation_id == witness for ref in finding.evidence_refs)
    (report_event,) = [e for e in result.diagnosis_trace if e["kind"] == "verification_report"]
    report = VerificationReport.model_validate(report_event["payload"])
    assert report.observation_refs == tuple(row.observation_id for row in supplementary)
    assert finding.finding_id in report.current_finding_refs
    if mode == "reuse":
        assert report.finding_refs == (finding.finding_id,)
    else:
        assert any(row.assertion_truth is TruthValue.UNKNOWN for row in findings)
        assert supplementary[0].observation_id != observation.observation_id
        assert supplementary[0].raw_output_refs == observation.raw_output_refs
        assert len(store.raw_outputs(case_id).digests()) == 2
        assert not store.orphan_raw_digests(case_id)
        historical = store.read_raw_output(
            final_case, observation.observation_id, "stdout", byte_range=(0, len(raw.encode())),
        )
        assert historical.data == raw.encode()
        assert cited not in evidence
    assert result.context_pack is not None
    assert result.context_pack.epistemic_state.hypotheses[0].ref == "H1"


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
    ("duplicate", "DIAGNOSIS_READ_ALREADY_OBSERVED"),
    ("question-ack", None),
    ("question-invalid-hypothesis", "EXCLUDED_FAULT_TARGET"),
    ("unknown-question", "INVALID_INVESTIGATION_QUESTION_REF"),
    ("invalidated-resample", None),
    ("commit-failure", None),
    ("admission-commit-failure", None),
    ("no-hypothesis-conclude", "UNKNOWN_SELECTED_HYPOTHESIS"),
    ("unreachable", "CONNECTION_FAILED"),
    ("timeout", "COMMAND_TIMEOUT"),
    ("repeat-failure", "DEVICE_OUTPUT_UNRECOGNISED"),
    ("parser", "DEVICE_OUTPUT_UNRECOGNISED"),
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
    if mode in {"parser", "repeat-failure"}:
        raw["exec"] = {"stdout": "unsupported output"}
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
            assert payload["verification_operations"] == (
                ["READ_DEVICE_CONFIG"] if mode == "denied-operation" else ["READ_BGP_ROUTE"]
            )
            rev = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            turn = {"hypotheses": [], "critical_unknowns": []}
            if rev == 0:
                if mode == "unknown-question":
                    return validate_scripted_turn(schema, payload, turn | {
                        "action": {"kind": "READ_NETWORK", "request": read, "investigate_question": "q-unknown"},
                    })
                investigate_q = None
                if mode in {"duplicate", "question-ack", "question-invalid-hypothesis"}:
                    turn.update(
                        hypotheses=[{"ref": "H1", "mechanism": "The target route is absent.",
                                     "rationale": "The symptom warrants a local RIB check."}],
                        critical_unknowns=[{"ref": "q-route", "question": "Does the RIB contain the route?",
                                            "hypothesis_refs": ["H1"]}],
                    )
                    investigate_q = "q-route"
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
                            "causal_adequacy": {"rationale": "No grounded basis.", "finding_refs": ["f"]},
                            "anchors": [{
                                "hypothesis_ref": "missing", "device": "CE", "subject_key": "s",
                                "evidence_ref": "e", "kind": "NON_CONFIGURATION",
                                "finding_refs": ["f"], "contribution": "Unproven.",
                            }],
                        },
                    })
                if mode == "no-hypothesis-conclude":
                    return validate_scripted_turn(schema, payload, turn | {"action": {
                        "kind": "CONCLUDE", "selected_hypotheses": ["missing"],
                        "explained_symptoms": ["symptom:1"],
                        "causal_adequacy": {
                            "rationale": "No grounded basis.", "finding_refs": ["f"],
                        },
                        "anchors": [{
                            "hypothesis_ref": "missing", "device": "CE", "subject_key": "s",
                            "evidence_ref": "e", "kind": "NON_CONFIGURATION",
                            "finding_refs": ["f"],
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
                if investigate_q is not None:
                    action_payload["investigate_question"] = investigate_q
                return validate_scripted_turn(schema, payload, turn | {"action": action_payload})

            if mode in {"duplicate", "invalidated-resample", "question-invalid-hypothesis"} and rev == 1:
                assert context.read_feedback is not None
                action_payload = {"kind": "READ_NETWORK", "request": read}
                if mode in {"duplicate", "question-invalid-hypothesis"}:
                    investigation = context.question_result
                    assert investigation.link.question_ref == "q-route"
                    assert investigation.observation_refs == (context.read_feedback.observation_id,)
                    assert investigation.evidence_refs == context.read_feedback.evidence_refs
                    assert investigation.requires_disposition
                    action_payload["investigate_question"] = "q-route"
                    turn["question_dispositions"] = [{
                        "outcome": "ANSWERED", "answer": "The target route is present.",
                        "reason": "The completed exact lookup found the selected route.",
                        "basis_refs": list(investigation.evidence_refs),
                    }]
                if mode == "question-invalid-hypothesis":
                    turn["hypotheses"] = [{"ref": "H2", "mechanism": "Excluded device failed.",
                                           "rationale": "Candidate cause.", "fault_targets": ["ISP"]}]
                if mode == "invalidated-resample":
                    assert context.epistemic_state.hypotheses[0].ref == "H1"
                    for ref in context.read_feedback.evidence_refs:
                        ledger.mark_invalid(ref, "source version superseded")
                return validate_scripted_turn(schema, payload, turn | {"action": action_payload})
            if mode == "question-ack":
                if rev == 1:
                    assert context.question_result.requires_disposition
                    return validate_scripted_turn(schema, payload, turn | {
                        "question_dispositions": [],
                        "action": {"kind": "LOAD_SKILL", "request": {
                            "skill_id": "diagnostic.ospf", "purpose": "Review a competing mechanism.",
                        }},
                    })
                pending = payload["decision_input"]["investigation_focus"]["pending_question_results"]
                assert [row["question_ref"] for row in pending] == ["q-route"]
                if rev == 2:
                    return validate_scripted_turn(schema, payload, turn | {
                        "question_dispositions": [],
                        "action": {
                            "kind": "CONCLUDE", "selected_hypotheses": ["missing"],
                            "explained_symptoms": ["symptom:1"],
                            "causal_adequacy": {"rationale": "No grounded basis.", "finding_refs": ["f"]},
                            "anchors": [{
                                "hypothesis_ref": "missing", "device": "CE", "subject_key": "s",
                                "evidence_ref": "e", "kind": "NON_CONFIGURATION",
                                "finding_refs": ["f"], "contribution": "Unproven.",
                            }],
                        },
                    })
                if rev == 3:
                    assert payload["admission_feedback"]["code"] == "QUESTION_RESULT_DISPOSITION_REQUIRED"
                    return validate_scripted_turn(schema, payload, turn | {
                        "action": {"kind": "READ_NETWORK", "request": read},
                        "question_dispositions": [{
                            "question_ref": "q-route", "outcome": "ANSWERED", "answer": "Present.",
                            "reason": "Test missing basis.", "basis_refs": ["ev:future"],
                        }],
                    })
                assert payload["admission_feedback"]["code"] == "INVALID_QUESTION_ANSWER_BASIS"
                return validate_scripted_turn(schema, payload, turn | {
                    "action": {"kind": "ABSTAIN", "reason": "The remaining cause is unknown."},
                    "question_dispositions": [{
                        "question_ref": "q-route", "outcome": "NO_CHANGE",
                        "reason": "Keep the question open until the evidence is sufficient.",
                    }],
                })
            if mode == "invalidated-resample":
                assert context.epistemic_state.hypotheses[0].ref == "H1"
                assert context.read_feedback is not None
                turn["hypotheses"] = [{
                    "ref": "H1", "mechanism": "The entry might have been withdrawn earlier.",
                    "assessment": "RETAINED",
                    "rationale": "The resample shows the entry is present now.",
                }]
            if mode in {"unreachable", "parser", "timeout", "repeat-failure"}:
                assert context.read_feedback is not None
                expected_execution = (
                    "TIMED_OUT" if mode == "timeout"
                    else "SUCCEEDED" if mode in {"parser", "repeat-failure"} else "FAILED"
                )
                assert context.read_feedback.status == expected_execution
                assert context.read_feedback.error_code == reason
                assert not context.read_feedback.evidence_refs and not context.finding_summary
                if mode == "repeat-failure" and rev == 1:
                    return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "READ_NETWORK", "request": read}})
                if mode == "repeat-failure":
                    assert payload["admission_feedback"]["code"] == (
                        "DIAGNOSIS_READ_PREVIOUSLY_UNAVAILABLE"
                    )
            if mode == "question-invalid-hypothesis":
                assert payload["admission_feedback"]["code"] == "EXCLUDED_FAULT_TARGET"
                assert [row.ref for row in context.epistemic_state.hypotheses] == ["H1"]
                assert context.epistemic_state.critical_unknowns[0].disposition == "OPEN"
            if mode in {"duplicate", "question-ack"}:
                existing = payload["admission_feedback"]["existing_evidence"]
                assert existing[0]["observation_id"] == context.read_feedback.observation_id
                assert context.question_result.outcome == "REJECTED"
                assert not context.question_result.observation_refs
                question = context.epistemic_state.critical_unknowns[0]
                assert question.disposition == "OPEN"
                assert question.status == "OPEN"
                assert not question.answer_basis_refs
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
        assert budget.used[BudgetResource.LLM_CALL] == 1
        assert not any(e["kind"] == "diagnosis_turn" for e in result.diagnosis_trace)
        return
    if mode == "commit-failure":
        assert result.status is CaseStatus.FAILED
        assert len(reads) == 1 and len(budget.reservations) == 1
        assert not observations and not evidence and not ledger.active_for_case(case_id)
        assert store.orphan_raw_digests(case_id) == store.raw_outputs(case_id).digests()
        assert store.orphan_raw_digests(case_id)
        assert roles.count("diagnosis.general") == 1
        failed = next(e["payload"] for e in result.diagnosis_trace
                      if e["kind"] == "diagnosis_failed")
        assert failed["read_commit"] == "ROLLED_BACK" and failed["physical_reads"] == 1
        return
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    failures = {"unreachable", "parser", "timeout", "repeat-failure"}
    if mode in {"out-of-focus-excluded", "duplicate", "question-ack", "question-invalid-hypothesis", "invalidated-resample"} | failures:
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
    if mode in {"duplicate", "question-invalid-hypothesis"}:
        recovered = await app.recover_diagnosis(case_id)
        current = recovered["current_epistemic"]["epistemic_state"]
        assert [row["ref"] for row in current["hypotheses"]] == ["H1"]
        assert current["critical_unknowns"][0]["disposition"] == "OPEN"
        assert not current["critical_unknowns"][0]["answer_basis_refs"]
        assert any(event["kind"] == "diagnosis_turn_rejected" for event in recovered["events"])
    if mode == "question-ack":
        events = list(result.diagnosis_trace)
        assert not any(e["kind"] == "diagnosis_question_disposition" for e in events)
        accepted = [e["payload"] for e in events if e["kind"] == "diagnosis_turn"
                    and e["payload"].get("question_dispositions")]
        assert len(accepted) == 1
        assert accepted[0]["question_dispositions"][0]["outcome"] == "NO_CHANGE"
        rejections = [
            (i, e["payload"]["admission_issue"]["code"])
            for i, e in enumerate(events) if e["kind"] == "diagnosis_turn_rejected"
        ]
        assert [code for _, code in rejections] == [
            "QUESTION_RESULT_DISPOSITION_REQUIRED", "INVALID_QUESTION_ANSWER_BASIS",
        ]
        assert rejections[0][0] < rejections[1][0]


@pytest.mark.parametrize("mode", ["unsupported", "parser-crash", "archive-failure", "ephemeral"])
async def test_p0b_raw_config_observation_without_normalized_evidence(
    tmp_path, monkeypatch, fake_docker, mode,
) -> None:
    from dataclasses import replace
    from hashlib import sha256

    from anthill.network.raw_outputs import RawOutputError, RawOutputStore

    stdout = b"\r\n\x1b[31m" + "interface Vlanif120 备注\r\n".encode() + b" ip address \xff\r\n"
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout_hex": stdout.hex()}})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    execution_modes = {"unsupported", "ephemeral"}
    if mode in execution_modes:
        environment = replace(environment, raw_only_operations=frozenset({"READ_DEVICE_CONFIG"}))
    elif mode == "parser-crash":
        def crash(*_args):
            raise RuntimeError("synthetic parser exception")

        monkeypatch.setattr("anthill.network.adapters.containerlab.parse_read", crash)
    else:
        def fail(*_args):
            raise RawOutputError("RAW_OUTPUT_WRITE_FAILED")

        monkeypatch.setattr(RawOutputStore, "put", fail)

    store = SQLiteDomainStore(tmp_path / "p0b.sqlite")
    case_id = "case:p0b"
    normalization = (
        "UNSUPPORTED" if mode in execution_modes
        else "NOT_ATTEMPTED" if mode == "archive-failure" else "FAILED"
    )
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
            assert not context.evidence_summary and not context.finding_summary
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
        assert not tx.findings(case_id) and not tx.evidence(case_id)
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
        if mode == "parser-crash":
            assert observation.normalization_error == "PARSER_FAILED"


async def test_p0c_raw_only_evidence_is_retained_and_shared_with_verifier(
    tmp_path, monkeypatch, fake_docker,
) -> None:
    from dataclasses import replace

    from anthill.case.application import DEFAULT_QUOTAS
    from anthill.contracts.goals import VerificationReport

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
    environment = replace(LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    ), raw_only_operations=frozenset({"READ_DEVICE_CONFIG"}))
    store = SQLiteDomainStore(tmp_path / "p0c.sqlite")
    case_id = "case:p0c"
    obs: list[str] = []
    spans: list[str] = []
    receipt = cursor = None
    verifier_round = 0

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal receipt, cursor, verifier_round
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE", "ISP"]}})
            if role == "diagnosis.verifier":
                assert "Raw text" in instructions
                goal = payload["goal"]
                assert set(goal.span_refs) == set(spans)
                rev = verifier_round
                verifier_round += 1
                feedback = payload.get("evidence_access_feedback")
                if rev == 0:
                    return validate_scripted_turn(schema, payload, {"action": {
                        "kind": "INSPECT_EVIDENCE",
                        "request": {"operation": "retain", "receipt_id": receipt},
                    }})
                if rev == 1:
                    assert feedback["code"] == "EVIDENCE_RECEIPT_NOT_DELIVERED"
                    return validate_scripted_turn(schema, payload, {"action": {
                        "kind": "INSPECT_EVIDENCE",
                        "request": {"operation": "selected", "span_id": spans[0]},
                    }})
                if rev == 2:
                    assert feedback["windows"][0]["observation_id"] == obs[0]
                    assert "10.1.120.2" in feedback["windows"][0]["text"]
                    return validate_scripted_turn(schema, payload, {"action": {
                        "kind": "INSPECT_EVIDENCE",
                        "request": {"operation": "selected", "span_id": spans[1]},
                    }})
                if rev == 3:
                    assert feedback["windows"][0]["observation_id"] == obs[1]
                    return validate_scripted_turn(schema, payload, {"action": {
                        "kind": "INSPECT_EVIDENCE",
                        "request": {
                            "operation": "read", "observation_ids": [obs[1]], "stream": "stdout",
                            "line": 2, "before": 1, "after": 2,
                        },
                    }})
                assert "header for this experiment" in feedback["windows"][0]["text"]
                return validate_scripted_turn(schema, payload, {"action": {
                    "kind": "STOP",
                    "reason": "The shared text does not establish an actual conflict.",
                }})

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
                    feedback = payload["admission_feedback"]
                    assert feedback["code"] == "RAW_OBSERVATION_ALREADY_AVAILABLE"
                    assert feedback["existing_archive"] == {
                        "observation_ids": [ctx.read_feedback.observation_id],
                        "stream": "stdout",
                        "captured_bytes": len(raw.encode()),
                    }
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
                assert all(row["normalization_status"] == "UNSUPPORTED"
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
                return validate_scripted_turn(schema, payload, {
                    "hypotheses": [{
                        "ref": "H1",
                        "mechanism": "The shared configured IP could cause a conflict.",
                        "rationale": "Both archives contain the same interface address.",
                    }],
                    "critical_unknowns": [{
                        "ref": "U1", "question": "Do both addresses share a broadcast domain?",
                        "hypothesis_refs": ["H1"], "observation_operation": "READ_DEVICE_CONFIG",
                    }],
                    "action": {
                        "kind": "VERIFY_FORMAL",
                        "requested_operation": "READ_DEVICE_CONFIG",
                        "targets": [{"device": "CE"}, {"device": "ISP"}],
                        "purpose": "RESOLVE_CAUSAL_LINK",
                        "question": "Can the proposed address conflict be verified?",
                        "hypothesis_ref": "H1", "investigate_question": "U1",
                    },
                })
            report = payload["feedback"]
            assert isinstance(report, VerificationReport), payload.get("admission_feedback")
            assert report.stop_reason == "PLANNER_STOP_SUGGESTED"
            assert not report.observation_refs and not report.finding_refs
            assert not ctx.epistemic_state.hypotheses[0].span_refs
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
        assert not tx.evidence(case_id) and not tx.findings(case_id)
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
    access_proposals = [
        action for e in result.diagnosis_trace
        if e["kind"] == "verification_plan" and isinstance(payload := e["payload"], dict)
        and isinstance(action := payload["action"], dict) and action["kind"] == "INSPECT_EVIDENCE"
    ]
    assert len(access_proposals) == 4
    assert all(set(action) == {"kind", "operation"} for action in access_proposals)
    assert "10.1.120.2" not in json.dumps(result.diagnosis_trace)



async def test_p1a_dynamic_scoping_consumes_shared_spans_and_commits_lldp(
    tmp_path, monkeypatch, fake_docker,
) -> None:
    from dataclasses import replace

    from anthill.case.application import DEFAULT_QUOTAS
    from anthill.contracts.scoping import ScopingTurn

    raw = "! config\ninterface eth1\n port trunk allow-pass vlan 120\n! end\n"
    adjacency = json.dumps({
        "lldp": {"interface": {"eth1": [{
            "chassis": {"name": "isp", "id": {"value": "00:11:22:33:44:55"}},
            "port": {"id": {"value": "eth2"}}, "ttl": 120,
        }, {
            "chassis": {"name": "outside", "id": {"value": "00:11:22:33:44:56"}},
            "port": {"id": {"value": "eth3"}}, "ttl": 120,
        }]}}
    })
    data = scenario(present=False)
    data["inspect"] = {"by_target": {
        f"clab-{LAB}-{device}": {"stdout": inspect_row(device)} for device in ("ce", "isp")
    }}
    data["exec"] = {"by_target": {
        "show running-config bgp": {"stdout": raw},
        "show lldp neighbor json": {"stdout": adjacency},
    }}
    fake_docker.configure(data)
    environment = replace(LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    ), raw_only_operations=frozenset({"READ_DEVICE_CONFIG"}))
    store = SQLiteDomainStore(tmp_path / "p1a.sqlite")
    case_id = "case:p1a"
    config_observation = diagnosis_receipt = diagnosis_span = scoping_span = relation = None
    initial_scope = initial_task = None
    scoping_round = initial_calls = 0
    config_read = {
        "device": "CE", "operation": "READ_DEVICE_CONFIG",
        "args": {"section": "bgp"}, "purpose": "Inspect the reported device configuration.",
    }
    goal = {
        "objective": "Find reported adjacent interfaces and investigate VLAN 120 carriage.",
        "known_objects": [{"object_type": "INTERFACE",
                           "identity": {"device": "CE", "name": "eth1"}}],
        "structural_unknowns": ["Is VLAN 120 forwarding to the neighbor?"],
        "boundary_devices": ["CE"],
    }

    class Model:
        calls = 0

        def remaining_calls(self) -> int:
            return 36 - self.calls

        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal scoping_round, initial_calls
            nonlocal config_observation, diagnosis_receipt, diagnosis_span, scoping_span, relation
            nonlocal initial_scope, initial_task
            self.calls += 1
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping" and schema is not ScopingTurn:
                initial_calls += 1
                assert "scoping_goal" not in payload
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            ctx = ContextPack.model_validate(payload["context_pack"])
            feedback = ctx.evidence_access_feedback
            if role == "diagnosis.scoping":
                assert "directed LLDP report" in instructions
                assert payload["authorized_boundary_devices"] == ["CE"]
                assert not payload["scoping_goal"].get("span_refs")
                assert any(row.observation_id == config_observation for row in ctx.observation_summary)
                assert ctx.investigation_scope == initial_scope
                assert ctx.task_constraints == initial_task
                assert not ctx.finding_summary and not ctx.epistemic_state.hypotheses
                rev = scoping_round
                scoping_round += 1
                if rev == 0:
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "retain", "receipt_id": diagnosis_receipt,
                    }})
                if rev == 1:
                    assert feedback["code"] == "EVIDENCE_RECEIPT_NOT_DELIVERED"
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "selected", "span_id": diagnosis_span,
                    }})
                if rev == 2:
                    assert "port trunk allow-pass vlan 120" in feedback["windows"][0]["text"]
                    assert feedback["windows"][0]["receipt_id"] != diagnosis_receipt
                    assert not any(call[-1] == "show lldp neighbor json"
                                   for call in fake_docker.calls())
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "search", "query": "interface eth1",
                        "observation_ids": [config_observation], "stream": "stdout",
                    }})
                if rev == 3:
                    (window,) = feedback["windows"]
                    start = raw.encode().index(b"interface eth1")
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "retain", "receipt_id": window["receipt_id"],
                        "byte_range": (start, start + len(b"interface eth1")),
                    }})
                if rev == 4:
                    scoping_span = feedback["span"]["span_id"]
                    assert scoping_span != diagnosis_span
                    return validate_scripted_turn(schema, payload, {"read_network": {
                        "device": "CE", "operation": "READ_LLDP_NEIGHBORS",
                        "purpose": "Identify peers reported by the local device.",
                    }})
                if rev == 5:
                    assert ctx.read_feedback.request.task_ref == payload["delegation_id"]
                    assert ctx.read_feedback.physical_reads == 1
                    assert any(item.observation_id == ctx.read_feedback.observation_id
                               and item.raw_archive_status == "AVAILABLE"
                               for item in ctx.observation_summary)
                    (relation,) = [
                        entry.relation for entry in ctx.network_context.relevant_relations
                        if entry.relation.relation_type.value == "NEIGHBOR_REPORTED"
                        and entry.relation.target_object.identity["reported_device"] == "ISP"
                    ]
                    return validate_scripted_turn(schema, payload, {"read_network": {
                        "device": "OUTSIDE", "operation": "READ_LLDP_NEIGHBORS",
                        "purpose": "Try to inspect the reported external neighbor.",
                    }})
                if rev == 6:
                    assert payload["admission_feedback"] == "SCOPING_READ_OUTSIDE_BOUNDARY"
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "get_evidence", "evidence_id": relation.source_refs[0],
                    }})
                assert rev == 7
                assert feedback["active"] and feedback["epoch_match"] == "MATCH"
                assert feedback["normalized_evidence"]["evidence_id"] in relation.source_refs
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "The local LLDP report identifies a neighbor.",
                    "relation_refs": [relation.relation_id],
                    "evidence_refs": list(relation.source_refs),
                    "span_refs": [diagnosis_span, scoping_span],
                    "observation_refs": [ctx.read_feedback.observation_id],
                    "candidates": [{
                        "source_object": {
                            "object_type": "INTERFACE",
                            "identity": {"device": "CE", "name": "eth1"},
                        },
                        "target_object": {
                            "object_type": "VLAN", "identity": {"device": "CE", "vlan_id": "120"},
                        },
                        "relation_type": "VLAN_CARRIAGE",
                        "interpretation": "The local interface may carry VLAN 120.",
                        "conditions": ["Confirm the running forwarding state."],
                        "span_refs": [diagnosis_span, scoping_span],
                    }],
                    "unresolved": goal["structural_unknowns"],
                    "limitations": ["One-sided adjacency does not establish VLAN forwarding."],
                }})

            assert role == "diagnosis.general"
            rev = payload["diagnosis_revision"]
            empty = {"hypotheses": [], "critical_unknowns": []}
            if rev == 0:
                initial_scope, initial_task = ctx.investigation_scope, ctx.task_constraints
                return validate_scripted_turn(schema, payload, empty | {
                    "action": {"kind": "READ_NETWORK", "request": config_read},
                })
            if rev == 1:
                config_observation = ctx.read_feedback.observation_id
                return validate_scripted_turn(schema, payload, empty | {
                    "action": {
                        "kind": "INSPECT_EVIDENCE",
                        "request": {
                            "operation": "read", "observation_ids": [config_observation],
                            "stream": "stdout", "line": 3,
                        },
                    },
                })
            if rev == 2:
                diagnosis_receipt = feedback["windows"][0]["receipt_id"]
                return validate_scripted_turn(schema, payload, empty | {
                    "action": {
                        "kind": "INSPECT_EVIDENCE",
                        "request": {"operation": "retain", "receipt_id": diagnosis_receipt},
                    },
                })
            if rev == 3:
                diagnosis_span = feedback["span"]["span_id"]
                return validate_scripted_turn(schema, payload, empty | {
                    "action": {"kind": "DELEGATE_SCOPING", "goal": goal},
                })
            assert ctx.scoping_result is not None
            assert ctx.scoping_result.outcome == "PARTIAL"
            assert ctx.scoping_result.model_calls == 8
            assert ctx.scoping_result.physical_reads == 1
            assert scoping_span in ctx.scoping_result.span_refs
            assert relation in ctx.scoping_result.relations
            assert {
                group.target_object.identity.get("reported_device")
                for group in ctx.network_context.relation_groups
                if group.relation_type == "NEIGHBOR_REPORTED"
            } == {"ISP", "OUTSIDE"}
            assert ctx.scoping_result.unresolved == tuple(goal["structural_unknowns"])
            (candidate,) = [
                row for group in ctx.network_context.relation_groups
                for row in group.sources if row.candidate is not None
            ]
            assert candidate.span_refs == (diagnosis_span, scoping_span)
            assert ctx.investigation_scope == initial_scope and ctx.task_constraints == initial_task
            assert not ctx.finding_summary
            if rev == 4:
                return validate_scripted_turn(schema, payload, empty | {
                    "action": {
                        "kind": "INSPECT_EVIDENCE",
                        "request": {"operation": "selected", "span_id": scoping_span},
                    },
                })
            if rev == 5:
                assert feedback["windows"][0]["text"] == "interface eth1"
                return validate_scripted_turn(schema, payload, empty | {
                    "action": {"kind": "DELEGATE_SCOPING", "goal": goal},
                })
            if rev == 6:
                assert payload["admission_feedback"]["code"] == "SCOPING_GOAL_ALREADY_INVESTIGATED"
                assert "ISP" not in ctx.investigation_scope.observation_targets
                return validate_scripted_turn(schema, payload, empty | {
                    "action": {
                        "kind": "READ_NETWORK",
                        "request": config_read | {
                            "device": "ISP", "purpose": "Inspect the peer identified by Scoping.",
                            "evidence_refs": list(relation.source_refs),
                        },
                    },
                })
            assert rev == 7
            assert ctx.read_feedback.request.device == "ISP"
            return validate_scripted_turn(schema, payload, empty | {"action": {"kind": "ABSTAIN", "reason": "VLAN forwarding remains unknown."}})

    model = Model()
    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0,
        allow_model_raw_output=True, model_factory=lambda _: model,
        quotas=dict(DEFAULT_QUOTAS) | {
            BudgetResource.NETWORK_READ: 3, BudgetResource.VERIFY_STEP: 0,
        },
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p1a", requested_read_devices=("CE", "ISP"),
        excluded_fault_targets=("CE",),
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert initial_calls == 1 and scoping_round == 8
    calls = [call[-1] for call in fake_docker.calls() if "vtysh" in call]
    assert calls == ["show running-config bgp", "show lldp neighbor json",
                     "show running-config bgp"]
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        rows = tx.observations(case_id)
        (lldp,) = [row for row in rows if row.operation == "READ_LLDP_NEIGHBORS"]
        assert lldp.initiator == "diagnosis.scoping"
        assert lldp.task_ref is not None
        stored_relations = tx.network_view(case_id).relations
        assert relation in stored_relations
        assert all(row.relation_type.value == "NEIGHBOR_REPORTED" for row in stored_relations)
        assert any(row.target_object.identity["reported_device"].upper() == "OUTSIDE"
                   for row in stored_relations)
        assert all(row.observation_id == lldp.observation_id for row in tx.evidence(case_id))
        assert not tx.findings(case_id)
        assert {row.span_id for row in tx.spans(case_id)} == {diagnosis_span, scoping_span}
        _, budget = tx.budget(case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 3
        assert budget.used.get(BudgetResource.VERIFY_STEP, 0) == 0
    events = result.diagnosis_trace
    (scoped,) = [event["payload"] for event in events if event["kind"] == "scoping_result"]
    assert scoped["delegation_id"] == lldp.task_ref
    assert scoped["budget_used"]["NETWORK_READ"] == 1
    assert scoped["budget_used"]["EVIDENCE_ACCESS"] == 4
    assert scoped["budget_used"]["LLM_CALL"] == 8
    assert any(event["kind"] == "scoping_diagnosis_context" for event in events)
    assert "port trunk allow-pass vlan 120" not in json.dumps(events)


@pytest.mark.parametrize("mode", [
    "invalid-hypothesis", "foreign-span", "forbidden-boundary", "bad-parameters",
    "unsupported-operation", "bad-relation", "raw-disabled", "empty-lldp",
    "reserve-diagnosis", "deadline", "rollback", "reuse-normalized",
])
async def test_p1a_scoping_host_admission_and_partial_stops(
    mode, tmp_path, monkeypatch, fake_docker,
) -> None:
    from anthill.case.application import DEFAULT_QUOTAS
    from anthill.case.orchestration import diagnosis
    from anthill.case.sqlite_store import DomainTransaction
    from anthill.contracts.scoping import ScopingTurn

    data = scenario(present=False)
    data["inspect"] = {"by_target": {f"clab-{LAB}-isp": {"stdout": inspect_row("isp")}}}
    lldp_rows = {"eth2": [{
        "chassis": {"name": "ce", "id": {"value": "00:11:22:33:44:55"}},
        "port": {"id": {"value": "eth1"}}, "ttl": 120,
    }]} if mode in {"rollback", "reuse-normalized"} else {}
    data["exec"] = {"stdout": json.dumps({"lldp": {"interface": lldp_rows}})}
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
    elif mode == "deadline":
        monkeypatch.setattr(diagnosis, "SCOPING_SECONDS", 0)
    elif mode == "rollback":
        register = DomainTransaction.register_relations

        def fail(self, case_id, relations, **kwargs):
            result = register(self, case_id, relations, **kwargs)
            if relations:
                raise ContractViolation("injected scoping material transaction failure")
            return result

        monkeypatch.setattr(DomainTransaction, "register_relations", fail)
    calls = child_rounds = 0

    class Model:
        def remaining_calls(self) -> int:
            return (4 if mode == "reserve-diagnosis" else 50) - calls

        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal calls, child_rounds
            calls += 1
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping" and schema is not ScopingTurn:
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            ctx = ContextPack.model_validate(payload["context_pack"])
            if role == "diagnosis.scoping":
                assert "ISP" not in ctx.investigation_scope.observation_targets
                assert payload["authorized_boundary_devices"] == ["ISP"]
                child_rounds += 1
                read = {
                    "device": "ISP", "operation": "READ_LLDP_NEIGHBORS",
                    "purpose": "Check which local adjacencies are reported.",
                }
                if mode == "reuse-normalized":
                    assert payload["remaining_network_reads"] == 0
                    (row,) = ctx.network_context.relevant_relations
                    if child_rounds == 1:
                        return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                            "operation": "get_evidence", "evidence_id": row.relation.source_refs[0],
                        }})
                    assert ctx.evidence_access_feedback["active"]
                    assert ctx.evidence_access_feedback["epoch_match"] == "MATCH"
                    return validate_scripted_turn(schema, payload, {"return_result": {
                        "summary": "Existing LLDP material reports the local adjacency.",
                        "relation_refs": [row.relation.relation_id], "answered": True,
                        "unresolved": [],
                    }})
                if mode == "raw-disabled":
                    assert payload["remaining_network_reads"] == 0
                    assert ctx.evidence_access_options["raw_text_authorized"] is False
                    if child_rounds == 1:
                        return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                            "operation": "search", "observation_ids": ["obs:guessed"],
                            "stream": "stdout", "query": "secret",
                        }})
                    assert ctx.evidence_access_feedback["code"] == "MODEL_RAW_OUTPUT_NOT_AUTHORIZED"
                    assert "windows" not in ctx.evidence_access_feedback
                elif mode == "bad-relation":
                    if child_rounds == 2:
                        assert payload["admission_feedback"].startswith(
                            "SCOPING_RELATION_NOT_CURRENT_IN_CONTEXT: relation_refs contains"
                        )
                        assert "r:guessed" in payload["admission_feedback"]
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
                elif mode in {"empty-lldp", "rollback"}:
                    if child_rounds == 1:
                        return validate_scripted_turn(schema, payload, {"read_network": read})
                    assert ctx.read_feedback.physical_reads == 1
                    assert not ctx.network_context.relevant_relations
                    assert not ctx.finding_summary
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "No trustworthy conclusion about adjacency or isolation.",
                    "unresolved": goal["structural_unknowns"],
                }})
            assert role == "diagnosis.general"
            empty = {"hypotheses": [], "critical_unknowns": []}
            revision = payload["diagnosis_revision"]
            if mode == "reuse-normalized":
                if revision == 0:
                    return validate_scripted_turn(schema, payload, empty | {"action": {"kind": "READ_NETWORK", "request": {
                        "device": "ISP", "operation": "READ_LLDP_NEIGHBORS",
                        "purpose": "Collect the local report of adjacent interfaces.",
                    }}})
                if revision == 1:
                    return validate_scripted_turn(schema, payload, empty | {"action": {"kind": "DELEGATE_SCOPING", "goal": goal}})
                assert revision == 2 and ctx.scoping_result.outcome == "ANSWERED"
                assert ctx.scoping_result.physical_reads == 0 and ctx.scoping_result.relations
                return validate_scripted_turn(schema, payload, empty | {"action": {"kind": "ABSTAIN", "reason": "Cause requires other evidence."}})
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
            return validate_scripted_turn(schema, payload, empty | {"action": {"kind": "ABSTAIN", "reason": "Relevant structure remains unknown."}})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0,
        allow_model_raw_output=mode == "foreign-span", model_factory=lambda _: Model(),
        quotas=dict(DEFAULT_QUOTAS) | {
            BudgetResource.NETWORK_READ: int(mode != "raw-disabled"),
        },
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p1a-bounds", requested_read_devices=("CE", "ISP"),
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is (
        CaseStatus.FAILED if mode == "rollback" else CaseStatus.ABSTAINED
    ), result.rendered_answer
    physical = int(mode in {"empty-lldp", "rollback", "reuse-normalized"})
    assert sum("vtysh" in call for call in fake_docker.calls()) == physical
    assert child_rounds == (
        0 if mode in {*rejections, "deadline"}
        else 1 if mode in {"reserve-diagnosis", "rollback"} else 2
    )
    if mode == "rollback":
        (failure,) = [event["payload"] for event in result.diagnosis_trace
                      if event["kind"] == "diagnosis_failed"]
        assert failure["physical_reads"] == 1 and failure["read_commit"] == "ROLLED_BACK"
        assert not any(event["kind"] == "scoping_result" for event in result.diagnosis_trace)
    with store.transaction(write=False) as tx:
        assert len(tx.observations(case_id)) == int(mode in {"empty-lldp", "reuse-normalized"})
        assert not tx.findings(case_id)
        assert len(tx.network_view(case_id).relations) == int(mode == "reuse-normalized")
        if mode == "rollback":
            assert not tx.evidence(case_id)
            _, budget = tx.budget(case_id, "VERIFICATION")
            assert len(budget.reservations) == 1


async def test_p1a_corrupt_archive_allows_justified_refresh_and_new_data_redelegation(
    tmp_path, monkeypatch, fake_docker,
) -> None:
    from dataclasses import replace

    from anthill.case.application import DEFAULT_QUOTAS
    from anthill.contracts.scoping import ScopingTurn

    old = "interface eth1\n! original sample\n"
    fresh = "interface eth1\n! refreshed sample\n"
    data = scenario(present=False)
    data["inspect"] = {"by_target": {
        f"clab-{LAB}-{device}": {"stdout": inspect_row(device)} for device in ("ce", "isp")
    }}
    data["exec"] = {"stdout": old}
    fake_docker.configure(data)
    environment = replace(LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    ), raw_only_operations=frozenset({"READ_DEVICE_CONFIG"}))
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
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal old_observation
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping" and schema is not ScopingTurn:
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            ctx = ContextPack.model_validate(payload["context_pack"])
            if role == "diagnosis.scoping":
                assert [row.ref for row in ctx.epistemic_state.hypotheses] == ["H1"]
                assert payload["scoping_goal"].get("hypothesis_refs") == ["H1"]
                identity = payload["delegation_id"]
                invocations[identity] = current = invocations.get(identity, 0) + 1
                if len(invocations) == 1 and current == 1:
                    (source,) = ctx.observation_summary
                    assert source.observation_id == old_observation
                    (blob,) = tmp_path.rglob(source.raw_output_refs[0].digest)
                    blob.write_text("damaged".ljust(len(old)), encoding="utf-8")
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "search", "query": "interface",
                        "observation_ids": [old_observation], "stream": "stdout",
                    }})
                if len(invocations) == 1 and current == 2:
                    assert ctx.evidence_access_feedback["code"] == "RAW_OUTPUT_DIGEST_MISMATCH"
                    data["exec"] = {"stdout": fresh}
                    fake_docker.scenario_path.write_text(json.dumps(data), encoding="utf-8")
                    return validate_scripted_turn(schema, payload, {"read_network": read | {
                        "refresh_reason": "The original retained output failed integrity checks.",
                        "hypothesis_refs": ["H1"],
                    }})
                if len(invocations) == 1:
                    assert current == 3
                    assert ctx.read_feedback.observation_id != old_observation
                    assert ctx.read_feedback.physical_reads == 1
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "The current material leaves the relationship open.",
                    "unresolved": goal["structural_unknowns"],
                }})

            assert role == "diagnosis.general"
            turn = {"hypotheses": [], "critical_unknowns": []}
            rev = payload["diagnosis_revision"]
            if rev == 0:
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "READ_NETWORK", "request": read}})
            if rev == 1:
                old_observation = ctx.read_feedback.observation_id
                return validate_scripted_turn(schema, payload, turn | {
                    "hypotheses": [{
                        "ref": "H1",
                        "mechanism": "The reported path may leave by another interface.",
                        "rationale": "The relevant forwarding context has not been established.",
                    }],
                    "action": {"kind": "DELEGATE_SCOPING", "goal": goal},
                })
            if rev == 2:
                assert ctx.scoping_result.physical_reads == 1
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "READ_NETWORK", "request": read | {
                    "device": "ISP", "purpose": "Find new structural material at the peer.",
                }}})
            if rev == 3:
                assert ctx.read_feedback.request.device == "ISP"
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "DELEGATE_SCOPING", "goal": goal}})
            assert rev == 4 and ctx.scoping_result.physical_reads == 0
            return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "ABSTAIN", "reason": "The structural premise remains open."}})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0, allow_model_raw_output=True,
        model_factory=lambda _: Model(),
        quotas=dict(DEFAULT_QUOTAS) | {BudgetResource.NETWORK_READ: 3},
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p1a-refresh", requested_read_devices=("CE", "ISP"),
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert list(invocations.values()) == [3, 1]
    assert sum("vtysh" in call for call in fake_docker.calls()) == 3
    with store.transaction(write=False) as tx:
        assert len(tx.observations(case_id)) == 3 and not tx.findings(case_id)


async def test_p1b_successive_scoping_reuses_and_reevaluates_committed_relations(
    tmp_path, monkeypatch, fake_docker,
) -> None:
    from fixtures.config_evidence import SAMPLE_BGP_RAW

    from anthill.case.application import DEFAULT_QUOTAS
    from anthill.contracts.scoping import ScopingTurn, StructuralRelationGroup
    from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind
    from anthill.network.adapters.containerlab import ContainerlabReadGateway

    raw = SAMPLE_BGP_RAW.decode().split("\n", 1)[1]
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout": raw}})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p1b.sqlite")
    case_id = "case:p1b"
    normalize = ContainerlabReadGateway._normalize
    config_reads = 0

    def first_capture_without_parser(command, capture, *, raw_only):
        nonlocal config_reads
        if command.operation == "READ_DEVICE_CONFIG":
            config_reads += 1
            raw_only = config_reads == 1
        return normalize(command, capture, raw_only=raw_only)

    monkeypatch.setattr(
        ContainerlabReadGateway, "_normalize", staticmethod(first_capture_without_parser),
    )
    common = {"device": "CE", "vrf": "default", "afi_safi": "ipv4"}
    peer = {"object_type": "BGP_PEER", "identity": common | {"peer": "192.0.2.6"}}
    goal = {
        "objective": "Find the policy attached to the peer and its literal references.",
        "known_objects": [peer],
        "structural_unknowns": ["What policy is explicitly attached?"],
        "boundary_devices": ["CE"],
    }
    read = {
        "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
        "purpose": "Inspect the exact peer binding and related named policy configuration.",
    }
    first_span = candidate_ref = wrong_ref = None
    prior_turns = second_turns = 0
    metrics = {}

    def source(ctx, ref):
        return next(
            (group, row) for group in ctx.network_context.relation_groups
            for row in group.sources if row.record_ref == ref
        )

    def candidate(name):
        return {
            "source_object": {
                "object_type": "ROUTING_POLICY",
                "identity": common | {"policy_name": name, "stage": "bgp_import"},
            },
            "target_object": peer,
            "relation_type": "ROUTE_MAP_BOUND_TO_PEER",
            "interpretation": "This policy may occupy the peer's import slot.",
            "conditions": ["Confirm the exact import slot against the effective configuration."],
            "span_refs": [first_span],
        }

    def first_window(ctx: ContextPack) -> dict:
        windows = (ctx.evidence_access_feedback or {})["windows"]
        assert isinstance(windows, list) and windows
        window = windows[0]
        assert isinstance(window, dict)
        return window

    class Model:
        calls = 0

        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal first_span, candidate_ref, wrong_ref, prior_turns, second_turns
            self.calls += 1
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping" and schema is not ScopingTurn:
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            ctx = ContextPack.model_validate(payload["context_pack"])
            feedback = ctx.evidence_access_feedback or {}
            if role == "diagnosis.scoping" and not candidate_ref:
                prior_turns += 1
                if prior_turns == 1:
                    return validate_scripted_turn(schema, payload, {"read_network": read})
                if prior_turns == 2:
                    assert ctx.read_feedback is not None
                    assert ctx.read_feedback.evidence_status.value != "ACQUIRED"
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "search", "query": "route-map FROM-ISP in",
                        "observation_ids": [ctx.read_feedback.observation_id], "stream": "stdout",
                    }})
                if prior_turns == 3:
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "retain", "receipt_id": first_window(ctx)["receipt_id"],
                    }})
                assert prior_turns == 4
                retained = feedback["span"]
                assert isinstance(retained, dict) and isinstance(retained["span_id"], str)
                first_span = retained["span_id"]
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "The retained source suggests a policy attachment.",
                    "unresolved": goal["structural_unknowns"],
                    "candidates": [candidate("FROM-ISP"), candidate("TO-ISP")],
                }})
            if role == "diagnosis.scoping":
                second_turns += 1
                group, row = source(ctx, candidate_ref)
                if second_turns == 1:
                    assert row.disposition == "UNVERIFIED" and row.span_refs == (first_span,)
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "get_relation", "relation_ref": candidate_ref,
                    }})
                if second_turns == 2:
                    found = StructuralRelationGroup.model_validate(feedback["relation_group"])
                    assert found.sources[0].record_ref == candidate_ref
                    assert found.sources[0].span_refs == (first_span,)
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "list_relations", "device": "CE",
                        "relation_type": "ROUTE_MAP_BOUND_TO_PEER",
                    }})
                if second_turns == 3:
                    inventory = feedback["relation_inventory"]
                    assert isinstance(inventory, list)
                    assert any(
                        isinstance(entry, dict) and entry.get("record_ref") == candidate_ref
                        for entry in inventory
                    )
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "selected", "span_id": first_span,
                    }})
                if second_turns == 4:
                    content = first_window(ctx)["text"]
                    assert isinstance(content, str) and "route-map FROM-ISP in" in content
                    return validate_scripted_turn(schema, payload, {"read_network": read | {
                        "refresh_reason": "The earlier output lacks normalized policy facts.",
                    }})
                assert second_turns == 5
                assert row.disposition == "CONFIRMED" and group.root_observation_count == 2
                assert set(row.observation_refs).isdisjoint(
                    item.observation_refs[0] for item in group.sources if item.origin.value
                    == "OBSERVATION_DERIVED"
                )
                assert group.compositions and not group.compositions[0].unmet_premises
                assert source(ctx, wrong_ref)[1].disposition == "CONTRADICTED"
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "A fresh normalized capture confirmed the import binding.",
                    "relation_refs": list(row.authority_refs), "unresolved": [], "answered": True,
                }})

            assert role == "diagnosis.general"
            revision = payload["diagnosis_revision"]
            turn = {"hypotheses": [], "critical_unknowns": []}
            if revision == 0:
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "DELEGATE_SCOPING", "goal": goal}})
            if revision == 1:
                candidates = {
                    group.source_object.identity["policy_name"]: row.record_ref
                    for group in ctx.network_context.relation_groups
                    for row in group.sources if row.candidate is not None
                }
                candidate_ref, wrong_ref = candidates["FROM-ISP"], candidates["TO-ISP"]
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "DELEGATE_SCOPING", "goal": goal | {
                    "objective": "Normalize the retained binding and check its dependencies.",
                }}})
            if revision == 2:
                group, row = source(ctx, candidate_ref)
                assert row.disposition == "CONFIRMED"
                assert source(ctx, wrong_ref)[1].required_premises[0].status == "REFUTED"
                assert not ctx.finding_summary
                metrics["groups"] = len(ctx.network_context.relation_groups)
                metrics["roots"] = len({
                    ref for group in ctx.network_context.relation_groups
                    for item in group.sources for ref in item.observation_refs
                })
                metrics["confirmed"] = sum(
                    item.disposition == "CONFIRMED" for group in ctx.network_context.relation_groups
                    for item in group.sources
                )
                metrics["contradicted"] = sum(
                    item.disposition == "CONTRADICTED"
                    for group in ctx.network_context.relation_groups for item in group.sources
                )
                metrics["unmet"] = sum(
                    len(comp.unmet_premises) for group in ctx.network_context.relation_groups
                    for comp in group.compositions
                ) + sum(
                    premise.status != "SATISFIED"
                    for group in ctx.network_context.relation_groups for item in group.sources
                    for premise in item.required_premises
                )
                authoritative = next(
                    item for item in group.sources if item.record_ref == row.authority_refs[0]
                )
                with store.transaction() as tx:
                    tx.append_invalidation(case_id, EvidenceInvalidation(
                        evidence_id=authoritative.evidence_refs[0], recorded_at=datetime.now(UTC),
                        kind=InvalidationKind.RELIABILITY, reason="Fixture withdraws source",
                    ))
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "INSPECT_EVIDENCE", "request": {
                    "operation": "get_relation", "relation_ref": candidate_ref,
                }}})
            assert revision == 3
            group, row = source(ctx, candidate_ref)
            assert row.disposition == "UNVERIFIED" and not row.authority_refs
            assert source(ctx, wrong_ref)[1].disposition == "UNVERIFIED"
            assert not group.compositions
            assert any(item.applicability == "INVALIDATED" for item in group.sources)
            expanded = StructuralRelationGroup.model_validate(feedback["relation_group"])
            assert expanded.sources[0].disposition == "UNVERIFIED"
            return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "ABSTAIN", "reason": "The binding needs confirmation."}})

    model = Model()
    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0,
        allow_model_raw_output=True, model_factory=lambda _: model,
        quotas=dict(DEFAULT_QUOTAS) | {
            BudgetResource.NETWORK_READ: 2, BudgetResource.VERIFY_STEP: 0,
        },
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p1b", requested_read_devices={"CE"},
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert (prior_turns, second_turns, config_reads, model.calls) == (4, 5, 2, 14)
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        results = tx.scoping_results(case_id)
        assert len(results) == 2 and results[0].findings is not None
        assert len(results[0].findings.candidates) == 2
        assert not tx.findings(case_id)
        assert len(tx.network_view(case_id).relations) == 2
        assert len(tx.spans(case_id)) == 1
        _, budget = tx.budget(case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 2
        assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 6
        assert budget.used[BudgetResource.ARCHIVE_SCAN_BYTES] > 0
        assert budget.used[BudgetResource.MODEL_RAW_BYTES] > 0
        costs = {key.value: value for key, value in budget.used.items()}
        print("P1-B acceptance:", metrics, costs)


async def test_p1b_inventory_attestation_changes_projection_without_granting_reads(
    tmp_path, monkeypatch, fake_docker,
) -> None:
    from anthill.case.inventory import EndpointAlias, attested_inventory
    from anthill.contracts.scoping import ScopingTurn

    data = scenario(present=False)
    data["inspect"] = {"by_target": {
        f"clab-{LAB}-{device}": {"stdout": inspect_row(device)} for device in ("ce", "isp")
    }}
    data["exec"] = {"stdout": json.dumps({"interface": {"eth1": {
        "chassis": {"name": "peer-name"}, "port": {"id": {"value": "eth2"}},
    }}})}
    fake_docker.configure(data)
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p1b-identity.sqlite")
    case_id = "case:p1b:identity"
    read = {
        "device": "CE", "operation": "READ_LLDP_NEIGHBORS",
        "purpose": "Locate the interface named in the local observation.",
    }

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                assert schema is not ScopingTurn
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            ctx = ContextPack.model_validate(payload["context_pack"])
            turn = {"hypotheses": [], "critical_unknowns": []}
            revision = payload["diagnosis_revision"]
            if revision == 0:
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "READ_NETWORK", "request": read}})
            (group,) = ctx.network_context.relation_groups
            assert ctx.task_constraints.readable_devices == ("CE",)
            if revision == 1:
                assert group.target_object.identity["reported_device"] == "PEER-NAME"
                assert ctx.read_feedback is not None and ctx.read_feedback.observation_id
                with store.transaction() as tx:
                    tx.append_inventory(case_id, attested_inventory(
                        lab_name=LAB, devices=("CE", "ISP"), source_ref="inventory:p1b:port-alias",
                        config_epoch=ctx.target_epochs.config_epoch,
                        endpoint_aliases=(EndpointAlias(
                            observation_id=ctx.read_feedback.observation_id, reporter="CE",
                            reported_device="PEER-NAME", reported_interface="eth2",
                            device="ISP", interface="eth2",
                        ),),
                    ))
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "INSPECT_EVIDENCE", "request": {
                    "operation": "get_relation", "relation_ref": group.sources[0].record_ref,
                }}})
            assert group.target_object.identity == {"device": "ISP", "name": "eth2"}
            assert group.sources[0].alias_refs == ("inventory:p1b:port-alias",)
            if revision == 2:
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "READ_NETWORK", "request": read | {"device": "ISP"}}})
            assert payload["admission_feedback"]["code"] == "READ_NOT_AUTHORIZED"
            return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "ABSTAIN", "reason": "The remote read needs authorization."}})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0,
        model_factory=lambda _: Model(),
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p1b-identity", requested_read_devices={"CE"},
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert sum(call[-1] == "show lldp neighbor json" for call in fake_docker.calls()) == 1
    with store.transaction(write=False) as tx:
        (record,) = tx.network_view(case_id).relations
        assert record.target_object.identity["reported_device"] == "PEER-NAME"


async def test_p1c_scoping_extends_topology_and_reevaluates_after_source_withdrawal(
    tmp_path, monkeypatch, fake_docker,
) -> None:
    from anthill.case.inventory import EndpointAlias, attested_inventory
    from anthill.contracts.paths import PathResult
    from anthill.contracts.scoping import ScopingTurn
    from anthill.evidence.ledger import EvidenceInvalidation, InvalidationKind
    from anthill.network.adapters.containerlab import ContainerlabReadGateway

    devices = ("CE", "ISP", "ORIGIN")
    case_id = "case:p1c:topology"
    data = scenario(present=False)
    data["inspect"] = {"by_target": {
        f"clab-{LAB}-{device.lower()}": {"stdout": inspect_row(device.lower())}
        for device in devices
    }}

    def reply(port: str, peer: str, remote_port: str) -> None:
        data["exec"] = {"stdout": json.dumps({"interface": {port: {
            "chassis": {"name": peer}, "port": {"id": {"value": remote_port}},
        }}})}
        fake_docker.configure(data)

    reply("eth1", "isp-label", "eth2")
    record = ContainerlabReadGateway._record
    captured_at = datetime(2026, 11, 27, tzinfo=UTC)

    def same_capture_slice(*args, **kwargs):
        row = record(*args, **kwargs)
        # The fixtures represent two device captures from one sample time.
        return row.model_copy(update={
            "collected_at": captured_at, "collection_ended_at": captured_at,
            "collection_started_at": captured_at,
        })

    monkeypatch.setattr(ContainerlabReadGateway, "_record", staticmethod(same_capture_slice))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p1c-topology.sqlite")
    objects = {
        device: {"object_type": "DEVICE", "identity": {"device": device}} for device in devices
    }
    goal = {
        "objective": "Trace the structural association toward the destination device.",
        "known_objects": [objects["CE"], objects["ORIGIN"]],
        "structural_unknowns": ["Which intermediate devices have supported associations?"],
        "boundary_devices": list(devices),
    }

    def read(device: str) -> dict:
        return {
            "read_network": {"operation": "READ_LLDP_NEIGHBORS", "device": device,
                             "purpose": "Inspect the reported frontier interfaces."},
        }

    def attest(ctx: ContextPack, reporter: str, label: str, device: str, port: str) -> None:
        assert ctx.read_feedback is not None and ctx.read_feedback.observation_id
        with store.transaction() as tx:
            tx.append_inventory(case_id, attested_inventory(
                lab_name=LAB, devices=devices, source_ref=f"inventory:alias:{reporter}",
                config_epoch=ctx.target_epochs.config_epoch,
                endpoint_aliases=(EndpointAlias(
                    observation_id=ctx.read_feedback.observation_id,
                    reporter=reporter, reported_device=label, reported_interface=port,
                    device=device, interface=port,
                ),),
            ))

    local_path = {"inspect_evidence": {"operation": "reconstruct_path"}}
    child_turns = 0

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal child_turns
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping" and schema is not ScopingTurn:
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            ctx = ContextPack.model_validate(payload["context_pack"])
            if role == "diagnosis.scoping":
                child_turns += 1
                feedback = ctx.evidence_access_feedback or {}
                if child_turns == 1:
                    assert payload["scoping_goal"]["path_goal"]["kind"] == "TOPOLOGICAL"
                    return validate_scripted_turn(schema, payload, local_path)
                if child_turns == 2:
                    partial = PathResult.model_validate(feedback["path_result"])
                    assert partial.completeness == "PARTIAL"
                    (hop,) = partial.paths[0].hops
                    assert hop.end and hop.end.identity["device"] == "ISP"
                    assert any(gap.frontier.identity.get("device") == "ISP" for gap in partial.gaps)
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "get_evidence", "evidence_id": hop.evidence_refs[0],
                    }})
                if child_turns == 3:
                    assert feedback["active"] is True
                    assert sum(call[-1] == "show lldp neighbor json"
                               for call in fake_docker.calls()) == 1
                    reply("eth3", "origin-label", "eth4")
                    return validate_scripted_turn(schema, payload, read("ISP"))
                if child_turns == 4:
                    attest(ctx, "ISP", "ORIGIN-LABEL", "ORIGIN", "eth4")
                    return validate_scripted_turn(schema, payload, local_path)
                path = PathResult.model_validate(feedback["path_result"])
                assert path.completeness == "COMPLETE" and path.operational_status == "UNVERIFIED"
                first, second = path.paths[0].hops
                assert first.end and first.end.identity == {"device": "ISP", "name": "eth2"}
                assert second.start.identity == {"device": "ISP", "name": "eth3"}
                assert path.paths[0].root_observation_count == 2
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "Two directed local reports establish the device association chain.",
                    "unresolved": ["Forwarding remains outside this result."],
                }})

            turn = {"hypotheses": [], "critical_unknowns": []}
            revision = payload["diagnosis_revision"]
            if revision == 0:
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "READ_NETWORK", "request": read("CE")["read_network"]}})
            if revision == 1:
                attest(ctx, "CE", "ISP-LABEL", "ISP", "eth2")
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "DELEGATE_SCOPING", "goal": goal}})
            path = ctx.path_result
            assert path is not None
            if revision == 2:
                assert path.completeness == "COMPLETE"
                assert ctx.scoping_result and ctx.scoping_result.outcome == "ANSWERED"
                ref = path.paths[0].hops[-1].evidence_refs[0]
                with store.transaction() as tx:
                    tx.append_invalidation(case_id, EvidenceInvalidation(
                        evidence_id=ref, kind=InvalidationKind.RELIABILITY,
                        reason="Test withdrew the second report", recorded_at=datetime.now(UTC),
                    ))
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "INSPECT_EVIDENCE", "request": local_path["inspect_evidence"]}})
            assert path.completeness == "PARTIAL"
            assert any(gap.reason == "APPLICABILITY_GAP" for gap in path.gaps)
            return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "ABSTAIN", "reason": "The topology needs resampling."}})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0,
        model_factory=lambda _: Model(),
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p1c-topology", requested_read_devices=set(devices),
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert child_turns == 5
    path_accesses = [
        payload for event in result.diagnosis_trace
        if event["kind"] == "evidence_access" and isinstance(payload := event["payload"], dict)
        and payload.get("operation") == "reconstruct_path" and payload.get("status") == "OK"
    ]
    assert [event["structural_completeness"] for event in path_accesses] == [
        "PARTIAL", "COMPLETE", "PARTIAL",
    ]
    assert [event["path_states_examined"] for event in path_accesses] == [2, 3, 2]
    assert [event["completeness"] for entry in result.diagnosis_trace
            if entry["kind"] == "diagnosis_path_context"
            and isinstance(event := entry["payload"], dict)] == ["COMPLETE", "PARTIAL"]
    with store.transaction(write=False) as tx:
        (saved,) = tx.scoping_results(case_id)
        assert saved.path_result and saved.path_result.completeness == "COMPLETE"
        _, budget = tx.budget(case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 2
        assert budget.used[BudgetResource.EVIDENCE_ACCESS] == 4
        assert budget.used.get(BudgetResource.VERIFY_STEP, 0) == 0
        assert budget.used.get(BudgetResource.ARCHIVE_SCAN_BYTES, 0) == 0
        assert not tx.findings(case_id)


@pytest.mark.parametrize("raw_only", [False, True])
async def test_p1c_configuration_dependency_is_scoped_and_never_operational(
    tmp_path, monkeypatch, fake_docker, raw_only,
) -> None:
    from dataclasses import replace

    from fixtures.config_evidence import SAMPLE_BGP_RAW

    from anthill.contracts.paths import PathResult
    from anthill.contracts.scoping import ScopingTurn

    raw = SAMPLE_BGP_RAW.decode().split("\n", 1)[1]
    fake_docker.configure(scenario(present=False) | {"exec": {"stdout": raw}})
    environment = replace(LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    ), raw_only_operations=frozenset({"READ_DEVICE_CONFIG"}) if raw_only else frozenset())
    store = SQLiteDomainStore(tmp_path / "p1c-config.sqlite")
    case_id = "case:p1c:config"
    binding = {"device": "CE", "vrf": "default", "afi_safi": "ipv4"}
    peer = {"object_type": "BGP_PEER", "identity": binding | {"peer": "192.0.2.6"}}
    goal = {
        "objective": "Find the prefix list referenced by the configured import policy.",
        "known_objects": [peer, {"object_type": "PREFIX_LIST", "identity": {
            "device": "CE", "name": "P", "stage": "bgp_import",
        }}],
        "structural_unknowns": ["Which configured policy references the target list?"],
        "boundary_devices": ["CE"],
    }
    child_turns = 0

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal child_turns
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping" and schema is not ScopingTurn:
                return validate_scripted_turn(schema, payload, {"scope_prior": {"observation_targets": ["CE"]}})
            ctx = ContextPack.model_validate(payload["context_pack"])
            feedback = ctx.evidence_access_feedback or {}
            if role == "diagnosis.scoping":
                child_turns += 1
                if child_turns == 1:
                    return validate_scripted_turn(schema, payload, {"read_network": {
                        "device": "CE", "operation": "READ_DEVICE_CONFIG",
                        "args": {"section": "bgp"}, "purpose": "Read the current policy binding.",
                    }})
                if child_turns == 2:
                    if not raw_only:
                        return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                            "operation": "reconstruct_path",
                        }})
                    assert ctx.read_feedback and ctx.read_feedback.observation_id
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "search", "query": "route-map FROM-ISP in",
                        "observation_ids": [ctx.read_feedback.observation_id], "stream": "stdout",
                    }})
                if raw_only and child_turns == 3:
                    windows = feedback["windows"]
                    assert isinstance(windows, list) and isinstance(windows[0], dict)
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "retain", "receipt_id": windows[0]["receipt_id"],
                    }})
                candidates = []
                if raw_only:
                    span = feedback["span"]
                    assert isinstance(span, dict)
                    policy = {
                        "object_type": "ROUTING_POLICY",
                        "identity": binding | {"policy_name": "FROM-ISP", "stage": "bgp_import"},
                    }
                    candidates.append({
                        "source_object": policy, "target_object": peer,
                        "relation_type": "ROUTE_MAP_BOUND_TO_PEER",
                        "interpretation": "The observed text suggests an import binding.",
                        "conditions": ["Confirm policy and prefix-list semantics."],
                        "span_refs": [span["span_id"]],
                    })
                else:
                    path = PathResult.model_validate(feedback["path_result"])
                    assert path.completeness == "COMPLETE"
                    bound, reference = path.paths[0].hops
                    assert bound.direction == "INVERSE_QUERY"
                    assert bound.original_source.identity["stage"] == "bgp_import"
                    assert reference.direction == "LOCAL_COMPOSITION"
                    assert reference.prefix_list == "P" and reference.route_map_sequence
                    assert reference.evidence_refs
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "Preserve the observed dependency and remaining semantic checks.",
                    "unresolved": ["Policy effect is unverified."], "candidates": candidates,
                }})

            turn = {"hypotheses": [], "critical_unknowns": []}
            if payload["diagnosis_revision"] == 0:
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "DELEGATE_SCOPING", "goal": goal}})
            assert ctx.path_result is not None
            assert ctx.path_result.operational_status == "UNVERIFIED"
            if raw_only:
                assert ctx.path_result.completeness == "PARTIAL"
                (hop,) = ctx.path_result.paths[0].hops
                assert hop.span_refs and hop.origin == "AGENT_PROPOSED"
            else:
                assert ctx.path_result.completeness == "COMPLETE"
                assert ctx.path_result.paths[0].root_observation_count == 1
            return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "ABSTAIN", "reason": "The policy effect is still unknown."}})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, discovery_reads=0,
        model_factory=lambda _: Model(), allow_model_raw_output=raw_only,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p1c-config", requested_read_devices={"CE"},
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    with store.transaction(write=False) as tx:
        (saved,) = tx.scoping_results(case_id)
        assert saved.path_result
        assert saved.path_result.completeness == ("PARTIAL" if raw_only else "COMPLETE")
        assert not tx.findings(case_id)
        assert len(tx.network_view(case_id).relations) == (0 if raw_only else 2)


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
    assert payloads[1]["admission_feedback"] == issue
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
