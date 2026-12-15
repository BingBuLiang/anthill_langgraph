"""Failure, scope and capture integrity at the CLI boundary."""

import pytest
from test_p2_provenance import _gateway, cli_request

from anthill.evidence.capture import capture_matches_request
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.tools import read_feedback


@pytest.mark.parametrize(
    "status,code",
    [
        ("FAILED", "NETWORK_UNREACHABLE"),
        ("TIMED_OUT", "TIMEOUT"),
        ("PERMISSION_DENIED", "PERMISSION_DENIED"),
        ("UNSUPPORTED", "UNSUPPORTED_OPERATION"),
    ],
)
async def test_execution_failure_is_recorded(status, code):
    adapter = FakeReadGateway(
        {("CE", "show version"): FakeResponse(status=status, error_code=code)}
    )
    request = cli_request()
    row = await _gateway(adapter).read(request)
    assert row.status == status and read_feedback(row, request).error_code == code
    assert not row.usable_stdout and len(adapter.calls) == 1


@pytest.mark.parametrize("field", ["case_id", "request_id", "device", "operation", "payload"])
async def test_response_identity_mismatch(field):
    class Wrong(FakeReadGateway):
        async def read(self, request):
            row = await super().read(request)
            return row.model_copy(
                update={
                    field: {"executed_command": "show ip route"} if field == "payload" else "other"
                }
            )

    row = await _gateway(Wrong({("CE", "show version"): {}})).read(cli_request())
    assert row.error_code == "RESPONSE_REQUEST_MISMATCH" and not row.usable_stdout


async def test_independent_reads_and_scope():
    adapter = FakeReadGateway({("CE", "show version"): FakeResponse(truncated=True)})
    gateway = _gateway(adapter)
    req = cli_request()
    denied = await gateway.read(req.model_copy(update={"case_id": "other"}))
    assert denied.status == "PERMISSION_DENIED" and not adapter.calls
    first = await gateway.read(req)
    second = await gateway.read(req.model_copy(update={"request_id": "new"}))
    assert first.observation_id != second.observation_id and len(adapter.calls) == 2
    assert first.truncated and not first.usable_stdout
    for payload in ({}, {"executed_command": "show ip route"}):
        assert not capture_matches_request(first.model_copy(update={"payload": payload}))
