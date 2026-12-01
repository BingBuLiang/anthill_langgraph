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


def test_one_fenced_object_is_accepted():
    cleaned, repair = _parse_model_json('```json\n{"action":{"kind":"STOP"}}\n```')
    assert json.loads(cleaned) == {"action": {"kind": "STOP"}}
    assert repair == "CODE_FENCE"
