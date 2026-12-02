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


@pytest.mark.parametrize("raw", [
    '{"nested":[{"x":1,"x":3}]}',
    '```json\n{"nested":[{"x":1,"x":3}]}\n```',
    '{"nested":[{"x":1,"x":3},],}',
])
def test_nested_duplicate_keys_are_rejected_even_if_syntax_can_be_repaired(raw):
    with pytest.raises(ModelCallFailed, match="duplicate_json_key"):
        _parse_model_json(raw)


def test_one_fenced_object_is_accepted():
    cleaned, repair = _parse_model_json('```json\n{"action":{"kind":"STOP"}}\n```')
    assert json.loads(cleaned) == {"action": {"kind": "STOP"}}
    assert repair == "CODE_FENCE"
