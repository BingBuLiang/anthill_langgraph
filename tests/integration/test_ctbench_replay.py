"""The native CTBench gateway keeps replay provenance and scopes model-visible config."""
import json

import pytest

from anthill.contracts.enums import ObservationStatus
from anthill.contracts.errors import PermissionDenied
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import SCOPED_CONFIG, CTBenchEnvironment
from anthill.network.raw_outputs import RawOutputStore


class ReplayClient(CTBenchClient):
    def __init__(self, *, mismatched: bool = False):
        super().__init__()
        self.mismatched = mismatched
        self.requests = []

    async def request(self, path, payload=None):
        self.requests.append((path, payload))
        if path == "/ip/health":
            body = {"status": "ok"}
        elif path.endswith("get_devices_list"):
            body = {
                "status": "success", "question_id": 1, "device_count": 2,
                "devices": ["Core_SW_01", "Core_SW_02"],
            }
        else:
            assert payload == {
                "question_number": 1, "device_name": "Core_SW_01",
                "command": "display current-configuration",
            }
            body = {
                "status": "success", "command_executed": "display current-configuration",
                "device_name": "Core_SW_02" if self.mismatched else "Core_SW_01",
                "result": (
                    "interface Vlanif120\n ip address 192.0.2.1 255.255.255.0\n"
                    " vrrp vrid 1 virtual-ip 192.0.2.254\n"
                    " vrrp vrid 1 authentication-mode simple private\n"
                    "#\ninterface Vlanif121\n ip address 198.51.100.1 255.255.255.0\n"
                ),
            }
        return HTTPReply(200, json.dumps(body).encode())


@pytest.mark.parametrize("mismatched", [False, True])
async def test_scoped_replay_preserves_http_capture_and_validates_identity(tmp_path, mismatched):
    client = ReplayClient(mismatched=mismatched)
    archive = RawOutputStore(tmp_path / "outputs", "case:ctbench")
    session = (await CTBenchEnvironment(client).connect()).with_raw_outputs(archive)
    request = ReadRequest(
        request_id="request:1", case_id="case:ctbench", device="CORE_SW_01",
        operation=READ_CLI, args={"command": SCOPED_CONFIG},
    )
    observation = await session.read(request)
    assert observation.matches_request(request)
    assert observation.payload["source"] == "CTBENCH_STATIC_REPLAY"
    assert observation.payload["http_body_sha256"]
    assert observation.normalization_status == "UNSUPPORTED"
    if mismatched:
        assert observation.status == ObservationStatus.FAILED
        assert not observation.raw_output_refs
    else:
        assert observation.status == ObservationStatus.SUCCEEDED
        [stdout] = observation.raw_output_refs
        window = archive.read_range(stdout.digest, stdout.captured_bytes, 0, stdout.captured_bytes)
        assert window.data == (
            b"interface Vlanif120\n ip address 192.0.2.1 255.255.255.0\n"
            b" vrrp vrid 1 virtual-ip 192.0.2.254\n"
        )

    with pytest.raises(PermissionDenied, match="CTBENCH_REPLAY_NOT_ALLOWED"):
        denied = request.model_copy(update={"args": {"command": "display current-configuration"}})
        await session.read(denied)
    assert len(client.requests) == 3


@pytest.mark.parametrize("reply, code, truncated", [
    (HTTPReply(0, b"", error="CONNECTION_FAILED"), "CONNECTION_FAILED", False),
    (HTTPReply(200, b'{"partial":', truncated=True), "OUTPUT_TRUNCATED", True),
    (HTTPReply(422, json.dumps({"device_name": "Core_SW_01", "command_executed":
        "display vlan", "result": "missing", "reason": "File missing"}).encode()),
     "CTBENCH_CAPTURE_MISSING", False),
])
async def test_failure_status_and_captured_bytes_are_preserved(tmp_path, reply, code, truncated):
    client = ReplayClient()
    session = await CTBenchEnvironment(client).connect()
    async def respond(path, payload=None):
        return reply
    client.request = respond
    archive = RawOutputStore(tmp_path / "outputs", "case:ctbench")
    request = ReadRequest(request_id="request:failed", case_id="case:ctbench", device="CORE_SW_01",
        operation=READ_CLI, args={"command": "display vlan"})
    result = await session.with_raw_outputs(archive).read(request)
    assert result.status != ObservationStatus.SUCCEEDED
    assert result.error_code == code and result.truncated == truncated
    if reply.body:
        [ref] = result.raw_output_refs
        assert archive._verified(ref.digest, ref.captured_bytes) == reply.body
        assert ref.truncated == truncated


async def test_large_response_is_archived_in_full(tmp_path):
    client = ReplayClient()
    session = await CTBenchEnvironment(client).connect()
    text = "x" * (1024 * 1024 + 7)
    reply = HTTPReply(200, json.dumps({"device_name": "Core_SW_01", "command_executed":
        "display vlan", "result": text, "status": "success"}).encode())
    async def respond(path, payload=None):
        return reply
    client.request = respond
    archive = RawOutputStore(tmp_path / "outputs", "case:ctbench")
    request = ReadRequest(request_id="request:large", case_id="case:ctbench", device="CORE_SW_01",
        operation=READ_CLI, args={"command": "display vlan"})
    result = await session.with_raw_outputs(archive).read(request)
    [ref] = result.raw_output_refs
    assert archive._verified(ref.digest, ref.captured_bytes) == text.encode()
    assert archive._verified(result.payload["http_body_sha256"], len(reply.body)) == reply.body
