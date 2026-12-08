"""P05 receipt, admission and closing through the production Host and SDK."""

import json

import pytest
from fixtures.route_evidence import RECEIVED_RAW
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from gda_fixtures import material_index, verifier_evidence_feedback, sdk_feedback

from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.contracts.enums import BudgetResource, CaseStatus

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

PEER_TARGET = {
    "device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "adj_rib_out",
    "peer": "192.0.2.6", "prefix": "10.10.10.0/24",
}
SELECTED = "10.10.10.0/24"
EXCLUDED = "10.20.20.0/24"
STDERR = "% Can't open configuration file /etc/frr/vtysh.conf due to 'No such file or directory'.\n"
LONG_IMPACT = (
    "This observation establishes advertised membership in the current view. "
    "The receiving router's decision is still unresolved. "
) * 8


def _goal(target=PEER_TARGET):
    return tools_reply(
        "verify_open",
        {
            "goal": {
                "mode": "premise",
                "question": "Is the route advertised to the selected peer?",
                "related_hypotheses": ["H"],
            },
            "targets": [target],
        },
    )


def _hypothesis():
    return tools_reply("propose_hypotheses", {"hypotheses": [{
        "ref": "local:H", "mechanism": "Export filtering prevents route receipt",
        "rationale": "Check the advertised view.",
    }]})


def _read_peer(target=PEER_TARGET):
    return tools_reply("read_network", {
        "device": target["device"], "operation": "READ_BGP_ROUTE",
        "scope": {key: target[key] for key in ("vrf", "afi_safi", "table")},
        "args": {key: target[key] for key in ("peer", "prefix")},
        "purpose": "Inspect the exact advertised prefix.",
    })




async def test_gda_retry_exhaustion_uses_one_terminal_opportunity(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        general += 1
        messages = wire["messages"]
        if general <= 2:
            return tools_reply("abstain", {"reason": "first"}, ("abstain", {"reason": "second"}))
        payload = json.loads(messages[-1]["content"])
        assert payload["required_stop"] == "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"
        assert payload["available_tools"] == ["respond"] and payload["remaining_llm_calls"] > 1
        paired = sdk_feedback(messages)
        assert set(paired) == {"call-0", "call-1"}
        assert all(row["code"] == "SINGLE_ACTION_REQUIRED" and not row["executed"]
                   for row in paired.values())
        return tools_reply("abstain", {"reason": "The permitted terminal action is sufficient."})

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert general == 3
    [stop] = events(result, "diagnosis_stopped")
    assert stop["terminal_action"] == "ABSTAIN"
    assert stop["trigger"] == "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"
    assert stop["stop_code"] == "ABSTAIN"


async def test_hypothesis_rephrasing_does_not_reset_case_stall_count(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        general += 1
        if general == 1:
            return _hypothesis()
        if general <= 4:
            return tools_reply("revise_hypothesis", {
                "ref": "H", "rationale": f"Revision {general} of an unverified explanation.",
            })
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        assert payload["required_stop"] == "NO_PROGRESS"
        assert payload["available_tools"] == ["respond"]
        return tools_reply("abstain", {"reason": "Rephrasing supplied no further evidence."})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, quotas={BudgetResource.NETWORK_READ: 0},
    )
    assert general == 5 and result.status is CaseStatus.ABSTAINED
    assert not events(result, "diagnosis_replanning")
    steps = [row for row in events(result, "diagnosis_progress")
             if row["outcome"] == "COGNITION_COMMITTED"]
    assert [step["consecutive_no_progress"] for step in steps] == [0, 1, 2, 3]
    assert steps[0]["changes"] == ["NEW_COMMITTED_KNOWLEDGE"]
    assert all(step["changes"] == [] for step in steps[1:])


@pytest.mark.parametrize("child_calls", [0, 2])
async def test_child_budget_preserves_parent_terminal_call(tmp_path, monkeypatch, child_calls):
    general = hva = 0

    def provider(request):
        nonlocal general, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            if hva == 1:
                assert "observe" in payload["available_tools"]
                assert payload["progress"]["remaining_budget"]["LLM_CALL"] == 2
                return _read_peer()
            assert payload["available_tools"] == ["report"]
            return tools_reply("report", {"reason": "No call remains to inspect the observation."})
        general += 1
        if general == 1:
            return _hypothesis()
        if general == 2 and child_calls:
            return _goal()
        if child_calls:
            assert payload["feedback"]["stop_reason"] == "BUDGET_EXCEEDED"
            assert payload["available_tools"] == ["respond"]
        else:
            assert "verify" not in payload["available_tools"]
        return tools_reply("abstain", {"reason": "Current material leaves the mechanism open."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        peer_view=RECEIVED_RAW.replace(b"receivedRoutes", b"advertisedRoutes"),
        quotas={BudgetResource.LLM_CALL: 6 if child_calls else 4},
    )
    assert result.status is CaseStatus.ABSTAINED
    assert (general, hva) == (3 if child_calls else 2, child_calls)
    spent = recover_diagnosis_trace(store, result.case_id)["budgets"]["VERIFICATION"]
    assert spent["used"]["LLM_CALL"] == (6 if child_calls else 3)
    assert not spent["pending_leases"]
    assert not events(result, "verification_assessment_committed")


async def test_sdk_hva_input_rejection_is_not_charged(tmp_path, monkeypatch):
    from anthill.infrastructure.agent_backends import structured_openai

    original = structured_openai.OpenAIStructuredModel._propose_once

    async def bounded(self, role, *args, **kwargs):
        if role != "diagnosis.verifier":
            return await original(self, role, *args, **kwargs)
        with monkeypatch.context() as guard:
            guard.setattr(structured_openai, "MAX_INPUT_BYTES", 1)
            return await original(self, role, *args, **kwargs)

    monkeypatch.setattr(structured_openai.OpenAIStructuredModel, "_propose_once", bounded)
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        assert not messages[0]["content"].startswith("# Hypothesis Verification Agent")
        general += 1
        if general == 1:
            return _hypothesis()
        if general == 2:
            return _goal()
        payload = json.loads(messages[-1]["content"])
        assert payload["feedback"]["stop_reason"] == "LLM_INPUT_LIMIT"
        return tools_reply("abstain", {"reason": "The verification request could not be sent."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert (result.status, general) == (CaseStatus.ABSTAINED, 3)
    [failure] = events(result, "verification_model_failure")
    assert failure["code"] == "LLM_INPUT_LIMIT" and not failure["dispatched"]
    assert not failure["precharged"]
    [work] = recover_diagnosis_trace(store, result.case_id)["verification_tasks"]
    assert not work["resource_usage"]
    assert events(result, "diagnosis_stopped")[0]["verification_budget_used"]["LLM_CALL"] == 4
