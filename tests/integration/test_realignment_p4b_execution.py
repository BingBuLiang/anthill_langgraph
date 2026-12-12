"""Production SDK records for objective repeats and one progress decision per response."""

import json

import pytest
import test_runtime_p01 as runtime_fixture
from test_r1_multihop_integration import COMMAND, SEED, _checked_wire, _environment, _observe
from test_runtime_p01 import events, run_case, tools_reply

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import HTTPReply

RAW = "S* 0.0.0.0/0 [1/0] via 192.0.2.1\n"
FRESH = "FRESH"
FAILURES = ("FAILED_A", "FAILED_B")


def _restore(observation, start, end):
    return "look", {"request": {
        "operation": "restore", "observation_ids": [observation],
        "stream": "stdout", "byte_range": [start, end],
    }}


async def test_restore_same_and_enlarged_visible_ranges_have_no_backend_repeat(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: RAW}))
    calls = 0

    def provider(messages, payload):
        nonlocal calls
        calls += 1
        if calls == 1:
            return tools_reply(*_observe(SEED))
        [window] = material_ranges(payload)
        assert window["command"] == COMMAND
        if payload["required_stop"]:
            assert payload["required_stop"] == "NO_PROGRESS"
            assert payload["available_tools"] == ["respond"]
            return tools_reply("respond", {"decision": "abstain", "summary": "No additional finding."})
        if calls >= 3:
            [tool] = [msg for msg in messages[:-1] if msg["role"] == "tool"][-1:]
            data = json.loads(tool["content"])
            item = data.get("evidence_access_feedback") or payload["context_pack"]["evidence_access_feedback"]
            assert item["status"] == "ALREADY_IN_CONTEXT"
            assert item["restored"] is False and not item["new_knowledge"]
            assert not item.get("windows") and "receipt_refs" not in item
        start = len(RAW) - 8 if calls <= 3 else 0
        return tools_reply(*_restore(window["ref"], start, len(RAW)))

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, operations={READ_CLI}, devices=(SEED,),
        question=f"Can {SEED} reach the service?", first_action_batch=True,
        quotas={BudgetResource.LLM_CALL: 24},
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain"
    restores = [row for row in events(result, "evidence_access") if row["operation"] == "restore"]
    assert 3 <= len(restores) <= 4 and len({row["parameters_sha256"] for row in restores}) == 2
    assert all(row["status"] == "ALREADY_IN_CONTEXT" and not row["backend_executed"]
               and not row["windows"] and row["usage"] == {"EVIDENCE_ACCESS": 1} for row in restores)
    checks = events(result, "evidence_visible_range_revalidated")
    assert sum(row["archive_scan_bytes"] for row in checks) <= len(RAW)
    assert len(events(result, "diagnosis_read")) == 1
    assert len(events(result, "diagnosis_replanning")) <= 1
    with store.transaction(write=False) as tx:
        receipts = [row["payload"] for row in tx.diagnosis_events(result.case_id)
                    if row["kind"] == "evidence_window_delivered"]
    assert sum(row["new_coverage_bytes"] for row in receipts) == len(RAW)


@pytest.mark.parametrize("order,expected", [
    (("FAILED_A", "FRESH", "FAILED_B"), 0),
    (("FRESH", "FAILED_B", "FAILED_A"), 0),
    (("FAILED_B", "FAILED_A", "FRESH"), 0),
    (FAILURES, 2),
    (("FAILED_A", "REPEATED"), 3),
    (("REPEATED",), 3),
])
async def test_observe_and_recovery_batch_progress_is_order_independent(tmp_path, monkeypatch, order, expected):
    env = _environment({SEED: RAW, FRESH: "Fresh device local state.\n", **dict.fromkeys(FAILURES, "")})
    original_request = env.client.request

    async def request(path, payload=None):
        reply = await original_request(path, payload)
        if payload and payload.get("device_name") in FAILURES:
            return HTTPReply(422, reply.body)
        return reply

    monkeypatch.setattr(env.client, "request", request)
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: env)
    calls = 0

    def provider(_, payload):
        nonlocal calls
        calls += 1
        if calls == 1:
            return tools_reply(*_observe(SEED))
        if calls <= 4:
            [seed] = [row for row in material_ranges(payload) if row["text"] == RAW]
            repeat = _restore(seed["ref"], 0, len(RAW))
            if calls < 4:
                return tools_reply(*repeat)
            assert payload["context_pack"]["investigation_progress"]["consecutive_no_progress"] == 2
            proposals = [repeat if device == "REPEATED" else _observe(device) for device in order]
            return tools_reply(*proposals[0], *proposals[1:])
        assert calls == 5
        assert payload["context_pack"]["investigation_progress"]["consecutive_no_progress"] == expected
        assert not payload["context_pack"].get("epistemic_state", {}).get("hypotheses")
        return tools_reply("respond", {"decision": "abstain", "summary": "No causal conclusion."})

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=(SEED, FRESH, *FAILURES), operations={READ_CLI},
        question=f"Can {SEED} reach the service?", first_action_batch=True,
        quotas={BudgetResource.LLM_CALL: 24},
    )
    if errors:
        raise errors[0]
    assert result.diagnostic_decision == "abstain"
    rows = [row for row in events(result, "diagnosis_progress") if row["invocation"] == "diagnosis:3"]
    assert len(rows) == 1 and rows[0]["consecutive_no_progress"] == expected
    statuses = {row["observation_id"]: row for row in events(result, "diagnosis_read")}
    with store.transaction(write=False) as tx:
        captures = [row for row in tx.observations(result.case_id) if row.observation_id in statuses]
    assert {row.device for row in captures} == {SEED, *(device for device in order if device != "REPEATED")}
    assert all(row.status.value == "FAILED" for row in captures if row.device in FAILURES)



