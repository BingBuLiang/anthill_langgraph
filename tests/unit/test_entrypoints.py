"""Offline scenario preview and input validation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.entrypoints.cli import main


def scenario_file(tmp_path: Path, **task) -> Path:
    path = tmp_path / "case.json"
    path.write_text(
        json.dumps({"scenario_id": "scenario:f1", "task": {"id": 1, **task}}),
        encoding="utf-8",
    )
    return path


def test_doctor_reports_python_and_packages(capsys) -> None:
    assert main(["doctor"]) == 0

    out = capsys.readouterr().out
    assert out.startswith("Python: ")
    assert "pydantic: " in out
    assert "openai: " in out


def test_pipeline_options_run_without_subcommand(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    scenario = scenario_file(tmp_path, question="Destination unreachable")
    assert main(["--input",str(scenario)]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "PREVIEW_ONLY"
    with pytest.raises(SystemExit):
        main(["--input",str(scenario),"--execute"])


def test_preview_prints_command_without_lab(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)

    code = main(
        [
            "diagnose",
            "--input",
            str(scenario_file(tmp_path, question="Destination unreachable")),
            "--request-device",
            "CE",
            "--request-device",
            "CE",
            "--request-device",
            "ISP",
            "--exclude-fault-target",
            "ISP",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "PREVIEW_ONLY"
    assert set(payload["command"]["requested_read_devices"]) == {"CE", "ISP"}
    assert payload["command"]["excluded_fault_targets"] == ["ISP"]
    # 种子不再是入口参数：它由任务解释从 g/eta 派生。
    assert "scope_seeds" not in payload["command"]
    assert payload["interpretation"]["goal"]["symptoms"][0]["description"] == (
        "Destination unreachable"
    )
    # 预览阶段还没有连接实验，因此生效策略必须显式标为待核定。
    assert payload["effective_policy"] == "PENDING_HOST_RESOLUTION"


def test_blank_question_stops_before_execution(tmp_path, capsys) -> None:
    path = tmp_path / "bad.json"
    path.write_text('{"scenario_id":"scenario:f1","task":{"question":"   "}}', encoding="utf-8")

    code = main(["diagnose", "--input", str(path), "--request-device", "CE"])

    assert code == 2
    assert "must not be blank" in capsys.readouterr().err


def test_missing_input_file_is_reported(tmp_path, capsys) -> None:
    code = main(["diagnose", "--input", str(tmp_path / "absent.json"), "--request-device", "CE"])

    assert code == 2
    assert "anthill:" in capsys.readouterr().err


def test_retired_plan_flag_is_rejected_before_database_open(tmp_path):
    from anthill.entrypoints.cli import build_parser

    state_db = tmp_path / "case.db"
    with pytest.raises(SystemExit) as rejected:
        build_parser().parse_args([
            "diagnose", "--input", "scenario.json", "--execute",
            "--state-db", str(state_db), "--plan", "archived-plan.json",
        ])
    assert rejected.value.code == 2
    assert not state_db.exists()
