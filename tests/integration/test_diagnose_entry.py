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
from gda_fixtures import validate_scripted_turn
from native_tool_fixture import ScriptedVerificationFixture
from pydantic import BaseModel

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.application import DEFAULT_QUOTAS, VerificationCaseApplication
from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.enums import BudgetResource, CaseStatus, TruthValue
from anthill.contracts.errors import ContractViolation
from anthill.entrypoints.cli import main
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.adapters.containerlab import ContainerlabReadGateway
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteResponse
from anthill.network.environment import LabEnvironment

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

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
    assert "topology (5 nodes, 4 edges)" in answer
    assert (
        any(
            f"REPORTED_CONNECTIVITY [USER_REPORTED] DEVICE(device={left}) — DEVICE(device={right})"
            in answer for left, right in (("CLIENT", "CE"), ("CE", "CLIENT"))
        )
    )
    _assert_only_model_expressible("PHYSICAL_LINK", answer)
    assert "refs: reported-context:0" in answer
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
    r"""READ_BGP_PEER_STATUS 的合法回显；用于成功的邻居摘要读取。"""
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


def test_initialization_without_open_needs_reads_nothing(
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



def test_initialization_does_not_fabricate_an_answerable_need(
    tmp_path, capsys, fake_docker, monkeypatch,
) -> None:
    scenario_data = scenario(present=False)
    scenario_data["exec"] = {"stdout": _peer_summary()}
    fake_docker.configure(scenario_data)
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    code = main(
        diagnose_args(tmp_path, dotenv, question="BGP peer on CE is down.")
        + ["--state-db", str(tmp_path / "initialized.sqlite3")]
    )

    assert code == 0, capsys.readouterr().err
    result = json.loads(capsys.readouterr().out)
    pack = result["context_pack"]
    assert result["status"] == "CREATED"
    assert result["diagnosis_ref"] is None and result["diagnosis_result"] is None
    assert pack["investigation_scope"]["protocol_domains"] == ["bgp"]
    assert pack["budget_stage"] == "INITIALIZATION"
    assert pack["remaining_budget"]["NETWORK_READ"] == 0
    assert not any(need["kind"] == "LOGICAL_RELATION" for need in pack["context_needs"]["open"])
    assert not pack["context_needs"]["resolved"]
    assert "discovery_feedback" not in pack
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert "exec" not in verbs
    with SQLiteDomainStore(tmp_path / "initialized.sqlite3").transaction(write=False) as tx:
        assert tx.evidence(result["case_id"]) == ()
        assert tx.observations(result["case_id"]) == ()
        assert tx.topology(result["case_id"]).edges == {}
        assert tx.get(result["case_id"]).status is CaseStatus.CREATED
        assert all(need.status.value == "PENDING" for need in tx.context(result["case_id"]).open_needs)
        assert tx.budget(result["case_id"], "INITIALIZATION")[1].limits == {
            BudgetResource.NETWORK_READ: 0,
        }
        with pytest.raises(KeyError):
            tx.budget(result["case_id"], "VERIFICATION")


@pytest.mark.parametrize("options", [[], ["--execute"], ["--diagnosis", "--export-graphs"]])
def test_resume_rejects_invalid_mode_before_opening_database(
    tmp_path, capsys, monkeypatch, options,
):
    def unexpected(*args, **kwargs):
        pytest.fail("An invalid recovery mode must fail in argument parsing")

    monkeypatch.setattr("anthill.entrypoints.cli.SQLiteDomainStore", unexpected)
    monkeypatch.setattr("anthill.entrypoints.cli.build_application", unexpected)
    with pytest.raises(SystemExit) as exc:
        main(["resume", "--case-id", "case:entry-test", "--state-db",
              str(tmp_path / "state.db"), *options])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "usage: anthill resume" in error
    for mode in ("--diagnosis", "--project-diagnosis", "--export-graphs"):
        assert mode in error


@pytest.mark.parametrize("force_no_progress", [False, True])
async def test_supervisor_tool_keeps_scope_and_returns_committed_findings(
    tmp_path, fake_docker, route_checker_input, monkeypatch, force_no_progress,
):
    fake_docker.configure(scenario(present=False))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    store = SQLiteDomainStore(tmp_path / "diagnosis.sqlite")
    case_id = "case:supervisor"
    selector = {"vrf": "default", "afi_safi": "ipv4", "table": "loc_rib", "prefix": PREFIX}

    class Model(ScriptedVerificationFixture):
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.scoping":
                return schema.model_validate({"seed_hints": ["ISP"]})
            if role == "diagnosis.verifier":
                return schema.model_validate({"action": {"kind": "EVALUATE", "claims": [{
                    "claim": {"subject": {"object_type": "BGP_ROUTE", "identity": {"device": "CE", **selector}},
                              "predicate": "EXISTS", "scope": {"device": "CE"}},
                    "role": "DECISIVE", "relevance": "Tests the CE selected route.",
                }]}})
            step = payload["diagnosis_revision"]
            if step in {1, 2} and not force_no_progress:
                assert payload["feedback"].stop_reason == ("ASSIGNMENT_REJECTED" if step == 1 else "UNSUPPORTED")
                assert not payload["feedback"].observation_refs
            if step == 3 and not force_no_progress:
                context = ContextPack.model_validate(payload["context_pack"])
                finding = context.finding_summary[0].finding
                assert finding.assertion_truth is TruthValue.FALSE
                assert finding.finding_id in payload["feedback"].finding_refs
                with store.transaction(write=False) as tx:
                    assert finding.finding_id in {row.finding_id for row in tx.findings(case_id)}
            if (step == 3 and not force_no_progress) or payload["final_turn"]:
                return schema.model_validate({"action": {"kind": "ABSTAIN", "reason": "The causal mechanism remains open."}})
            operation = "READ_BGP_PRE_POLICY" if step == 1 or force_no_progress else "READ_BGP_ROUTE"
            return schema.model_validate({"action": {
                "kind": "VERIFY_FORMAL", "requested_operation": operation,
                "goal": {"mode": "premise", "question": "Does the selected route exist?"},
                "targets": [{"device": "ISP" if step == 0 else "CE", **selector}],
            }})

    app = VerificationCaseApplication(
        environment=environment, domain_store=store,
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: Model(),
        quotas={**DEFAULT_QUOTAS, BudgetResource.NETWORK_READ: 0} if force_no_progress else DEFAULT_QUOTAS,
    )
    outcome = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="scenario:supervisor",
        question=f"Destination {PREFIX} is unreachable from CE.", requested_read_devices={"CE"},
    ))
    assert outcome.status is CaseStatus.ABSTAINED, outcome.rendered_answer
    assert len([argv for argv in fake_docker.calls() if argv[2] == "exec"]) == int(not force_no_progress)
    recovered = recover_diagnosis_trace(store, case_id)
    assert recovered["checkpoint_status"] == "COMPLETE"
    assert recovered["events"] == list(outcome.diagnosis_trace)
    if force_no_progress:
        assert outcome.diagnosis_trace[-1]["payload"]["stop_code"] == "NO_PROGRESS"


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
                return validate_scripted_turn(schema, payload, {"seed_hints": ["CE"]})

            assert role == "diagnosis.general"
            revision = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            scope = context.investigation_scope
            assert not scope.protocol_domains
            state = {}
            if revision in {1, 3, 4}:
                evidence_refs = [summary.evidence_id for summary in context.evidence_summary]
                if revision != 4:
                    assert evidence_refs
                dependency = {1: "ISP", 3: "ORIGIN", 4: "CLIENT"}[revision]
                return validate_scripted_turn(schema, payload, {**state, "action": {
                    "kind": "REVISE_SCOPE",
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
        environment=environment, domain_store=store, scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: Model(),
        gate_gda_reads_until_first_handoff=False,
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="scope-pivot",
        question=f"Destination {PREFIX} is unreachable from CE.",
        requested_read_devices={"CE"} if restrict else set(),
    ))
    trace = recover_diagnosis_trace(store, case_id)
    assert result.status is CaseStatus.ABSTAINED
    assert calls.count("diagnosis.scoping") == 0
    observed = {item["device"] for item in trace["observations"]}
    assert observed == ({"CE"} if restrict else {"CE", "ISP"})
    budget = trace["budgets"]["VERIFICATION"]
    assert budget["limits"]["SCOPE_PIVOT"] == 2
    assert budget["used"].get("SCOPE_PIVOT", 0) == (0 if restrict else 2)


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
                return validate_scripted_turn(schema, payload, {"seed_hints": ["CE"]})
            assert role == "diagnosis.general"
            rev = payload["diagnosis_revision"]
            context = ContextPack.model_validate(payload["context_pack"])
            turn = {}
            if rev == 0:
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
                            "explained_symptoms": ["symptom-1"],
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
                        "explained_symptoms": ["symptom-1"],
                        "causal_adequacy": {
                            "rationale": "No grounded basis.", "evidence_refs": ["f"],
                        },
                        "anchors": [{
                            "hypothesis_ref": "missing", "device": "CE", "localization": "Observed device state",
                            "evidence_ref": "e", "kind": "NON_CONFIGURATION",
                            "contribution": "Unproven.",
                        }],
                    }})
                if mode == "deadline":
                    self.deadline_expired = True
                action_payload = {"kind": "READ_NETWORK", "request": read}
                return validate_scripted_turn(schema, payload, turn | {"action": action_payload})

            if mode == "invalidated-resample" and rev == 1:
                assert context.read_feedback is not None
                for ref in context.read_feedback.evidence_refs:
                    ledger.mark_invalid(ref, "source version superseded")
                return schema.model_validate({"action": {"kind": "READ_NETWORK", "request": {
                    **read, "refresh_reason": "The prior capture was invalidated.",
                }}})
            if mode in {"unreachable", "timeout"}:
                assert context.read_feedback is not None
                expected_execution = "TIMED_OUT" if mode == "timeout" else "FAILED"
                assert context.read_feedback.status == expected_execution
                assert context.read_feedback.error_code == reason
                assert not context.read_feedback.evidence_refs and not context.finding_summary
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
        environment=environment, domain_store=store, scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: Model(),
        quotas=quotas, host_policy=policy,

    )
    result = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p0a-guards",
        question=f"Destination {PREFIX} is unreachable from CE.",
        excluded_fault_targets=({device} if mode == "out-of-focus-excluded" else set()),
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
    if mode in {"out-of-focus-excluded", "invalidated-resample"} | failures:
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
                return validate_scripted_turn(schema, payload, {"seed_hints": ["CE"]})
            assert role == "diagnosis.general"
            empty = {}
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
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: Model(),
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