@pytest.mark.parametrize("opportunities", [0, 1, 2, 3, 5])
async def test_settlement_uses_role_envelope_not_case_balance(tmp_path, monkeypatch, opportunities):
    from anthill.case.evidence_access import EvidenceAccess
    from anthill.case.orchestration.context_projector import DiagnosisContextProjector
    from anthill.case.orchestration.progress import ProgressAndStallTracker
    from anthill.diagnosis.agents.structured import MeteredStructuredModel

    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: RAW}))
    calls = 0
    initial = 2 + opportunities if opportunities else 0
    original = EvidenceAccess.select_working_set
    folded = False

    def select(access, feedbacks, **kwargs):
        nonlocal folded
        if kwargs.get("confirmed_only") and not folded:
            # Identify the already acknowledged capture outside the wire filter.
            assert access.delivered_windows()
            folded = True
            cap = access.raw_turn_bytes
            access.raw_turn_bytes = 0
            try:
                return original(access, feedbacks, **kwargs)
            finally:
                access.raw_turn_bytes = cap
        return original(access, feedbacks, **kwargs)

    monkeypatch.setattr(EvidenceAccess, "select_working_set", select)
    monkeypatch.setattr(
        MeteredStructuredModel, "role_call_limit",
        lambda _, role: max(0, initial - calls) if role == "diagnosis.general" else None,
    )
    monkeypatch.setattr(ProgressAndStallTracker, "required_stop", lambda _: "NO_PROGRESS" if calls >= 2 else None)
    monkeypatch.setattr(DiagnosisContextProjector, "replanning_paths", lambda *_: {})

    def provider(_, payload):
        nonlocal calls
        calls += 1
        if calls == 1:
            return tools_reply(*_observe(SEED))
        if calls == 2:
            [window] = material_ranges(payload)
            return tools_reply("look", {"request": {
                "operation": "search", "observation_ids": [window["ref"]],
                "query": "unmatched-prefix",
            }})
        assert calls == 3
        assert payload["required_stop"] == "NO_PROGRESS"
        assert payload["remaining_llm_calls"] == opportunities
        assert payload["remaining_supervisor_turns"] > opportunities
        flags = payload["settlement"]
        assert flags["response_correction_available"] == (opportunities >= 2)
        assert flags["may_restore_missing_range"] == (opportunities >= 3)
        assert ("look" in payload["available_tools"]) == (opportunities >= 3)
        assert "respond" in payload["available_tools"]
        assert set(payload["available_tools"]) <= {"respond", "look"}
        return tools_reply("respond", {"decision": "abstain", "summary": "No mechanism established."})

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=(SEED,), operations={READ_CLI},
        question=f"Can {SEED} reach the service?",
        quotas={BudgetResource.LLM_CALL: 24},
    )
    if errors:
        raise errors[0]
    assert not events(result, "verification_started")
    if opportunities:
        assert calls == 3 and result.diagnostic_decision == "abstain"
        assert len(events(result, "diagnosis_read")) == 1
    else:
        assert calls == 0 and result.status.value == "STOPPED"
        assert result.termination["stop_code"] == "GDA_ROLE_CALL_LIMIT"
        assert not events(result, "diagnosis_read")
    with store.transaction(write=False) as tx:
        assert tx.get(result.case_id).status == result.status
