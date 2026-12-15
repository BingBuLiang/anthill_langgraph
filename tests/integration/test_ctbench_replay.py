"""The native CTBench gateway archives the exact output of a scoped command."""
import json

import pytest

from anthill.evidence.observations import ObservationStatus
from anthill.contracts.errors import PermissionDenied
from anthill.network.reads import STATIC_REPLAY_CONFIGURATION, ReadRequest
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import (
    CONFIG_CAPTURE,
    CTBenchEnvironment,
    CTBenchReadPolicy,
)
from anthill.evidence.raw_outputs import RawOutputStore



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
                "command": CONFIG_CAPTURE,
            }
            body = {
                "status": "success", "command_executed": CONFIG_CAPTURE,
                "device_name": "Core_SW_02" if self.mismatched else "Core_SW_01",
                "result": (
                    "sysname Core_SW_01\n#\n"
                    "interface Vlanif120\n ip address 192.0.2.1 255.255.255.0\n"
                    " vrrp vrid 1 virtual-ip 192.0.2.254\n"
                    "#\ninterface Vlanif121\n description outside the approved scope\n"
                ),
            }
        return HTTPReply(200, json.dumps(body).encode())


async def test_q37_replay_uses_selected_question_for_inventory_and_capture():
    class Replay37(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                assert payload == {"question_id": 37}
                body = {
                    "status": "success", "question_id": "37", "device_count": 1,
                    "devices": ["TestClient"],
                }
            else:
                assert payload == {
                    "question_number": 37, "device_name": "TestClient", "command": "ip route",
                }
                body = {
                    "status": "success", "command_executed": "ip route",
                    "device_name": "TestClient", "result": "default via 192.0.2.1",
                }
            return HTTPReply(200, json.dumps(body).encode())

    session = await CTBenchEnvironment(Replay37(), 37, {"TESTCLIENT": ("ip route",)}).connect()
    assert session.directory.lab_name == "ctbench-q37"
    assert session.snapshot.config_epoch.startswith("ctbench-static:q37:")
    observation = await session.read(ReadRequest(
        request_id="request:q37", case_id="case:ctbench-q37:fixture", device="TESTCLIENT",
        command="ip route",
    ))
    assert observation.status == ObservationStatus.SUCCEEDED
    assert observation.payload["platform"] == "ctbench-ip"
    assert "command_family" not in observation.payload


def test_ctbench_policy_does_not_disclose_unfiltered_catalog() -> None:
    policy = CTBenchReadPolicy(
        {
            "CORE_SW_01": ("display ip routing-table", "display current-configuration"),
            "AGG_SW_01": ("display vlan",),
        },
        question_number=37,
    )

    decision = policy.admit(
        platform="ctbench-display",
        device="CORE_SW_01",
        command="display ip routing-table 114.114.114.114",
    )

    assert decision.admitted is False
    assert decision.reason_code == "COMMAND_FAMILY_DENIED"
    assert "CORE_SW_01" not in decision.reason
    assert "display ip routing-table" not in decision.reason
    assert "display current-configuration" not in decision.reason
    assert "display vlan" not in decision.reason


@pytest.mark.parametrize("mismatched", [False, True])
async def test_config_replay_preserves_http_capture_and_validates_identity(tmp_path, mismatched):
    client = ReplayClient(mismatched=mismatched)
    archive = RawOutputStore(tmp_path / "outputs", "case:ctbench")
    session = (await CTBenchEnvironment(client, 1, {"CORE_SW_01": (CONFIG_CAPTURE, "display vlan")}).connect()).with_raw_outputs(archive)
    request = ReadRequest(
        request_id="request:1", case_id="case:ctbench", device="CORE_SW_01",
        command=CONFIG_CAPTURE,
    )
    observation = await session.read(request)
    assert observation.matches_request(request)
    assert observation.payload["source"] == "CTBENCH_STATIC_REPLAY"
    assert observation.payload["http_body_sha256"]
    if mismatched:
        assert "vrp_cli_topology" not in observation.payload
        assert observation.status == ObservationStatus.FAILED
        assert "command_family" not in observation.payload
        assert not observation.raw_output_refs
    else:
        assert observation.status == ObservationStatus.SUCCEEDED
        assert observation.payload["command_family"] == STATIC_REPLAY_CONFIGURATION
        [stdout] = observation.raw_output_refs
        window = archive.read_range(stdout.digest, stdout.captured_bytes, 0, stdout.captured_bytes)
        assert window.data == (
            b"sysname Core_SW_01\n#\n"
            b"interface Vlanif120\n ip address 192.0.2.1 255.255.255.0\n"
            b" vrrp vrid 1 virtual-ip 192.0.2.254\n"
            b"#\ninterface Vlanif121\n description outside the approved scope\n"
        )
        assert "vrp_cli_topology" not in observation.payload

    with pytest.raises(PermissionDenied, match="CTBENCH_REPLAY_NOT_ALLOWED"):
        denied = request.model_copy(update={"command": "display current-configuration interface Vlanif120"})
        await session.read(denied)
    assert len(client.requests) == 3


async def test_allowed_vrp_interface_config_stays_exact_raw_stdout(tmp_path):
    command = "display current-configuration interface Vlanif120"
    data = "interface Vlanif120\n ip address 192.0.2.1 255.255.255.0\n vrrp vrid 1 priority 120\n"

    class ScopedReplay(ReplayClient):
        async def request(self, path, payload=None):
            if path.endswith("/execute"):
                assert payload["command"] == command
                return HTTPReply(200, json.dumps({
                    "status": "success", "device_name": "Core_SW_01",
                    "command_executed": command, "result": data,
                }).encode())
            return await super().request(path, payload)

    archive = RawOutputStore(tmp_path / "outputs", "case:ctbench")
    env = CTBenchEnvironment(ScopedReplay(), 1, {"CORE_SW_01": (command,)},
                             replay_platforms={"CORE_SW_01": "huawei-vrp-ctbench"})
    session = (await env.connect()).with_raw_outputs(archive)
    observation = await session.read(ReadRequest(
        request_id="request:config", case_id="case:ctbench", device="CORE_SW_01",
        command=command,
    ))
    [stdout] = observation.raw_output_refs
    assert observation.status == ObservationStatus.SUCCEEDED
    assert "vrp_cli_topology" not in observation.payload
    assert "vrp_cli_topology" not in observation.payload
    assert archive.read_range(stdout.digest, stdout.captured_bytes, 0, stdout.captured_bytes).data == data.encode()


@pytest.mark.parametrize("reply, code, truncated", [
    (HTTPReply(0, b"", error="CONNECTION_FAILED"), "CONNECTION_FAILED", False),
    (HTTPReply(200, b'{"partial":', truncated=True), "OUTPUT_TRUNCATED", True),
    (HTTPReply(422, json.dumps({"device_name": "Core_SW_01", "command_executed":
        "display vlan", "result": "missing", "reason": "File missing"}).encode()),
     "CTBENCH_CAPTURE_MISSING", False),
])
async def test_failure_status_and_captured_bytes_are_preserved(tmp_path, reply, code, truncated):
    client = ReplayClient()
    session = await CTBenchEnvironment(client, 1, {"CORE_SW_01": (CONFIG_CAPTURE, "display vlan")}).connect()
    async def respond(path, payload=None):
        return reply
    client.request = respond
    archive = RawOutputStore(tmp_path / "outputs", "case:ctbench")
    request = ReadRequest(request_id="request:failed", case_id="case:ctbench", device="CORE_SW_01",
        command="display vlan")
    result = await session.with_raw_outputs(archive).read(request)
    assert result.status != ObservationStatus.SUCCEEDED
    assert result.error_code == code and result.truncated == truncated
    if reply.body:
        [ref] = result.raw_output_refs
        assert archive._verified(ref.digest, ref.captured_bytes) == reply.body
        assert ref.truncated == truncated


async def test_large_response_is_archived_in_full(tmp_path):
    client = ReplayClient()
    session = await CTBenchEnvironment(client, 1, {"CORE_SW_01": (CONFIG_CAPTURE, "display vlan")}).connect()
    text = "x" * (1024 * 1024 + 7)
    reply = HTTPReply(200, json.dumps({"device_name": "Core_SW_01", "command_executed":
        "display vlan", "result": text, "status": "success"}).encode())
    async def respond(path, payload=None):
        return reply
    client.request = respond
    archive = RawOutputStore(tmp_path / "outputs", "case:ctbench")
    request = ReadRequest(request_id="request:large", case_id="case:ctbench", device="CORE_SW_01",
        command="display vlan")
    result = await session.with_raw_outputs(archive).read(request)
    [ref] = result.raw_output_refs
    assert archive._verified(ref.digest, ref.captured_bytes) == text.encode()
    assert archive._verified(result.payload["http_body_sha256"], len(reply.body)) == reply.body


async def test_offline_probe_uses_gateway_for_catalog_and_raw_search(tmp_path, capsys):
    from argparse import Namespace
    from scripts.run_ctbench import _probe

    client = ReplayClient()
    env = CTBenchEnvironment(client, 1, {"CORE_SW_01": (CONFIG_CAPTURE,)})
    args = Namespace(probe=("Core_SW_01", CONFIG_CAPTURE), search="sysname")
    assert await _probe(args, tmp_path, env, "case:probe") == 0
    assert "RawSearchPage" in capsys.readouterr().out
    args.probe = ("CORE_SW_01", CONFIG_CAPTURE + "; write")
    assert await _probe(args, tmp_path, env, "case:probe") == 2
    assert "PERMISSION_DENIED" in capsys.readouterr().out
    assert len([p for p, _ in client.requests if p.endswith("/execute")]) == 1
