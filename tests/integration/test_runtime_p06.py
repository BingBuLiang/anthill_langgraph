"""Plan 06 regressions at the SDK request and durable Case boundaries."""

import json

from native_tool_fixture import stored_material
import pytest
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from gda_fixtures import sdk_feedback

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.contracts.enums import BudgetResource, CaseStatus

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")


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
            assert payload["feedback"]["execution_outcome"] == "PARTIAL"
            return tools_reply("abstain", {"reason": "The full explanation remains open."})

        hva += 1
        if hva == 1 and with_prior:
            return tools_reply("submit_claims", {"claims": [{
                "ref": "local:condition", "statement": "An earlier local proposition.",
                "status": "UNDETERMINED", "rationale": "No complete view.",
            }]})
        if hva == 1 + with_prior:
            return tools_reply("report", {
                "status": None, "rationale": 3, "claims": [{"statement": "Uncommitted."}],
            })
        [receipt] = list(sdk_feedback(messages).values())
        assert receipt["code"] == "INVALID_TOOL_ARGUMENTS"
        assert {item["error_type"] for item in receipt["detail"]} == {
            "extra_forbidden", "string_type",
        }
        return tools_reply("report", {
            "status": "UNDETERMINED", "rationale": "No complete pre-policy view.",
            "incomplete": True,
        })

    result, _ = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    [report] = events(result, "verification_report")
    assert report["agent_reported"]
    assert report["conclusion"] == "UNDETERMINED" and "accepted_assessments" not in report
    assert sum(row["producer"]["role"] == "diagnosis.verifier"
               for row in events(result, "cognition_committed")) == int(with_prior)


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
            return tools_reply("report", {"status": "GUESSED", "rationale": "No observations."})
        [(call_id, correction)] = sdk_feedback(messages).items()
        [issue] = correction["detail"]
        assert call_id == "call-0"
        assert issue["error_type"] == "literal_error"
        assert issue["field_path"] == "status"
        assert "UNDETERMINED" in issue["message"]
        assert payload["execution_phase"] == "CLOSING"
        assert payload["available_tools"] == ["report"]
        assert "executable_read_targets" not in payload
        assert "allowed_operations" not in payload
        assert "verification_capabilities" not in payload
        return tools_reply("report", {"status": None, "rationale": "No investigation call remains."})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, quotas={BudgetResource.LLM_CALL: 7}, verification_research=False,
    )
    assert result.status is CaseStatus.ABSTAINED
    assert hva == 2
    [report] = events(result, "verification_report")
    assert report["execution_outcome"] == "PARTIAL" and report.get("conclusion") is None
    assert report["closing_reason"] == "BUDGET_EXCEEDED"
    assert not events(result, "verification_read")


@pytest.mark.parametrize("explicit_link", [True, False])
async def test_report_preserves_explicit_relation_without_inferred_edges(tmp_path, monkeypatch, explicit_link):
    from test_p4_a_1_vertical_slices import ENDPOINT, LAB, inspect_stdout
    from test_runtime_p05 import _hypothesis
    from test_runtime_p05_1 import CONFIG_READ

    from anthill.case.application import VerificationCaseApplication
    from anthill.network.environment import LabEnvironment

    gda = hva = 0
    basis = None

    def provider(request):
        nonlocal gda, hva, basis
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
                source = next(row for row in payload["context"]["materials"]
                              if "evidence_id" in row)
                return tools_reply("inspect_evidence", {"request": inspect_stdout(
                    source["ref"], "route-map FROM-ISP",
                )["request"]})
            if hva == 3:
                window = next(row for row in material_ranges(payload) if "deny 5" in row["text"])
                basis = window["source_ref"]
                if explicit_link:
                    return tools_reply("submit_claims", {"relations": [{
                        "source_ref": basis, "target_ref": "H", "relation": "SUPPORTS",
                        "reason": "The inbound filter prevents acceptance of the selected prefix.",
                    }]})
            return tools_reply("report", {
                "status": "SUPPORTED", "basis_refs": [basis],
                "rationale": "The inbound filter prevents acceptance of the selected prefix.",
            })

        gda += 1
        if gda == 1:
            return _hypothesis()
        if gda == 2:
            return tools_reply("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": "H"},
                "targets": [{"device": "CE"}],
            })
        assert payload["feedback"]["basis_refs"] == [basis]
        return tools_reply("abstain", {"reason": "The complete network explanation remains open."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    graph = result.context_pack.cognition_graph
    if explicit_link:
        [relation] = graph["relations"]
        assert relation["source"]["ref"] == stored_material(store, result.case_id)[basis] and relation["target"]["ref"] == "H"
        assert relation["relation"] == "SUPPORTS"
        [report] = events(result, "verification_report")
        assert relation["producer"]["assignment_ref"] == report["assignment_ref"]
    else:
        assert not graph or not graph["relations"]
    app = VerificationCaseApplication(
        environment=LabEnvironment(lab_name=LAB, docker_endpoint=ENDPOINT),
        domain_store=store, allow_model_raw_output=True,
    )
    recovered = await app.recover_diagnosis(
        result.case_id, current_epochs=result.context_pack.target_epochs,
    )
    assert recovered["current_epistemic"].get("cognition_graph") == graph
