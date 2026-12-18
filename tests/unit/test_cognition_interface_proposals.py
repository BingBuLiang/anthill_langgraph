"""Offline proposal compilation against the actual E–C–H staging and provenance contracts."""

import pytest
from pydantic import ValidationError

from anthill.contracts.errors import ContractViolation
from anthill.contracts.references import ReferenceIssue
from anthill.reasoning.cognition import stage_cognition
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.proposals import (
    RecordClaims,
    RecordHypotheses,
    ReviseHypothesis,
    compile_cognition,
    inline_sources,
    proposal_field,
)
from anthill.reasoning.provenance import trace
from anthill.reasoning.records import BoundRef, Producer

GDA = Producer(role="diagnosis.general", instance_handle="g")
LINK = {"target": "hyp:h@1", "reason": "A required condition is absent."}
MATERIAL = {"E1": "E1", "E3": "E3"}


def _stage(state, call, data):
    def material(ref, field):
        if ref not in MATERIAL:
            raise ReferenceIssue("EVIDENCE", "NOT_DELIVERED", field, ref)
        return BoundRef(ref=ref, version=MATERIAL[ref])

    def bind(ref, field, version, kind):
        if not ref.endswith(f"@{version}"):
            raise ReferenceIssue(kind, "STALE", field, ref)

    return stage_cognition(
        state, data, producer=GDA, tool_call=("turn", call), allowed_targets={"r", "s"},
        resolve_material=material, bind_version=bind,
        citation_receipts=lambda ref, _: ("receipt:1",) if ref == "E3" else (),
    )


def test_minimal_calls_and_conditional_fields():
    statement = {"claims": [{"statement": "port down"}]}
    mechanism = {"hypotheses": [{"mechanism": "link failure"}]}
    assert compile_cognition(RecordClaims.model_validate(statement)) == statement
    assert compile_cognition(RecordHypotheses.model_validate(mechanism)) == mechanism
    schema = ReviseHypothesis.model_json_schema()
    assert schema["properties"]["fault_targets"]["maxItems"] == 10
    for field in ("fault_targets", "mechanism", "rationale"):
        with pytest.raises(ValidationError) as exc:
            ReviseHypothesis.model_validate({"ref": "hyp:x", field: None})
        assert exc.value.errors()[0]["loc"] == (field,)
    with pytest.raises(ValidationError):
        ReviseHypothesis.model_validate({"ref": "hyp:x"})
    with pytest.raises(ValidationError):
        RecordHypotheses.model_validate({"hypotheses": [{"mechanism": "x", "basis_refs": []}]})


@pytest.mark.parametrize("body", [
    {},
    {"claims": [{"statement": "x", "name": "c", "revise": "claim:y@1"}]},
    {"claims": [{"statement": "x", "revise": "local:fake"}]},
    {"claims": [{"statement": "x", "name": "local:b"}]},
    {"claims": [{"statement": "x", "ref": "claim:id"}]},
    {"claims": [{"statement": "x", "producer": "other"}]},
    {"claims": [{"statement": "x", "refutes": [{"target": "hyp:y"}]}]},
    {"claims": [{"statement": "x", "supports": [{**LINK, "reason": "   "}]}]},
    {"relations": [{"source": "E1", "target": "hyp:y", "relation": "SUPPORTS"}]},
    {"relations": [{"source": "E1", "target": "hyp:y", "relation": "CONFIRMS"}]},
])
def test_invalid_input_rejected_before_staging(body):
    with pytest.raises(ValidationError):
        RecordClaims.model_validate(body)


def test_existing_batch_limits_apply_after_expanding_directions():
    body = {"claims": [{"statement": "x", "supports": [LINK] * 8, "refutes": [LINK] * 8}]}
    assert len(compile_cognition(RecordClaims.model_validate(body))["relations"]) == 16
    with pytest.raises(ValidationError, match="at most 16"):
        RecordClaims.model_validate({
            **body, "relations": [{"source": "E1", "target": "hyp:y", "relation": "GROUNDS"}]
        })


def test_compiled_fields_preserve_original_relation_and_device_indices():
    proposal = RecordClaims.model_validate({
        "claims": [
            {"statement": "A", "name": "a", "supports": [LINK]},
            {"statement": "B", "revise": "claim:b@1", "refutes": [LINK, LINK]},
        ],
        "relations": [{"source": "E1", "target": "local:a", "relation": "GROUNDS"}],
    })
    data = compile_cognition(proposal)
    assert inline_sources(proposal) == {1: 0, 2: 1, 3: 1}
    assert data["relations"][2]["source_ref"] == "claim:b@1"
    for path, expected in {
        "relations[0].source_ref": "relations[0].source",
        "relations[1].target_ref": "claims[0].supports[0].target",
        "relations[3].reason": "claims[1].refutes[1].reason",
        "relations[3].source_ref": "claims[1].revise",
        "claims[1].ref": "claims[1].revise",
    }.items():
        assert proposal_field(proposal, path) == expected
    edit = ReviseHypothesis.model_validate({"ref": "hyp:h", "fault_targets": ["s", "s", "a"]})
    assert proposal_field(edit, "hypotheses[0].fault_targets[0]", "a") == "fault_targets[2]"
    assert proposal_field(edit, "hypotheses[0].basis_refs[0]") == "sources[0]"
    assert proposal_field(edit, "hypotheses[0].ref") == "ref"


