"""Offline CTBench diagnosis and trajectory regression."""

import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from xml.etree.ElementTree import parse

import httpx
import openai
import pytest
from test_p4_a_1_vertical_slices import IndependentRouteModel, _app
from test_runtime_p01 import SCOPING, completion, run_case, tools_reply


from anthill.workbench.projection import material_ranges
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.case.commands import StartDiagnosisCommand
from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource
from anthill.contracts.errors import ContractViolation
from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import HTTPReply

ROOT = Path(__file__).resolve().parents[2]
SPEC = spec_from_file_location("ctbench_runner", ROOT / "scripts/run_ctbench.py")
assert SPEC is not None and SPEC.loader is not None
runner = module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


async def test_verify_stage_uses_effective_remaining_provider_calls(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from ctbench_p1 import StageTransport

    stage = StageTransport("verify", (), 4, tmp_path / "mock-paid.jsonl")
    stage.seeded = True
    remaining = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        remaining.append((payload["remaining_llm_calls"], payload["final_turn"]))
        if payload["final_turn"]:
            assert payload["available_tools"] == ["respond"]
            return tools_reply("abstain", {"reason": "Fixture reached its final request."})
        return tools_reply("propose_hypotheses", {"hypotheses": [{
            "mechanism": f"An independent configuration cause {len(remaining)} could explain the symptom.",
            "rationale": "Evaluate the available configuration evidence.", "fault_targets": ["CE"],
        }]})

    async def mock_upstream(request):
        response = provider(request)
        if "tools" in json.loads(request.content):
            stage.paid_requests += 1
        return response

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(mock_upstream)),
    ))
    result, store = await run_case(
        tmp_path, monkeypatch, model_factory=lambda trace, roles: runner.CTBenchModel(
            trace, api_key="fixture", base_url="https://fixture.invalid/v1", model="fixture",
            roles=roles, deepseek_thinking=False, replay_guidance="", stage_transport=stage,
        ),
    )
    assert remaining == [(4, False), (3, False), (2, False), (1, True)]
    assert result.status is CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert budget.used[BudgetResource.LLM_CALL] == 5



def test_q37_default_directory_and_replay_use_the_same_question(tmp_path, monkeypatch):
    source = ROOT / "CTBench_question/q37_full_question_information.json"
    run_in_directory = runner._run_in_directory

    def use_test_root(args, _root, config, **options):
        assert args.input == source
        return run_in_directory(args, tmp_path, config, **options)

    async def capture(args, case, directory, config, *, roles, **stages):
        assert case.question_number == 37
        assert directory.parent == tmp_path / ".anthill/ctbench"
        assert directory.name.endswith("-Q37")
        replay = runner._replay_environment(args, case)
        assert replay.question_number == 37
        assert "ip route" in replay.command_catalog["EMPLOYEE_WIFI_CLIENT02"]
        assert "show ip route" in replay.command_catalog["BJHQ_CSR1000V_GW_01"]
        assert not stages
        return 0

    monkeypatch.setattr(runner, "_run_in_directory", use_test_root)
    monkeypatch.setattr(runner, "run", capture)
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    assert runner.main(["--question", "37"]) == 0
    assert runner.main(["--question", "37"]) == 0
    assert len(list((tmp_path / ".anthill/ctbench").glob("*-Q37"))) == 2


def test_replay_guidance_describes_constraints_without_q1_solution_path() -> None:
    guidance = runner._replay_guidance()

    assert "static CTBench captures" in guidance
    assert "authorized READ_CLI" in guidance
    assert "captured configuration and runtime output directly support" in guidance
    for leaked_detail in (
        "Q1",
        "CORE_SW_01",
        "CORE_SW_02",
        "display ip interface brief",
        "Vlanif120",
        "two-peer",
        "dual-master",
        "virtual address",
        "fault_reason",
        "fault_port",
        "destination",
    ):
        assert leaked_detail not in guidance



@pytest.mark.parametrize("diagnose", [True, False])
def test_runner_honors_diagnosis_dotenv(tmp_path, monkeypatch, diagnose):
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"ANTHILL_DIAGNOSE={diagnose}\n")
    monkeypatch.delenv("ANTHILL_DIAGNOSE", raising=False)
    received = []

    def capture(args, _root, _config, *, case):
        received.append(case.question_number)
        return 0

    monkeypatch.setattr(runner, "_run_in_directory", capture)
    assert runner.main(["--dotenv", str(dotenv)]) == 0
    assert received == ([1] if diagnose else [])


