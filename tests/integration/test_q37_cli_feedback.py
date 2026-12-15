"""Replay the Q37 rejected reads on the current CTBench gateway and native SDK."""

import pytest


@pytest.mark.parametrize(("text", "expected"), [
    ("", "EMPTY_OUTPUT"),
    ("<EXAMPLE> display version\n", "EMPTY_OUTPUT"),
    ("% Invalid input detected at '^' marker.", "COMMAND_ERROR"),
    ("description Error:Incomplete command", "OUTPUT_PRESENT"),
    ("!\nbanner login\nError:Incomplete command\nend", "OUTPUT_PRESENT"),
])
def test_cli_response_envelope(text, expected):
    from anthill.network.errors import cli_output_status

    assert cli_output_status("display version", text) == expected
