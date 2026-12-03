"""Stage selection and repair-only preflight for the CTBench Q1 command."""

import json
from argparse import Namespace
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from xml.etree.ElementTree import parse

import pytest
from test_p4_a_1_vertical_slices import IndependentRouteModel, _app

from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import HTTPReply

ROOT = Path(__file__).resolve().parents[2]
SPEC = spec_from_file_location("ctbench_runner", ROOT / "scripts/run_ctbench.py")
assert SPEC is not None and SPEC.loader is not None
runner = module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


def test_q37_default_directory_and_replay_use_the_same_question(tmp_path, monkeypatch):
    source = ROOT / "CTBench_question/q37_full_question_information.json"
    run_in_directory = runner._run_in_directory

    def use_test_root(args, _root, config, **options):
        assert args.input == source
        return run_in_directory(args, tmp_path, config, **options)

    async def capture(args, case, directory, config, **stages):
        assert case.question_number == 37
        assert directory.parent == tmp_path / ".anthill/ctbench"
        assert directory.name.endswith("-Q37")
        replay = runner._replay_environment(args, case)
        assert replay.question_number == 37
        assert "ip route" in replay.command_catalog["EMPLOYEE_WIFI_CLIENT02"]
        assert "show ip route" in replay.command_catalog["BJHQ_CSR1000V_GW_01"]
        assert stages == {"diagnose": True, "repair": False}
        return 0

    monkeypatch.setattr(runner, "_run_in_directory", use_test_root)
    monkeypatch.setattr(runner, "run", capture)
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    monkeypatch.setenv("ANTHILL_REPAIR", "false")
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


