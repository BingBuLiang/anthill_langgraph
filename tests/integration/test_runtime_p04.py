"""P04 wire regressions through the production Case, SDK and SQLite."""

import json

import pytest
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

def raw_call(name, arguments):
    return completion(calls=[{
        "id": "p04-call", "type": "function",
        "function": {"name": name, "arguments": arguments},
    }])


async def test_native_evaluation_correction_after_config_delivery(tmp_path, monkeypatch):
    general = verifier = 0

    def provider(request):
        nonlocal general, verifier
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            verifier += 1
            if verifier == 1:
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG",
                    "args": {"section": "bgp"}, "purpose": "Inspect the configured policy.",
                })
            if verifier == 2:
                source = next(row for row in payload["context"]["evidence_summary"]
                              if row["fact"].get("kind") == "raw_cli")
                return tools_reply("inspect_evidence", {
                    "request": {"operation": "inspect", "ref": source["evidence_id"]},
                })
            if verifier == 3:
                assert "deny 5" in payload["evidence_working_set"][0]["text"]
                return raw_call("submit_verification_update", '{"assessments":[')
            if verifier == 4:
                [reply] = [row for row in messages if row["role"] == "tool"]
                assert reply["tool_call_id"] == "p04-call"
                error = json.loads(reply["content"])
                assert error["code"] == "json_invalid"
                assert error["tool"] == "submit_verification_update"
                assert error["detail"][0]["field_path"] == "$"
                assert "line 1" in error["detail"][0]["message"]
                assert "not executed" in error["detail"][0]["message"]
                assert not any(tool["function"]["name"] == "interpret_goal" for tool in wire["tools"])
                return raw_call("submit_verification_update", (
                    '{"conditions":[{"ref":"local:gap","role":"NECESSARY",'
                    '"statement":"Actual route receipt remains unknown",},],'
                    '"assessments":[{"ref":"local:a","subject":'
                    + json.dumps("current_goal") +
                    ',"judgment":"UNDETERMINED","rationale":"Operational contribution remains open",},],}'
                ))
            return tools_reply("report", {
                "summary": "Operational contribution remains open.",
                "assessment_refs": [row["assessment_id"] for row in payload["progress"]["admitted_assessments"]],
            })

        general += 1
        if general == 1:
            return tools_reply("submit_reasoning_update", {"hypotheses": [{
                "ref": "local:H", "mechanism": "The configured import rule affects reachability",
                "rationale": "The target route is missing.",
            }]})
        if general == 2:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Does the rule affect reachability?",
                        "related_hypotheses": ["H"],
                        "causal_scope": "ACTUAL_FAULT_CONTRIBUTION",
                    },
                    "targets": [{"device": "CE"}],
                },
            )
        return tools_reply("abstain", {"reason": "Retain the unresolved assessment."})

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert (general, verifier) == (3, 5)
    assert events(result, "evidence_window_delivered")
    [report] = events(result, "verification_report")
    [assessment] = report["accepted_assessments"]
    assert assessment["proposal"]["assessment"] == "UNDETERMINED"
    assert "Actual route receipt remains unknown" in report["unresolved_conditions"]
    parsed = events(result, "native_tool_arguments")
    repair = next(row for row in parsed if row["repair_kind"] == "TRAILING_COMMA")
    assert repair["repair_attempted"] and repair["parse_outcome"] == "PARSED"
    assert repair["argument_bytes"] > repair["repaired_argument_bytes"]


@pytest.mark.parametrize(("value", "code"), [
    ('{"k":1,"k":2}', "duplicate_json_key"),
    ('{"k":{"x":1,"x":2,}}', "duplicate_json_key"),
    ('{"k":NaN}', "json_invalid"),
    ('{"k":1e999}', "json_invalid"),
    ('{"k": [1,,]}', "json_invalid"),
    ('{"k": [1,]', "json_invalid"),
    ('{"required":,}', "json_invalid"),
    ('[]', "ARGUMENT_OBJECT_REQUIRED"),
])
def test_unrecoverable_native_arguments(value, code):
    from native_tool_fixture import native_call

    from anthill.diagnosis.agents.exceptions import ModelCallFailed
    from anthill.diagnosis.agents.native_tools import tool_arguments

    [call] = native_call("evaluate", value)["tool_calls"]
    with pytest.raises(ModelCallFailed) as failure:
        tool_arguments(call, {"evaluate"})
    assert failure.value.code == code


