import pytest
from pydantic import ValidationError

from anthill.contracts.references import ReferenceIssue
from anthill.reasoning.cognition import stage_cognition
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.proposals import UpdateHypothesis
from anthill.reasoning.records import Producer
from anthill.reasoning.tools import HypothesisCapability, UpdateHypothesisTool
from unittest.mock import Mock
from anthill.tools.registry import is_feedback_entry, register_feedback_tool
from anthill.agents.registry import AgentRoleRegistry


PRODUCER = Producer(role="diagnosis.general", instance_handle="agent")


def stage(state, items, call):
    return stage_cognition(
        state, {"hypotheses": items}, producer=PRODUCER, tool_call=("turn", call),
        allowed_targets={"R1", "R2"}, resolve_material=lambda ref, field: None,
        bind_version=lambda ref, field, expected, kind: None,
        strict_hypothesis_batch=True,
    )


def test_input_requires_creation_mechanism_and_non_null_edits():
    for item in ({}, {"ref": "hyp:abc@1"}, {"mechanism": None}):
        with pytest.raises(ValidationError):
            UpdateHypothesis(hypotheses=[item])
    assert UpdateHypothesis(hypotheses=[{"mechanism": "fault"}]).hypotheses[0].mechanism == "fault"
    schema = UpdateHypothesis.model_json_schema()
    assert schema["$defs"]["HypothesisUpdate"]["properties"]["ref"]["pattern"].startswith("^H")


def test_update_hypothesis_single_item_contract():
    _, entry = register_feedback_tool(UpdateHypothesisTool(), Mock())
    schema = entry[0]["function"]["parameters"]
    items = schema["properties"]["hypotheses"]
    assert items["minItems"] == items["maxItems"] == 1
    assert items["description"]
    fields = schema["$defs"]["HypothesisUpdate"]["properties"]
    assert all(field["description"] for field in fields.values())
    for name, expected in (("mechanism", "string"), ("rationale", "string"), ("fault_targets", "array")):
        assert fields[name].get("type") == expected
        assert "anyOf" not in fields[name]
        with pytest.raises(ValidationError):
            UpdateHypothesis(hypotheses=[{"ref": "hyp:abc@1", name: None}])
    assert fields["fault_targets"]["maxItems"] == 10
    for name in ("mechanism", "rationale"):
        assert (fields[name]["minLength"], fields[name]["maxLength"]) == (1, 1600)
    for batch in ([], [{"mechanism": "A"}, {"mechanism": "B"}]):
        with pytest.raises(ValidationError):
            UpdateHypothesis(hypotheses=batch)
    UpdateHypothesis(hypotheses=[{"ref": "hyp:abc@1", "mechanism": "revised"}])


def test_versions_and_duplicate_registration():
    state = EpistemicState(case_id="case", task_id="task")
    first = stage(state, [{"mechanism": "fault", "fault_targets": ["R1"]}], "1")
    ref = first.hypotheses[0].ref
    same = stage(state, [{"ref": f"{ref}@1", "rationale": "new reason"}], "2")
    assert same.hypotheses[0].version == 1
    repeated = stage(state, [{"mechanism": "fault", "fault_targets": ["R1"], "rationale": "ignored"}], "3")
    assert repeated.explanations == {}
    revised = stage(state, [{"ref": f"{ref}@1", "mechanism": "different"}], "4")
    assert revised.hypotheses[0].version == 2
    assert state.hypothesis_at(ref, 1).mechanism == "fault"


def test_batch_failure_does_not_publish_partial_hypotheses():
    state = EpistemicState(case_id="case", task_id="task")
    with pytest.raises(ReferenceIssue):
        stage(state, [{"mechanism": "first"}, {"mechanism": "bad", "fault_targets": ["unknown"]}], "1")
    assert state.hypothesis_refs == ()
    with pytest.raises(ReferenceIssue):
        stage(state, [{"mechanism": "same"}, {"mechanism": "same"}], "2")
    assert state.hypothesis_refs == ()


def test_revision_to_existing_hypothesis_rejects_atomically():
    state = EpistemicState(case_id="case", task_id="task")
    first = stage(state, [{"mechanism": "fault A"}, {"mechanism": "fault B"}], "1")
    a, b = first.hypotheses
    with pytest.raises(ReferenceIssue) as failure:
        stage(state, [{"ref": f"{b.ref}@1", "mechanism": "fault A"}], "2")
    assert failure.value.field == "hypotheses[0]"
    assert failure.value.ref == f"{b.ref}@1"
    assert state.hypothesis(a.ref) == a
    assert state.hypothesis(b.ref) == b
    assert state.committed(("turn", "2")) is None


@pytest.mark.parametrize("reverse", [False, True])
def test_create_matching_existing_and_revise_same_object_rejects_atomically(reverse):
    state = EpistemicState(case_id="case", task_id="task")
    [original] = stage(state, [{"mechanism": "A", "fault_targets": ["R1"]}], "1").hypotheses
    rows = [
        {"mechanism": "A", "fault_targets": ["R1"]},
        {"ref": f"{original.ref}@1", "mechanism": "B"},
    ]
    with pytest.raises(ReferenceIssue):
        stage(state, rows[::-1] if reverse else rows, "2")
    assert state.hypothesis(original.ref) == original
    assert state.hypothesis_refs == (original.ref,)
    assert state.committed(("turn", "2")) is None


def test_feedback_registration_and_validation_are_native():
    tx = Mock()
    tx.instances.return_value = {"actor": {"turn": "turn"}}
    tx.turn.return_value = ("actor", {"tool_calls": [{"id": "call"}]}, False)
    tx.actions.return_value = []
    tx.diagnosis_events.return_value = []
    context = HypothesisCapability(tx, "case", "actor", None, None)
    name, entry = register_feedback_tool(UpdateHypothesisTool(), lambda *_: context)
    assert name == "update_hypothesis" and is_feedback_entry(entry)
    result, facts = entry[1](tx, "case", "actor", {"hypotheses": [{}]})
    assert result["status"] == "FAILED"
    assert result["errors"][0]["path"] == "hypotheses[0]"
    assert facts == {"cognition_changed": False}
    tx.record.assert_not_called()


def test_hypothesis_tool_role_authorization():
    roles = AgentRoleRegistry.from_package()
    for role in roles.ids():
        tags = roles.get(role).tool_tags
        assert ("update_hypothesis" in tags) == (role == "diagnosis.general")
        assert not {"record_hypotheses", "revise_hypothesis"} & set(tags)
