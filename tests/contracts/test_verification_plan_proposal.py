import json

import pytest
from pydantic import ValidationError

from anthill.contracts.enums import ObjectType, PredicateName
from anthill.contracts.goals import VerificationTurnProposal
from anthill.verification.args import ExistsArgs
from anthill.verification.plan_prompt import build_verification_plan_prompt
from anthill.verification.predicates import PredicateRegistry, PredicateSpec, build_first_registry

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
    "assessment": "UNRESOLVED",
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


def test_prompt_uses_registered_predicates_and_proposal_schema() -> None:
    prompt = build_verification_plan_prompt(build_first_registry())
    assert '"predicate": "EXISTS"' in prompt
    assert '"object_type": "BGP_ROUTE"' in prompt
    assert '"predicate": "POLICY_EVALUATES_TO"' in prompt
    assert '"predicate": "RELATION_EXISTS"' in prompt
    assert '"predicate": "IN_SET"' in prompt
    assert '"predicate": "COMPARE"' in prompt
    assert '"predicate": "SET_CONTAINS"' not in prompt
    assert '"VerificationTurnProposal"' in prompt
    assert "preferred_next_read" not in prompt


def test_prompt_lists_one_entry_per_predicate_and_object_type() -> None:
    r"""同一谓词在不同对象类型上是两条条目，顺序固定且可复现。

    提示里不能出现"EXISTS: 适用于多个对象类型"这种聚合写法——那会让 Agent 以为
    同一套证据规则适用于所有对象。
    """
    registry = PredicateRegistry()
    for subject_type, checker in (
        (ObjectType.ROUTE_MAP_ENTRY, "core.config_entry_exists.v1"),
        (ObjectType.BGP_ROUTE, "core.exists.v1"),
    ):
        registry.register(
            PredicateSpec(PredicateName.EXISTS, subject_type, ExistsArgs, checker)
        )

    prompt = build_verification_plan_prompt(registry)
    payload = next(
        line
        for line in prompt.splitlines()
        if line.startswith("[") and '"predicate": "EXISTS"' in line
    )
    entries = json.loads(payload)

    assert [entry["object_type"] for entry in entries] == ["BGP_ROUTE", "ROUTE_MAP_ENTRY"]
    assert "Each entry is one (predicate, object type) pair" in prompt
