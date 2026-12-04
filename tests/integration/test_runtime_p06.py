"""Plan 06 regressions at the SDK request and durable Case boundaries."""

import json

import pytest
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.contracts.enums import BudgetResource, CaseStatus

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

@pytest.mark.parametrize("strict", [False, True])
async def test_reasoning_then_delegation_requires_separate_responses(tmp_path, monkeypatch, strict):
    gda = hva = 0
    hypothesis = {
        "ref": "local:H", "mechanism": "A BGP policy filters the prefix.",
        "rationale": "The scoped report is compatible with filtering.",
    }
    goal = {
        "question": "Does the inbound policy filter the prefix?",
        "targets": [{"device": "CE"}], "hypothesis_refs": ["H"],
    }

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            return tools_reply("report", {"summary": "No tested policy evidence."})
        gda += 1
        if gda == 1:
            assert "parallel_tool_calls" not in wire
            return tools_reply("submit_reasoning_update", {"hypotheses": [hypothesis]}, ("verify_open", goal))
        if gda == 2:
            receipts = [(row["tool_call_id"], json.loads(row["content"]))
                        for row in messages if row["role"] == "tool"]
            assert [call_id for call_id, _ in receipts] == ["call-0", "call-1"]
            assert [row["code"] for _, row in receipts] == ["SINGLE_ACTION_REQUIRED"] * 2
            assert not payload["committed_hypothesis_refs"]
            assert hva == 0
            return tools_reply("submit_reasoning_update", {"hypotheses": [hypothesis]})
        if gda == 3:
            assert payload["committed_hypothesis_refs"] == ["H"]
            return tools_reply("verify_open", goal)
        assert payload["feedback"]["stop_reason"] == "AGENT_STOPPED"
        return tools_reply("abstain", {"reason": "No grounded mechanism."})

    result, store = await run_case(tmp_path, monkeypatch, provider, first_action_batch=not strict)
    assert result.status is CaseStatus.ABSTAINED
    assert len(events(result, "verification_requested")) == 1
    assert not [row for row in events(result, "native_tool_batch") if row["role"] == "diagnosis.general"]
    budget = recover_diagnosis_trace(store, result.case_id)["budgets"]["VERIFICATION"]
    assert budget["used"]["LLM_CALL"] == 1 + gda + hva
    assert not budget["pending_leases"]


@pytest.mark.parametrize("with_prior", [False, True])
async def test_report_rejects_inline_judgments_and_preserves_committed_work(
    tmp_path, monkeypatch, with_prior,
):
    from test_runtime_p05 import _goal, _hypothesis

    gda = hva = 0

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if not messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            gda += 1
            if gda == 1:
                return _hypothesis()
            if gda == 2:
                return _goal()
            assert payload["feedback"]["execution_outcome"] == ("PARTIAL" if with_prior else "BLOCKED")
            return tools_reply("abstain", {"reason": "The full explanation remains open."})

        hva += 1
        if hva == 1 and with_prior:
            return tools_reply("submit_verification_update", {
                "conditions": [{"ref": "local:condition", "statement": "An earlier local proposition.",
                                "role": "NECESSARY"}],
                "assessments": [{"ref": "local:a", "subject_ref": "local:condition",
                                 "judgment": "UNDETERMINED", "rationale": "No complete view."}],
            })
        if hva == 1 + with_prior:
            return tools_reply("report", {
                "summary": 3, "assessments": [{"assessment": "SUPPORTED"}],
            })
        [receipt] = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
        assert receipt["code"] == "INVALID_TOOL_ARGUMENTS"
        assert {item["error_type"] for item in receipt["detail"]} == {
            "extra_forbidden", "string_type",
        }
        return tools_reply("report", {
            "summary": "No complete pre-policy view.",
            "assessment_refs": [row["assessment_id"] for row in payload["progress"]["admitted_assessments"]],
        })

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    [report] = events(result, "verification_report")
    assert report["agent_reported"]
    assert report["agent_assessment"]["status"] is None
    assert len(report["accepted_assessments"]) == int(with_prior)
    assert len(events(result, "verification_assessment_committed")) == int(with_prior)


