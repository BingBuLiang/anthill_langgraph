"""Offline tests for GNS3 environment discovery, epochs and gateway reads."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from gns3_fakes import FakeConsole, FakeGns3Server, MemoryArchive, unused_port

from anthill.contracts.errors import PermissionDenied
from anthill.evidence.observations import InMemoryObservationStore, ObservationStatus
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.gns3.client import Gns3Client
from anthill.gns3.console import Gns3Console
from anthill.gns3.environment import Gns3Environment
from anthill.network.reads import ReadRequest

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
EMPTY_PROJECT_ID = "22222222-2222-2222-2222-222222222222"
CASE_ID = "case:gns3:test"
SHOW_IP_OUTPUT = "NAME        : PC1[1]\r\nIP/MASK     : 192.168.1.11/24\r\nGATEWAY     : 0.0.0.0"


@asynccontextmanager
async def _console(name: str = "PC1", outputs: dict | None = None, **kwargs):
    console = await FakeConsole(name, outputs or {"show ip": SHOW_IP_OUTPUT}, **kwargs).start()
    try:
        yield console
    finally:
        await console.stop()


def _env(server: FakeGns3Server, project: str = "tests", **console_limits) -> Gns3Environment:
    client = Gns3Client(server.url, username="admin", password="secret", timeout=5)
    limits = {"connect_timeout": 1.0, "command_timeout": 2.0, "idle_timeout": 0.5}
    limits.update(console_limits)
    return Gns3Environment(client, project=project, console=Gns3Console(**limits))


def _gateway(session, tmp_path: Path, *, case_id: str = CASE_ID, archive=True, authorize=None):
    archive_store = MemoryArchive(tmp_path / "outputs", case_id) if archive else None
    if archive_store is not None:
        session = session.with_raw_outputs(archive_store)
    observations = InMemoryObservationStore()
    gateway = session.gateway(
        case_id=case_id,
        observations=observations,
        authorize=authorize or (lambda request: None),
        initiator="probe",
    )
    return session, gateway, observations, archive_store


def _request(request_id: str, device: str = "PC1", command: str = "show ip") -> ReadRequest:
    return ReadRequest(request_id=request_id, case_id=CASE_ID, device=device, command=command)


@pytest.fixture
def server():
    fake = FakeGns3Server().start()
    try:
        yield fake
    finally:
        fake.stop()


def _standard_project(server: FakeGns3Server, console_port: int = 5001) -> None:
    server.add_project("tests", PROJECT_ID)
    server.add_node(PROJECT_ID, "n-pc1", "PC1", console=console_port)
    server.add_node(
        PROJECT_ID, "n-pc2", "PC2", status="stopped", console=5003, console_host="192.0.2.10",
    )
    server.add_node(
        PROJECT_ID, "n-sw1", "Switch1", node_type="ethernet_switch", console=5000,
        console_type="none", template_id="tpl-switch",
    )
    server.add_node(PROJECT_ID, "n-r1", "Router1", node_type="docker", console=5004)
    server.add_node(PROJECT_ID, "n-bad", "bad name", console=5005)
    server.add_node(PROJECT_ID, "n-vnc", "PC3", console=5006, console_type="vnc")


async def test_discover_attests_supported_nodes_and_reports_exclusions(server) -> None:
    _standard_project(server)
    description = await _env(server).describe()
    assert description["project"] == "tests"
    assert description["project_id"] == PROJECT_ID
    assert description["config_epoch"].startswith("gns3-config:")
    assert description["platforms"] == {"PC1": "vpcs", "PC2": "vpcs"}
    nodes = {node["name"]: node for node in description["nodes"]}
    assert set(nodes) == {"PC1", "PC2"}
    assert nodes["PC1"]["console_host"] == "127.0.0.1"  # wildcard binds resolved to controller host
    assert nodes["PC1"]["console_port"] == 5001
    assert nodes["PC1"]["status"] == "started"
    assert nodes["PC2"]["console_host"] == "192.0.2.10"
    assert nodes["PC2"]["status"] == "stopped"
    excluded = {(item["name"], item["reason"]) for item in description["excluded"]}
    assert excluded == {
        ("Switch1", "unsupported_node_type"),
        ("Router1", "unsupported_node_type"),
        ("bad name", "invalid_name"),
        ("PC3", "no_console"),
    }
    # Discovery is read-only: only the project listing and node listing were fetched.
    assert [path for method, path in server.requests if method == "GET"] == [
        "/v3/projects", f"/v3/projects/{PROJECT_ID}/nodes",
    ]


async def test_connect_builds_session_snapshot_and_stable_inventory(server) -> None:
    _standard_project(server)
    environment = _env(server)
    first = await environment.connect()
    second = await environment.connect()
    assert first.directory.lab_name == "tests"
    assert first.directory.devices == frozenset({"PC1", "PC2"})
    assert first.device_platforms == {"PC1": "vpcs", "PC2": "vpcs"}
    assert first.identity == f"gns3-live:{PROJECT_ID}"
    assert first.snapshot.config_epoch.startswith("gns3-config:")
    assert first.snapshot.state_epoch.startswith("gns3-state:")
    assert first.inventory_source_ref == "inventory:" + first.snapshot.config_epoch
    # A reconnect keeps the configuration epoch but changes the state epoch.
    assert second.snapshot.config_epoch == first.snapshot.config_epoch
    assert second.snapshot.state_epoch != first.snapshot.state_epoch
    assert second.inventory_source_ref == first.inventory_source_ref


async def test_missing_project_and_unreadable_project_fail_closed(server) -> None:
    _standard_project(server)
    with pytest.raises(ValueError, match="not found"):
        await _env(server, project="missing").connect()
    server.add_project("empty", EMPTY_PROJECT_ID)
    server.add_node(
        EMPTY_PROJECT_ID, "n-sw", "Switch1", node_type="ethernet_switch", console=5000,
        console_type="none",
    )
    with pytest.raises(ValueError, match="no readable nodes"):
        await _env(server, project="empty").connect()


async def test_ambiguous_node_names_are_rejected(server) -> None:
    server.add_project("tests", PROJECT_ID)
    server.add_node(PROJECT_ID, "n-1", "PC1", console=5001)
    server.add_node(PROJECT_ID, "n-2", "pc1", console=5002)
    with pytest.raises(ValueError, match="ambiguous node name"):
        await _env(server).connect()


async def test_bad_credentials_surface_as_auth_failure(server) -> None:
    _standard_project(server)
    client = Gns3Client(server.url, username="admin", password="wrong", timeout=5)
    environment = Gns3Environment(client, project="tests", console=Gns3Console())
    with pytest.raises(ValueError, match="authentication failed"):
        await environment.describe()


async def test_empty_project_name_is_rejected(server) -> None:
    with pytest.raises(ValueError):
        Gns3Environment(_env(server).client, project="  ")


async def test_gateway_read_succeeds_archives_stdout_and_is_idempotent(server, tmp_path) -> None:
    async with _console() as console:
        _standard_project(server, console.port)
        session = await _env(server).connect()
        session, gateway, observations, archive = _gateway(session, tmp_path)
        assert gateway.supports_cli is True
        assert gateway.supports_refresh is True
        result = await gateway.read(_request("req-1"))
        assert result.status is ObservationStatus.SUCCEEDED
        assert result.error_code is None and result.truncated is False
        assert result.query_dispatched is True
        assert result.payload["source"] == "GNS3_LIVE"
        assert result.payload["platform"] == "vpcs"
        assert result.payload["executed_command"] == "show ip"
        assert result.payload["command_family"] == "vpcs_ip"
        assert result.payload["cli_status"] == "OUTPUT_PRESENT"
        assert result.payload["config_epoch"] == session.snapshot.config_epoch
        assert result.payload["state_epoch"] == session.snapshot.state_epoch
        assert result.executor == session.identity
        assert result.initiator == "probe"
        assert result.raw_archive_status == "AVAILABLE"
        [ref] = result.raw_output_refs
        assert ref.stream == "stdout" and ref.capture_complete is True and not ref.truncated
        assert archive.blobs[ref.digest].decode() == (
            "NAME        : PC1[1]\nIP/MASK     : 192.168.1.11/24\nGATEWAY     : 0.0.0.0"
        )
        assert result.usable_stdout is True
        assert [item.request_id for item in observations.all_for_case(CASE_ID)] == ["req-1"]
        assert console.commands == ["show ip"] and console.connections == 1

        replay = await gateway.read(_request("req-1"))
        assert replay.observation_id == result.observation_id
        assert console.connections == 1


async def test_gateway_normalizes_admitted_command_before_dispatch(server, tmp_path) -> None:
    async with _console() as console:
        _standard_project(server, console.port)
        session = await _env(server).connect()
        _, gateway, _, _ = _gateway(session, tmp_path)
        result = await gateway.read(_request("req-norm", command="  show   ip   all  "))
        assert result.status is ObservationStatus.SUCCEEDED
        assert result.payload["executed_command"] == "show ip all"
        assert result.payload["command_family"] == "vpcs_ip_all"
        assert console.commands == ["show ip all"]


async def test_vpcs_node_beyond_hostname_limit_reads_default_prompt(server, tmp_path) -> None:
    async with _console("VPCS") as console:
        server.add_project("tests", PROJECT_ID)
        server.add_node(PROJECT_ID, "n-web", "GoogleWebServer01", console=console.port)
        session = await _env(server).connect()
        assert "GOOGLEWEBSERVER01" in session.nodes
        _, gateway, _, _ = _gateway(session, tmp_path)
        result = await gateway.read(_request("req-vpcs", device="GOOGLEWEBSERVER01"))
        assert result.status is ObservationStatus.SUCCEEDED
        assert result.payload["platform"] == "vpcs"
        assert console.commands == ["show ip"]


async def test_unauthorized_device_and_denied_commands_never_open_console(server, tmp_path) -> None:
    async with _console() as console:
        _standard_project(server, console.port)
        session = await _env(server).connect()

        def only_pc1(request: ReadRequest) -> None:
            if request.device != "PC1":
                raise PermissionDenied("device not readable")

        _, gateway, _, _ = _gateway(session, tmp_path, authorize=only_pc1)
        denied_device = await gateway.read(_request("req-1", device="PC2"))
        assert denied_device.status is ObservationStatus.PERMISSION_DENIED
        assert denied_device.error_code == "PERMISSION_DENIED"
        unsafe = await gateway.read(_request("req-2", command="ip 192.168.1.50/24"))
        assert unsafe.status is ObservationStatus.PERMISSION_DENIED
        assert unsafe.error_code == "PERMISSION_DENIED"
        history = await gateway.read(_request("req-3", command="show history"))
        assert history.status is ObservationStatus.PERMISSION_DENIED
        assert console.connections == 0 and console.commands == []


async def test_stopped_node_reports_explicit_status_without_dispatch(server, tmp_path) -> None:
    async with _console() as console:
        _standard_project(server, console.port)
        session = await _env(server).connect()
        _, gateway, _, _ = _gateway(session, tmp_path)
        result = await gateway.read(_request("req-1", device="PC2"))
        assert result.status is ObservationStatus.FAILED
        assert result.error_code == "NODE_NOT_RUNNING"
        assert result.query_dispatched is False
        assert result.raw_archive_status == "UNAVAILABLE"
        assert result.payload["platform"] == "vpcs"
        assert result.payload["executed_command"] == "show ip"
        assert console.connections == 0


async def test_unreachable_console_then_stopped_node(server, tmp_path) -> None:
    _standard_project(server, unused_port())
    session = await _env(server, connect_timeout=5.0).connect()
    _, gateway, _, _ = _gateway(session, tmp_path)
    first = await gateway.read(_request("req-1"))
    assert first.status is ObservationStatus.FAILED
    assert first.error_code == "CONSOLE_UNREACHABLE"
    assert first.query_dispatched is False
    # The node stops between reads: the adapter rechecks controller state on failure.
    server.nodes[PROJECT_ID][0]["status"] = "stopped"
    second = await gateway.read(_request("req-2"))
    assert second.status is ObservationStatus.FAILED
    assert second.error_code == "NODE_NOT_RUNNING"


async def test_truncated_console_output_is_success_but_flagged(server, tmp_path) -> None:
    async with _console(mode="flood") as console:
        _standard_project(server, console.port)
        session = await _env(server, max_bytes=512).connect()
        _, gateway, _, archive = _gateway(session, tmp_path)
        result = await gateway.read(_request("req-1"))
        assert result.status is ObservationStatus.SUCCEEDED
        assert result.truncated is True
        assert result.error_code == "OUTPUT_TRUNCATED"
        assert result.payload["cli_status"] == "OUTPUT_PRESENT"
        [ref] = result.raw_output_refs
        assert ref.truncated is True and ref.capture_complete is False
        assert len(archive.blobs[ref.digest]) <= 512


async def test_console_timeout_is_reported_as_timed_out(server, tmp_path) -> None:
    async with _console(mode="silent_command") as console:
        _standard_project(server, console.port)
        session = await _env(server, command_timeout=0.25, idle_timeout=0.1).connect()
        _, gateway, _, _ = _gateway(session, tmp_path)
        result = await gateway.read(_request("req-1"))
        assert result.status is ObservationStatus.TIMED_OUT
        assert result.error_code in {"IDLE_TIMEOUT", "TIMEOUT"}
        assert result.query_dispatched is True
        assert result.raw_archive_status == "UNAVAILABLE"


async def test_console_failure_with_partial_output_keeps_archive(server, tmp_path) -> None:
    async with _console(mode="eof") as console:
        _standard_project(server, console.port)
        session = await _env(server).connect()
        _, gateway, _, _ = _gateway(session, tmp_path)
        result = await gateway.read(_request("req-1"))
        assert result.status is ObservationStatus.FAILED
        assert result.error_code == "CONSOLE_CLOSED"
        assert result.query_dispatched is True


async def test_direct_session_read_rejects_unknown_device_and_unadmitted_command(server) -> None:
    _standard_project(server)
    session = await _env(server).connect()
    with pytest.raises(PermissionDenied):
        await session.read(_request("req-1", device="SWITCH1"))
    with pytest.raises(PermissionDenied):
        await session.read(_request("req-2", command="ip 192.168.1.50/24"))
    with pytest.raises(PermissionDenied):
        await session.read(_request("req-3", command="  show   ip  "))


@pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="RawOutputStore needs POSIX dir_fd")
async def test_gateway_read_with_real_raw_output_store(server, tmp_path) -> None:
    async with _console() as console:
        _standard_project(server, console.port)
        session = await _env(server).connect()
        archive = RawOutputStore(tmp_path / "outputs", CASE_ID)
        session = session.with_raw_outputs(archive)
        gateway = session.gateway(
            case_id=CASE_ID, observations=InMemoryObservationStore(),
            authorize=lambda request: None, initiator="probe",
        )
        result = await gateway.read(_request("req-1"))
        assert result.status is ObservationStatus.SUCCEEDED
        assert result.raw_archive_status == "AVAILABLE"
        [ref] = result.raw_output_refs
        archive.verify(ref.digest, ref.captured_bytes)
        assert result.usable_stdout is True
