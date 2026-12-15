"""Native tools use strict JSON, without grammar repair, at the wire boundary."""

import pytest

from anthill.host.exceptions import ModelCallFailed
from anthill.host.tools import native_action


@pytest.mark.parametrize("raw,code", [
    ('{"args":1,"args":1}', "duplicate_json_key"),
    ('{"nested":[{"x":1,"x":3}]}', "duplicate_json_key"),
    ('{"args":{"value":1e999}}', "json_invalid"),
    ('{"args":{"value":NaN}}', "json_invalid"),
    ('{"args":{"value":Infinity}}', "json_invalid"),
    ('{"args":{}} {"action":{}}', "json_invalid"),
    ('[]', "ARGUMENT_OBJECT_REQUIRED"),
])
def test_native_json_rejects_ambiguous_and_non_object_proposals(raw, code):
    call = {"function": {"name": "review", "arguments": raw}}
    with pytest.raises(ModelCallFailed) as failure:
        native_action(call, {"review": None})
    assert failure.value.code == code


@pytest.mark.parametrize("raw", [
    '\x60\x60\x60json\n{"content":"Valid text"}\n\x60\x60\x60',
    '{"content":"Valid text",}',
])
def test_native_json_does_not_repair_provider_arguments(raw):
    with pytest.raises(ModelCallFailed):
        native_action({"function": {"name": "report", "arguments": raw}}, {})
