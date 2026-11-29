"""Stage selection and repair-only preflight for the CTBench Q1 command."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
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
