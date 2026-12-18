"""Run the real CLI, provider serialization and on-disk Case Runtime using MockTransport."""

import asyncio
import json
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest

from anthill.entrypoints import cli
from anthill.entrypoints.application import VerificationCaseApplication
from anthill.entrypoints.input import StartDiagnosisCommand
from anthill.entrypoints.pipeline import load_pipeline_config
from anthill.entrypoints.replay import export_replay
from anthill.host import loop
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore

CASE = "case:offline-entry"
SCOPING = "diagnosis.scoping"
GENERAL = "diagnosis.general"


class OfflineNetwork:
    directory = SimpleNamespace(
        lab_name="documents", devices=frozenset({"EXAMPLE"}),
    )
    inventory_source_ref = "inventory:offline"
    snapshot = SimpleNamespace(config_epoch="fixture:config", state_epoch="fixture:state")

    async def connect(self):
        return self

    def with_raw_outputs(self, outputs):
        return self

    def gateway(self, **kwargs):
        return None  # No executable reads in this communication-only environment.


def _run(monkeypatch, tmp_path, capsys, *, interruption=None, conclude=False, question=None):
    dotenv = tmp_path / ".env"
    dotenv.write_text("")
    state = tmp_path / "state.db"
    scenario = tmp_path / "case.json"
    scenario.write_text(json.dumps({
        "scenario_id": "offline-entry",
        "task": {"id": 1, "question": question or "Destination 192.0.2.10 is unreachable from EXAMPLE."},
    }))
    for key, value in {
        "ANTHILL_DIAGNOSE": "1",
        "OPENAI_API_KEY": "unused-offline-key",
        "OPENAI_BASE_URL": "https://offline.invalid/v1",
        "ANTHILL_MODEL_CONTEXT_TOKENS": "8192",
    }.items():
        monkeypatch.setenv(key, value)



    wires = []
    counts = Counter()

    async def mock(request):
        body = json.loads(request.content)
        context = json.loads(body["messages"][-1]["content"])
        if "capability" in context:
            capability = context["capability"]
            menu = {tool["function"]["name"] for tool in body["tools"]}
            assert not {"read_cli", "read_network_state", "list_commands"} & menu
            wires.append(context)
            counts[capability] += 1
            if capability == SCOPING:
                if "handoff" not in context:
                    name, args = "wait", {}
                else:
                    name, args = "handoff", {"receiver": GENERAL, "references": []}
            else:
                assert capability == GENERAL
                if interruption in {"terminal", "cancel"} and counts[GENERAL] == 1:
                    name, args = "request", {"receiver": SCOPING, "instruction": "Review the draft."}
                elif interruption == "cancel" and counts[GENERAL] == 2:
                    [request_id] = context["outbound"]
                    name, args = "cancel_request", {"request_id": request_id}
                elif conclude and counts[GENERAL] == 1 + (interruption == "terminal"):
                    name, args = "save_diagnosis", {
                        "kind": "ABSTAIN",
                        "reason": "No evidence was available to establish a cause.",
                    }
                elif conclude:
                    from test_runtime_evaluation import feedback_from_wire

                    [proposal] = feedback_from_wire(context, body)
                    name, args = "finish_diagnosis", {
                        "note": "End without an asserted cause.",
                        "results": [proposal["result"]],
                    }
                else:
                    name, args = "wait", {}
        else:
            # Preserve deterministic interpretation when the fixture needs only advisory hints.
            name, args = "interpret_task", {}
        actions = [(name, args)]
        if name == "handoff":
            actions.append(("wait", {}))
        return httpx.Response(200, json={
            "id": "offline", "model": "mock", "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [
                    {"id": f"call-{index}", "type": "function",
                     "function": {"name": action, "arguments": json.dumps(arguments)}}
                    for index, (action, arguments) in enumerate(actions)
                ],
            }}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        })

    class MockClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(mock)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)
    def model(trace,roles):
        return OpenAIStructuredModel(trace,api_key="unused-offline-key",base_url="https://offline.invalid/v1",
                                      model=None,roles=roles,context_limit_tokens=8192,
                                      provider_input_token_count=lambda *_: 100)
    def app():
        return VerificationCaseApplication(environment=OfflineNetwork(),domain_store=SQLiteDomainStore(state),
                                           model_factory=model,allow_model_raw_output=True)
    command = StartDiagnosisCommand(case_id=CASE,question=json.loads(scenario.read_text())["task"]["question"])
    if interruption:
        with monkeypatch.context() as fault:
            if interruption == "before":
                submit = loop.dispatch

                def fail_before_commit(*args, **kwargs):
                    result = submit(*args, **kwargs)
                    if not args[0].handoff_count(CASE):
                        return result
                    raise RuntimeError("interrupted around handoff commit")

                fault.setattr(loop, "dispatch", fail_before_commit)
            else:
                end = DomainTransaction.end_turn

                def fail_after_commit(self, case_id, turn):
                    end(self, case_id, turn)
                    if interruption == "cancel" and any(
                        e["name"] == "cancel_request" for e in self.actions(case_id, turn)
                    ):
                        raise RuntimeError("interrupted around cancel commit")
                    if (interruption == "after" and self.handoff_count(case_id)) or self.get(case_id).status == "ABSTAINED":
                        raise RuntimeError("interrupted around handoff commit")

                fault.setattr(DomainTransaction, "end_turn", fail_after_commit)
            with pytest.raises(RuntimeError, match="interrupted around (handoff|cancel) commit"):
                asyncio.run(app().start(command))
        with SQLiteDomainStore(state, read_only=True).transaction(write=False) as tx:
            assert tx.handoff_count(CASE) == int(interruption != "before")
            expected = "ABSTAINED" if interruption == "terminal" else "RUNNING"
            assert tx.get(CASE).status == expected
            if interruption == "terminal":
                assert tx.relations(CASE)
            if interruption == "cancel":
                assert not tx.relations(CASE)
                [(_, notice)] = tx.pending(CASE, wires[0]["instance_handle"])
                assert notice["outcome"] == "CANCELLED" and tx.instances(CASE)[tx.execution(CASE)[0]]["turn"]
        if interruption == "terminal":
            def forbidden(*args, **kwargs):
                pytest.fail("Terminal cleanup must not instantiate any live backend")
            monkeypatch.setattr(OfflineNetwork, "connect", forbidden)
            monkeypatch.delenv("OPENAI_API_KEY")
        result = asyncio.run(app().recover_diagnosis(CASE))
    else:
        result = asyncio.run(app().start(command)).model_dump(mode="json")
    assert cli.main(["resume","--export-graphs","--state-db",str(state),"--case-id",CASE]) == 0
    export_replay(load_pipeline_config(dotenv),state,CASE,tmp_path)
    capsys.readouterr()
    return state,result,wires


