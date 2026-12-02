"""The structured backend accepts one unambiguous proposal at a time."""

import json

import pytest

from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.infrastructure.agent_backends.structured_openai import _parse_model_json


@pytest.mark.parametrize("raw,code", [
    ('{"action":1,"action":1}', "duplicate_json_key"),
    ('{"action":1,"action":2}', "duplicate_json_key"),
    ('{"action":{"kind":"STOP","kind":"READ_NETWORK"}}', "duplicate_json_key"),
    ('{"action":{"value":NaN}}', "json_invalid"),
    ('{"action":{"value":Infinity}}', "json_invalid"),
    ('{"action":{}} {"action":{}}', "json_invalid"),
    ('[]', "json_object_required"),
])
def test_ambiguous_and_non_object_proposals_are_rejected(raw, code):
    with pytest.raises(ModelCallFailed, match=code) as failure:
        _parse_model_json(raw)
    assert failure.value.detail[0]["retryable"]


@pytest.mark.parametrize("raw, expected_kind", [
    ('{"a":1,"a":2,"nested":[{"x":1,"x":3}]}', "DUPLICATE_KEY_LAST_VALUE"),
    ('```json\n{"a":1,"a":2,"nested":[{"x":1,"x":3}]}\n```', "CODE_FENCE+DUPLICATE_KEY_LAST_VALUE"),
    ('{"a":1,"a":2,"nested":[{"x":1,"x":3},],}', "TRAILING_COMMA+DUPLICATE_KEY_LAST_VALUE"),
])
def test_duplicate_repair_keeps_last_nested_values(raw, expected_kind):
    cleaned, repair = _parse_model_json(raw, repair_duplicate_keys=True)
    assert json.loads(cleaned) == {"a": 2, "nested": [{"x": 3}]}
    assert repair == expected_kind


@pytest.mark.parametrize("raw", [
    '{"a":1,"a":2} trailing',
    '{"a":1,"a":NaN}',
    '{"a":1,"a":2',
    '[{"a":1,"a":2}]',
])
def test_duplicate_repair_preserves_other_json_rejections(raw):
    with pytest.raises(ModelCallFailed):
        _parse_model_json(raw, repair_duplicate_keys=True)


def test_one_fenced_object_is_accepted():
    cleaned, repair = _parse_model_json('```json\n{"action":{"kind":"STOP"}}\n```')
    assert json.loads(cleaned) == {"action": {"kind": "STOP"}}
    assert repair == "CODE_FENCE"
