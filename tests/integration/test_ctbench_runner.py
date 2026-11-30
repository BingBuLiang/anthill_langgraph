"""Stage selection and repair-only preflight for the CTBench Q1 command."""

import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from xml.etree.ElementTree import parse

import pytest
from test_direct_conclude_e2e import DirectConclusionModel
from test_p4_a_1_vertical_slices import _app

from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.commands import StartDiagnosisCommand
from anthill.contracts.enums import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.ctbench import CTBenchCase

ROOT = Path(__file__).resolve().parents[2]
SPEC = spec_from_file_location("ctbench_runner", ROOT / "scripts/run_ctbench.py")
assert SPEC is not None and SPEC.loader is not None
runner = module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


@pytest.mark.parametrize(("diagnose", "repair"), [(True, True), (True, False), (False, True)])
def test_runner_selects_stages_from_dotenv(tmp_path, monkeypatch, diagnose, repair):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        f"ANTHILL_DIAGNOSE={diagnose}\nANTHILL_REPAIR={repair}\n",
    )
    monkeypatch.delenv("ANTHILL_DIAGNOSE", raising=False)
    monkeypatch.delenv("ANTHILL_REPAIR", raising=False)
    received = []

    def capture(args, _root, _config, **stages):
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
    case_id = runner.Q1_CASE_PREFIX + "incomplete"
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

    class MissingFieldsFirst(DirectConclusionModel):
        async def propose(self, role, instructions, payload, schema):
            if role == "diagnosis.general" and self.calls == 2:
                feedback = payload["admission_feedback"]
                assert feedback["code"] == "CTBENCH_ANSWER_FIELDS"
                assert "fault_reason is required" in feedback["reason"]
            turn = await super().propose(role, instructions, payload, schema)
            if role == "diagnosis.general" and self.calls == 3:
                data = turn.model_dump(mode="json")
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
    assert result.diagnosis_result is not None and model.calls == 3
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
