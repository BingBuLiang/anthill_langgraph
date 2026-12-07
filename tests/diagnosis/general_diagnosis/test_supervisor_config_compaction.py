from pydantic import BaseModel

from anthill.contracts.context_pack import EpistemicStateSummary, HypothesisStateSummary
from anthill.diagnosis.agents.native_tools import project_workbench, suppress_delivered_fact_duplicates
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    DiagnosisProposal,
    GeneralDiagnosisAgent,
)


def test_workbench_prefers_explicit_fact_body_and_keeps_locators_separate():
    fact = {"evidence_id": "ev:fact", "observation_id": "obs:state", "fact": {"mode": "active"}}
    empty = {"evidence_id": "ev:empty", "observation_id": "obs:empty", "subject_key": "unknown", "origin": "OBSERVED_STATE", "fact": {}}
    raw = {"evidence_id": "ev:raw", "observation_id": "obs:raw", "subject_key": "cli", "origin": "OBSERVED_STATE", "fact": {"kind": "raw_cli"}}
    view = project_workbench({"evidence_summary": [fact, empty, raw]})

    expected = [fact | {"evidence_ref": "ev:fact"}]
    assert view["evidence_summary"] == expected
    assert [row["content_kind"] for row in view["evidence_catalog"]] == ["FACT_LOCATOR", "RAW_CAPTURE"]
    assert all("fact" not in row for row in view["evidence_catalog"])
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
        async def propose(self, role, instructions, payload, schema):
            payloads.append(payload)
            return DiagnosisProposal(action=AbstainAction(reason="Insufficient evidence."))

    pack = Pack(
        evidence_summary=[{"evidence_id": "ev:fact", "observation_id": "obs:state",
                           "fact": {"mode": "active"}}],
        epistemic_state=EpistemicStateSummary(hypotheses=(HypothesisStateSummary(
            ref="H1", evidence_assessment="SUPPORTED", mechanism="route filtering",
            rationale="A local policy may cause route filtering.", revisions=(1,),
        ),)),
    )
    before = pack.model_dump(mode="json")
    result = await GeneralDiagnosisAgent(Model(), max_turns=2).run(
        context_pack=lambda: pack, verify_hypothesis=unused, revise_scope=unused,
        review_turn=lambda *args: None, required_stop=lambda: None,
    )
    assert result.code == "ABSTAIN"
    assert pack.model_dump(mode="json") == before
    assert "decision_input" not in payloads[0]
    [hypothesis] = payloads[0]["context_pack"]["epistemic_state"]["hypotheses"]
    assert hypothesis["ref"] == "H1" and hypothesis["mechanism"] == "route filtering"
    assert "revisions" not in hypothesis