def test_created_checkpoint_replays_without_provider(tmp_path, capsys):
    from anthill.case.records import CaseRecord, TaskContract
    from anthill.entrypoints.interpretation import draft_interpretation
    from anthill.host.runtime import persist_initial
    from anthill.network.environment import deployment_inventory

    path = tmp_path / "state.db"
    question = "Destination 192.0.2.10 is unreachable from EXAMPLE."
    task = TaskContract(question=question, goal=draft_interpretation(question).require_goal().goal,
                        readable_devices={"EXAMPLE"}, allowed_operations={"READ_CLI"})
    persist_initial(SQLiteDomainStore(path), CaseRecord(case_id=CASE, task=task),
                    deployment_inventory(OfflineNetwork()), [{"kind": "initialized"}])
    with SQLiteDomainStore(path, read_only=True).transaction(write=False) as tx:
        assert tx.execution(CASE) == (None, None)
        case = tx.get(CASE)
        assert case.case_id == CASE and case.status == "CREATED"
        assert case.task.readable_devices == {"EXAMPLE"}
        assert case.task.question == "Destination 192.0.2.10 is unreachable from EXAMPLE."
        assert tx.inventories(CASE)[0].source_ref == "inventory:offline"
        assert not tx.topology(CASE).nodes and not tx.topology(CASE).edges
    assert cli.main(["resume", "--diagnosis", "--case-id", CASE, "--state-db", str(path)]) == 0
    restored = json.loads(capsys.readouterr().out)
    assert restored["checkpoint_status"] == "INCOMPLETE"
    assert restored["events"][0]["kind"] == "initialized"