async def test_benchmark_requires_answer_fields_before_host_commits(tmp_path):
    case = CTBenchCase.load(ROOT / "CTBench_question/q1_full_question_information.json")

    class MissingFieldsFirst(IndependentRouteModel):
        def conclusion(self, payload, report_ref=None):
            decision = super().conclusion(payload, report_ref)
            [window] = [row for row in material_ranges(payload)
                        if row["ref"] == self.observation_id and self.prefix in row["text"]]
            decision["causal_adequacy"]["evidence_refs"] = [window["evidence_ref"]]
            if self.calls == 7:
                feedback = payload["admission_feedback"]
                assert feedback["code"] == "CTBENCH_ANSWER_FIELDS"
                assert "fault_reason is required" in feedback["reason"]
                decision["anchors"][0].update({
                    "fault_reason": "INTERFACE IP ERROR", "fault_port": "Vlanif120",
                })
            return decision

    from anthill.entrypoints.presentation import render_diagnosis_result

    output = runner._ctbench_output_spec(case.question)
    model = MissingFieldsFirst()
    app, store = _app(tmp_path, model)
    case_id = "case:benchmark-fields"
    result = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE",), output_spec=output,
    ))
    assert result.status is CaseStatus.COMPLETED
    assert result.diagnosis_result is not None and model.calls == 7
    assert result.rendered_answer == (
        "CE;Vlanif120;interface IP error"
    )
    with store.transaction(write=False) as tx:
        assert tx.get(case_id).diagnosis_result == result.diagnosis_result
    proposal = result.diagnosis_result.proposal
    [anchor] = proposal.anchors

    def replace_anchor(**fields):
        return result.diagnosis_result.model_copy(update={"proposal": proposal.model_copy(
            update={"anchors": (anchor.model_copy(update=fields),)},
        )})

    with pytest.raises(ContractViolation, match="fault_port is required"):
        render_diagnosis_result(replace_anchor(fault_port=None), output)
    with pytest.raises(ContractViolation, match="destination is required"):
        render_diagnosis_result(replace_anchor(fault_reason="blackhole route"), output)
    route = replace_anchor(fault_reason="BLACKHOLE ROUTE", destination="192.0.2.1", fault_port=None)
    assert render_diagnosis_result(route, output) == "CE;192.0.2.1;blackhole route"


def test_trajectory_keeps_diagnosis_order(tmp_path):
    diagnosis = (
        {"kind": "llm_started", "payload": {"call_id": "llm:1", "role": "diagnosis.scoping"}},
        {"kind": "evidence_inline_projection", "payload": {"private": "Unselected event"}},
        {"kind": "llm_finished", "payload": {"call_id": "llm:1", "outcome": "VALIDATED"}},
        {"kind": "diagnosis_stopped", "payload": {"status": "COMPLETED"}},
    )
    runner._export_trajectory(tmp_path, "case:ctbench", diagnosis)
    graph = json.loads((tmp_path / "multi_agent_trace.json").read_text())
    events = graph["events"]
    assert [event["sequence"] for event in events] == [1, 2, 3]
    assert events[1]["role"] == "diagnosis.scoping" and events[1]["source_sequence"] == 3
    assert events[-1]["detail"] == "COMPLETED"
    assert "COMPLETED" in " ".join(parse(tmp_path / "multi_agent_trace.svg").getroot().itertext())


@pytest.mark.parametrize("setting", ["false", "true"])
def test_trajectory_action_tags_follow_configuration(tmp_path, setting):
    diagnosis = (
        {"kind": "scoping_started", "action_tag": "SCOPING.PLAN_SCOPE"},
        {"kind": "diagnosis_turn", "payload": {"action": {"kind": "CONCLUDE"}}},
    )
    enabled = runner.trace_action_tags_enabled({"TRACE_ACTION_TAGS": setting})
    runner._export_trajectory(tmp_path, "case:ctbench", diagnosis, show_action_tags=enabled)
    graph = json.loads((tmp_path / "multi_agent_trace.json").read_text())
    labels = [event.get("action_tag") for event in graph["events"]]
    text = " ".join(parse(tmp_path / "multi_agent_trace.svg").getroot().itertext())
    expected = ["SCOPING.PLAN_SCOPE", "DIAGNOSIS.CONCLUDE"]
    assert labels == (expected if enabled else [None, None])
    assert all((label in text) == enabled for label in expected)