@pytest.mark.parametrize("plain_text", [True, False])
async def test_terminal_choice_preserves_budget_and_missing_e_gate(tmp_path, monkeypatch, plain_text):
    from anthill.contracts.enums import BudgetResource, CaseStatus

    sent = []
    reasons = "".join(
        f"Candidate {n} still requires independent corroboration at the configured observation scope. "
        for n in range(16)
    ).strip()

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        sent.append(wire)
        if plain_text:
            return completion(content="The investigation remains incomplete.")
        return tools_reply("abstain", {"reason": reasons})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider,
        base_url="https://api.openai.com/v1", quotas={BudgetResource.LLM_CALL: 2},
    )
    assert result.status == CaseStatus.ABSTAINED
    [wire] = sent
    assert wire["tool_choice"] == "required" and wire["parallel_tool_calls"] is False
    assert [row["function"]["name"] for row in wire["tools"]] == ["abstain"]
    [stop] = events(result, "diagnosis_stopped")
    if plain_text:
        assert stop["interaction_error"] == "TOOL_CALL_REQUIRED"
        assert stop["stop_code"] == "LLM_CALL_BUDGET_EXHAUSTED"
    else:
        assert "interaction_error" not in stop
        assert stop["reason"] == reasons
    assert stop["verification_budget_used"]["LLM_CALL"] == 2
    assert result.diagnosis_result is None


async def test_known_bgp_view_limit_blocks_another_physical_read(tmp_path, monkeypatch):
    general = 0
    read = {
        "device": "CE", "operation": "READ_BGP_ROUTE",
        "scope": {"vrf": "default", "afi_safi": "ipv4", "table": "adj_rib_in_pre_policy"},
        "args": {"peer": "192.0.2.6", "prefix": "10.10.10.0/24"},
        "purpose": "Determine whether the local router receives the prefix.",
    }

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        general += 1
        payload = json.loads(wire["messages"][-1]["content"])
        if general == 1:
            return tools_reply("read_network", read)
        if general == 2:
            [view] = payload["context_pack"]["authorized_investigation"]["network_view_capabilities"]
            assert view["device"] == "CE" and view["peer"] == "192.0.2.6"
            assert view["status"] == "UNSUPPORTED"
            return tools_reply("read_network", {
                **read, "refresh_reason": "Repeat the unavailable view once.",
            })
        assert "BGP_PRE_POLICY_VIEW_UNAVAILABLE" in payload["admission_feedback"]["reason"]
        return tools_reply("abstain", {"reason": "The pre-policy view requires unavailable capability."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        bgp_peer={"warning": "Inbound soft reconfiguration not enabled"},
    )
    assert general == 3, result.rendered_answer
    with store.transaction(write=False) as tx:
        [observation] = tx.observations(result.case_id)
    assert observation.normalization_error == "BGP_PRE_POLICY_VIEW_UNAVAILABLE"


async def test_internal_projection_preserves_pending_evidence_delivery(tmp_path, monkeypatch):
    from copy import deepcopy

    from anthill.case.orchestration.context_projector import DiagnosisContextProjector

    original = DiagnosisContextProjector.supervisor_pack
    inspected = 0
    general = 0

    def project(self):
        nonlocal inspected
        session = self.session
        assert session.access is not None
        if session.access._feedback is not None:
            inspected += 1

            def snapshot():
                return deepcopy((
                    session.case, session.epistemic.summary(), session.access._feedback,
                    session.access._pending, session.budget.used, session.budget.reservations,
                    len(session.trace.events), session.completed_reports, session.delivered_claims,
                    session.skill_state.metrics,
                ))

            before = snapshot()
            assert self.pack() == self.pack()
            self.reasoning_graph()
            self.read_relation_projection()
            assert snapshot() == before
        return original(self)

    monkeypatch.setattr(DiagnosisContextProjector, "supervisor_pack", project)

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        general += 1
        payload = json.loads(wire["messages"][-1]["content"])
        if general == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Check local configuration.",
            })
        if general == 2:
            [row] = payload["context_pack"]["evidence_summary"]
            return tools_reply("inspect_evidence", {"request": {"operation": "inspect", "ref": row["evidence_id"]}})
        assert "deny 5" in payload["evidence_working_set"][0]["text"]
        return tools_reply("abstain", {"reason": "Operational evidence remains outstanding."})

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert (general, inspected) == (3, 1), result.rendered_answer
    assert len(events(result, "evidence_window_delivered")) == 1
