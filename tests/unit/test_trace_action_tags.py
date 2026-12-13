import pytest

from anthill.infrastructure.diagnosis_trace import DiagnosisTrace, derive_trace_action_tag
from anthill.entrypoints.bootstrap import build_application


@pytest.mark.parametrize(
    ("kind", "payload", "expected"),
    [
        ("scoping_started", {}, "SCOPING.PLAN_SCOPE"),
        ("scoping_turn", {"action": "READ_CLI"}, "SCOPING.EXPLORE_EVIDENCE"),
        ("scoping_read_admitted", {}, "SCOPING.EXPLORE_EVIDENCE"),
        ("diagnosis_turn", {"action": {"kind": "READ_NETWORK"}},
         "DIAGNOSIS.EXPLORE_EVIDENCE"),
        ("diagnosis_turn", {"action": {"kind": "REVISE_SCOPE"}}, "DIAGNOSIS.ANALYZE_EVIDENCE"),
        ("diagnosis_turn", {"decision": "CONCLUDE"}, "DIAGNOSIS.CONCLUDE"),
        ("diagnosis_turn", {"action": {"kind": "ABSTAIN"}}, "DIAGNOSIS.ABSTAIN"),
        ("diagnosis_correction", {}, "DIAGNOSIS.RECOVER"),
        ("diagnosis_stopped", {"status": "ABSTAINED", "terminal_action": "ABSTAIN"}, "DIAGNOSIS.ABSTAIN"),
        ("diagnosis_stopped", {"status": "ABSTAINED"}, None),
        ("scoping_turn", {"status": "REJECTED"}, None),
        ("llm_finished", {"action": "CONCLUDE"}, None),
        ("diagnosis_turn", {"action": {"kind": "UNKNOWN"}}, None),
    ],
)
def test_derive_trace_action_tag(kind, payload, expected):
    assert derive_trace_action_tag(kind, payload) == expected


@pytest.mark.parametrize("enabled", [False, True])
def test_trace_action_tags_are_optional(enabled):
    trace = DiagnosisTrace("case-1", None, trace_action_tags=enabled)
    payload = {"action": {"kind": "READ_CLI"}, "decision": "CONTINUE"}
    trace.append("diagnosis_turn", payload)
    trace.append("unclassified", {})
    event, other = trace.events
    assert event["payload"] == payload
    assert set(event) == {"kind", "recorded_at", "payload"} | (
        {"action_tag"} if enabled else set()
    )
    if enabled:
        assert event["action_tag"] == "DIAGNOSIS.EXPLORE_EVIDENCE"
    assert "action_tag" not in other
    assert "action_tag" not in payload


def test_trace_action_tags_configuration(monkeypatch, tmp_path):
    monkeypatch.setattr("anthill.entrypoints.bootstrap.LabEnvironment.from_env", lambda **_: None)
    dotenv = tmp_path / ".env"
    dotenv.write_text("TRACE_ACTION_TAGS=1\n")
    monkeypatch.delenv("TRACE_ACTION_TAGS", raising=False)
    assert build_application(dotenv_path=dotenv)._trace_action_tags is True
    monkeypatch.setenv("TRACE_ACTION_TAGS", "0")
    assert build_application(dotenv_path=dotenv)._trace_action_tags is False
    assert build_application(dotenv_path=dotenv, trace_action_tags=True)._trace_action_tags is True
    monkeypatch.setenv("TRACE_ACTION_TAGS", "1")
    assert build_application(dotenv_path=dotenv)._trace_action_tags is True
    monkeypatch.setenv("TRACE_ACTION_TAGS", "true")
    assert build_application(dotenv_path=dotenv)._trace_action_tags is True
    monkeypatch.setenv("TRACE_ACTION_TAGS", "false")
    assert build_application(dotenv_path=dotenv)._trace_action_tags is False
