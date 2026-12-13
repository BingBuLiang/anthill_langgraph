from pydantic import BaseModel

from anthill.agents.registry import AgentRoleRegistry
from anthill.host.session import RoleSession
from anthill.contracts.context_pack import EpistemicStateSummary, HypothesisStateSummary
from anthill.workbench.projection import project_workbench, suppress_delivered_fact_duplicates
from anthill.agents.general_diagnosis.supervisor import (
    GeneralDiagnosisAgent,
)


def test_workbench_prefers_explicit_fact_body_and_keeps_locators_separate():
    fact = {"evidence_id": "ev:fact", "observation_id": "obs:state", "fact": {"mode": "active"}}
    empty = {"evidence_id": "ev:empty", "observation_id": "obs:empty", "subject_key": "unknown", "origin": "OBSERVED_STATE", "fact": {}}
    raw = {"evidence_id": "ev:raw", "observation_id": "obs:raw", "subject_key": "cli", "origin": "OBSERVED_STATE", "fact": {"kind": "raw_cli"}}
    view = project_workbench({"evidence_summary": [fact, empty, raw]})

    expected = [fact]
    assert view["evidence_summary"] == expected
    locator, capture = view["observation_summary"]
    assert locator["fact_locators"][0]["evidence_id"] == "ev:empty"
    assert capture["evidence_id"] == "ev:raw" and "fact" not in capture
    explicit = {"active": True, "epoch_match": "MATCH", "normalized_evidence": fact}
    assert suppress_delivered_fact_duplicates(view, explicit)["evidence_summary"] == []
    assert suppress_delivered_fact_duplicates(view, explicit | {"active": False})["evidence_summary"] == expected


async def test_supervisor_sends_one_view_without_changing_pack():
    payloads = []

    class Pack(BaseModel):
        case_id: str = "case:test"
        evidence_summary: list[dict]
        epistemic_state: EpistemicStateSummary

    async def unused(action):
        raise AssertionError("Unexpected action")

    class Model:
        async def propose_tools(self, role, instructions, messages, tools):
            from native_tool_fixture import native_call, native_payload
            payloads.append(native_payload(messages))
            return native_call("abstain", {"reason": "Insufficient evidence."})

    pack = Pack(
        evidence_summary=[{"evidence_id": "ev:fact", "observation_id": "obs:state",
                           "fact": {"mode": "active"}}],
        epistemic_state=EpistemicStateSummary(hypotheses=(HypothesisStateSummary(
            ref="H1", evidence_assessment="SUPPORTED", mechanism="route filtering",
            rationale="A local policy may cause route filtering.", revisions=(1,),
        ),)),
    )
    before = pack.model_dump(mode="json")
    result = await GeneralDiagnosisAgent(
        Model(), roles=AgentRoleRegistry.from_package(), max_turns=2,
    ).run(
        role_session=RoleSession(),
        context_pack=lambda: pack, verify_hypothesis=unused, revise_scope=unused,
        review_native_action=lambda *args: None, required_stop=lambda: None,
    )
    assert result.code == "ABSTAIN"
    assert pack.model_dump(mode="json") == before
    assert "decision_input" not in payloads[0]
    [hypothesis] = payloads[0]["context_pack"]["epistemic_state"]["hypotheses"]
    assert hypothesis["ref"] == "H1" and hypothesis["mechanism"] == "route filtering"
    assert "revisions" not in hypothesis