def test_scoping_and_general_receive_full_question_as_task(monkeypatch, tmp_path, capsys):
    symptoms = (
        "Destination 192.0.2.10 is unreachable from EXAMPLE, root cause analysis.\n"
        "Destination 192.0.2.11 is unreachable from EXAMPLE."
    )
    question = symptoms + "\nRoute fault output format: fault node;destination IP;fault root cause."
    path, _, wires = _run(monkeypatch, tmp_path, capsys, question=question)
    assert [(wire["capability"], wire["task"]) for wire in wires] == [
        (SCOPING, question), (SCOPING, question), (GENERAL, question), (GENERAL, question),
    ]
    with SQLiteDomainStore(path, read_only=True).transaction(write=False) as tx:
        assert tx.get(CASE).task.question == question


def test_cli_turns_and_exports_follow_committed_root_handoff(monkeypatch, tmp_path, capsys):
    path, result, wires = _run(monkeypatch, tmp_path, capsys)
    assert result["status"] == "STOPPED"
    assert result["diagnosis_result"] is None
    assert result["termination"]["reason_code"] == "GLOBAL_QUIESCENCE", result["diagnosis_trace"]
    assert [wire["capability"] for wire in wires] == [SCOPING, SCOPING, GENERAL, GENERAL]
    with SQLiteDomainStore(path, read_only=True).transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1
        owner, _ = tx.execution(CASE)
        assert owner == wires[-1]["instance_handle"]
        assert {r["capability"] for r in tx.instances(CASE).values()} == {SCOPING, GENERAL}
        assert tx.instances(CASE)[wires[0]["instance_handle"]]["capability"] == SCOPING
        assert not tx.relations(CASE)
    assert cli.main(["resume", "--diagnosis", "--case-id", CASE, "--state-db", str(path)]) == 0
    restored = json.loads(capsys.readouterr().out)
    assert restored["checkpoint_status"] == "COMPLETE"
    [handoff] = [m for m in restored["messages"] if m["primitive"] == "HANDOFF"]
    assert handoff["sender"] == wires[0]["instance_handle"]
    event_sequence = next(i for i, event in enumerate(restored["events"], 1)
                          if event.get("kind") == "sent"
                          and event.get("message_id") == handoff["message_id"])
    assert any(event_sequence in row["confirmed"] and row["recipient"] == owner
               for row in restored["deliveries"])
    assert restored["budgets"]["execution"]["used"]["LLM_CALL"] >= len(wires)
    assert (tmp_path / "cognition_graph.json").is_file()
    trajectory = json.loads((tmp_path / "multi_agent_trace.json").read_text())
    assert trajectory["events"][-1]["kind"] == "stopped"
    assert {(e["agent_id"], e["role"], e["task_id"]) for e in trajectory["events"]
            if e["kind"] == "invoked"} == {
        (handoff["sender"], SCOPING, None), (owner, GENERAL, "T0"),
    }


@pytest.mark.parametrize("interruption", ["before", "after"])
def test_cli_restart_recovers_single_handoff(monkeypatch, tmp_path, capsys, interruption):
    monkeypatch.delenv("ANTHILL_TRACE_REPLAY_ENABLED", raising=False)
    path, result, wires = _run(monkeypatch, tmp_path, capsys, interruption=interruption)
    assert (tmp_path / "trace_replay.html").is_file()
    assert [wire["capability"] for wire in wires] == [SCOPING, SCOPING, GENERAL, GENERAL]
    assert result["checkpoint_status"] == "COMPLETE"
    assert result["termination"]["reason_code"] == "GLOBAL_QUIESCENCE"
    assert sum(event["kind"] == "runtime_epochs" for event in result["events"]) == 1
    [handoff] = [row for row in result["messages"] if row["primitive"] == "HANDOFF"]
    assert handoff["receiver"] == wires[2]["instance_handle"]
    with SQLiteDomainStore(path, read_only=True).transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1 and len(tx.instances(CASE)) == 2
        assert tx.execution(CASE)[0] == handoff["receiver"] != GENERAL
        assert tx.instances(CASE)[handoff["sender"]]["task_id"] is None
        assert tx.instances(CASE)[handoff["receiver"]]["task_id"] == "T0"
        assert set(tx.tasks(CASE)) == {"T0"}
        assert not tx.relations(CASE)