async def test_p0c_raw_only_evidence_is_recalled_and_inspected_by_diagnosis(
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
    ranges: list[tuple[int, int]] = []
    cursor = None

    class Model:
        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal cursor
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping":
                return validate_scripted_turn(schema, payload, {"seed_hints": ["CE", "ISP"]})

            assert role == "diagnosis.general"
            rev = payload["diagnosis_revision"]
            ctx = ContextPack.model_validate(payload["context_pack"])
            turn = {}
            reply = ctx.evidence_access_feedback
            windows = payload.get("evidence_working_set", [])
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
                (window,) = windows
                assert window["match_start"] == raw.encode().index(b"Vlanif120")
                assert window["observation_id"] == obs[0]
                cursor = reply["next_cursor"]
                return inspect(operation="read", observation_ids=[obs[0]], stream="stdout",
                               line=2, after=2)
            if rev == 6:
                ranges.append(tuple(reply["requested_range"]))
                return inspect(operation="search", query="Vlanif120", observation_ids=obs,
                               stream="stdout", cursor=cursor)
            if rev == 7:
                assert any(row["observation_id"] == obs[1] for row in windows)
                return inspect(operation="read", observation_ids=[obs[1]], stream="stdout",
                               line=2, after=2)
            if rev == 8:
                ranges.append(tuple(reply["requested_range"]))
                assert not ctx.finding_summary
                return inspect(operation="read", observation_ids=[obs[0]], stream="stdout", byte_range=ranges[0])
            if rev == 9:
                assert reply["status"] == "ALREADY_IN_CONTEXT"
                return inspect(operation="read", observation_ids=[obs[1]], stream="stdout", byte_range=ranges[1])
            if rev == 10:
                assert reply["status"] == "ALREADY_IN_CONTEXT"
                assert {row["observation_id"] for row in windows} == set(obs)
                assert any("10.1.120.2" in row["text"] for row in windows)
                return inspect(operation="read", observation_ids=[obs[1]], stream="stdout",
                               line=2, before=1, after=2)
            assert rev == 11
            assert any("header for this experiment" in row["text"] for row in windows)
            return validate_scripted_turn(schema, payload, turn | {
                "action": {"kind": "ABSTAIN", "reason": "The actual broadcast domain and conflict remain unknown."},
            })

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store,
        allow_model_raw_output=True, scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: Model(),
        quotas=dict(DEFAULT_QUOTAS) | {BudgetResource.NETWORK_READ: 2},
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p0c",
        question=f"Destination {PREFIX} is unreachable from CE and ISP.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert len([call for call in fake_docker.calls() if "vtysh" in call]) == 2
    reopened = SQLiteDomainStore(store.path)
    with reopened.transaction(write=False) as tx:
        assert not tx.findings(case_id)
        assert len(tx.evidence(case_id)) == 2
        assert all(row.fact["kind"] == "raw_cli" for row in tx.evidence(case_id))
        assert not tx.spans(case_id)
        observations = tx.observations(case_id)
        assert {row.observation_id for row in observations} == set(obs)
        assert len({row.raw_output_refs[0].digest for row in observations}) == 1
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

    if mode == "deadline":
        from anthill.case.orchestration.scoping_runner import _ScopingPass

        seconds = _ScopingPass.seconds

        def expired_child(child):
            return seconds(child) if child.initial else 0

        monkeypatch.setattr(_ScopingPass, "seconds", expired_child)

    data = scenario(present=False)
    data["exec"] = {"stdout": '{"lldp":{"interface":{}}}'}
    fake_docker.configure(data)
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    )
    store = SQLiteDomainStore(tmp_path / "p1a-bounds.sqlite")
    case_id = f"case:p1a:{mode}"
    goal = {
        "objective": "Investigate a possible neighboring switch.",
        "known_objects": [{"object_type": "DEVICE", "identity": {"device": "CE"}}],
        "structural_unknowns": ["Is there a relevant directly reported adjacency?"],
        "boundary_devices": ["CE"],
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
            from json import dumps, loads
            payload = loads(messages[-1]["content"])
            self.last_scoping_result = next((loads(row["content"])
                for row in reversed(messages[:-1]) if row.get("role") == "tool"), {})
            self.tool_feedback = next((loads(row["content"]).get("evidence_access_feedback")
                for row in reversed(messages[:-1]) if row.get("role") == "tool"
                and loads(row["content"]).get("evidence_access_feedback") is not None), None)
            if role == "diagnosis.general":
                from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal
                proposal = await self.propose(role, instructions, payload, DiagnosisProposal)
                data = proposal.action.model_dump(mode="json", exclude_none=True)
                name = data.pop("kind").lower()
                if name in {"read_network", "load_skill"}:
                    data = data["request"]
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
            return 50 - calls

        async def propose[T: BaseModel](
            self, role: str, instructions: str, payload: object, schema: type[T],
        ) -> T:
            nonlocal calls, child_rounds
            calls += 1
            assert isinstance(payload, dict)
            if role == "diagnosis.scoping" and schema is not dict:
                return validate_scripted_turn(schema, payload, {"seed_hints": ["CE"]})
            if role == "diagnosis.scoping":
                ctx = payload["context_pack"]
                assert "budget_stage" not in ctx
                assert ctx["authorized_investigation"]["footprint"] == ["CE"]
                assert list(ctx["authorized_investigation"]["network_read_operations_by_device"]) == ["CE"]
                child_rounds += 1
                assert "CE" in ctx["authorized_investigation"]["network_read_operations_by_device"]
                if mode == "advice-only":
                    return validate_scripted_turn(schema, payload, {"return_result": {
                        "summary": "The link is reported and still needs corroboration.",
                        "unresolved": goal["structural_unknowns"],
                    }})
                read = {
                    "device": "CE", "operation": "READ_LLDP_NEIGHBORS",
                    "purpose": "Check which local adjacencies are reported.",
                }
                if mode == "raw-disabled":
                    assert payload["remaining_resources"]["NETWORK_READ"] == 0
                    if child_rounds == 1:
                        return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                            "operation": "search", "observation_ids": ["obs:guessed"],
                            "stream": "stdout", "query": "secret",
                        }})
                    assert self.tool_feedback["code"] == "MODEL_RAW_OUTPUT_NOT_AUTHORIZED"
                    assert "windows" not in self.tool_feedback
                elif mode == "bad-relation":
                    if child_rounds == 2:
                        issue = self.last_scoping_result
                        assert issue["code"] == "INVALID_TOOL_ARGUMENTS"
                        assert "Remove undeclared fields" in json.dumps(issue)
                    return validate_scripted_turn(schema, payload, {"return_result": {
                        "summary": "An uncommitted link.",
                        "relation_refs": ["r:guessed"], "unresolved": [],
                    }})
                elif mode == "reserve-diagnosis":
                    assert payload["remaining_resources"]["LLM_CALL"] == 1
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
                    assert self.last_scoping_result["status"] == "executed"
                    assert not ctx.get("topology", {}).get("edges")
                    assert "finding_summary" not in ctx
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "No trustworthy conclusion about adjacency or isolation.",
                    "unresolved": goal["structural_unknowns"],
                }})
            assert role == "diagnosis.general"
            from anthill.contracts.scoping import ScopingResult

            handoff = payload["context_pack"].get("scoping_result")
            scoping_result = ScopingResult.model_validate(handoff) if handoff else None
            empty = {}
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
                assert scoping_result.goal.mode == "INITIAL_SCOPE"
                assert payload["admission_feedback"]["code"] == rejections[mode]
            else:
                assert scoping_result is not None
                stop = {
                    "reserve-diagnosis": "SCOPING_MODEL_BUDGET",
                    "deadline": "SCOPING_DEADLINE",
                    "bad-relation": "SCOPING_NO_PROGRESS",
                }.get(mode)
                if stop:
                    assert scoping_result.stop_reason == stop
                assert scoping_result.outcome != "ANSWERED"
                assert scoping_result.unresolved == tuple(goal["structural_unknowns"])
                assert not scoping_result.topology_refs
                if mode == "advice-only":
                    assert scoping_result.summary.startswith("The link is reported")
            return validate_scripted_turn(schema, payload, empty | {"action": {"kind": "ABSTAIN", "reason": "Relevant structure remains unknown."}})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store,
        allow_model_raw_output=mode == "foreign-span", scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: Model(),
        quotas=dict(DEFAULT_QUOTAS) | {
            BudgetResource.LLM_CALL: 3 if mode == "reserve-diagnosis" else 36,
            BudgetResource.NETWORK_READ: int(mode != "raw-disabled"),
        },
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
        assert not tx.topology(case_id).edges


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
            from json import dumps, loads
            payload = loads(messages[-1]["content"])
            self.last_scoping_result = next((loads(row["content"])
                for row in reversed(messages[:-1]) if row.get("role") == "tool"), {})
            self.tool_feedback = next((loads(row["content"]).get("evidence_access_feedback")
                for row in reversed(messages[:-1]) if row.get("role") == "tool"
                and loads(row["content"]).get("evidence_access_feedback") is not None), None)
            if role == "diagnosis.general":
                from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal
                proposal = await self.propose(role, instructions, payload, DiagnosisProposal)
                data = proposal.action.model_dump(mode="json", exclude_none=True)
                name = data.pop("kind").lower()
                if name in {"read_network", "load_skill"}:
                    data = data["request"]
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
                return validate_scripted_turn(schema, payload, {"seed_hints": ["CE"]})
            if role == "diagnosis.scoping":
                ctx = payload["context_pack"]
                assert "budget_stage" not in ctx
                assert "epistemic_state" not in ctx
                assert "hypothesis_refs" not in payload["scoping_goal"]
                from anthill.diagnosis.agents.structured import model_delivery
                identity = model_delivery.get().invocation.rsplit(":", 1)[0]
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
                    }})
                if len(invocations) == 1:
                    assert current == 3
                    assert self.last_scoping_result["observation_id"] != old_observation
                    assert self.last_scoping_result["status"] == "executed"
                return validate_scripted_turn(schema, payload, {"return_result": {
                    "summary": "The current material leaves the relationship open.",
                    "unresolved": goal["structural_unknowns"],
                }})

            assert role == "diagnosis.general"
            ctx = payload["context_pack"]
            turn = {}
            rev = payload["diagnosis_revision"]
            if rev == 0:
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "READ_NETWORK", "request": read}})
            if rev == 1:
                old_observation = ctx["read_feedback"]["observation_id"]
                return validate_scripted_turn(schema, payload, turn | {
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
        environment=environment, domain_store=store, allow_model_raw_output=True,
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _: Model(),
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


@pytest.mark.parametrize("tool", ["read_network", "read_cli"])
async def test_gda_cannot_combine_first_hypothesis_with_a_physical_read(tmp_path, monkeypatch, tool):
    from test_runtime_p01 import READ_ROUTE, SCOPING, completion, events, run_case, tools_reply

    turns = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        turns.append(json.loads(wire["messages"][-1]["content"]))
        if len(turns) == 1:
            read = READ_ROUTE if tool == "read_network" else {"request": {
                "device": "CE", "command": "show ip route", "purpose": "Inspect current routes.",
            }}
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "An interface fault can explain packet loss.",
                "rationale": "Check the local path.", "fault_targets": ["CE"],
            }]}, (tool, read))
        assert not turns[-1]["committed_hypothesis_refs"]
        issue = turns[-1]["admission_correction"]["detail"]
        assert any(row["error_type"] == "SINGLE_ACTION_REQUIRED" for row in issue)
        return tools_reply("abstain", {"reason": "No verified result."})

    result, store = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert result.status == CaseStatus.ABSTAINED and len(turns) == 2
    assert not events(result, "cognition_committed")
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)
