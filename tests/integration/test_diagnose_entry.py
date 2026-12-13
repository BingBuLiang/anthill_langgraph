r"""诊断入口（CLI -> Case Application -> Verification Agent）的端到端测试。

链路：

``.env`` -> `LabEnvironment` -> 运行时节点发现 -> Host 授权
-> `TaskContract` / `InvestigationScope` -> `VerificationAssignment`
-> `HypothesisVerificationAgent` -> `GatekeepingReadGateway` -> 假 Docker CLI
-> `ObservationRecord` -> `EvidenceRecord` -> `CaseRunResult`

假 CLI 只替换 Docker 进程；argv 组装、超时、解析、授权、预算与判定都是真实代码。
"""

from __future__ import annotations

import json
from pathlib import Path


import pytest
from native_tool_fixture import primitive_call
from gda_fixtures import validate_scripted_turn
from pydantic import BaseModel

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.application import VerificationCaseApplication
from anthill.infrastructure.diagnosis_trace import recover_diagnosis_trace
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.entrypoints.cli import main
from anthill.evidence.ledger import InMemoryEvidenceLedger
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


def diagnose_args(
    tmp_path: Path,
    dotenv: Path,
    *,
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
    for device in devices:
        args += ["--request-device", device]
    return args


def test_cli_shares_roles_with_provider_and_resumes_offline(
    tmp_path, capsys, fake_docker, monkeypatch,
):
    from unittest.mock import patch

    import httpx
    import openai
    from native_tool_fixture import scoping_handoff
    from test_runtime_p01 import SCOPING, completion, tools_reply

    from anthill.agents.registry import AgentRoleRegistry

    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-fixture")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://fixture.invalid/v1")
    database = tmp_path / "state.sqlite3"
    prompts = []

    def respond(request):
        wire = json.loads(request.content)
        assert wire["model"] == "fixture"
        if "tools" not in wire:
            return completion(content=SCOPING)
        prompts.append(wire["messages"][0]["content"])
        if len(prompts) == 1:
            return tools_reply("handoff", scoping_handoff((
                "Is the route present?", "No routing observation is available.",
            )))
        return tools_reply("abstain", {"reason": "There is no independent evidence."})

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ))
    roles = AgentRoleRegistry.from_package()
    args = diagnose_args(tmp_path, dotenv)[1:]  # Direct pipeline options used by the CLI.
    with patch.object(AgentRoleRegistry, "from_package", return_value=roles) as load:
        assert main([*args, "--live-agents", "--model", "fixture", "--state-db", str(database)]) == 0
        outcome = json.loads(capsys.readouterr().out)
        assert outcome["diagnostic_decision"] == "abstain"
        assert len(prompts) == 2
        for prompt, role in zip(prompts, ("diagnosis.scoping", "diagnosis.general"), strict=True):
            assert roles.get(role).instructions.strip() in prompt
        resume = ["resume", "--state-db", str(database), "--case-id", outcome["case_id"]]
        assert main([*resume, "--diagnosis"]) == 0
        recovered = json.loads(capsys.readouterr().out)
        assert recovered["checkpoint_status"] == "COMPLETE"
        assert recovered["diagnosis_result"] == outcome["diagnosis_result"]
        assert main([*resume, "--export-graphs"]) == 0
        load.assert_called_once_with()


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
def test_execute_without_model_only_initializes_the_case(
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


@pytest.mark.parametrize("show_topology", [False, True])
def test_reported_topology_becomes_a_local_network_context(
    tmp_path, capsys, fake_docker, monkeypatch, show_topology
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    question = json.loads(
        (Path(__file__).resolve().parents[2] / "examples" / "ebgp_evidence_p0_f1.json").read_text(
            encoding="utf-8"
        )
    )["task"]["question"]

    state = tmp_path / "state.sqlite3"
    args = diagnose_args(tmp_path, dotenv, question=question) + ["--state-db", str(state)]
    if show_topology:
        args += ["--topology-show"]
    code = main(args)

    output = capsys.readouterr()
    assert code == 0, output.err
    result = json.loads(output.out)
    answer = result["rendered_answer"]
    topology_json = tmp_path / "topology_pool.json"
    topology_svg = tmp_path / "topology_pool.svg"
    if show_topology:
        from xml.etree.ElementTree import parse

        with SQLiteDomainStore(state, read_only=True).transaction(write=False) as tx:
            pool = tx.topology(result["case_id"])
        assert len(pool.edges) == 4
        assert json.loads(topology_json.read_text()) == pool.model_dump(mode="json")
        assert "REPORTED_CONNECTIVITY" in list(parse(topology_svg).getroot().itertext())
        assert f"topology_pool_svg={topology_svg}" in output.err
        assert topology_json.stat().st_mode & 0o077 == 0
        assert topology_svg.stat().st_mode & 0o077 == 0
    else:
        assert not topology_json.exists() and not topology_svg.exists()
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

def test_topology_export_requires_executed_persisted_case(tmp_path, capsys):
    with pytest.raises(SystemExit) as rejected:
        main(["--topology-show", "--input", str(tmp_path / "not-opened.json")])
    assert rejected.value.code == 2
    assert "--topology-show requires --execute and --state-db" in capsys.readouterr().err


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

    code = main(diagnose_args(tmp_path, dotenv, question=question))

    assert code == 0, capsys.readouterr().err
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "CREATED" and payload["diagnosis_result"] is None
    answer = payload["rendered_answer"]
    assert "output spec: format=LINE_RECORDS" in answer
    assert "fields=fault-node;destination-IP;fault-reason" in answer
    assert "reasons=route-advertisement,forwarding" in answer
    # 没有 L5 结论时不得为了凑格式编造 fault-node / fault-reason。


def test_device_outside_the_deployed_lab_is_refused_before_exec(
    tmp_path, capsys, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(present=False))
    dotenv = write_dotenv(tmp_path, monkeypatch, fake_docker.binary)

    code = main(diagnose_args(tmp_path, dotenv, devices=("RR1",)))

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


def test_initialization_reads_nothing(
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
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert verbs.count("exec") == 0


def test_initialization_preserves_protocol_without_network_reads(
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
    assert "context_needs" not in pack
    assert pack["budget_stage"] == "INITIALIZATION"
    assert pack["remaining_budget"]["NETWORK_READ"] == 0
    assert "discovery_feedback" not in pack
    verbs = [call[2] if call[0] == "--host" else call[0] for call in fake_docker.calls()]
    assert "exec" not in verbs
    with SQLiteDomainStore(tmp_path / "initialized.sqlite3").transaction(write=False) as tx:
        assert tx.evidence(result["case_id"]) == ()
        assert tx.observations(result["case_id"]) == ()
        assert tx.topology(result["case_id"]).edges == {}
        assert tx.get(result["case_id"]).status is CaseStatus.CREATED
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
            raise AssertionError(role)

        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_action, native_payload
            payload = native_payload(messages)
            calls.append(role)

            assert role == "diagnosis.general"
            revision = payload["diagnosis_revision"]
            context = payload["context_pack"]
            scope = context["investigation_scope"]
            assert not scope["protocol_domains"]
            if revision in {1, 3, 4}:
                evidence_refs = [row["evidence_id"] for key in ("evidence_summary", "materials")
                                 for row in context.get(key, ()) if row.get("evidence_id")]
                if revision != 4:
                    assert evidence_refs
                dependency = {1: "ISP", 3: "ORIGIN", 4: "CLIENT"}[revision]
                return native_action({
                    "kind": "REVISE_SCOPE",
                    "proposed_targets": [{"device": dependency}],
                    "rationale": "Compare the selected route with the upstream hop.",
                    "supporting_evidence_refs": evidence_refs,
                })
            if revision == 2 and restrict:
                assert "OUTSIDE_AUTHORIZED_SCOPE" in payload["feedback"]
                return native_action({"kind": "ABSTAIN", "reason": "Upstream access is restricted."})
            if revision == 5:
                assert "SCOPE_PIVOT" in payload["feedback"]
                return native_action({"kind": "ABSTAIN", "reason": "Pivot budget is exhausted."})
            device = "CE" if revision == 0 else "ISP"
            if device == "ISP":
                assert set(scope["observation_targets"]) == {"CE", "ISP"}
                data["inspect"] = {"stdout": inspect_row("isp")}
                fake_docker.scenario_path.write_text(json.dumps(data), encoding="utf-8")
            else:
                assert scope["observation_targets"] == ["CE"]
            return native_action({
                "kind": "READ_NETWORK",
                "request": {
                    "device": device, "operation": "READ_BGP_ROUTE",
                    "scope": {key: selectors[key] for key in ("vrf", "afi_safi", "table")},
                    "args": {"prefix": PREFIX},
                    "purpose": "Compare the selected route at this hop.",
                },
            })

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _trace, _roles: Model(),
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
    ("stale", "MODEL_CASE_CONTEXT_CHANGED"),
    ("deadline", "DIAGNOSIS_READ_DEADLINE"),
    ("no-network-budget", "NETWORK_READ_BUDGET_EXHAUSTED"),
    ("out-of-focus-excluded", None),
    ("invalidated-resample", None),
    ("commit-failure", None),
    ("admission-commit-failure", None),
    ("no-hypothesis-conclude", "EVIDENCE_NOT_FOUND"),
    ("unreachable", "CONNECTION_FAILED"),
    ("timeout", "COMMAND_TIMEOUT"),
])
async def test_p0a_direct_read_guards_and_feedback(
    tmp_path, monkeypatch, fake_docker, mode, reason,
) -> None:
    from anthill.case.application import DEFAULT_QUOTAS
    from anthill.host.policy import HostPolicy
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction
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
            raise AssertionError(role)

        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_action, native_payload, native_call
            payload = native_payload(messages)
            roles.append(role)
            assert role == "diagnosis.general"
            rev = payload["diagnosis_revision"]
            context = payload["context_pack"]
            if rev == 0:
                if mode == "out-of-focus-excluded":
                    assert device not in context["investigation_scope"]["observation_targets"]
                    assert device in context["task_constraints"]["excluded_fault_targets"]
                    assert device in context["task_constraints"]["readable_devices"]
                if mode in {"stale", "no-hypothesis-conclude"}:
                    if mode == "stale":
                        with store.transaction() as tx:
                            current = tx.get(case_id)
                            tx.replace(current.advance(CaseStatus.RUNNING), current.revision)
                            concurrent_revisions.append(current.revision + 1)
                    return native_call("respond", {
                        "decision": "complete", "summary": "No grounded basis.",
                        "selected": [{
                            "hypothesis": "hyp:missing", "reports": [],
                            "anchor": {
                                "device": "CE", "object": "CE route", "entry": "Observed device state",
                                "evidence": "ev:missing", "kind": "NON_CONFIGURATION",
                            },
                        }],
                        "explained_symptoms": ["Unproven."], "basis": ["ev:missing"],
                    })
                if mode == "deadline":
                    self.deadline_expired = True
                action_payload = {"kind": "READ_NETWORK", "request": read}
                return native_action(action_payload)

            if mode == "invalidated-resample" and rev == 1:
                assert context.get("read_feedback") is not None
                for ref in context["read_feedback"].get("evidence_refs"):
                    ledger.mark_invalid(ref, "source version superseded")
                return native_action({"kind": "READ_NETWORK", "request": {
                    **read, "refresh_reason": "The prior capture was invalidated.",
                }})
            if mode in {"unreachable", "timeout"}:
                assert context.get("read_feedback") is not None
                expected_execution = "TIMED_OUT" if mode == "timeout" else "FAILED"
                assert context["read_feedback"].get("status") == expected_execution
                assert context["read_feedback"].get("error_code") == reason
                assert not context["read_feedback"].get("evidence_refs")
            return native_action({"kind": "ABSTAIN", "reason": "The remaining cause is unknown."})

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
        environment=environment, domain_store=store, scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _trace, _roles: Model(),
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
        _, budget = tx.budget(case_id, "VERIFICATION")
        if mode == "stale":
            assert len(concurrent_revisions) == 1
            committed = tx.get(case_id)
            assert committed.revision > concurrent_revisions[0]
            assert committed.status is CaseStatus.ABSTAINED
            assert committed.diagnosis_result.diagnostic_decision == "abstain"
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
    assert result.status is (CaseStatus.STOPPED if mode == "deadline" else CaseStatus.ABSTAINED), result.rendered_answer
    assert result.diagnostic_decision == (None if mode == "deadline" else "abstain")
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
        if mode == "deadline":
            assert any(item.get("code") == "LLM_CASE_DEADLINE" and not item["executed"]
                       for event in result.diagnosis_trace if event["kind"] == "native_tool_batch"
                       for item in event["payload"]["results"])
            return
        if mode == "no-network-budget":
            assert any(event["kind"] == "diagnosis_correction" and "TOOL_NOT_EXPOSED" in str(event["payload"])
                       for event in result.diagnosis_trace)
            return
        (rejected,) = [
            event["payload"] for event in result.diagnosis_trace
            if event["kind"] == "diagnosis_turn_rejected"
        ]
        assert (
            str(rejected["reason"]).startswith(reason)
            or rejected.get("admission_issue", {}).get("code") == reason
        )


@pytest.mark.parametrize("mode", ["available", "archive-failure", "ephemeral"])
async def test_p0b_raw_config_observation_without_normalized_evidence(
    tmp_path, monkeypatch, fake_docker, mode,
) -> None:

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
            raise AssertionError(role)

        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_action, native_payload
            payload = native_payload(messages)
            assert role == "diagnosis.general"
            if payload["diagnosis_revision"] == 0:
                return native_action({
                        "kind": "READ_NETWORK",
                        "request": {
                            "device": "CE", "operation": "READ_DEVICE_CONFIG",
                            "args": {"section": "bgp"}, "purpose": "Inspect the reported device.",
                        },
                    })

            context = payload["context_pack"]
            assert context.get("read_feedback") is not None
            assert context["read_feedback"].get("status") == "SUCCEEDED"
            assert not context.get("evidence_summary")
            (summary,) = context["materials"]
            assert summary["ref"] == context["read_feedback"]["observation_id"]
            assert "digest" not in json.dumps(summary)
            if mode == "archive-failure":
                assert payload["required_stop"] == "RAW_OUTPUT_ARCHIVE_FAILED"
                assert "ranges" not in summary
                assert summary["raw_archive_error"] == "RAW_OUTPUT_WRITE_FAILED"
            else:
                assert summary.get("raw_archive_status", "AVAILABLE") == archive
            return native_action({"kind": "ABSTAIN", "reason": "No applicable semantic evidence."})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store if mode != "ephemeral" else None,
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _trace, _roles: Model(),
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




@pytest.mark.parametrize("corrupt_at_ack,repeat_unchanged", [
    pytest.param(False, False, id="fresh-redelegation"),
    pytest.param(True, False, id="source-corrupted-at-ack"),
    pytest.param(False, True, id="unchanged-redelegation"),
])
async def test_p1a_refresh_and_redelegation_respect_request_disclosure(
    tmp_path, monkeypatch, fake_docker, corrupt_at_ack, repeat_unchanged,
) -> None:
    """A stale source fails closed; new actions can ask the same question with or without new material."""
    from anthill.communication.messages import AgentEndpoint, RequestEnvelope, ReportEnvelope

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
        "question": "Which interface leads to the peer?",
        "purpose": "Identify the local interface related to the reported path.",
        "focus_devices": ["CE"],
    }
    read = {
        "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
        "purpose": "Inspect configured local interfaces.",
    }

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            from json import dumps, loads
            payload = loads(messages[-1]["content"])
            self.native_input = messages
            self.last_scoping_result = next((loads(row["content"])
                for row in reversed(messages[:-1]) if row.get("role") == "tool"), {})
            self.tool_feedback = next((loads(row["content"]).get("evidence_access_feedback")
                for row in reversed(messages[:-1]) if row.get("role") == "tool"
                and loads(row["content"]).get("evidence_access_feedback") is not None), None)
            if role == "diagnosis.general":
                from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn
                proposal = await self.propose(role, instructions, payload, DiagnosisTurn)
                data = proposal.action.model_dump(mode="json", exclude_none=True)
                name = data.pop("kind").lower()
                if name in {"read_network", "load_skill"}:
                    data = data["request"]
            else:
                result = await self.propose(role, instructions, payload, dict)
                name, data = next(iter(result.items()))
            if name == "inspect_evidence":
                data = {"request": data}
            name, data = primitive_call(name, data)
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
                assert "scoping_goal" not in payload
                assert payload["scoping_request"]["question"] == goal["question"]
                assert payload["scoping_request"]["focus_devices"] == ["CE"]
                assert "hypothesis_refs" not in payload["scoping_request"]
                from anthill.host.structured import model_delivery
                identity = model_delivery.get().invocation.rsplit(":", 1)[0]
                invocations[identity] = current = invocations.get(identity, 0) + 1
                if len(invocations) == 1 and current == 1 and not repeat_unchanged:
                    (source,) = ctx["materials"]
                    assert source["ref"] == old_observation
                    if corrupt_at_ack:
                        from hashlib import sha256
                        (blob,) = tmp_path.rglob(sha256(old.encode()).hexdigest())
                        blob.write_text("damaged".ljust(len(old)), encoding="utf-8")
                    return validate_scripted_turn(schema, payload, {"inspect_evidence": {
                        "operation": "search", "query": "interface",
                        "observation_ids": [old_observation], "stream": "stdout",
                    }})
                if len(invocations) == 1 and current == 2:
                    assert not corrupt_at_ack
                    assert self.tool_feedback and self.tool_feedback["status"] == "OK"
                    assert "archive_integrity_feedback" not in ctx
                    data["exec"] = {"stdout": fresh}
                    fake_docker.scenario_path.write_text(json.dumps(data), encoding="utf-8")
                    return validate_scripted_turn(schema, payload, {"read_network": read | {
                        "refresh_reason": "Recheck the current interface configuration after the reported change.",
                    }})
                if len(invocations) == 1 and not repeat_unchanged:
                    assert current == 3
                    assert self.last_scoping_result["observation_id"] != old_observation
                    assert self.last_scoping_result["status"] == "executed"
                return validate_scripted_turn(schema, payload, {"report": {
                    "answer_status": "PARTIAL",
                    "unresolved_premises": [{
                        "premise": goal["question"],
                        "impact_on_diagnosis": "The current material leaves the relationship open.",
                    }],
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
                    "action": {"kind": "DELEGATE_SCOPING", **goal},
                })
            if rev == 2 and corrupt_at_ack:
                assert "original sample" not in json.dumps(self.native_input)
                assert not ctx.get("directed_scoping_reports")
                return validate_scripted_turn(schema, payload, turn | {"action": {
                    "kind": "ABSTAIN", "reason": "The source required for structural review is no longer verifiable.",
                }})
            if repeat_unchanged:
                assert ctx.get("directed_scoping_reports")
                if rev == 2:
                    return validate_scripted_turn(schema, payload, {"action": {"kind": "DELEGATE_SCOPING", **goal}})
                assert rev == 3
                return validate_scripted_turn(schema, payload, {"action": {
                    "kind": "ABSTAIN", "reason": "Both requests left the premise open.",
                }})
            if rev == 2:
                assert ctx.get("directed_scoping_reports")
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "READ_NETWORK", "request": read | {
                    "device": "ISP", "purpose": "Find new structural material at the peer.",
                }}})
            if rev == 3:
                assert ctx["read_feedback"]["request"]["device"] == "ISP"
                return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "DELEGATE_SCOPING", **goal}})
            assert rev == 4
            return validate_scripted_turn(schema, payload, turn | {"action": {"kind": "ABSTAIN", "reason": "The structural premise remains open."}})

    result = await VerificationCaseApplication(
        environment=environment, domain_store=store, allow_model_raw_output=True,
        scoping_limits=ScopingLimits(max_calls=0, case_reserve=()), model_factory=lambda _trace, _roles: Model(),
        quotas=dict(DEFAULT_QUOTAS) | {BudgetResource.NETWORK_READ: 6},
    ).start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="p1a-refresh", requested_read_devices=("CE", "ISP"),
        question=f"Destination {PREFIX} is unreachable from CE.",
    ))
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert list(invocations.values()) == ([1] if corrupt_at_ack else [1, 1] if repeat_unchanged else [3, 1])
    assert sum("vtysh" in call for call in fake_docker.calls()) == (1 if corrupt_at_ack or repeat_unchanged else 3)
    with store.transaction(write=False) as tx:
        observations = tx.observations(case_id)
        assert len(observations) == (1 if corrupt_at_ack or repeat_unchanged else 3)
        directed = [row for row in tx.scoping_results(case_id) if row.request_ref is not None]
        journal = tx.diagnosis_events(case_id)
        delivered = [row["payload"] for row in journal if row["kind"] == "scoping_report_delivered"]
        assert len({row.request_ref for row in directed}) == len(directed)
        assert [row.physical_reads for row in directed] == (
            [0] if corrupt_at_ack else [0, 0] if repeat_unchanged else [1, 0]
        )
        for row in directed:
            recipient = AgentEndpoint(role="diagnosis.scoping")
            request = tx.communication(case_id, row.request_ref, receiver=recipient)
            assert isinstance(request, RequestEnvelope)
            assert request.payload.question == goal["question"]
            assert row.local_payload is None
            if corrupt_at_ack:
                assert row.stop_reason == "SCOPING_REQUEST_DISCLOSURE_UNPROVEN"
                assert row.communication_ref is None and not delivered
            else:
                report = tx.communication(case_id, row.communication_ref, receiver=request.sender)
                assert isinstance(report, ReportEnvelope)
                assert report.correlation_ref == request.message_id
                assert report.payload.answer_status == "PARTIAL"
                assert sum(event["communication_ref"] == report.message_id for event in delivered) == 1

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
