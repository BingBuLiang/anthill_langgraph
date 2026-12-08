"""Q1 interaction regressions through the production Host, SDK and SQLite."""

import json

import test_runtime_p01 as fixture
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from gda_fixtures import sdk_feedback

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment

CANDIDATE = {
    "mechanism": "A local configuration rule may block the affected traffic.",
    "rationale": "Selective loss is consistent with a rule matching only that traffic.",
}


def propose(**fields):
    return tools_reply("propose_hypotheses", {"hypotheses": [CANDIDATE | fields]})


def capture_assertions(provider, errors):
    def checked(request):
        try:
            return provider(json.loads(request.content))
        except Exception as exc:
            errors.append(exc)
            raise

    return checked


async def test_q1_combination_fault_target_and_minimal_proposal(tmp_path, monkeypatch):
    errors = []
    stage = 0

    def provider(wire):
        nonlocal stage
        if "tools" not in wire:
            return completion(content=SCOPING)
        stage += 1
        payload = json.loads(wire["messages"][-1]["content"])
        tools = {row["function"]["name"]: row["function"] for row in wire["tools"]}
        if stage == 1:
            proposal = tools["hypothesize"]["parameters"]["$defs"]["Candidate"]
            assert "ref" not in proposal["properties"]
            assert set(proposal["required"]) == {"mechanism", "rationale", "fault_targets"}
            return tools_reply("hypothesize", {"hypotheses": [CANDIDATE]})
        if stage == 2:
            assert any(issue["field_path"] == "hypotheses[0].fault_targets"
                       for issue in payload["admission_correction"]["detail"])
            return propose(fault_targets=["CE eth1"])
        if stage == 3:
            issue = payload["admission_feedback"]
            assert issue["code"] == "UNKNOWN_FAULT_TARGET"
            assert issue["field_path"] == "hypotheses[0].fault_targets[0]"
            assert issue["value"] == "CE eth1"
            assert issue["allowed_fault_targets"] == ["CE"]
            assert "permitted" in issue["next_step"]
            return propose(fault_targets=["ISP"])
        if stage == 4:
            assert payload["admission_feedback"]["code"] == "EXCLUDED_FAULT_TARGET"
            return propose(fault_targets=["CE"])
        assert stage == 5
        [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
        assert (
            hypothesis["ref"].startswith("hyp:") and hypothesis.get("evidence_assessment") is None
        )
        assert hypothesis["fault_targets"] == ["CE"]
        return tools_reply("abstain", {"reason": "The candidate has yet to be verified."})

    result, store = await run_case(
        tmp_path,
        monkeypatch,
        capture_assertions(provider, errors),
        first_action_batch=True,
        devices=("CE", "ISP"),
        excluded_fault_targets=("ISP",),
    )
    assert not errors, errors
    assert result.status is CaseStatus.ABSTAINED and stage == 5
    with store.transaction(write=False) as tx:
        assert (
            sum(row["kind"] == "cognition_committed" for row in tx.diagnosis_events(result.case_id))
            == 1
        )

