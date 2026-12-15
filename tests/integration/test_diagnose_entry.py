"""Preview and recovery modes never attach to a network."""
import json
from pathlib import Path
import pytest
from anthill.entrypoints.cli import main

_DEFAULT_QUESTION = "Destination 10.9.9.9 is unreachable from CE."

def write_scenario(tmp_path: Path, question: str = _DEFAULT_QUESTION) -> Path:
    path = tmp_path / "case.json"
    path.write_text(
        json.dumps({"scenario_id": "scenario:f1", "task": {"id": 1, "question": question}}),
        encoding="utf-8",
    )
    return path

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


@pytest.mark.parametrize("options", [
    [], ["--execute", "--diagnosis"], ["--diagnosis", "--export-graphs"],
])
def test_resume_rejects_invalid_mode_before_opening_database(
    tmp_path, capsys, monkeypatch, options,
):
    def unexpected(*args, **kwargs):
        pytest.fail("An invalid recovery mode must fail in argument parsing")

    monkeypatch.setattr("anthill.entrypoints.cli.SQLiteDomainStore", unexpected)
    with pytest.raises(SystemExit) as exc:
        main(["resume", "--case-id", "case:entry-test", "--state-db",
              str(tmp_path / "state.db"), *options])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    if "--execute" in options:
        assert "unrecognized arguments: --execute" in error
        return
    assert "usage: anthill resume" in error
    for mode in ("--diagnosis", "--export-graphs"):
        assert mode in error
