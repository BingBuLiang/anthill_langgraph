"""Offline tests for GNS3 case instantiation, host config push and dispatch."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

import gns3_case as case
import pytest
from gns3_fakes import FakeConsole, FakeGns3Server, MemoryArchive

HOST = "HQ_MKT_PC01"
SWITCH = "AGG_SW_01"
HOST_IP = "10.1.10.251/24"
HOST_GW = "10.1.10.254"
SHOW_IP_OUTPUT = (
    f"NAME        : {HOST}[1]\r\n"
    f"IP/MASK     : {HOST_IP}\r\n"
    f"GATEWAY     : {HOST_GW}"
)


def _write_capture(root: Path, device: str, *, address: str | None = HOST_IP,
                   gateway: str | None = HOST_GW) -> None:
    directory = root / device
    directory.mkdir(parents=True, exist_ok=True)
    lines = [
        "ip addr",
        "1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 state UNKNOWN",
        "    link/loopback 00:00:00:00:00:00 brd 00:00:00:00:00:00",
        "    inet 127.0.0.1/8 scope host lo",
        "2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP",
        "    link/ether 8a:1c:fe:4a:66:a0 brd ff:ff:ff:ff:ff:ff",
    ]
    if address:
        lines.append(f"    inet {address} brd 10.1.10.255 scope global dynamic eth0")
    (directory / "ip_addr.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    route = ""
    if gateway:
        route = f"default via {gateway} dev eth0 \n"
    (directory / "ip_route.txt").write_text(
        route + f"{HOST_IP.rsplit('/', 1)[0]}/24 dev eth0 proto kernel scope link\n",
        encoding="utf-8",
    )


def _lab(source: Path) -> dict:
    return {
        "source": str(source),
        "question": "37",
        "nodes": [
            {
                "name": HOST, "vendor": "linux", "platform": "linux",
                "kind": "host", "config": None,
            },
            {
                "name": SWITCH, "vendor": "huawei", "platform": "huawei-vrp",
                "kind": "switch", "config": f"37/{SWITCH}/display_current-configuration.txt",
            },
        ],
        "links": [
            {
                "a": {"device": HOST, "port": "eth0"},
                "b": {"device": SWITCH, "port": "HundredGigE1/0/1"},
                "evidence": ["config_description"],
            },
        ],
        "issues": [],
    }


def _dotenv(tmp_path: Path, server: FakeGns3Server) -> Path:
    path = tmp_path / ".env"
    path.write_text(
        "\n".join([
            "GNS3_HOST=127.0.0.1",
            f"GNS3_PORT={urlsplit(server.url).port}",
            "GNS3_USERNAME=admin",
            "GNS3_PASSWORD=secret",
            "ANTHILL_GNS3_HTTP_TIMEOUT=5",
            "ANTHILL_GNS3_CONSOLE_CONNECT_TIMEOUT=2",
            "ANTHILL_GNS3_CONSOLE_COMMAND_TIMEOUT=3",
            "ANTHILL_GNS3_CONSOLE_IDLE_TIMEOUT=0.5",
            "",
        ]),
        encoding="utf-8",
    )
    return path


def _instantiate_args(tmp_path: Path, server: FakeGns3Server, *, apply: bool) -> argparse.Namespace:
    return argparse.Namespace(
        lab=tmp_path / "lab.json",
        source=None,
        dotenv=_dotenv(tmp_path, server),
        project="ctbench-q37-case",
        run_dir=tmp_path / "run",
        apply=apply,
        no_dispatch=False,
        no_archive=False,
        command=None,
    )


def _dispatch_args(tmp_path: Path, server: FakeGns3Server, instance: Path,
                   commands: list[str] | None) -> argparse.Namespace:
    return argparse.Namespace(
        instance=instance,
        project=None,
        dotenv=_dotenv(tmp_path, server),
        run_dir=tmp_path / "run",
        no_archive=False,
        command=commands,
    )


def _memory_archive(root: Path, case_id: str) -> MemoryArchive:
    return MemoryArchive(root, case_id)


@pytest.fixture
def server():
    fake = FakeGns3Server().start()
    try:
        yield fake
    finally:
        fake.stop()


def test_vpcs_commands_from_capture(tmp_path: Path) -> None:
    _write_capture(tmp_path, HOST)
    commands, warnings, complete = case.vpcs_commands(tmp_path, HOST)
    assert commands == [
        f"set pcname {HOST}",
        f"ip {HOST_IP} {HOST_GW}",
        "save",
    ]
    assert warnings == []
    assert complete is True


def test_vpcs_commands_warn_on_missing_capture_and_gateway(tmp_path: Path) -> None:
    directory = tmp_path / "HostA"
    directory.mkdir()
    commands, warnings, complete = case.vpcs_commands(tmp_path, "HostA")
    assert commands == ["set pcname HostA", "save"]
    assert complete is False
    assert "missing ip_addr.txt" in warnings
    assert "missing ip_route.txt" in warnings

    _write_capture(tmp_path, "HostB", gateway=None)
    commands, warnings, complete = case.vpcs_commands(tmp_path, "HostB")
    assert commands == ["set pcname HostB", f"ip {HOST_IP}", "save"]
    assert complete is True
    assert "no default gateway found; configuring address only" in warnings


def test_vpcs_commands_warn_on_multiple_addresses(tmp_path: Path) -> None:
    directory = tmp_path / "HostTwo"
    directory.mkdir()
    (directory / "ip_addr.txt").write_text(
        "2: eth0: <UP>\n"
        "    inet 10.1.10.10/24 scope global eth0\n"
        "3: eth1: <UP>\n"
        "    inet 10.1.20.10/24 scope global eth1\n",
        encoding="utf-8",
    )
    (directory / "ip_route.txt").write_text(
        "default via 10.1.10.254 dev eth0\n", encoding="utf-8",
    )
    commands, warnings, complete = case.vpcs_commands(tmp_path, "HostTwo")
    assert commands[1] == "ip 10.1.10.10/24 10.1.10.254"
    assert complete is True
    assert any("multiple IPv4 addresses" in warning for warning in warnings)


def test_vpcs_commands_skip_hostname_beyond_vpcs_limit(tmp_path: Path) -> None:
    device = "GoogleWebServer01"
    _write_capture(tmp_path, device)
    commands, warnings, complete = case.vpcs_commands(tmp_path, device)
    assert commands == [f"ip {HOST_IP} {HOST_GW}", "save"]
    assert complete is True
    assert any("12-character" in warning for warning in warnings)


async def test_console_script_pushes_commands_and_detects_rejection() -> None:
    console = await FakeConsole(HOST, {
        f"set pcname {HOST}": f"{HOST}> ",
        f"ip {HOST_IP} {HOST_GW}": "Checking for duplicate address...",
        "save": "Saving startup configuration to startup.vpc",
    }).start()
    try:
        ok = await case.run_console_script(
            "127.0.0.1", console.port,
            [f"set pcname {HOST}", f"ip {HOST_IP} {HOST_GW}", "save"],
            connect_timeout=1.0, command_timeout=2.0, idle_timeout=0.5,
        )
        assert ok["error"] is None
        assert len(ok["responses"]) == 3
        rejected = await case.run_console_script(
            "127.0.0.1", console.port, ["bogus command"],
            connect_timeout=1.0, command_timeout=2.0, idle_timeout=0.5,
        )
        assert rejected["error"] == "COMMAND_REJECTED"
        assert console.commands[-1] == "bogus command"
    finally:
        await console.stop()


async def test_instantiate_dry_run_plans_deploy_and_dispatch(
    tmp_path: Path, server: FakeGns3Server, capsys,
) -> None:
    source = tmp_path / "capture"
    _write_capture(source, HOST)
    lab = _lab(source)
    args = _instantiate_args(tmp_path, server, apply=False)
    code = await case.instantiate(args, lab, archive_factory=_memory_archive)
    assert code == 0
    out = capsys.readouterr()
    plan = json.loads(out.out)
    deploy = {item["name"]: item for item in plan["config_deploy"]}
    assert deploy[HOST]["method"] == "vpcs_console"
    assert deploy[HOST]["deployable"] is True
    assert deploy[HOST]["planned_commands"] == [
        f"set pcname {HOST}", f"ip {HOST_IP} {HOST_GW}", "save",
    ]
    assert deploy[SWITCH]["deployable"] is False
    assert deploy[SWITCH]["reason"] == "placeholder_has_no_os"
    assert deploy[SWITCH]["config_source"] == f"37/{SWITCH}/display_current-configuration.txt"
    assert plan["dispatch"] == [{"device": HOST, "commands": ["show ip"]}]
    assert server.writes == []
    assert "pass --apply" in out.err


def _parse_reports(stdout: str) -> list[dict]:
    reports = []
    marker = '{\n  "schema"'
    start = 0
    while True:
        index = stdout.find(marker, start)
        if index < 0:
            break
        report, _ = json.JSONDecoder().raw_decode(stdout[index:])
        reports.append(report)
        start = index + 1
    return reports


async def _instantiate_with_console(
    tmp_path: Path, server: FakeGns3Server, *, extra_outputs: dict[str, str] | None = None,
):
    source = tmp_path / "capture"
    _write_capture(source, HOST)
    lab = _lab(source)
    outputs = {
        f"set pcname {HOST}": f"{HOST}> ",
        f"ip {HOST_IP} {HOST_GW}": "Checking for duplicate address...",
        "save": "Saving startup configuration to startup.vpc",
        "show ip": SHOW_IP_OUTPUT,
        "show version": "VPCS 0.8.4",
        **(extra_outputs or {}),
    }
    console = await FakeConsole(HOST, outputs).start()
    server.console_ports[HOST] = console.port
    args = _instantiate_args(tmp_path, server, apply=True)
    code = await case.instantiate(args, lab, archive_factory=_memory_archive)
    return code, console, args


async def test_instantiate_applies_host_config_and_dispatches(
    tmp_path: Path, server: FakeGns3Server, capsys,
) -> None:
    code, console, args = await _instantiate_with_console(tmp_path, server)
    try:
        assert code == 0
        out = capsys.readouterr().out
        reports = _parse_reports(out)
        assert len(reports) == 1
        report = reports[0]
        assert [command for command in console.commands] == [
            f"set pcname {HOST}",
            f"ip {HOST_IP} {HOST_GW}",
            "save",
            "show ip",
        ]
    finally:
        await console.stop()

    assert report["schema"] == case.SCHEMA
    assert report["project"] == "ctbench-q37-case"
    project_id = report["project_id"]
    assert report["config_epoch"].startswith("gns3-config:")
    assert report["readable_devices"] == [HOST]
    assert {item["name"]: item["reason"] for item in report["excluded"]} == {
        SWITCH: "unsupported_node_type",
    }
    nodes = {item["name"]: item for item in report["nodes"]}
    assert nodes[HOST]["status"] == "applied"
    assert nodes[HOST]["method"] == "vpcs_console"
    assert nodes[HOST]["commands"] == [
        f"set pcname {HOST}", f"ip {HOST_IP} {HOST_GW}", "save",
    ]
    assert nodes[SWITCH]["status"] == "not_deployable"
    assert nodes[SWITCH]["reason"] == "placeholder_has_no_os"
    assert nodes[SWITCH]["config_source"].endswith("display_current-configuration.txt")

    assert len(report["dispatches"]) == 1
    entry = report["dispatches"][0]
    assert entry["device"] == HOST and entry["command"] == "show ip"
    observation = entry["observation"]
    assert observation["status"] == "SUCCEEDED"
    assert observation["raw_archive_status"] == "AVAILABLE"
    assert observation["payload"]["platform"] == "vpcs"
    assert observation["payload"]["command_family"] == "vpcs_ip"
    assert observation["payload"]["cli_status"] == "OUTPUT_PRESENT"
    assert f"{HOST} show ip" in report["outputs"]
    assert "10.1.10.251/24" in report["outputs"][f"{HOST} show ip"]

    instance_path = args.run_dir / "instance.json"
    assert report["instance_path"] == str(instance_path)
    instance = json.loads(instance_path.read_text(encoding="utf-8"))
    assert instance["project_id"] == project_id
    assert "outputs" not in instance
    assert len(instance["dispatches"]) == 1

    # Project layout: one vpcs host started by the deploy step, one switch placeholder.
    project = next(item for item in server.projects if item["project_id"] == project_id)
    assert project["name"] == "ctbench-q37-case"
    raw_nodes = {node["name"]: node for node in server.nodes[project_id]}
    assert raw_nodes[HOST]["status"] == "started"
    assert raw_nodes[SWITCH]["status"] == "started"
    assert len(server.links[project_id]) == 1
    host_id = raw_nodes[HOST]["node_id"]
    assert ("POST", f"/v3/projects/{project_id}/nodes/{host_id}/start", {}) in server.writes


async def test_dispatch_runs_explicit_commands_and_denies_writes(
    tmp_path: Path, server: FakeGns3Server, capsys,
) -> None:
    code, console, args = await _instantiate_with_console(tmp_path, server)
    assert code == 0
    capsys.readouterr()
    instance_path = args.run_dir / "instance.json"
    try:
        dispatch_args = _dispatch_args(
            tmp_path, server, instance_path,
            [f"{HOST}=show version", f"{HOST}=ip 10.1.10.9/24"],
        )
        dispatch_code = await case.dispatch(dispatch_args, archive_factory=_memory_archive)
    finally:
        await console.stop()
    assert dispatch_code == 2
    assert console.commands == [
        f"set pcname {HOST}",
        f"ip {HOST_IP} {HOST_GW}",
        "save",
        "show ip",
        "show version",
    ]
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == case.DISPATCH_SCHEMA
    assert report["project"] == "ctbench-q37-case"
    first, second = report["dispatches"]
    assert first["observation"]["status"] == "SUCCEEDED"
    assert first["observation"]["payload"]["command_family"] == "vpcs_version"
    assert "VPCS 0.8.4" in report["outputs"][f"{HOST} show version"]
    assert second["observation"]["status"] == "PERMISSION_DENIED"
    assert not second["observation"]["query_dispatched"]

    instance = json.loads(instance_path.read_text(encoding="utf-8"))
    assert len(instance["dispatches"]) == 3
    assert "last_dispatch_at" in instance


async def test_dispatch_rejects_unknown_device_without_console_contact(
    tmp_path: Path, server: FakeGns3Server, capsys,
) -> None:
    code, console, args = await _instantiate_with_console(tmp_path, server)
    assert code == 0
    capsys.readouterr()
    try:
        dispatch_args = _dispatch_args(
            tmp_path, server, args.run_dir / "instance.json",
            ["NO_SUCH_DEVICE=show ip"],
        )
        dispatch_code = await case.dispatch(dispatch_args, archive_factory=_memory_archive)
    finally:
        await console.stop()
    assert dispatch_code == 2
    report = json.loads(capsys.readouterr().out)
    observation = report["dispatches"][0]["observation"]
    assert observation["status"] == "PERMISSION_DENIED"
    assert console.commands == [
        f"set pcname {HOST}",
        f"ip {HOST_IP} {HOST_GW}",
        "save",
        "show ip",
    ]
