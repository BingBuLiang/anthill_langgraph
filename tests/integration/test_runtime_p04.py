"""Malformed SDK actions, constrained closure and a known unsupported source."""

import pytest

from anthill.host.exceptions import ModelCallFailed
from anthill.host.native_tools import tool_arguments


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ('{"k":1,"k":2}', "duplicate_json_key"),
        ('{"k":{"x":1,"x":2,}}', "json_invalid"),
        ('{"k":NaN}', "json_invalid"),
        ('{"k":1e999}', "json_invalid"),
        ('{"k": [1,,]}', "json_invalid"),
        ('{"k": [1,]', "json_invalid"),
        ('{"required":,}', "json_invalid"),
        ("[]", "ARGUMENT_OBJECT_REQUIRED"),
    ],
)
def test_unrecoverable_native_arguments(value, code):
    call = {"function": {"name": "evaluate", "arguments": value}}
    with pytest.raises(ModelCallFailed) as failure:
        tool_arguments(call, {"evaluate"})
    assert failure.value.code == code