def test_cli_commits_formal_abstention_from_catalogued_candidate(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("ANTHILL_TRACE_REPLAY_ENABLED", raising=False)
    path, result, wires = _run(monkeypatch, tmp_path, capsys, conclude=True)
    assert '"decision":"abstain"' in (tmp_path / "trace_replay.html").read_text()
    assert len(wires) == 4
    assert result["status"] == "ABSTAINED"
    assert result["diagnostic_decision"] == "abstain"
    assert result["termination"]["kind"] == "finished"
    assert not any(e["kind"] == "stopped" for e in result["diagnosis_trace"])
    assert cli.main(["resume", "--diagnosis", "--case-id", CASE, "--state-db", str(path)]) == 0
    restored = json.loads(capsys.readouterr().out)
    assert restored["diagnosis_result"] == result["diagnosis_result"]
    assert restored["rendered_answer"] == result["rendered_answer"]


def test_cli_recovers_terminal_cleanup_without_lab_or_provider(monkeypatch, tmp_path, capsys):
    path, result, _ = _run(monkeypatch, tmp_path, capsys, interruption="terminal", conclude=True)
    assert result["checkpoint_status"] == "COMPLETE"
    assert result["execution_status"] == "ABSTAINED"
    assert not any(event["kind"] == "runtime_epochs" for event in result["events"])
    [closed] = [event for event in result["events"] if event["kind"] == "closed"]
    assert closed["outcome"] == "CANCELLED"
    assert result["diagnosis_result"] is not None
    with SQLiteDomainStore(path, read_only=True).transaction(write=False) as tx:
        assert not tx.relations(CASE)
        assert all(row["status"] == "DONE" and not row["turn"]
                   for row in tx.instances(CASE).values())
        assert sum(event["kind"] == "finished" for event in tx.diagnosis_events(CASE)) == 1
        assert {r["capability"] for r in tx.instances(CASE).values()} == {SCOPING, GENERAL}


def test_t35_cli_recovers_cancel_and_replays_single_system_receipt(monkeypatch, tmp_path, capsys):
    path, result, wires = _run(monkeypatch, tmp_path, capsys, interruption="cancel")
    assert result["termination"]["reason_code"] == "GLOBAL_QUIESCENCE"
    [receipt] = [e["system"] for w in wires if w["capability"] == SCOPING
                 for e in w["events"] if "system" in e]
    assert receipt["outcome"] == "CANCELLED" and receipt["reason_code"] == "CALLER_CANCELLED"
    assert cli.main(["resume", "--diagnosis", "--case-id", CASE, "--state-db", str(path)]) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["checkpoint_status"] == "COMPLETE" and not replay["open_requests"]
    assert [m["primitive"] for m in replay["messages"]] == ["HANDOFF", "REQUEST"]
    assert receipt["request_id"] == replay["messages"][1]["message_id"]
    assert [e for e in replay["events"] if e["kind"] == "closed"] == [receipt]
    [action] = [e for e in replay["events"] if e.get("name") == "cancel_request"]
    assert action["outcome"] == "ACCEPTED"
    seq = replay["events"].index(receipt) + 1
    assert sum(seq in e["confirmed"] for e in replay["deliveries"] if e["recipient"] == wires[0]["instance_handle"]) == 1
    assert cli.main(["resume", "--export-graphs", "--case-id", CASE, "--state-db", str(path)]) == 0
    trace = json.loads((tmp_path / "multi_agent_trace.json").read_text())
    [step] = [row for row in trace["events"] if row["kind"] == "closed"]
    assert step["source_sequence"] == seq and "CALLER_CANCELLED" in step["detail"]


def test_disabled_replay_skips_export(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ANTHILL_TRACE_REPLAY_ENABLED", "false")
    _run(monkeypatch, tmp_path, capsys)
    assert not (tmp_path / "trace_replay.html").exists()
    assert (tmp_path / "cognition_graph.json").is_file()


def test_failed_replay_keeps_terminal_result(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ANTHILL_TRACE_REPLAY_ENABLED", "true")
    (tmp_path / "trace_replay.html").mkdir()
    _, result, _ = _run(monkeypatch, tmp_path, capsys, conclude=True)
    assert result["diagnostic_decision"] == "abstain"


@pytest.mark.parametrize(("change", "code"), [
    ("deployment", "RECOVERY_DEPLOYMENT_CHANGED"),
    ("policy", "RECOVERY_POLICY_CHANGED"),
    ("exclusion", "RECOVERY_POLICY_CHANGED"),
    ("provider", "RECOVERY_PROVIDER_BOUND_CHANGED"),
])
async def test_active_recovery_rechecks_execution_boundaries(tmp_path, change, code):
    from anthill.case.records import CaseRecord, TaskContract
    from anthill.contracts.errors import ContractViolation
    from anthill.entrypoints.interpretation import draft_interpretation
    from anthill.host.policy import HostPolicy
    from anthill.network.environment import deployment_inventory

    network = OfflineNetwork()
    store = SQLiteDomainStore(tmp_path / "recovery.db")
    text = "Destination is unreachable from EXAMPLE."
    task = TaskContract(question=text, goal=draft_interpretation(text).require_goal().goal,
                        readable_devices={"EXAMPLE"}, allowed_operations={"READ_CLI"})
    case = CaseRecord(case_id=CASE, task=task)
    from anthill.case.records import CaseStatus

    with store.transaction() as tx:
        tx.create(case)
        tx.append_inventory(CASE, deployment_inventory(network))
        tx.replace(case.advance(CaseStatus.RUNNING), 0)
        owner = tx.add_instance(CASE, SCOPING, fingerprint="fixture")
        tx.initialize_execution(CASE, owner, {"token_bound": 64})
    if change == "deployment":
        network.inventory_source_ref = "inventory:replacement"
    policy = HostPolicy(readable_devices=set() if change == "policy" else {"EXAMPLE"},
                        allowed_operations={"READ_CLI"},
                        excluded_fault_targets={"example"} if change == "exclusion" else set())
    app = VerificationCaseApplication(
        environment=network, domain_store=store, host_policy=policy,
        model_factory=lambda *_: SimpleNamespace(token_bound=65 if change == "provider" else 64),
    )
    with pytest.raises(ContractViolation, match=code):
        await app.recover_diagnosis(CASE)
    with store.transaction(write=False) as tx:
        assert tx.get(CASE).status == CaseStatus.RUNNING
        assert not tx.diagnosis_events(CASE)


def test_failed_runtime_initialization_rolls_back_all_authorities(tmp_path):
    from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
    from anthill.host.runtime import persist_initial
    from anthill.network.environment import deployment_inventory

    store = SQLiteDomainStore(tmp_path / "state.db")
    task = TaskContract(question="why?", goal=DiagnosisGoal.single_symptom("why?"),
                        readable_devices={"EXAMPLE"})
    case = CaseRecord(case_id=CASE, task=task)
    inventory = deployment_inventory(OfflineNetwork())

    def fail(tx):
        assert tx.get(CASE) == case and tx.inventories(CASE) == (inventory,)
        assert tx.diagnosis_events(CASE)[0]["kind"] == "initialized"
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        persist_initial(store, case, inventory, [{"kind": "initialized"}], initialize=fail)
    with store.transaction(write=False) as tx:
        with pytest.raises(KeyError):
            tx.get(CASE)
        assert not tx.inventories(CASE) and not tx.diagnosis_events(CASE)
