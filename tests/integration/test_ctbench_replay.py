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
