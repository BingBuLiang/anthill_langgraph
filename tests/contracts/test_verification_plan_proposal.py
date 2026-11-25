import json

import pytest
from pydantic import ValidationError

from anthill.contracts.enums import ObjectType, PredicateName
from anthill.contracts.goals import VerificationPlanProposal
from anthill.verification.args import ExistsArgs
from anthill.verification.plan_prompt import build_verification_plan_prompt
from anthill.verification.predicates import PredicateRegistry, PredicateSpec, build_first_registry


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"discovery_intent": "   "},
        {"stopping_rationale": " "},
        {"discovery_intent": "discover peer", "stopping_rationale": "stop"},
        {"discovery_intent": "discover peer", "preferred_next_read": "command"},
        {"discovery_intent": "discover peer", "authorization_ref": "forged"},
    ],
)
def test_invalid_proposal_envelopes(fields) -> None:
    with pytest.raises(ValidationError):
        VerificationPlanProposal.model_validate({"goal_id": "goal", **fields})


def test_prompt_uses_registered_predicates_and_proposal_schema() -> None:
    prompt = build_verification_plan_prompt(build_first_registry())
    assert '"predicate": "EXISTS"' in prompt
    assert '"object_type": "BGP_ROUTE"' in prompt
    assert '"predicate": "POLICY_EVALUATES_TO"' in prompt
    assert '"predicate": "RELATION_EXISTS"' in prompt
    assert '"predicate": "IN_SET"' in prompt
    assert '"predicate": "COMPARE"' in prompt
    assert '"predicate": "SET_CONTAINS"' not in prompt
    assert '"VerificationPlanProposal"' in prompt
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