@pytest.mark.parametrize(("show_topology", "scoping_only"), [(False, True), (True, True), (False, False), (True, False)])
def test_ctbench_topology_show_exports_committed_scoping_pool(tmp_path, monkeypatch, capsys, show_topology, scoping_only):
    from anthill.ctbench.client import CTBenchClient
    from anthill.ctbench.session import CONFIG_CAPTURE, SCOPED_CONFIG, CTBenchEnvironment

    device = "CORE_SW_01"
    config = (ROOT / "tests/fixtures/run03_vlanif120.stdout").read_text().replace("}\n", "#\n")
    reads = []

    async def replay_request(_, path, payload=None):
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path.endswith("get_devices_list"):
            body = {"status": "success", "question_id": 1, "device_count": 1, "devices": [device]}
        else:
            assert payload["device_name"] == device and payload["command"] == CONFIG_CAPTURE
            reads.append(payload["command"])
            body = {"status": "success", "device_name": device, "command_executed": CONFIG_CAPTURE,
                    "result": config}
        return HTTPReply(200, json.dumps(body).encode())

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content={"goal": {"symptoms": [{
                "symptom_id": "scene", "description": "Inspect local interfaces",
                "object_hints": [device],
            }]}, "seed_hints": [device]})
        if wire["messages"][0]["content"].startswith("# General Diagnosis Agent"):
            return tools_reply("abstain", {"reason": "Insufficient evidence for diagnosis."})
        if not reads:
            return tools_reply("observe", {"device": device, "command": SCOPED_CONFIG,
                                           "purpose": "Inspect the interface configuration."})
        return tools_reply("handoff", {"summary": "Interface configuration inspected."})

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    monkeypatch.setattr(CTBenchClient, "request", replay_request)
    monkeypatch.setattr(runner, "_replay_environment", lambda args, _case: CTBenchEnvironment(
        CTBenchClient(args.server), command_catalog={device: (SCOPED_CONFIG,)},
    ))
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-fixture")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://fixture.invalid/v1")
    run_dir = tmp_path / "run"
    dotenv = tmp_path / "case.env"
    custom = show_topology and not scoping_only
    if custom:
        dotenv.write_text(
            "CTBENCH_CASE_CALL_LIMIT=83\nCTBENCH_CASE_TIMEOUT_SECONDS=720\n"
            "CTBENCH_ARCHIVE_SDK=true\nCTBENCH_TOPOLOGY_SHOW=true\n"
        )
    args = ["--dotenv", str(dotenv), "--model", "fixture",
            "--run-dir", str(run_dir)]
    if scoping_only:
        args.append("--scoping-only")
    elif not custom:
        args.extend(["--question", "1", "--archive-sdk"])
    if show_topology and not custom:
        args.append("--topology-show")
    from unittest.mock import patch

    registry = runner.AgentRoleRegistry
    with patch.object(registry, "from_package", wraps=registry.from_package) as load:
        code = runner.main(args)
        load.assert_called_once_with()
    output = capsys.readouterr()
    assert code == 0, output
    assert reads == [CONFIG_CAPTURE]
    if not scoping_only:
        result = json.loads((run_dir / "run.json").read_text())
        assert result["termination"]["verification_budget_limits"]["LLM_CALL"] == (83 if custom else 70)
        started = next(e["payload"] for e in result["diagnosis_trace"] if e["kind"] == "diagnosis_started")
        assert started["case_wall_time_limit_seconds"] == (720 if custom else 480)
        assert (run_dir / "sdk").is_dir()
        assert result["diagnostic_decision"] == "abstain"
    topology_json = run_dir / "topology_pool.json"
    topology_svg = run_dir / "topology_pool.svg"
    if show_topology:
        result = json.loads((run_dir / "run.json").read_text())
        with SQLiteDomainStore(run_dir / "state.sqlite3", read_only=True).transaction(write=False) as tx:
            pool = tx.topology(result["case_id"])
        assert pool.edges
        data = json.loads(topology_json.read_text())
        assert data == pool.model_dump(mode="json")
        assert config not in topology_json.read_text()
        assert device in " ".join(parse(topology_svg).getroot().itertext())
        assert f"topology_pool_svg={topology_svg}" in output.err
    else:
        assert not topology_json.exists() and not topology_svg.exists()
