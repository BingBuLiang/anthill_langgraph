import pytest
from pydantic import ValidationError

from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.references import ReferenceIssue
from anthill.reasoning.cognition import stage_cognition
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.proposals import UpdateClaim
from anthill.reasoning.records import BoundRef, Producer
from anthill.reasoning.tools import HypothesisCapability, UpdateClaimTool
from unittest.mock import Mock
from anthill.tools.registry import is_feedback_entry, register_feedback_tool


PRODUCER = Producer(role="diagnosis.verifier", instance_handle="one")


def test_single_claim_or_direct_evidence_contract():
    _, entry = register_feedback_tool(UpdateClaimTool(), Mock())
    schema = entry[0]["function"]["parameters"]
    assert schema["properties"]["claims"]["maxItems"] == 1
    claim = {"statement": "DNS replies are blocked.", "sources": ["E1", "E2"]}
    UpdateClaim(claims=[claim])
    with pytest.raises(ValidationError):
        UpdateClaim(claims=[claim, {"statement": "No route.", "sources": ["E3"]}])
    with pytest.raises(ValidationError):
        UpdateClaim()
    UpdateClaim(relations=[{"source": "E1", "target": "H1@1", "relation": "SUPPORTS",
                            "reason": "The log shows a denied DNS reply."}])


def test_claim_schema_describes_fields_and_omits_nullable_statement():
    _, entry = register_feedback_tool(UpdateClaimTool(), Mock())
    schema = entry[0]["function"]["parameters"]
    claim = schema["$defs"]["ClaimUpdate"]
    statement = claim["properties"]["statement"]
    assert "anyOf" not in statement and statement["type"] == "string"
    assert (statement["minLength"], statement["maxLength"]) == (1, 1600)
    assert "statement" not in claim.get("required", [])
    for model in (schema, *schema["$defs"].values()):
        assert all(field["description"] for field in model["properties"].values())
    edit = {"ref": "claim:abc@1", "sources": ["E1"]}
    UpdateClaim(claims=[edit])
    with pytest.raises(ValidationError):
        UpdateClaim(claims=[{**edit, "statement": None}])


def test_native_registration_and_verifier_only():
    tx = Mock()
    tx.instances.return_value = {"actor": {"turn": "turn"}}
    tx.turn.return_value = ("actor", {"tool_calls": [{"id": "call"}]}, False)
    tx.actions.return_value = []
    tx.diagnosis_events.return_value = []
    context = HypothesisCapability(tx, "case", "actor", None, None)
    name, entry = register_feedback_tool(UpdateClaimTool(), lambda *_: context)
    assert name == "update_claim" and is_feedback_entry(entry)
    feedback, facts = entry[1](tx, "case", "actor", {"claims": [{}]})
    assert feedback["status"] == "FAILED"
    assert facts == {"cognition_changed": False}
    tx.record.assert_not_called()
    roles = AgentRoleRegistry.from_package()
    for role in roles.ids():
        assert ("update_claim" in roles.get(role).tool_tags) == (role == "diagnosis.verifier")
    with pytest.raises(ValidationError):
        UpdateClaim(claims=[{"statement": "no sources"}])


def test_claim_update_versions_and_atomic_batch():
    state = EpistemicState(case_id="case", task_id="task")

    def stage(items, call, producer=PRODUCER):
        return stage_cognition(state, {"claims": items}, producer=producer,
            tool_call=("turn", call), allowed_targets=set(),
            resolve_material=lambda ref, field: BoundRef(ref=ref, version=ref),
            bind_version=lambda *args: None, strict_claim_batch=True)

    first = stage([{"statement": "first", "basis_refs": ["E1"]}], "1")
    ref = first.claims[0].ref
    unchanged = stage([{"ref": ref + "@1", "basis_refs": ["E2"]}], "2")
    assert unchanged.claims[0].version == 1
    with pytest.raises(ReferenceIssue):
        stage([{"ref": ref + "@1", "statement": "changed"}], "3")
    assert state.claims[ref].version == 1
    with pytest.raises(ReferenceIssue):
        stage([{"statement": "other", "basis_refs": ["E1"]},
               {"ref": ref + "@1", "statement": "changed"}], "4")
    assert len(state.claims) == 1
    revised = stage([{"ref": ref + "@1", "statement": "changed", "basis_refs": ["E1"]}], "5")
    assert revised.claims[0].version == 2
    with pytest.raises(ReferenceIssue):
        stage([{"ref": ref + "@2", "basis_refs": ["E1"]}], "6",
              Producer(role="diagnosis.verifier", instance_handle="another"))
