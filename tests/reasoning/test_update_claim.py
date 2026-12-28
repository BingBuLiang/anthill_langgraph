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


def test_batch_claim_or_direct_evidence_contract():
    _, entry = register_feedback_tool(UpdateClaimTool(), Mock())
    schema = entry[0]["function"]["parameters"]
    assert schema["properties"]["claims"]["maxItems"] == 8
    claim = {"statement": "DNS replies are blocked.", "sources": ["E1", "E2"]}
    UpdateClaim(claims=[claim])
    UpdateClaim(claims=[claim] * 8)
    with pytest.raises(ValidationError):
        UpdateClaim(claims=[claim] * 9)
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


def stage_batch(claims, state=None, call="1", actor=PRODUCER):
    from functools import partial
    from anthill.reasoning.claim_batch import ClaimBatch

    state = state or EpistemicState(case_id="case", task_id="task")
    prior, edges = dict(state.claims), state.relations
    batch = ClaimBatch({"claims": claims})
    stage = partial(stage_cognition, state, producer=actor, tool_call=("turn", call),
                    allowed_targets=set(), resolve_material=lambda ref, field: BoundRef(ref=ref, version=ref),
                    strict_claim_batch=True)

    def bind(ref, field, version, kind):
        if ref.partition("@")[2] != str(version):
            raise ReferenceIssue(kind, "STALE", field, ref)

    commit = batch.stage(state, stage, lambda *_: None, None, bind)
    return state, batch.feedback(commit, prior, edges)


def finding(name, *sources):
    return {"name": name, "statement": name, "sources": sources or ("E1",)}


@pytest.mark.parametrize("reverse", [False, True])
def test_cycles_and_blocked_descendants_are_order_independent(reverse):
    claims = [finding("a", "E1", "local:b"), finding("b", "local:c"), finding("c", "local:a"),
              finding("other", "local:b"), finding("self", "local:self"),
              finding("valid"), finding("derived", "local:valid"), finding("tail", "local:other")]
    state, result = stage_batch(claims[::-1] if reverse else claims)
    assert {i["name"]: i["status"] for i in result["items"]} == {
        "a": "FAILED", "b": "FAILED", "c": "FAILED", "other": "BLOCKED", "self": "FAILED",
        "valid": "SUCCESS", "derived": "SUCCESS", "tail": "BLOCKED"}
    assert len(state.claims) == 2 and len(state.relations) == 2


def test_duplicate_identities_and_wrong_owner():
    state, first = stage_batch([finding("a"), finding("a"), finding("b", "local:a"), finding("good"),
                                finding("C1"), finding("missing", "local:none")])
    assert [i["status"] for i in first["items"]] == ["FAILED", "FAILED", "BLOCKED", "SUCCESS", "FAILED", "FAILED"]
    ref = first["claims"][0]
    edit = {"ref": ref, "sources": ["E2"]}
    _, result = stage_batch([edit, edit, {**finding("new"), "ref": ref}], state, "2")
    assert result["status"] == "FAILED" and len(result["errors"]) == 3
    _, result = stage_batch([edit, finding("independent")], state, "3",
                            PRODUCER.model_copy(update={"instance_handle": "other"}))
    assert result["status"] == "PARTIAL_SUCCESS"
    assert "you produced" in result["errors"][0]["message"]
    assert len(state.claims) == len(state.relations) == 2


def test_malformed_link_does_not_discard_finding_or_sibling_link():
    row = {**finding("a"), "relations": [
        {"target": "local:b", "relation": "SUPPORTS"},
        {"target": "local:b", "relation": "REFUTES", "reason": "observed"},
        {"target": "local:bad", "relation": "REFUTES", "reason": "observed"}]}
    state, result = stage_batch([row, finding("b"), {**finding("bad"), "extra": True}])
    assert result["status"] == "PARTIAL_SUCCESS"
    assert [i["status"] for i in result["items"][0]["relations"]] == ["FAILED", "SUCCESS", "BLOCKED"]
    assert result["errors"][0]["path"] == "claims[0].relations[0].reason"
    assert len(state.claims) == 2 and len(state.relations) == 3


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("valid", [False, True])
def test_mixed_revision_does_not_rebind_or_lose_prior_sources(reverse, valid):
    state, first = stage_batch([finding("original")])
    ref = first["claims"][0]
    revision = {"ref": ref, "statement": "changed", "sources": ["E1" if valid else "claim:missing@1"]}
    rows = [finding("derived", ref), revision]
    _, result = stage_batch(rows[::-1] if reverse else rows, state, "2")
    assert result["status"] == "PARTIAL_SUCCESS"
    assert {row.statement for row in state.claims.values()} == (
        {"changed"} if valid else {"original", "derived"})
    assert all(e.source.version == 1 for e in state.relations if e.source.ref.startswith("claim:"))


def test_limits_and_unrecognized_fields_fail_closed():
    from anthill.reasoning.claim_batch import ClaimBatch

    for raw in ({"claims": [finding("x")] * 9}, {"claims": "oops"}, {"claims": [finding("x")], "extra": 1},
                {"claims": [dict(finding("x"), relations=[{}] * 16)], "relations": [{}]}):
        with pytest.raises(ValueError):
            ClaimBatch(raw)
    bad = [{**finding(k), k: []} for k in ("supports", "refutes", "revise")]
    state, result = stage_batch(bad + [finding("legit")])
    assert [row["status"] for row in result["items"]] == ["FAILED"] * 3 + ["SUCCESS"]
    assert len(state.claims) == 1


def test_two_node_cycle_does_not_reject_directional_cycles():
    a = dict(finding("a"), relations=[{"relation": "SUPPORTS", "target": "local:b", "reason": "a"}])
    b = dict(finding("b"), relations=[{"relation": "REFUTES", "target": "local:a", "reason": "b"}])
    state, result = stage_batch([a, b, finding("c", "local:d"), finding("d", "local:c")])
    assert [item["status"] for item in result["items"]] == ["SUCCESS"] * 2 + ["FAILED"] * 2
    assert len(state.claims) == 2 and len(state.relations) == 4