async def test_precise_correction_reaches_provider_as_paired_result(tmp_path, monkeypatch):
    from test_runtime_p05 import _goal, _hypothesis

    gda = hva = 0

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if not messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            gda += 1
            if gda == 1:
                return _hypothesis()
            if gda == 2:
                return _goal()
            return tools_reply("abstain", {"reason": "No tested mechanism."})

        hva += 1
        if hva == 1:
            return tools_reply("submit_verification_update", {"assessments": [{
                "ref": "local:a", "subject_ref": payload["goal"]["subject_ref"],
                "judgment": "GUESSED", "rationale": "No observations.",
            }]})
        [correction] = [row for row in messages if row["role"] == "tool"]
        [issue] = json.loads(correction["content"])["detail"]
        assert correction["tool_call_id"] == "call-0"
        assert issue["error_type"] == "literal_error"
        assert issue["field_path"] == "assessments[0].judgment"
        assert "UNDETERMINED" in issue["message"]
        assert payload["execution_phase"] == "CLOSING"
        assert payload["available_tools"] == ["report", "submit_verification_update"]
        assert "executable_read_targets" not in payload
        assert "allowed_operations" not in payload
        assert "verification_capabilities" not in payload
        return tools_reply("report", {})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, quotas={BudgetResource.LLM_CALL: 7},
    )
    assert result.status is CaseStatus.ABSTAINED
    assert hva == 2
    [report] = events(result, "verification_report")
    assert report["execution_outcome"] == "BLOCKED"
    assert report["stop_reason"] == "BUDGET_EXCEEDED"
    assert not events(result, "verification_read")


@pytest.mark.parametrize("explicit_link", [True, False])
async def test_causal_edge_uses_admitted_explicit_mechanism(tmp_path, monkeypatch, explicit_link):
    from test_p4_a_1_vertical_slices import ENDPOINT, LAB, inspect_stdout
    from test_runtime_p05 import _hypothesis
    from test_runtime_p05_1 import CONFIG_READ

    from anthill.case.application import VerificationCaseApplication
    from anthill.network.environment import LabEnvironment

    gda = hva = 0
    graph_seen = {}

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            if hva == 1:
                return tools_reply("read_network", CONFIG_READ)
            if hva == 2:
                source = next(row for row in payload["context"]["evidence_summary"]
                              if row["fact"].get("kind") == "raw_cli")
                return tools_reply("inspect_evidence", {"request": inspect_stdout(
                    source["observation_id"], "route-map FROM-ISP",
                )["request"]})
            if hva == 3:
                window = payload["evidence_access_feedback"]["windows"][0]
                return tools_reply("inspect_evidence", {"request": {
                    "operation": "retain", "receipt_id": window["receipt_id"],
                }})
            span = payload["evidence_access_feedback"]["span"]["span_id"]
            assessment = {
                "ref": "local:a", "subject_ref": payload["goal"]["subject_ref"],
                "judgment": "SUPPORTED", "basis_refs": [span],
                "rationale": "The inbound filter prevents acceptance of the reported prefix.",
            }
            if explicit_link:
                assessment["causal_effect_ref"] = payload["reported_symptoms"][0]["symptom_id"]
            return tools_reply("submit_verification_update", {"assessments": [assessment]},
                               ("report", {"assessment_refs": ["local:a"]}))


        gda += 1
        if gda == 1:
            return _hypothesis()
        if gda == 2:
            return tools_reply("verify_open", {
                "question": "Does the configured CE policy filter the reported route?",
                "hypothesis_refs": ["H"], "targets": [{"device": "CE"}],
                "causal_scope": "ACTUAL_FAULT_CONTRIBUTION",
                "verification_scope": "FULL_MECHANISM",
            })
        if gda == 3:
            assert payload["feedback"]["accepted_assessments"]
            return tools_reply("inspect_evidence", {
                "request": {"operation": "get_reasoning_graph", "refs": ["H"]},
            })
        feedback = payload["context_pack"]["evidence_access_feedback"]
        graph_seen.update(feedback["reasoning_graph"])
        return tools_reply("abstain", {"reason": "The complete network explanation remains open."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    assert any(row["kind"] == "SUPPORTS" for row in graph_seen["edges"])
    causes = [row for row in graph_seen["edges"] if row["kind"] == "CAUSES"]
    assert len(causes) == int(explicit_link)
    terminal = events(result, "diagnosis_stopped")[-1]["explanation_graph"]
    assert sum(row["kind"] == "CAUSES" for row in terminal["edges"]) == int(explicit_link)
    app = VerificationCaseApplication(
        environment=LabEnvironment(lab_name=LAB, docker_endpoint=ENDPOINT),
        domain_store=store, allow_model_raw_output=True,
    )
    snapshot = await app.recover_diagnosis(
        result.case_id, current_epochs=result.context_pack.target_epochs,
    )
    graph = snapshot["current_epistemic"]["explanation_graph"]
    assert sum(row["kind"] == "CAUSES" for row in graph["edges"]) == int(explicit_link)
    if explicit_link:
        [cause] = causes
        assert (cause["source"], cause["target"], cause["applicability"]) == (
            "H", "symptom-1", "CURRENT",
        )
        assert cause["basis_refs"][0].startswith("assess:")
        [argument] = [row for row in graph_seen["nodes"] if row["id"] == cause["basis_refs"][0]]
        assert argument["payload"]["argument"]["basis_refs"][0].startswith("span:")
