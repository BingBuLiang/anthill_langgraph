r"""入口层单元测试：不需要 Docker、不需要模型、不需要 LangGraph 运行。

覆盖：`doctor`、预览模式、输入校验、设备去重、提案文件解析，以及
``--execute`` 在配置缺失时的显式失败。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.entrypoints.bootstrap import build_application
from anthill.entrypoints.cli import main
from anthill.entrypoints.input import read_verification_plans
from anthill.network.containerlab import LabConfigurationError

_ENV_KEYS = (
    "ANTHILL_NETWORK_MODE",
    "ANTHILL_CONTAINERLAB_NAME",
    "ANTHILL_DOCKER_ENDPOINT",
    "ANTHILL_DOCKER_ENGINE_ID",
    "ANTHILL_DOCKER_CLI",
)


def scenario_file(tmp_path: Path, **task) -> Path:
    path = tmp_path / "case.json"
    path.write_text(
        json.dumps({"scenario_id": "scenario:f1", "task": {"id": 1, **task}}),
        encoding="utf-8",
    )
    return path


def plan_file(tmp_path: Path, *, prefix: str = "10.10.10.0/24"):
    path = tmp_path / "plan.json"
    path.write_text(
        json.dumps(
            {"action": {
                "kind": "EVALUATE",
                "claims": [
                    {
                        "role": "DECISIVE",
                        "relevance": "Decide whether the prefix is in the Loc-RIB.",
                        "claim": {
                            "predicate": "EXISTS",
                            "subject": {
                                "object_type": "BGP_ROUTE",
                                "identity": {
                                    "device": "CE",
                                    "vrf": "default",
                                    "afi_safi": "ipv4",
                                    "table": "loc_rib",
                                    "prefix": prefix,
                                },
                            },
                            "scope": {"device": "CE"},
                        },
                    }
                ],
            }}
        ),
        encoding="utf-8",
    )
    return path


def test_doctor_reports_python_and_packages(capsys) -> None:
    assert main(["doctor"]) == 0

    out = capsys.readouterr().out
    assert out.startswith("Python: ")
    assert "pydantic: " in out
    assert "langgraph: " in out


def test_pipeline_options_run_without_subcommand(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHILL_DIAGNOSE", raising=False)
    monkeypatch.delenv("ANTHILL_REPAIR", raising=False)
    (tmp_path / ".env").write_text("ANTHILL_DIAGNOSE=false\nANTHILL_REPAIR=false\n")
    scenario = scenario_file(tmp_path, question="Destination unreachable")
    assert main(["--execute", "--live-agents", "--input", str(scenario)]) == 0
    assert "diagnosis and repair are both disabled" in capsys.readouterr().out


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


def test_invalid_plan_file_is_rejected(tmp_path, capsys) -> None:
    path = tmp_path / "bad-plan.json"
    path.write_text(
        '[{"action": {"kind": "STOP", "reason": "done"}, "unexpected": true}]', encoding="utf-8"
    )

    code = main(
        [
            "diagnose",
            "--input",
            str(scenario_file(tmp_path)),
            "--plan",
            str(path),
            "--request-device",
            "CE",
        ]
    )

    assert code == 2
    assert "anthill:" in capsys.readouterr().err


def test_read_verification_plans_accepts_single_object_and_rejects_empty(tmp_path) -> None:
    single = plan_file(tmp_path)
    plans = read_verification_plans(single)
    assert len(plans) == 1
    assert plans[0].action.kind == "EVALUATE"
    assert plans[0].action.claims[0].role == "DECISIVE"

    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="no proposals"):
        read_verification_plans(empty)


def test_bootstrap_requires_deployed_lab_configuration(tmp_path, monkeypatch) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    missing = tmp_path / "missing.env"

    with pytest.raises(LabConfigurationError, match="missing"):
        build_application(plans=read_verification_plans(plan_file(tmp_path)), dotenv_path=missing)


def test_bootstrap_builds_application_from_dotenv(tmp_path, monkeypatch) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    path.write_text(
        "ANTHILL_NETWORK_MODE=containerlab\n"
        "ANTHILL_CONTAINERLAB_NAME=ebgp-evidence-p0\n"
        "ANTHILL_DOCKER_ENDPOINT=unix:///Users/someone/.colima/default/docker.sock\n",
        encoding="utf-8",
    )

    app = build_application(plans=read_verification_plans(plan_file(tmp_path)), dotenv_path=path)

    assert hasattr(app, "start")
