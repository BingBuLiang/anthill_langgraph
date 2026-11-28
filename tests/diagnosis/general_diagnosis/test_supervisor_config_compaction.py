from copy import deepcopy
from json import dumps

from pydantic import BaseModel

from anthill.contracts.context_pack import (
    EpistemicStateSummary,
    HypothesisAssessmentAudit,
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


def test_diagnosis_view_preserves_open_obligations_and_schema_constraints():
    original = {
        "available_capabilities": [{"operation": "READ", "parameters": {
            "title": "Read", "description": "x" * 300, "type": "object",
            "properties": {"table": {"type": "string", "enum": ["loc-rib"],
                                      "description": "Choose a table."}},
            "required": ["table"],
        }}],
        "epistemic_state": {"critical_unknowns": [
            {"ref": "u1", "question": "q", "disposition": "ANSWERED", "answer": "a",
             "answer_basis_refs": ["e1"], "status": "BLOCKED", "blocked_reason": "pending",
             "latest_investigation": {"evidence_refs": ["e1"]}},
            {"ref": "u2", "question": "q2", "disposition": "OPEN",
             "latest_investigation": {"evidence_refs": ["e2"]}},
        ]},
    }
    compact = _compact_diagnosis_view(deepcopy(original))
    schema = compact["available_capabilities"][0]["parameters"]
    assert "title" not in schema and "description" not in schema
    assert schema["required"] == ["table"]
    assert schema["properties"]["table"]["enum"] == ["loc-rib"]
    answered, opened = compact["epistemic_state"]["critical_unknowns"]
    assert "latest_investigation" not in answered
    assert answered["status"] == "BLOCKED" and answered["blocked_reason"] == "pending"
    assert opened == original["epistemic_state"]["critical_unknowns"][1]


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
            ref="H1", assessment="SUPPORTED", mechanism="route filtering",
            unresolved_preconditions=("check route",), alternative_to=("H2",),
            evidence_refs=("ev:state",), explanation_status="INCOMPLETE",
            audits=(HypothesisAssessmentAudit(revision=1, assessment="SUPPORTED"),),
            revisions=(1,),
        ),)),
    )
    before = pack.model_dump(mode="json")
    result = await GeneralDiagnosisAgent(Model(), max_turns=2).run(
        context_pack=lambda: pack, verify_hypothesis=unused, revise_scope=unused,
        review_turn=lambda *args: None, required_stop=lambda: None,
        verification_operations=frozenset({"READ_BGP_ROUTE", "READ_DEVICE_CONFIG"}),
    )
    assert payloads[0]["verification_operations"] == ["READ_BGP_ROUTE", "READ_DEVICE_CONFIG"]
    assert result.code == "ABSTAIN"
    assert pack.model_dump(mode="json") == before
    assert before["epistemic_state"]["hypotheses"][0]["assessment"] == "SUPPORTED"
    assert before["epistemic_state"]["hypotheses"][0]["audits"]
    [hypothesis] = payloads[0]["context_pack"]["epistemic_state"]["hypotheses"]
    assert hypothesis["ref"] == "H1" and hypothesis["mechanism"] == "route filtering"
    assert "assessment" not in hypothesis and "audits" not in hypothesis
    assert "revisions" not in hypothesis
    assert hypothesis["unknowns"] == ["check route"] and hypothesis["rivals"] == ["H2"]
    assert "unresolved_preconditions" not in hypothesis
    [host_state] = payloads[0]["context_pack"]["epistemic_state"]["hypothesis_host_state"]
    assert host_state["evidence_refs"] == ["ev:state"]
    assert host_state["explanation_status"] == "INCOMPLETE"
    assert any(row.get("group_type") == "shared_config_evidence"
               for row in payloads[0]["context_pack"]["evidence_summary"])