async def test_q37_without_preloaded_reachability_blocks_stalled_investigation(tmp_path, monkeypatch):
    source = ROOT / "CTBench_question/q37_full_question_information.json"
    captures = source.parent / "37"
    case = CTBenchCase.load(source)
    client = "EMPLOYEE_WIFI_CLIENT02"
    server = "GOOGLEWEBSERVER01"
    dispatched = []
    turns = []
    scoping_turns = []

    async def replay(self, path, payload=None):
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path.endswith("get_devices_list"):
            devices = sorted(p.name for p in captures.iterdir() if p.is_dir())
            body = {
                "status": "success", "question_id": "37", "devices": devices,
                "device_count": len(devices),
            }
        else:
            name, command = payload["device_name"], payload["command"]
            dispatched.append((name.upper(), command))
            body = {"device_name": name, "command_executed": command, "result": ""}
            if name.upper() == server and command == "ip route":
                return HTTPReply(403, json.dumps({**body, "status": "execution_failed"}).encode())
            output = captures / name / f"{command.replace(' ', '_')}.txt"
            body.update(status="success", result=output.read_text())
        return HTTPReply(200, json.dumps(body).encode())

    def read(device, command):
        return {"kind": "READ_CLI", "request": {
            "device": device, "command": command, "purpose": "Inspect forwarding",
        }}

    async def propose(self, role, _instructions, payload, schema):
        if role == "diagnosis.scoping":
            return schema.model_validate({})
        turns.append(payload)
        step = len(turns)
        pack = payload["context_pack"]
        assert not pack.get("knowledge_slices")
        if step == 2:
            observation = pack["read_feedback"]["observation_id"]
            search = {"kind": "INSPECT_EVIDENCE", "request": {
                "operation": "search", "query": "NO_SUCH_ENTRY",
                "stream": "stdout", "observation_ids": [observation],
            }}
            turns[0]["scripted_search"] = search
        action = {
            1: read(client, "ip route"),
            2: turns[0].get("scripted_search"),
            3: turns[0].get("scripted_search"),
            4: read(client, "ip addr"),
            5: read(server, "ip addr"),
            6: read(server, "configure terminal"),
            7: read(server, "ip route"),
            8: read(server, "ip route"),
            9: {"kind": "ABSTAIN", "reason": "Further path evidence is required."},
        }[step]
        return schema.model_validate({"action": action})

    async def propose_tools(self, role, _instructions, messages, tools):
        payload = json.loads(messages[-1]["content"])
        if role == "diagnosis.general":
            from native_tool_fixture import native_action

            class Script:
                @staticmethod
                def model_validate(value):
                    return native_action(value["action"])

            return await propose(self, role, _instructions, payload, Script)
        assert role == "diagnosis.scoping"
        assert not payload["context_pack"].get("knowledge_slices")
        pack = payload["context_pack"]
        assert pack["capability_transparency"]["adapter_can_read_operations"] == ["READ_CLI"]
        assert pack["capability_transparency"]["policy_allowed_operations"] == ["READ_CLI"]
        assert [row["operation"] for row in pack["available_capabilities"]] == ["READ_CLI"]
        cli = next(t for t in tools if t["function"]["name"] == "read_cli")
        assert cli["function"]["parameters"]["properties"]["hypothesis_refs"]["maxItems"] == 0
        replay_view = pack["authorized_investigation"]["static_replay"]
        assert "ip addr" in replay_view["commands_by_device"][client]
        assert set(replay_view["commands_by_device"]) <= set(payload["authorized_boundary_devices"])
        scoping_turns.append(payload)
        if len(scoping_turns) == 1:
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"scoping-read-{len(scoping_turns)}", "type": "function", "function": {
                    "name": "read_cli", "arguments": json.dumps({
                        "device": client, "command": "ip addr", "purpose": "Inspect client",
                        **({"hypothesis_refs": ["invented"]} if len(scoping_turns) == 1 else {}),
                    }),
                },
            }]}
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": "scoping-result", "type": "function", "function": {
                "name": "return_result", "arguments": json.dumps({
                    "summary": "Path needs investigation.",
                    "unresolved": ["Next-hop forwarding"],
                }),
            },
        }]}

    monkeypatch.setattr(runner.CTBenchClient, "request", replay)
    monkeypatch.setattr(runner.CTBenchModel, "propose", propose)
    monkeypatch.setattr(runner.CTBenchModel, "propose_tools", propose_tools)
    args = Namespace(input=source, server="http://127.0.0.1:8037", timeout=10,
                     probe=None, model=None, state_db=None)
    assert await runner.run(
        args, case, tmp_path, {"OPENAI_API_KEY": "test"}, diagnose=True, repair=False,
    ) == 0
    result = json.loads((tmp_path / f"{tmp_path.name}.json").read_text())
    assert result["status"] == "ABSTAINED"
    assert dispatched == [(client, "ip addr"), (client, "ip route"), (server, "ip addr"), (server, "ip route")]
    assert any(row["kind"] == "scoping_read_admitted" for row in result["diagnosis_trace"])
    assert any(row["kind"] == "scoping_initial_read_refs_discarded" for row in result["diagnosis_trace"])
    corrections = [t["admission_feedback"] for t in turns if t["admission_feedback"]]
    assert "INVESTIGATION_SWITCH_DEVICE_REQUIRED" in [row["code"] for row in corrections]
    records = turns[-1]["decision_input"]["stalled_investigations"]["actions"]
    assert {row["reason"] for row in records} == {
        "EMPTY_ARCHIVE_SEARCH", "PERMISSION_DENIED",
    }


@pytest.mark.parametrize(("diagnose", "repair"), [(True, True), (True, False), (False, True)])
def test_runner_selects_stages_from_dotenv(tmp_path, monkeypatch, diagnose, repair):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        f"ANTHILL_DIAGNOSE={diagnose}\nANTHILL_REPAIR={repair}\n",
    )
    monkeypatch.delenv("ANTHILL_DIAGNOSE", raising=False)
    monkeypatch.delenv("ANTHILL_REPAIR", raising=False)
    received = []

    def capture(args, _root, _config, *, case, **stages):
        assert case.question_number == 1
        received.append((args.state_db, stages))
        return 0

    monkeypatch.setattr(runner, "_run_in_directory", capture)
    argv = ["--dotenv", str(dotenv)]
    db = None
    if not diagnose:
        db = tmp_path / "archived.sqlite3"
        db.touch()
        argv.extend(["--state-db", str(db)])
    assert runner.main(argv) == 0
    assert received == [(db, {"diagnose": diagnose, "repair": repair})]


def test_repair_only_requires_existing_db(monkeypatch, capsys):
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "false")
    monkeypatch.setenv("ANTHILL_REPAIR", "true")
    assert runner.main([]) == 2
    assert "requires --state-db" in capsys.readouterr().err


