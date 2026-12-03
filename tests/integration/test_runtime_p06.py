"""Plan 06 regressions at the SDK request and durable Case boundaries."""

import json

import pytest
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.contracts.enums import BudgetResource, CaseStatus


@pytest.mark.parametrize("strict", [False, True])
async def test_hypothesis_then_delegation_selects_at_most_one(tmp_path, monkeypatch, strict):
    gda = hva = 0
    hypothesis = {
        "ref": "H", "mechanism": "A BGP policy filters the prefix.",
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
            return tools_reply("report", {"unresolved_conditions": ["No tested policy evidence."]})
        gda += 1
        if gda == 1:
            assert "parallel_tool_calls" not in wire
            return tools_reply("update_hypotheses", {"hypotheses": [hypothesis]}, ("verify_open", goal))
        if gda == 2:
            receipts = [(row["tool_call_id"], json.loads(row["content"]))
                        for row in messages if row["role"] == "tool"]
            assert [call_id for call_id, _ in receipts] == ["call-0", "call-1"]
            if strict:
                assert [row["code"] for _, row in receipts] == ["SINGLE_ACTION_REQUIRED"] * 2
                assert not payload["committed_hypothesis_refs"]
                return tools_reply("abstain", {"reason": "No admitted hypothesis."})
            assert receipts[0][1]["committed"]
            assert receipts[1][1]["status"] == "SKIPPED"
            assert receipts[1][1]["executed"] is False
            assert payload["committed_hypothesis_refs"] == ["H"]
            assert hva == 0
            return tools_reply("verify_open", goal)
        assert payload["feedback"]["stop_reason"] == "AGENT_STOPPED"
        return tools_reply("abstain", {"reason": "No grounded mechanism."})

    result, store = await run_case(tmp_path, monkeypatch, provider, first_action_batch=not strict)
    assert result.status is CaseStatus.ABSTAINED
    assert len(events(result, "verification_requested")) == int(not strict)
    assert len(events(result, "native_tool_batch")) == int(not strict)
    budget = recover_diagnosis_trace(store, result.case_id)["budgets"]["VERIFICATION"]
    assert budget["used"]["LLM_CALL"] == 1 + gda + hva
    assert not budget["pending_leases"]


@pytest.mark.parametrize("with_prior", [False, True])
async def test_report_fields_fail_independently_and_preserve_admitted_items(tmp_path, monkeypatch, with_prior):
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
            assert payload["feedback"]["execution_outcome"] == "TERMINATED"
            assert payload["feedback"]["limitations"] == ["No complete pre-policy view."]
            return tools_reply("abstain", {"reason": "The full explanation remains open."})

        hva += 1
        if hva == 1 and with_prior:
            return tools_reply("evaluate", {"assessments": [{
                "statement": "An earlier local proposition.",
                "assessment": "UNDETERMINED", "explanation": "No complete view.",
            }]})
        assessments = [
            {
                "statement": "A malformed target.", "premise_ref": "some-prior-premise",
                "assessment": "UNDETERMINED", "explanation": "No complete view.",
            },
            {
                "statement": "An unsupported assertion.",
                "assessment": "SUPPORTED", "explanation": "This has no admitted support.",
                "basis_refs": ["ev:missing"],
            },
        ]
        if with_prior:
            assessments.insert(1, {
                "statement": "A valid sibling.", "assessment": "UNDETERMINED",
                "explanation": "Evidence cannot distinguish the alternatives.",
            })
        return tools_reply("report", {
            "reason": 3, "assessment": {"assessment": "SUPPORTED"},
            "assessments": assessments, "limitations": ["No complete pre-policy view."],
            "unresolved_conditions": ["The assigned proposition still needs evidence."],
        })

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    [report] = events(result, "verification_report")
    assert report["execution_outcome"] == "TERMINATED"
    assert report["stop_reason"] == "AGENT_STOPPED"
    assert report["agent_assessment"]["status"] is None
    assert len(report["accepted_assessments"]) == (2 if with_prior else 0)
    assert {issue["field"] for issue in report["report_issues"]} == {"report", "report.reason"}
    first, unsupported = report["rejected_assessments"]
    assert first["field"] == "action.assessments[0].premise_ref"
    assert first["code"] == "verification_assessment_target_conflict"
    assert unsupported["field"].startswith(f"action.assessments[{2 if with_prior else 1}]")
    assert report["unresolved_conditions"]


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
            return tools_reply("evaluate", {"assessments": [{
                "statement": "A new proposition.", "premise_ref": "prior",
                "assessment": "UNDETERMINED", "explanation": "No observations.",
            }]})
        [correction] = [row for row in messages if row["role"] == "tool"]
        [issue] = json.loads(correction["content"])["detail"]
        assert correction["tool_call_id"] == "call-0"
        assert issue["error_type"] == "verification_assessment_target_conflict"
        assert issue["field_path"] == "assessments[0].premise_ref"
        assert "statement" in issue["message"] and "premise_ref" in issue["message"]
        assert payload["execution_phase"] == "REPORT_ONLY"
        assert payload["available_tools"] == ["report"]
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
    assert report["execution_outcome"] == "TERMINATED"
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
            basis = [{
                "source_ref": span, "relation": "SUPPORTS",
                "explanation": "The delivered sequence explicitly denies the matching prefix.",
            }]
            assessment = {
                "assessment": "SUPPORTED", "basis_refs": [span], "basis_relations": basis,
                "explanation": "The inbound filter prevents acceptance of the reported prefix.",
            }
            if explicit_link:
                assessment["causal_link"] = {
                    "source_ref": "H", "target_ref": payload["reported_symptoms"][0]["symptom_id"],
                    "mechanism": "An inbound deny suppresses the route for the reported destination.",
                    "basis_relations": basis,
                }
            return tools_reply("report", {"assessments": [assessment]})

        gda += 1
        if gda == 1:
            return _hypothesis()
        if gda == 2:
            return tools_reply("verify_open", {
                "question": "Does the configured CE policy filter the reported route?",
                "hypothesis_refs": ["H"], "targets": [{"device": "CE"}],
                "causal_scope": "ACTUAL_FAULT_CONTRIBUTION",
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
        assert cause["basis_refs"][1].startswith("span:")
