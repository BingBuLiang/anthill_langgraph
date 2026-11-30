import pytest
from pydantic import ValidationError

from anthill.contracts.goals import VerificationTurnProposal

NETWORK = {
    "kind": "READ_NETWORK",
    "request": {"device": "CE", "operation": "read_bgp_peer", "purpose": "Check peer state"},
}
CLI = {
    "kind": "READ_CLI",
    "request": {"device": "CE", "command": "show ip ospf", "purpose": "Check OSPF adjacencies"},
}
STOP = {"kind": "STOP", "reason": "The remaining condition is unobservable"}
CLAIM = {
    "claim": {
        "predicate": "EXISTS",
        "subject": {"object_type": "BGP_ROUTE", "identity": {"prefix": "192.0.2.0/24"}},
        "args": {},
        "scope": {"device": "CE"},
    },
    "role": "DECISIVE",
    "relevance": "A direct route check",
}
ASSESSMENT = {
    "statement": "Peer is established",
    "assessment": "UNDETERMINED",
    "explanation": "Peer state is currently unobserved",
}


@pytest.mark.parametrize("action", [
    NETWORK,
    CLI,
    {"kind": "INSPECT_EVIDENCE", "request": {"operation": "get_evidence", "evidence_id": "ev"}},
    {"kind": "LOAD_SKILL", "request": {"query": "OSPF"}},
    {"kind": "EVALUATE", "claims": [CLAIM]},
    {"kind": "EVALUATE", "assessments": [ASSESSMENT]},
    {"kind": "EVALUATE", "claims": [CLAIM], "assessments": [ASSESSMENT]},
    {"kind": "DISCOVER_BINDING", "token": "binding:1"},
    {"kind": "RETRY_OBLIGATION", "obligation_refs": ["ob:1"]},
    STOP,
])
def test_verification_action_branches(action) -> None:
    assert VerificationTurnProposal.model_validate({"action": action}).action.kind == action["kind"]


@pytest.mark.parametrize("raw", [
    {},
    {"action": {}},
    {"action": {"kind": "UNKNOWN"}},
    {"action": [NETWORK, STOP]},
    {"action": NETWORK, "stop": STOP},
    {"action": {**NETWORK, "claims": [CLAIM]}},
    {"action": {**STOP, "read_network": NETWORK["request"]}},
    {"action": {"kind": "LOAD_SKILL", "request": {"query": "x"}, "assessments": []}},
    {"action": {"kind": "EVALUATE"}},
    {"action": {"kind": "EVALUATE", "claims": [CLAIM, {}]}},
    {"action": {"kind": "EVALUATE", "assessments": [ASSESSMENT, {}]}},
    {"action": {"kind": "EVALUATE", "assessments": [ASSESSMENT] * 17}},
    {"action": {"kind": "RETRY_OBLIGATION", "obligation_refs": []}},
    {"action": {"kind": "DISCOVER_BINDING", "token": " "}},
    {"action": {"kind": "STOP", "reason": " "}},
    *({"action": STOP, identity: "forged"} for identity in (
        "goal_id", "assignment_ref", "case_id", "authorization_ref",
    )),
])
def test_invalid_turns(raw) -> None:
    with pytest.raises(ValidationError):
        VerificationTurnProposal.model_validate(raw)


@pytest.mark.parametrize("read", [NETWORK, CLI])
def test_read_local_investigation_constraints(read) -> None:
    outcomes = [
        {"observation": "up", "impact": "supports"},
        {"observation": "down", "impact": "refutes"},
    ]
    valid = {
        **read, "request": {**read["request"], "refresh_reason": "Compare time samples"},
        "sampling_intent": "TIME_SERIES", "material_gap": "Unknown peer state",
        "expected_outcomes": outcomes, "investigation_refs": ["premise:1"],
    }
    VerificationTurnProposal.model_validate({"action": valid})
    for action in (
        {**valid, "request": read["request"]},
        {**valid, "request": {**valid["request"], "purpose": ""}},
        {**valid, "material_gap": None},
        {**valid, "expected_outcomes": [outcomes[0]] * 2},
        {**valid, "expected_outcomes": [outcomes[0], {**outcomes[1], "impact": "supports"}]},
        {**valid, "expected_outcomes": outcomes * 3},
        {**valid, "investigation_refs": ["premise:1"] * 9},
    ):
        with pytest.raises(ValidationError):
            VerificationTurnProposal.model_validate({"action": action})


@pytest.mark.parametrize("form", ["AssessmentPremise", "DirectAssessment"])
def test_runtime_schema_exposes_exactly_the_four_assessment_states(form):
    fields = VerificationTurnProposal.model_json_schema()["$defs"][form]["properties"]
    assert fields["assessment"]["enum"] == ["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]
    assert "historical_assessment" not in fields
    candidate = {**ASSESSMENT, "assessment": "UNRESOLVED"}
    if form == "DirectAssessment":
        del candidate["statement"]
    with pytest.raises(ValidationError):
        VerificationTurnProposal.model_validate({
            "action": {"kind": "EVALUATE", "assessments": [candidate]},
        })
