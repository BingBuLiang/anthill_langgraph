from copy import deepcopy
from json import dumps

from pydantic import BaseModel

from anthill.contracts.context_pack import (
    EpistemicStateSummary,
    HypothesisStateSummary,
)
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    DiagnosisProposal,
    GeneralDiagnosisAgent,
    _compact_config_evidence,
    _compact_diagnosis_view,
)


def _rows():
    return [
        {
            "evidence_id": f"ev:{source}:{i}", "observation_id": source,
            "origin": "EXPLICIT_CONFIG", "subject_key": "router-1",
            "coverage": {"scope": f"prefix-{i}"}, "version": {"epoch": 1},
            "active": i != 2, "parser_version": "parser-v1",
            "fact": {"device": "router-1", "protocol": "bgp", "value": i,
                     **({"extra": None} if i == 1 else {})},
        }
        for source in ("source-a", "source-b") for i in range(5)
    ]


def _expand(row):
    if row.get("group_type") != "shared_config_evidence":
        return [row]
    common = row["common"]
    result = []
    for item in row["evidence"]:
        result.append({
            **common, **item, "fact": {**common.get("fact", {}), **item.get("fact", {})},
        })
    return result


def test_compaction_preserves_all_records_and_isolates_sources():
    rows = _rows()
    observed = {**deepcopy(rows[0]), "evidence_id": "ev:state", "origin": "OBSERVED_STATE"}
    rows.insert(2, observed)
    original = {"evidence_summary": rows, "other": {"unchanged": True}}
    before = deepcopy(original)
    compact = _compact_config_evidence(original)
    assert original == before
    assert compact["other"] == before["other"]
    groups = [row for row in compact["evidence_summary"] if row.get("group_type")]
    assert len(groups) == 2
    assert {group["common"]["observation_id"] for group in groups} == {"source-a", "source-b"}
    assert observed in compact["evidence_summary"]
    expanded = [item for row in compact["evidence_summary"] for item in _expand(row)]
    assert {row["evidence_id"]: row for row in expanded} == {
        row["evidence_id"]: row for row in rows
    }
    assert len(dumps(compact)) < len(dumps(original))




async def test_supervisor_sends_compacted_view_without_changing_pack():
    rows = _rows()
    payloads = []

    class Pack(BaseModel):
        finding_summary: tuple = ()
        case_id: str = "case:test"
        available_capabilities: tuple = ()
        evidence_summary: list[dict]
        epistemic_state: EpistemicStateSummary

    async def unused(action):
        raise AssertionError("Unexpected action")

    class Model:
        async def propose(self, role, instructions, payload, schema):
            payloads.append(payload)
            return DiagnosisProposal(action=AbstainAction(reason="Insufficient evidence."))

    pack = Pack(
        evidence_summary=rows,
        epistemic_state=EpistemicStateSummary(hypotheses=(HypothesisStateSummary(
            ref="H1", evidence_assessment="SUPPORTED", mechanism="route filtering",
            rationale="A local policy may cause route filtering.",
            revisions=(1,),
        ),)),
    )
    before = pack.model_dump(mode="json")
    result = await GeneralDiagnosisAgent(Model(), max_turns=2).run(
        context_pack=lambda: pack, verify_hypothesis=unused, revise_scope=unused,
        review_turn=lambda *args: None, required_stop=lambda: None,
        verification_operations=frozenset({"READ_BGP_ROUTE", "READ_DEVICE_CONFIG"}),
    )
    assert payloads[0]["formal_verification_operations"] == ["READ_BGP_ROUTE", "READ_DEVICE_CONFIG"]
    assert result.code == "ABSTAIN"
    assert pack.model_dump(mode="json") == before
    [hypothesis] = payloads[0]["context_pack"]["epistemic_state"]["hypotheses"]
    assert hypothesis["ref"] == "H1" and hypothesis["mechanism"] == "route filtering"
    assert hypothesis["evidence_assessment"] == "SUPPORTED"
    view = _compact_diagnosis_view(payloads[0]["context_pack"])
    assert any(row.get("group_type") == "shared_config_evidence"
               for row in view["evidence_summary"])