def test_implicit_alias_cannot_be_guessed_or_capture_an_explicit_name():
    claim = {"statement": "x", "refutes": [LINK]}
    proposal = RecordClaims.model_validate({"claims": [claim]})
    data = compile_cognition(proposal)
    hidden = data["claims"][0]["ref"]
    assert data["relations"][0]["source_ref"] == hidden
    assert compile_cognition(proposal) == data
    named = RecordClaims.model_validate({"claims": [
        claim, {"statement": "y", "name": hidden.removeprefix("local:")},
    ]})
    assert compile_cognition(named)["claims"][0]["ref"] != hidden
    guessed = RecordClaims.model_validate({
        "claims": [claim, {"statement": "z", "sources": [hidden]}]
    })
    state = EpistemicState(task_id="T0", case_id="case")
    with pytest.raises(ReferenceIssue) as exc:
        _stage(state, "bad", compile_cognition(guessed))
    assert proposal_field(guessed, exc.value.field) == "claims[1].sources[0]"
    assert not state.claims and not state.relations


@pytest.mark.parametrize(("second", "path"), [
    ({"name": "a"}, "claims[1].name"),
    ({"sources": ["E1", "ev:bad"]}, "claims[1].sources[1]"),
    ({"refutes": [LINK]}, "claims[1].refutes[0].target"),
])
def test_bad_batch_is_atomic_and_can_be_corrected(second, path):
    state = EpistemicState(task_id="T0", case_id="case")
    first = {"statement": "one", "name": "a", "sources": ["E1"]}
    proposal = RecordClaims.model_validate({"claims": [first, {"statement": "two", **second}]})
    with pytest.raises(ReferenceIssue) as exc:
        _stage(state, "bad", compile_cognition(proposal))
    assert proposal_field(proposal, exc.value.field, exc.value.ref) == path
    assert not state.claims and not state.relations and state.committed(("turn", "bad")) is None
    corrected = compile_cognition(RecordClaims.model_validate({"claims": [first]}))
    accepted = _stage(state, "ok", corrected)
    assert _stage(state, "ok", corrected) == accepted
    with pytest.raises(ContractViolation, match="COGNITION_CALL_CONFLICT"):
        _stage(state, "ok", {"claims": [{"statement": "different"}]})


def test_new_calls_match_internal_commits_history_and_exact_provenance():
    actual, control = (EpistemicState(task_id="T0", case_id="case") for _ in range(2))

    def compare(call, proposal, expected):
        result = _stage(actual, call, compile_cognition(proposal))
        assert result == _stage(control, call, expected)
        assert actual.relations == control.relations
        return result

    mechanisms = [{"mechanism": "filter", "fault_targets": ["r"]}, {"mechanism": "link"}]
    initial = RecordHypotheses.model_validate({"hypotheses": mechanisms})
    a, b = compare("1", initial, {"hypotheses": mechanisms}).hypotheses
    assert compare("2", initial, {"hypotheses": mechanisms}).hypotheses == (a, b)
    assert len(actual.hypothesis_refs) == 2
    h, other = a.ref + "@1", b.ref + "@1"
    findings = RecordClaims.model_validate({"claims": [
        {"statement": "A", "name": "a", "sources": ["E3"]},
        {"statement": "B", "name": "b", "sources": ["local:a"],
         "supports": [{"target": h, "reason": "filter present"}],
         "refutes": [{"target": other, "reason": "link is up"}]},
    ]})
    c, d = compare("3", findings, {
        "claims": [
            {"statement": "A", "ref": "local:a", "basis_refs": ["E3"]},
            {"statement": "B", "ref": "local:b", "basis_refs": ["local:a"]},
        ],
        "relations": [
            dict(source_ref="local:b", target_ref=h, relation="SUPPORTS", reason="filter present"),
            dict(source_ref="local:b", target_ref=other, relation="REFUTES", reason="link is up"),
        ],
    }).claims
    sources = ["E1", d.ref + "@1"]
    same = compare("4", ReviseHypothesis.model_validate({"ref": h, "sources": sources}),
                   {"hypotheses": [{"ref": h, "basis_refs": sources}]})
    assert same.hypotheses == (a,)
    root = BoundRef(ref=a.ref, version=1)
    proof = trace(actual, root, material=MATERIAL.get)
    assert proof == trace(control, root, material=MATERIAL.get)
    assert len(proof.claims) == len(proof.evidence) == 2
    assert any(r.citation_receipt_ids == ("receipt:1",) for r in proof.relations)
    claim = c.ref + "@1"
    edit = RecordClaims.model_validate({"claims": [{"revise": claim, "statement": "A2"}]})
    compare("5", edit, {"claims": [{"ref": claim, "statement": "A2"}]})
    clear = ReviseHypothesis.model_validate({"ref": h, "fault_targets": []})
    updated = compare("6", clear, {"hypotheses": [{"ref": h, "fault_targets": []}]})
    assert updated.hypotheses[0].version == 2 and not updated.hypotheses[0].fault_targets
    assert actual.claim_at(c.ref, 1) == c and actual.hypothesis_at(a.ref, 1) == a
    assert trace(actual, root, historical=True) == proof
    assert not any(r.target == root for r in actual.current_relations(MATERIAL.get))
