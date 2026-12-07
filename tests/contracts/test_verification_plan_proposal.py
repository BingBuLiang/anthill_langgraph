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
REPORT = {"kind": "REPORT_VERIFICATION", "status": None, "rationale": "The remaining condition is unobservable"}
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

@pytest.mark.parametrize("action", [
    NETWORK,
    CLI,
    {"kind": "INSPECT_EVIDENCE", "request": {"operation": "inspect", "ref": "ev"}},
    {"kind": "LOAD_SKILL", "request": {"query": "OSPF"}},
    {"kind": "EVALUATE", "claims": [CLAIM]},
    {"kind": "DISCOVER_BINDING", "token": "binding:1"},
    {"kind": "RETRY_OBLIGATION", "obligation_refs": ["ob:1"]},
    REPORT,
])
def test_verification_action_branches(action) -> None:
    assert VerificationTurnProposal.model_validate({"action": action}).action.kind == action["kind"]


@pytest.mark.parametrize("raw", [
    {},
    {"action": {}},
    {"action": {"kind": "UNKNOWN"}},
    {"action": [NETWORK, REPORT]},
    {"action": NETWORK, "stop": REPORT},
    {"action": {**NETWORK, "claims": [CLAIM]}},
    {"action": {**NETWORK, "investigation_refs": ["premise:1"]}},
    {"action": {**REPORT, "read_network": NETWORK["request"]}},
    {"action": {"kind": "LOAD_SKILL", "request": {"query": "x"}, "assessments": []}},
    {"action": {"kind": "EVALUATE"}},
    {"action": {"kind": "EVALUATE", "claims": [CLAIM, {}]}},
    {"action": {"kind": "RETRY_OBLIGATION", "obligation_refs": []}},
    {"action": {"kind": "DISCOVER_BINDING", "token": " "}},
    {"action": {"kind": "REPORT_VERIFICATION", "status": None, "rationale": " "}},
    *({"action": REPORT, identity: "forged"} for identity in (
        "goal_id", "assignment_ref", "case_id", "authorization_ref",
    )),
])
def test_invalid_turns(raw) -> None:
    with pytest.raises(ValidationError):
        VerificationTurnProposal.model_validate(raw)


@pytest.mark.parametrize("read", [NETWORK, CLI])
def test_read_refresh_requires_a_non_empty_reason_when_given(read):
    action = {**read, "request": {**read["request"], "refresh_reason": "Compare time samples"}}
    VerificationTurnProposal.model_validate({"action": action})
    with pytest.raises(ValidationError):
        VerificationTurnProposal.model_validate({
            "action": {**read, "request": {**read["request"], "refresh_reason": ""}},
        })


def test_native_report_uses_shared_evaluation_states():
    from anthill.contracts.goals import ReportVerification

    fields = ReportVerification.model_json_schema()["properties"]
    assert fields["status"]["anyOf"][0]["enum"] == ["SUPPORTED", "REFUTED", "PROVISIONAL", "UNDETERMINED"]
    assert fields["status"]["anyOf"][1] == {"type": "null"}
    assert "assessments" not in fields
    with pytest.raises(ValidationError):
        ReportVerification.model_validate({**REPORT, "status": "UNRESOLVED"})