def test_repair_only_stops_before_model_setup_without_completed_rca(
    tmp_path, monkeypatch, capsys,
):
    db = tmp_path / "archived.sqlite3"
    case = CTBenchCase.load(ROOT / "CTBench_question/q1_full_question_information.json")
    case_id = "case:ctbench-q1:incomplete"
    with SQLiteDomainStore(db).transaction() as tx:
        tx.create(CaseRecord(case_id=case_id, task=TaskContract(
            question=case.question, goal=DiagnosisGoal.single_symptom("VRRP dual-master"),
            readable_devices=frozenset({"CORE_SW_01"}),
        )))
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "false")
    monkeypatch.setenv("ANTHILL_REPAIR", "true")

    def unexpected_model(*_args):
        pytest.fail("Incomplete diagnosis should be rejected before model setup")

    monkeypatch.setattr(runner, "build_repair_model", unexpected_model)
    directory = tmp_path / "repair"
    assert runner.main(["--state-db", str(db), "--run-dir", str(directory)]) == 2
    assert "requires a completed diagnosis RCA" in capsys.readouterr().err
    assert not (directory / "repair-run.json").exists()

async def test_benchmark_requires_answer_fields_before_host_commits(tmp_path):
    case = CTBenchCase.load(ROOT / "CTBench_question/q1_full_question_information.json")

    class MissingFieldsFirst(IndependentRouteModel):
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.general" and self.calls == 4:
                feedback = payload["admission_feedback"]
                assert feedback["code"] == "CTBENCH_ANSWER_FIELDS"
                assert "fault_reason is required" in feedback["reason"]
            turn = await super().propose(role, instructions, payload, schema)
            if role == "diagnosis.general" and self.calls == 5:
                data = turn.model_dump(mode="json", exclude_unset=True)
                data["action"]["anchors"][0].update({
                    "fault_reason": "INTERFACE IP ERROR", "fault_port": "Vlanif120",
                })
                return schema.model_validate(data)
            return turn

    def validate(result):
        runner._ctbench_answer(result, case.question)

    model = MissingFieldsFirst()
    app, store = _app(tmp_path, model, validate_conclusion=validate)
    case_id = "case:benchmark-fields"
    result = await app.start(StartDiagnosisCommand(
        case_id=case_id, scenario_id="scenario:direct", question="Does CE have the route?",
        requested_read_devices=("CE",),
    ))
    assert result.status is CaseStatus.COMPLETED
    assert result.diagnosis_result is not None and model.calls == 5
    assert runner._ctbench_answer(result.diagnosis_result, case.question) == (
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
        runner._ctbench_answer(replace_anchor(fault_port=None), case.question)
    with pytest.raises(ContractViolation, match="destination is required"):
        runner._ctbench_answer(replace_anchor(fault_reason="blackhole route"), case.question)
    route = replace_anchor(fault_reason="BLACKHOLE ROUTE", destination="192.0.2.1", fault_port=None)
    assert runner._ctbench_answer(route, case.question) == "CE;192.0.2.1;blackhole route"


def test_trajectory_keeps_diagnosis_and_repair_order(tmp_path):
    diagnosis = (
        {"kind": "llm_started", "payload": {"call_id": "llm:1", "role": "diagnosis.scoping"}},
        {"kind": "evidence_inline_projection", "payload": {"private": "Unselected event"}},
        {"kind": "llm_finished", "payload": {"call_id": "llm:1", "outcome": "VALIDATED"}},
        {"kind": "diagnosis_stopped", "payload": {"status": "COMPLETED"}},
    )
    runner._export_trajectory(tmp_path, "case:ctbench", diagnosis, {
        "run_id": "repair:test",
        "events": [
            {"kind": "candidate", "candidate_revision": 1, "payload": {"summary": "A & B"}},
            {"kind": "analysis", "candidate_revision": 1, "payload": {"assessment": "ACCEPTABLE"}},
            {"kind": "stopped", "payload": {"status": "ADVISORY"}},
        ],
    })
    graph = json.loads((tmp_path / "multi_agent_trace.json").read_text())
    events = graph["events"]
    assert graph["repair_run_id"] == "repair:test"
    assert [event["sequence"] for event in events] == list(range(1, 7))
    assert events[1]["role"] == "diagnosis.scoping" and events[1]["source_sequence"] == 3
    assert events[3]["stage"] == "repair" and events[3]["candidate_revision"] == 1
    assert events[-1]["detail"] == "ADVISORY"
    svg = parse(tmp_path / "multi_agent_trace.svg")
    assert "A & B" in " ".join(svg.getroot().itertext())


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
