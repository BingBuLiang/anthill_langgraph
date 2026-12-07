"""Stage selection and repair-only preflight for the CTBench Q1 command."""

import json
from asyncio import CancelledError
from collections import Counter
from contextlib import nullcontext
from argparse import Namespace
from functools import partial
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from xml.etree.ElementTree import parse

import httpx
import openai
import pytest
from test_p4_a_1_vertical_slices import IndependentRouteModel, _app
from test_runtime_p01 import completion, tools_reply
from test_runtime_p2a import verification_report

from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.ctbench import CTBenchCase
from anthill.ctbench.client import HTTPReply

ROOT = Path(__file__).resolve().parents[2]
SPEC = spec_from_file_location("ctbench_runner", ROOT / "scripts/run_ctbench.py")
assert SPEC is not None and SPEC.loader is not None
runner = module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


@pytest.mark.parametrize("mode", ["full", "premise", "recover", "runtime_source"])
def test_runner_native_scoping_verification_and_close(tmp_path, monkeypatch, mode):
    """Drive the CLI and CTBench Gateway with synthetic responses at the two transports."""
    question = tmp_path / "question.json"
    question.write_text(json.dumps({
        "question_number": 99, "scenario_id": "34758557-0a57-41d2-83dc-cbf0e842be72",
        "question": {"text": (
            "CE cannot forward traffic on eth1. Inspect its configuration.\n"
            "Route fault output format: device and destination. Fault root causes include: "
            "(1) Filtering. If multiple, report each.\n"
            "Port fault output format: device and port. Fault root causes include: "
            "(1) Administrative shutdown. If multiple, report each."
        )},
    }))
    disposition = "no shutdown" if mode == "recover" else "shutdown"
    body = f"interface eth1\n description customer\n {disposition}\n"
    captures = tmp_path / "99" / "CE"
    captures.mkdir(parents=True)
    command = "show interface brief" if mode == "runtime_source" else "show running-config"
    (captures / f"{command.replace(' ', '_')}.txt").write_text(body)
    cli = {"device": "CE", "command": command, "purpose": "Read interface state."}
    directory = tmp_path / "run"
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "OPENAI_API_KEY=fixture\nOPENAI_BASE_URL=https://api.deepseek.com\n"
        "ANTHILL_DEEPSEEK_THINKING=false\n"
    )
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHILL_DEEPSEEK_THINKING"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    monkeypatch.setenv("ANTHILL_REPAIR", "false")
    reads = []
    wire_requests = []
    turns = Counter()
    refs = {}

    def replay(client, path, payload):
        assert client.endpoint == "http://127.0.0.1:8030"
        if path == "/ip/health":
            result = {"status": "ok"}
        elif path == "/ip/api/agent/get_devices_list":
            assert payload == {"question_id": 99}
            result = {
                "status": "success", "question_id": "99", "device_count": 1, "devices": ["CE"],
            }
        else:
            assert path == "/ip/api/agent/execute"
            assert payload == {
                "question_number": 99, "device_name": "CE", "command": cli["command"],
            }
            reads.append(payload)
            result = {"status": "success", "device_name": "CE",
                      "command_executed": cli["command"], "result": body}
        return HTTPReply(200, json.dumps(result).encode())

    def provider(request):
        wire = json.loads(request.content)
        wire_requests.append(wire)
        assert wire["thinking"] == {"type": "disabled"}
        if "tools" not in wire:
            return completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "CE eth1 cannot forward",
                                       "object_hints": ["CE"]}]},
                "seed_hints": ["CE"],
            })
        messages = wire["messages"]
        assert "These are static CTBench captures" in messages[0]["content"]
        payload = json.loads(messages[-1]["content"])
        tools = {tool["function"]["name"]: tool["function"]["parameters"] for tool in wire["tools"]}

        def reply(name, args, *more):
            assert {name, *(item[0] for item in more)} <= tools.keys()
            return tools_reply(name, args, *more)

        if messages[0]["content"].startswith("# Scoping Agent"):
            turns["scoping"] += 1
            if turns["scoping"] == 1:
                return reply("read_cli", cli)
            return reply("return_result", {"summary": "Collected the interface configuration."})

        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            turns["hva"] += 1
            [window] = payload["evidence_working_set"]
            assert window["text"] == body and window["receipt_id"] != refs["gda_receipt"]
            assert window["observation_id"] == refs["observation"]
            assert "parallel_tool_calls" not in wire
            refs["hva_receipt"] = window["receipt_id"]
            assert {"submit_claims", "report"} <= tools.keys()
            return verification_report(
                payload, window, "REFUTED" if " no shutdown" in window["text"] else "SUPPORTED",
                f"The applicable config contains {disposition}.",
            )

        turns["gda"] += 1
        step = turns["gda"]
        pack = payload["context_pack"]
        assert payload["available_tools"] == list(tools)
        assert "read_network" not in tools
        if step == 1:
            [window] = payload["evidence_working_set"]
            assert window["projection_source"] == "HANDOFF" and window["text"] == body
            [source] = pack["evidence_summary"]
            refs.update(gda_receipt=window["receipt_id"], observation=source["observation_id"],
                        evidence=source["evidence_id"])
            return reply("inspect_evidence", {
                "request": {"operation": "read", "observation_ids": [refs["observation"]],
                            "stream": "stdout", "byte_range": [0, len(body)]},
            })
        if step == 2:
            refs["span"] = {"source": refs["observation"], "quote": disposition}
            return reply("submit_reasoning_update", {"hypotheses": [{
                "ref": "local:h",
                "mechanism": "Configured shutdown prevents forwarding on CE eth1.",
                "rationale": "The interface configuration can explain the absence of forwarding.",
                "fault_targets": ["CE"],
            }]})
        if step == 3:
            [result] = [msg for msg in messages if msg["role"] == "tool"]
            assert result["tool_call_id"] == "call-0"
            refs["hypothesis"] = json.loads(result["content"])["local_refs"]["local:h"]
        hypothesis = refs["hypothesis"]
        pivot = 6 if mode == "recover" else 3
        progress = payload["decision_input"]["investigation_progress"]
        if step <= pivot:
            assert "read_cli" not in tools
            assert progress["consecutive_no_progress"] == step - 3
            if step > 3:
                paired = {msg["tool_call_id"]: json.loads(msg["content"])
                          for msg in messages if msg["role"] == "tool"}
                assert set(paired) == {"call-0", "call-1"}
                access = paired["call-0"]["evidence_access_feedback"]
                assert access["status"] == "ALREADY_IN_CONTEXT"
                assert access["previously_delivered_ranges"] == [[0, len(body)]]
                assert access["not_yet_confirmed_ranges"] == []
                assert access["ranges_in_this_request"] == [[0, len(body)]]
                assert progress["last_round"]["new_confirmed_coverage_bytes"] == 0
                assert progress["guidance"]
            if step < pivot:
                read = {"operation": "read", "observation_ids": [refs["observation"]],
                        "stream": "stdout", "byte_range": [0, len(body)]}
                return reply("inspect_evidence", {"request": read},
                             ("inspect_evidence", {"request": {"operation": "list_observations"}}))
            assert bool(payload.get("replanning")) == (mode == "recover")
            return reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": (
                            "Does the configured shutdown explain loss of forwarding on CE eth1?"
                        ),
                        "related_hypotheses": [hypothesis],
                    }
                    if mode == "premise"
                    else {
                        "mode": "full_mechanism",
                        "hypothesis": hypothesis,
                        "investigation_focus": (
                            "Does the configured shutdown explain loss of forwarding on CE eth1?"
                        ),
                    },
                    "targets": [{"device": "CE", "interface": "eth1"}],
                    "evidence_refs": [refs["evidence"]],
                },
            )
        if step == pivot + 1:
            assert "read_cli" not in tools
            report = payload["feedback"]
            status = report["status"]
            refs["report"] = report["report_ref"]
            assert status == ("REFUTED" if mode == "recover" else "SUPPORTED")
            if mode == "premise":
                return reply("revise_hypothesis", {
                    "ref": hypothesis, "rationale": "The local interface property was independently checked.",
                })
            return reply("revise_hypothesis", {
                "ref": hypothesis, "status": status, "report_refs": [refs["report"]],
                "rationale": "Integrate the independent report on the selected mechanism.",
            })
        if step == pivot + 2 and mode != "recover":
            return reply("conclude", {
                "selected_hypotheses": [hypothesis], "report_refs": [refs["report"]],
                "explained_symptoms": ["s1"],
                "anchors": [{
                    "hypothesis_ref": hypothesis, "kind": "CONFIGURATION", "device": "CE",
                    "fault_port": "eth1", "fault_reason": "Administrative shutdown",
                    "localization": "CE eth1 shutdown", "evidence_ref": refs["evidence"],
                    "span_ref": refs["span"], "contribution": "The port cannot forward traffic.",
                }],
                "causal_adequacy": {"rationale": "Shutdown prevents link forwarding.",
                                    "evidence_refs": [refs["evidence"]]},
            })
        if mode == "premise":
            assert (
                payload["admission_feedback"]["code"] == "RCA_INDEPENDENT_HVA_REPORT_REQUIRED"
            )
        if mode == "runtime_source":
            assert payload["admission_feedback"]["code"] == "CONFIGURATION_ANCHOR_WRONG_SOURCE"
        return reply("abstain", {"reason": "The complete cause remains unverified."})

    sdk = openai.AsyncOpenAI

    def client(**kwargs):
        return sdk(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)))

    monkeypatch.setattr(openai, "AsyncOpenAI", client)
    monkeypatch.setattr(runner.CTBenchClient, "_request", replay)
    exit_code = runner.main([str(question), "--run-dir", str(directory), "--dotenv", str(dotenv),
                             "--model", "fixture"])
    result = json.loads((directory / "run.json").read_text())
    (directory / "sdk-wire.json").write_text(json.dumps(wire_requests, indent=2))
    assert exit_code == 0
    assert result["status"] == ("COMPLETED" if mode == "full" else "ABSTAINED")
    assert result["rendered_answer"] == (
        "CE;eth1;Administrative shutdown" if mode == "full" else None
    )
    assert bool(result["diagnosis_result"]) == (mode == "full")
    store = SQLiteDomainStore(directory / "state.sqlite3", read_only=True)
    with store.transaction(write=False) as tx:
        trace = tx.diagnosis_events(result["case_id"])
        [observation] = tx.observations(result["case_id"])
        _, budget = tx.budget(result["case_id"], "VERIFICATION")
        assert tx.get(result["case_id"]).status.value == result["status"]
    assert len(reads) == turns["hva"] == 1
    assert observation.observation_id == refs["observation"]
    assert budget.used[BudgetResource.LLM_CALL] == len(wire_requests)
    [assignment] = [row["payload"] for row in trace if row["kind"] == "verification_assignment"]
    [record] = [row for row in trace if row["kind"] == "verification_report"]
    assert record["payload"]["report_ref"] == refs["report"]
    assert record["payload"]["basis_refs"] == ["receipt:" + refs["hva_receipt"]]
    assert any(row["kind"] == "verification_report_delivered" for row in trace)
    receipts = {row["payload"]["receipt_id"]: row["payload"] for row in trace
                if row["kind"] == "evidence_window_delivered"}
    assert receipts[refs["gda_receipt"]]["actor"].startswith("diagnosis.general:")
    assert receipts[refs["hva_receipt"]]["actor"] == assignment["assignment_ref"]
    recovery_events = [row["payload"] for row in trace if row["kind"] == "diagnosis_replanning"]
    assert len(recovery_events) == (mode == "recover")
    if mode == "recover":
        [recovery] = recovery_events
        progress = [row["payload"] for row in trace if row["kind"] == "diagnosis_progress"]
        assert [row["consecutive_no_progress"] for row in progress[2:6]] == [1, 2, 3, 0]
        assert recovery["invocation"] == progress[5]["invocation"]
        assert "FIRST_VERIFICATION_HANDOFF" in progress[5]["changes"]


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
        assert "capability_transparency" not in pack
        assert pack["authorized_investigation"]["network_read_operations_by_device"][client] == ["READ_CLI"]
        cli = next(t for t in tools if t["function"]["name"] == "read_cli")
        assert "hypothesis_refs" not in cli["function"]["parameters"]["properties"]
        replay_view = pack["authorized_investigation"]["static_replay"]
        assert "ip addr" in replay_view["commands_by_device"][client]
        assert set(replay_view["commands_by_device"]) <= set(pack["authorized_investigation"]["network_read_operations_by_device"])
        scoping_turns.append(payload)
        if len(scoping_turns) == 1:
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"scoping-read-{len(scoping_turns)}", "type": "function", "function": {
                    "name": "read_cli", "arguments": json.dumps({
                        "device": client, "command": "ip addr", "purpose": "Inspect client",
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


@pytest.mark.parametrize("scenario", [
    "four_archives", "long_verification", "long_closing", "scoping_budget",
    "mixed_fits", "mixed_pressure", "blocked_handoff", "blocked_503", "blocked_cancel",
    "blocked_budget", "blocked_stale", "blocked_partial",
])
def test_runner_projects_joint_evidence_on_the_native_wire(tmp_path, monkeypatch, scenario):
    """Exercise the CLI with synthetic captures and authoritative Case persistence."""
    if scenario in {"scoping_budget", "mixed_fits", "mixed_pressure"}:
        # Use an explicit small local cap to exercise pressure without changing the Case ledger.
        monkeypatch.setattr(
            runner, "_diagnose", partial(runner._diagnose, scoping_limits=ScopingLimits(max_raw_bytes=8192)),
        )
    blocked = scenario.startswith("blocked_")
    source_lengths = {
        "four_archives": (2832, 2830, 217, 181),
        "blocked_handoff": (3668, 4785, 2830),
        "long_verification": (4785, 1353),
        "long_closing": (4785, 1353),
        "scoping_budget": (4096, 1566),
        "mixed_fits": (2832, 2830, 217, 181),
        "mixed_pressure": (2832, 2830, 217, 181),
    }["blocked_handoff" if blocked else scenario]
    long_case = scenario.startswith("long_") or blocked
    mixed_batch = scenario.startswith("mixed_")
    commands = ("show running-config", "show ip route", "show interface brief", "show ip ospf neighbor")
    captures = {
        command: f"fixture-archive-{index} " + chr(65 + index) * (size - 18)
        for index, (command, size) in enumerate(zip(commands, source_lengths))
    }
    if scenario.startswith("long_"):
        body = bytearray(captures[commands[0]].encode())
        for start, end, label in ((640, 980, "first record"), (3000, 3120, "second record"),
                                  (4200, 4320, "tail record")):
            body[start - 1:end + 1] = b"\n" + label.encode().ljust(end - start, b".") + b"\n"
        captures[commands[0]] = body.decode()
    assert [len(body.encode()) for body in captures.values()] == list(source_lengths)
    parent_command = commands[3] if blocked else "show interface brief"
    parent_body = "fixture-parent-observation " + "P" * 37
    if scenario == "blocked_partial":
        from anthill.case.orchestration.session import DiagnosisSession

        permits = DiagnosisSession.permits_general_source

        def parent_scope(self, row):
            return permits(self, row) and row.request.args.get("command") != commands[1]

        monkeypatch.setattr(DiagnosisSession, "permits_general_source", parent_scope)
    if scenario == "blocked_budget":
        parent_body = parent_body.ljust(256, "P")
    if long_case:
        captures[parent_command] = parent_body
    question = tmp_path / "question.json"
    question.write_text(json.dumps({
        "question_number": 99, "scenario_id": "34758557-0a57-41d2-83dc-cbf0e842be72",
        "question": {"text": "Determine which observations are available for CE's reported routing problem."},
    }))
    if scenario == "blocked_budget":
        # Negative case: a Case-wide limit covers the six parent-source sends and three
        # verifier requests, leaving less than the smallest new parent window.
        from anthill.case.application import DEFAULT_QUOTAS

        monkeypatch.setitem(
            DEFAULT_QUOTAS, BudgetResource.MODEL_RAW_BYTES, 6 * len(parent_body) + 3 * 10594
        )
    capture_directory = tmp_path / "99" / "CE"
    capture_directory.mkdir(parents=True)
    for command, body in captures.items():
        (capture_directory / f"{command.replace(' ', '_')}.txt").write_text(body)
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "OPENAI_API_KEY=fixture\nOPENAI_BASE_URL=https://api.deepseek.com\n"
        "ANTHILL_DEEPSEEK_THINKING=false\n"
    )
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHILL_DEEPSEEK_THINKING"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHILL_DIAGNOSE", "true")
    monkeypatch.setenv("ANTHILL_REPAIR", "false")
    directory = tmp_path / "run"
    observed = {"scoping": [], "general": [], "verifier": []}
    request_failures = []

    def replay(_client, path, payload):
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path == "/ip/api/agent/get_devices_list":
            body = {"status": "success", "question_id": "99", "device_count": 1, "devices": ["CE"]}
        else:
            command = payload["command"]
            body = {"status": "success", "device_name": "CE", "command_executed": command,
                    "result": captures[command]}
        return HTTPReply(200, json.dumps(body).encode())

    def cli_calls(role):
        return [
            ("read_cli", {"request": {"device": "CE", "command": command, "purpose": "Collect fixture material."}}
             if role == "verifier" else
             {"device": "CE", "command": command, "purpose": "Collect fixture material."})
            for command in captures if role != "verifier" or command != parent_command
        ]

    def decode(wire):
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        paired = {row["tool_call_id"]: json.loads(row["content"])
                  for row in messages if row["role"] == "tool"}
        windows = payload.get("evidence_working_set", [])
        assert not any(
            row.get("evidence_access_feedback", {}).get("windows") for row in paired.values()
        )
        for window in windows:
            assert not any(window["text"] in row["content"] for row in messages[:-1]
                           if isinstance(row.get("content"), str))
        return payload, paired, windows

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "CE reports a routing issue",
                                       "object_hints": ["CE"]}]},
                "seed_hints": ["CE"],
            })
        payload, paired, windows = decode(wire)
        title = wire["messages"][0]["content"].splitlines()[0]
        role = {"# Scoping Agent": "scoping", "# Hypothesis Verification Agent": "verifier"}            .get(title, "general")
        observed[role].append(wire)
        step = len(observed[role])
        if role == "scoping":
            if mixed_batch and step == 1:
                first, *_ = cli_calls(role)
                return tools_reply(*first)
            if mixed_batch and step == 2:
                [prior] = windows
                _, *fresh = cli_calls(role)
                end = 2048 if scenario == "mixed_fits" else 2832
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "read", "observation_ids": [prior["observation_id"]],
                    "stream": "stdout", "byte_range": [0, end],
                }}, *fresh)
            if mixed_batch:
                assert step == 3
                delivered = {row["tool_call_id"] for row in windows
                             if row["projection_source"] == "TOOL_RESULT"}
                assert delivered == {"call-1", "call-2", "call-3"}
                revisit = paired["call-0"]["evidence_access_feedback"]
                assert revisit["status"] == "ALREADY_IN_CONTEXT"
                if scenario == "mixed_fits":
                    assert revisit["ranges_in_this_request"] == [[0, 2048]]
                    assert sum(len(row["text"].encode()) for row in windows) == 5276
                else:
                    assert revisit["delivery_code"] == "MODEL_RAW_BYTES_EXHAUSTED"
                    assert revisit["undelivered_ranges"] == [[0, 2832]]
                    assert sum(len(row["text"].encode()) for row in windows) == 3228
                return tools_reply("return_result", {"summary": "The archive comparison is complete."})
            if long_case and step == 1:
                return tools_reply("read_cli", {"device": "CE", "command": parent_command,
                                                "purpose": "Collect an independent parent observation."})
            if not long_case and step == 1:
                [first, *rest] = cli_calls(role)
                return tools_reply(*first, *rest)
            if scenario == "scoping_budget" and step == 2:
                assert sum(len(row["text"].encode()) for row in windows) == 5662
                return tools_reply("inspect_evidence", {"request": {"operation": "list_observations"}})
            if scenario == "scoping_budget" and step == 3:
                assert sum(len(row["text"].encode()) for row in windows) <= 2530
                assert "submit_topology_update" in {item["function"]["name"] for item in wire["tools"]}
            return tools_reply("return_result", {"summary": "Scoping is complete."})
        if role == "general" and scenario == "four_archives":
            assert sorted(len(row["text"].encode()) for row in windows) == sorted(source_lengths)
            if step > 1:
                _, _, first_windows = decode(observed["general"][0])
                assert [row["observation_id"] for row in windows] == [
                    row["observation_id"] for row in first_windows
                ]
            if step == 1:
                return tools_reply("inspect_evidence", {"request": {"operation": "list_observations"}})
            if step == 2:
                return tools_reply("query_topology", {"mode": "LIST_DEVICES"})
            if step == 3:
                return tools_reply("submit_reasoning_update", {"hypotheses": [{
                    "ref": "local:h", "mechanism": "The symptoms may depend on CE's local route selection.",
                    "rationale": "The records describe different views whose implications need verification.",
                }]})
            if step == 4:
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "read", "observation_ids": [windows[-1]["observation_id"]],
                    "stream": "stdout", "byte_range": [0, windows[-1]["end_byte"]],
                }}, ("inspect_evidence", {"request": {"operation": "list_observations"}}))
            assert paired["call-0"]["evidence_access_feedback"]["status"] == "ALREADY_IN_CONTEXT"
        elif role == "general" and long_case:
            if step == 1:
                assert [row["text"] for row in windows] == [parent_body]
                return tools_reply("submit_reasoning_update", {"hypotheses": [{
                    "ref": "local:h", "mechanism": "CE's local configuration may account for the symptom.",
                    "rationale": "Verify the local operational and configured views.", "fault_targets": ["CE"],
                }]})
            if blocked and 2 <= step < 5:
                return tools_reply(
                    "inspect_evidence", {"request": {"operation": "list_observations"}}
                )
            if step == (5 if blocked else 2):
                if blocked:
                    assert payload["replanning"]
                    assert (
                        payload["decision_input"]["investigation_progress"][
                            "consecutive_no_progress"
                        ]
                        == 3
                    )
                return tools_reply(
                    "verify_open",
                    {
                        "goal": {
                            "mode": "full_mechanism",
                            "hypothesis": (payload["committed_hypothesis_refs"])[0],
                            "investigation_focus": "Do the local views support the mechanism?",
                        },
                        "targets": [{"device": "CE"}],
                        "cli_reads": [
                            {"device": "CE", "command": command}
                            for command in captures
                            if command != parent_command
                        ],
                    },
                )
            if blocked:
                tools = payload["available_tools"]
                assert "read_cli" not in tools
                if step == 6:
                    if scenario == "blocked_budget":
                        assert tools == ["abstain"] and payload["required_stop"] == "NO_PROGRESS"
                        assert not windows
                        return tools_reply(
                            "abstain", {"reason": "No new material fits the remaining quota."}
                        )
                    assert "inspect_evidence" in tools and not payload["final_turn"]
                    assert payload["feedback"]["execution_outcome"] in {"BLOCKED", "FAILED"}
                    assert not payload["feedback"].get("report_ref")
                    assert payload["decision_input"]["investigation_progress"][
                        "awaiting_evidence_confirmation"
                    ]
                    delivered = [row for row in windows if row["projection_source"] == "HANDOFF"]
                    expected_sizes = (
                        [2830, 3668] if scenario == "blocked_partial" else [2830, 3668, 4096]
                    )
                    assert sorted(len(row["text"].encode()) for row in delivered) == expected_sizes
                    if scenario == "blocked_partial":
                        assert captures[commands[1]][:128] not in json.dumps(wire)
                    if scenario == "blocked_cancel":
                        raise CancelledError
                    if scenario == "blocked_503":
                        return httpx.Response(503, json={"error": {"message": "fixture outage"}})
                    if scenario == "blocked_stale":
                        with SQLiteDomainStore(directory / "state.sqlite3").transaction() as tx:
                            scope = tx.scope(payload["context_pack"]["case_id"])
                            tx.replace_scope(
                                scope.model_copy(update={"revision": scope.revision + 1}),
                                expected_revision=scope.revision,
                            )
                    return tools_reply(
                        "inspect_evidence", {"request": {"operation": "list_observations"}}
                    )
                assert step == 7
                return tools_reply(
                    "abstain", {"reason": "The observations lack an independent assessment."}
                )
            report = payload["feedback"]
            assert report["status"] == "PROVISIONAL"
            assert len(report["material_refs"]) == 2
            first_payload = json.loads(observed["general"][0]["messages"][-1]["content"])
            assert windows[0]["receipt_id"] == first_payload["evidence_working_set"][0]["receipt_id"]
            assert windows[0]["text"] == parent_body and windows[0]["projection_source"] == "REPROJECT"
            expected_ranges = [(0, 1353), (0, 4096)]
            assert sorted((row["start_byte"], row["end_byte"])
                          for row in windows[1:]) == expected_ranges
            assert all(row["projection_source"] == "HANDOFF" for row in windows[1:])
        elif role == "verifier":
            if step == 1:
                [first, *rest] = cli_calls(role)
                return tools_reply(*first, *rest)
            if blocked:
                if step == 2:
                    rows = [row for row in payload["context"]["observation_summary"]
                            if row["raw_output_refs"][0]["captured_bytes"] in source_lengths]
                    assert len(rows) == 3
                    queries = [("inspect_evidence", {"request": {"operation": "inspect",
                               "ref": row["observation_id"]}}) for row in rows]
                    return tools_reply(*queries[0], *queries[1:])
                return tools_reply("submit_claims", {
                    "claims": [{
                        "ref": "local:unbound", "statement": "The comparison is established.",
                        "status": "PROVISIONAL", "basis_refs": ["ev:unavailable"],
                        "rationale": "An unresolved comparison.",
                    }],
                })
            if step == 2:
                rows = [row for row in payload["context"]["observation_summary"]
                        if row["raw_output_refs"][0]["captured_bytes"] in source_lengths]
                assert len(rows) == 2
                queries = [("inspect_evidence", {"request": {"operation": "inspect", "ref": row["observation_id"]}})
                           for row in rows]
                return tools_reply(*queries[0], queries[1], ("inspect_evidence", {
                    "request": {"operation": "inspect", "ref": "obs:unavailable"},
                }))
            if step == 3:
                assert sorted(row["end_byte"] for row in windows) == [1353, 4096]
                assert {window["tool_call_id"] for window in windows} == {"call-0", "call-1"}
                assert paired["call-2"]["evidence_access_feedback"]["status"] == "REJECTED"
                long = next(row for row in windows if row["end_byte"] == 4096)
                assert any(p["evidence_access_feedback"].get("archive_visibility", {}).get("unread") == [[4096, 4785]]
                           for p in paired.values())
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "inspect", "ref": long["observation_id"], "byte_range": [0, 6000],
                }})
            if step == 4:
                assert any(row["evidence_access_feedback"]["code"] == "RAW_OUTPUT_INVALID_RANGE"
                           and row["evidence_access_feedback"]["archive_range"]["max_window_bytes"] == 4096
                           for row in paired.values())
                if scenario == "long_closing":
                    long = next(row for row in windows if row["end_byte"] == 4096)
                    return tools_reply("inspect_evidence", {"request": {
                        "operation": "read", "observation_ids": [long["observation_id"]],
                        "stream": "stdout", "byte_range": [4096, 4785],
                    }})
            if step == (5 if scenario == "long_closing" else 4):
                long = next(row for row in windows if row["end_byte"] == 4096)
                other = next(row for row in windows if (
                    row["start_byte"] == 4096 if scenario == "long_closing"
                    else row["observation_id"] != long["observation_id"]
                ))
                receipts = ["receipt:" + row["receipt_id"] for row in (long, other)]
                if scenario == "long_closing":
                    return tools_reply("submit_claims", {"claims": [{
                        "ref": "local:joint", "statement": "Both portions describe the local view.",
                        "status": "PROVISIONAL", "basis_refs": receipts,
                        "rationale": "The two authorized archive windows bear on the proposition.",
                    }]})
                return tools_reply("report", {
                    "status": "PROVISIONAL", "basis_refs": receipts,
                    "rationale": "Two authorized reading windows bear on the scoped proposition.",
                })
            [claim] = [row for row in payload["context"]["cognition_graph"]["nodes"]
                       if row["kind"] == "claim"]
            if payload["execution_phase"] == "CLOSING":
                assert not windows
                assert {"report"} == {tool["function"]["name"] for tool in wire["tools"]}
                return tools_reply("report", {
                    "status": "PROVISIONAL", "basis_refs": [claim["ref"]],
                    "rationale": "The committed local claim retains two previously delivered windows.",
                    "incomplete": True,
                })
            assert step < 9
            return tools_reply("inspect_evidence", {"request": {
                "operation": "inspect", "ref": windows[0]["observation_id"],
                "byte_range": [windows[0]["start_byte"], windows[0]["end_byte"]],
            }})
        return tools_reply("abstain", {"reason": "The fixture does not establish a definitive cause."})

    def checked_provider(request):
        try:
            return provider(request)
        except Exception as exc:
            request_failures.append(exc)
            raise

    client = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: client(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(checked_provider)),
    ))
    monkeypatch.setattr(runner.CTBenchClient, "_request", replay)
    with pytest.raises(CancelledError) if scenario == "blocked_cancel" else nullcontext():
        exit_code = runner.main(
            [
                str(question),
                "--run-dir",
                str(directory),
                "--dotenv",
                str(dotenv),
                "--model",
                "fixture",
            ]
        )
    (directory / "sdk-wire.json").write_text(json.dumps(observed, indent=2))
    if request_failures:
        raise request_failures[0]
    interrupted = scenario in {"blocked_503", "blocked_cancel", "blocked_stale"}
    if scenario != "blocked_cancel":
        assert exit_code == (2 if interrupted else 0)
        result = json.loads((directory / "run.json").read_text())
        assert result["status"] == ("FAILED" if interrupted else "ABSTAINED")
    store = SQLiteDomainStore(directory / "state.sqlite3", read_only=True)
    with store.transaction(write=False) as tx:
        [case_id] = tx.case_ids()
        trace = tx.diagnosis_events(case_id)
        _, budget = tx.budget(case_id, "VERIFICATION")
        spans = tx.spans(case_id)
    dispatched = [row["payload"] for row in trace if row["kind"] == "evidence_working_set_dispatched"]
    assert sum(row["charged_bytes"] for row in dispatched) == budget.used[BudgetResource.MODEL_RAW_BYTES]
    if scenario == "four_archives":
        assert len(observed["general"]) == 5
        assert sum(row["raw_bytes"] for row in dispatched if row["actor"].startswith("diagnosis.general")) == 30300
    if blocked:
        assert not spans
        [report] = [row["payload"] for row in trace if row["kind"] == "verification_report"]
        assert report["execution_outcome"] in {"BLOCKED", "FAILED"} and not report["agent_reported"]
        assert not report.get("report_ref")
        deliveries = [row["payload"] for row in trace if row["kind"] == "evidence_window_delivered"]
        child = {row["observation_id"]: row["receipt_id"] for row in deliveries
                 if row["actor"] == report["assignment_ref"]}
        parent = [row for row in deliveries if row["actor"].startswith("diagnosis.general")
                  and row["observation_id"] in child]
        settlements = [row["payload"] for row in trace if row["kind"] == "diagnosis_progress"]
        if interrupted or scenario == "blocked_budget":
            assert not parent and len(observed["general"]) == 6
            assert settlements[-1]["consecutive_no_progress"] == 4
            assert settlements[-1]["new_confirmed_coverage_bytes"] == 0
        else:
            assert len(parent) == (2 if scenario == "blocked_partial" else 3)
            assert all(row["receipt_id"] != child[row["observation_id"]] for row in parent)
            assert [
                (row["consecutive_no_progress"], row["new_confirmed_coverage_bytes"])
                for row in settlements[-2:]
            ] == [(0, 6498 if scenario == "blocked_partial" else 10594), (1, 0)]
        assert len([row for row in trace if row["kind"] == "diagnosis_replanning"]) == 1
    elif long_case:
        assert not spans
        [report] = [row["payload"] for row in trace if row["kind"] == "verification_report"]
        assert report["conclusion"] == "PROVISIONAL"
        window_receipts = {
            "receipt:" + row["payload"]["receipt_id"]: row["payload"]
            for row in trace if row["kind"] == "evidence_window_delivered"
            and row["payload"]["actor"] == report["assignment_ref"]
        }
        ranges = {(window_receipts[pin["ref"]]["start_byte"], window_receipts[pin["ref"]]["end_byte"])
                  for pin in report["material"]}
        assert ranges == ({(0, 4096), (4096, 4785)} if scenario == "long_closing"
                          else {(0, 4096), (0, 1353)})
        assert any(row["kind"] == "verification_report_delivered" for row in trace)
