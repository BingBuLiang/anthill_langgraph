import json
from pathlib import Path

import pytest

from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.network.containerlab import (
    ContainerlabTopology,
    DockerExecTransport,
    LabConfigurationError,
    is_frr_image,
    validate_docker_endpoint,
    validate_lab_name,
)
from anthill.network.environment import LabEnvironment, load_env_file, resolve_environment
from anthill.network.frr import (
    READ_BGP_PEER_STATUS,
    READ_BGP_ROUTE,
    compile_read,
    parse_read,
)

LAB = "ebgp-evidence-p0"
CONTAINER_ID = "a" * 64


def request(operation: str, **updates) -> ReadRequest:
    payload = {
        "request_id": "req-1",
        "case_id": "case-1",
        "device": "CE",
        "operation": operation,
        "scope": ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
        "args": {} if operation == READ_BGP_PEER_STATUS else {"prefix": "192.0.2.0/24"},
    } | updates
    return ReadRequest(**payload)


def summary_response(**overrides) -> bytes:
    payload = {
        "vrfId": 0,
        "vrfName": "default",
        "routerId": "192.0.2.1",
        "localAS": 65000,
        "peers": {
            "192.0.2.2": {"remoteAs": 65001, "state": "Established"},
        },
        "totalPeers": 1,
        "displayedPeers": 1,
    } | overrides
    return json.dumps(payload).encode()


def route_response(routes: dict) -> bytes:
    return json.dumps(
        {
            "vrfId": 0,
            "vrfName": "default",
            "tableVersion": 12,
            "routerId": "192.0.2.1",
            "defaultLocPrf": 100,
            "localAS": 65000,
            "routes": routes,
        }
    ).encode()


def path(network: str, prefix_len: int, *, bestpath: bool, valid: bool = True) -> dict:
    payload = {"network": network, "prefixLen": prefix_len, "valid": valid}
    if bestpath:
        payload["bestpath"] = True
    return payload


# --------------------------------------------------------------- endpoint ----


@pytest.mark.parametrize(
    "endpoint",
    [
        "unix:///var/run/docker.sock",
        "unix:///Users/someone/.colima/default/docker.sock",
        "ssh://server4",
        "ssh://ops@server4:22",
    ],
)
def test_supported_docker_endpoints(endpoint: str) -> None:
    assert validate_docker_endpoint(endpoint) == endpoint


@pytest.mark.parametrize(
    "endpoint", ["", "tcp://10.0.0.1:2375", "unix://relative.sock", "ssh://", "server4"]
)
def test_rejected_docker_endpoints(endpoint: str) -> None:
    with pytest.raises(LabConfigurationError):
        validate_docker_endpoint(endpoint)


def test_lab_name_matches_topology_file() -> None:
    topology = Path("configs/containerlab/ebgp-evidence-p0/topology_f1.clab.yml")
    declared = next(
        line.split(":", 1)[1].strip()
        for line in topology.read_text(encoding="utf-8").splitlines()
        if line.startswith("name:")
    )
    assert validate_lab_name(declared) == LAB


# ------------------------------------------------------------------- argv ----


def test_ps_argv_carries_lab_and_node_labels() -> None:
    transport = DockerExecTransport("ssh://server4")
    argv = transport.full_argv(transport.ps_argv(LAB))

    assert argv[:8] == (
        "--host",
        "ssh://server4",
        "ps",
        "--all",
        "--filter",
        f"label=containerlab={LAB}",
        "--filter",
        "label=clab-node-name",
    )
    assert argv[8] == "--format"
    assert "containerlab" in argv[9] and "clab-node-name" in argv[9]


def test_exec_argv_uses_verified_container_id() -> None:
    transport = DockerExecTransport("unix:///var/run/docker.sock")
    command = (
        "vtysh",
        "-d",
        "bgpd",
        "-c",
        "show bgp vrf default ipv4 unicast summary json",
    )

    argv = transport.full_argv(transport.exec_argv(CONTAINER_ID, command))

    assert argv == ("--host", "unix:///var/run/docker.sock", "exec", CONTAINER_ID, *command)
    # 容器名绝不能出现在 exec 参数里：命令只认 inspect 核对过的容器 ID。
    assert not any(part.startswith("clab-") for part in argv)


@pytest.mark.parametrize("container_id", ["ce", "a" * 63, "a" * 65, "A" * 64, ""])
def test_exec_requires_full_container_id(container_id: str) -> None:
    transport = DockerExecTransport()
    with pytest.raises(LabConfigurationError):
        transport.exec_argv(container_id, ("vtysh", "-c", "show version"))


def test_inspect_argv_rejects_foreign_container_names() -> None:
    transport = DockerExecTransport()
    with pytest.raises(LabConfigurationError):
        transport.inspect_argv("ce")


# --------------------------------------------------------------- topology ----


def test_topology_is_derived_from_discovered_nodes() -> None:
    topology = ContainerlabTopology(LAB, frozenset({"ce", "isp", "server"}))

    assert topology.devices == frozenset({"CE", "ISP", "SERVER"})
    assert topology.name_for("CE") == f"clab-{LAB}-ce"
    with pytest.raises(LabConfigurationError):
        topology.name_for("ORIGIN")


def inspect_output(*, name: str = f"/clab-{LAB}-ce", node: str = "ce", lab: str = LAB) -> bytes:
    return json.dumps(
        [CONTAINER_ID, name, "frrouting/frr@sha256:990e83", "running", lab, node]
    ).encode()


def test_parse_inspect_confirms_identity() -> None:
    topology = ContainerlabTopology(LAB, frozenset({"ce"}))
    node = topology.parse_inspect("CE", inspect_output())

    assert node.container_id == CONTAINER_ID
    assert node.name == f"clab-{LAB}-ce"
    assert node.state == "running"


@pytest.mark.parametrize(
    "raw",
    [
        inspect_output(lab="another-lab"),
        inspect_output(node="isp"),
        inspect_output(name=f"/clab-{LAB}-isp"),
        json.dumps([CONTAINER_ID, f"/clab-{LAB}-ce", "frrouting/frr", "running", LAB]).encode(),
        b"not json",
    ],
)
def test_parse_inspect_rejects_mismatch(raw: bytes) -> None:
    topology = ContainerlabTopology(LAB, frozenset({"ce"}))
    with pytest.raises(LabConfigurationError):
        topology.parse_inspect("CE", raw)


def test_frr_image_detection() -> None:
    assert is_frr_image("frrouting/frr@sha256:990e83")
    assert is_frr_image("quay.io/frrouting/frr:10.0")
    assert not is_frr_image("nginx:latest")


# -------------------------------------------------------------- environment ---


def test_load_env_file_parses_comments_quotes_and_export(tmp_path) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "# comment\n"
        "\n"
        "export ANTHILL_NETWORK_MODE=containerlab\n"
        f'ANTHILL_CONTAINERLAB_NAME="{LAB}"\n'
        "ANTHILL_DOCKER_ENDPOINT='ssh://server4'\n"
        "ANTHILL_DOCKER_ENGINE_ID=\n"
        "malformed-line\n",
        encoding="utf-8",
    )

    values = load_env_file(path)

    assert values == {
        "ANTHILL_NETWORK_MODE": "containerlab",
        "ANTHILL_CONTAINERLAB_NAME": LAB,
        "ANTHILL_DOCKER_ENDPOINT": "ssh://server4",
        "ANTHILL_DOCKER_ENGINE_ID": "",
    }
    assert load_env_file(tmp_path / "missing") == {}


def test_process_environment_overrides_dotenv(tmp_path, monkeypatch) -> None:
    path = tmp_path / ".env"
    path.write_text(f"ANTHILL_CONTAINERLAB_NAME={LAB}\n", encoding="utf-8")
    monkeypatch.setenv("ANTHILL_CONTAINERLAB_NAME", "override-lab")

    assert resolve_environment(dotenv_path=path)["ANTHILL_CONTAINERLAB_NAME"] == "override-lab"


def test_environment_reads_dotenv(tmp_path, monkeypatch) -> None:
    for key in (
        "ANTHILL_NETWORK_MODE",
        "ANTHILL_CONTAINERLAB_NAME",
        "ANTHILL_DOCKER_ENDPOINT",
        "ANTHILL_DOCKER_ENGINE_ID",
        "ANTHILL_DOCKER_CLI",
    ):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    path.write_text(
        "ANTHILL_NETWORK_MODE=containerlab\n"
        f"ANTHILL_CONTAINERLAB_NAME={LAB}\n"
        "ANTHILL_DOCKER_ENDPOINT=unix:///Users/someone/.colima/default/docker.sock\n"
        "ANTHILL_DOCKER_ENGINE_ID=engine-1\n",
        encoding="utf-8",
    )

    environment = LabEnvironment.from_env(dotenv_path=path)

    assert environment.lab_name == LAB
    assert environment.docker_endpoint.endswith("/.colima/default/docker.sock")
    assert environment.engine_id == "engine-1"
    assert environment.transport().endpoint == environment.docker_endpoint


def test_environment_requires_containerlab_mode_and_required_keys() -> None:
    with pytest.raises(LabConfigurationError):
        LabEnvironment.from_env(env={"ANTHILL_NETWORK_MODE": "fake"})
    with pytest.raises(LabConfigurationError):
        LabEnvironment.from_env(env={"ANTHILL_NETWORK_MODE": "containerlab"})
    with pytest.raises(LabConfigurationError):
        LabEnvironment.from_env(
            env={"ANTHILL_CONTAINERLAB_NAME": LAB, "ANTHILL_DOCKER_ENDPOINT": "tcp://1:2"}
        )


# -------------------------------------------------------------- frr compile ---


def test_compile_peer_summary_uses_fixed_template() -> None:
    command = compile_read(request(READ_BGP_PEER_STATUS))

    assert command.argv() == (
        "vtysh",
        "-d",
        "bgpd",
        "-c",
        "show bgp vrf default ipv4 unicast summary json",
    )


def test_peer_summary_does_not_require_a_table_dimension() -> None:
    # 邻居枚举不按表划分：缺少 table 不能变成“请求非法”，否则发现路径永远发不出请求。
    command = compile_read(
        request(
            READ_BGP_PEER_STATUS,
            scope=ReadScope(vrf="default", afi_safi="ipv4"),
        )
    )

    assert command.command == "show bgp vrf default ipv4 unicast summary json"


def test_compile_route_query_uses_exact_prefix() -> None:
    command = compile_read(request(READ_BGP_ROUTE, args={"prefix": "192.0.2.0/24"}))

    assert command.command == (
        "show bgp vrf default ipv4 unicast 192.0.2.0/24 longer-prefixes json"
    )
    assert str(command.prefix) == "192.0.2.0/24"
    assert command.device == "CE"


@pytest.mark.parametrize(
    ("operation", "updates", "expected"),
    [
        (READ_BGP_PEER_STATUS, {"args": {"prefix": "192.0.2.0/24"}}, ContractViolation),
        (
            READ_BGP_PEER_STATUS,
            {"scope": ReadScope(afi_safi="ipv4", table="loc_rib")},
            ContractViolation,
        ),
        (READ_BGP_ROUTE, {"scope": ReadScope(vrf="default", afi_safi="ipv4")}, ContractViolation),
        (READ_BGP_ROUTE, {"args": {}}, ContractViolation),
        (READ_BGP_ROUTE, {"args": {"prefix": "192.0.2.1/24"}}, ContractViolation),
        (READ_BGP_ROUTE, {"args": {"prefix": "192.0.2.0"}}, ContractViolation),
        # IPv6 前缀本身被模板支持；配 ipv4 作用域是“地址族矛盾”，属于请求契约违规。
        (READ_BGP_ROUTE, {"args": {"prefix": "2001:db8::/32"}}, ContractViolation),
        (
            READ_BGP_ROUTE,
            {"args": {"prefix": "192.0.2.0/24", "peer": "192.0.2.2"}},
            ContractViolation,
        ),
        ("READ_UNKNOWN", {"args": {}}, UnsupportedCapability),
    ],
)
def test_compile_rejects_out_of_template_requests(operation, updates, expected) -> None:
    with pytest.raises(expected):
        compile_read(request(operation, **updates))


# ---------------------------------------------------------------- frr parse ---


def test_parse_peer_summary_normalises_payload() -> None:
    command = compile_read(request(READ_BGP_PEER_STATUS))
    payload = parse_read(command, summary_response())

    assert payload == {
        "vrf": "default",
        "afi_safi": "ipv4-unicast",
        "router_id": "192.0.2.1",
        "local_as": 65000,
        "peers": [{"peer": "192.0.2.2", "remote_as": 65001, "state": "Established"}],
        "total_peers": 1,
        "displayed_peers": 1,
        "completeness": "COMPLETE",
    }


def test_parse_peer_summary_without_counters_is_unknown_coverage() -> None:
    command = compile_read(request(READ_BGP_PEER_STATUS))
    raw = summary_response(totalPeers=None, displayedPeers=None)
    # JSON null 不是整数：计数缺失时覆盖未知，而非声称完整。
    payload = json.loads(raw)
    payload.pop("totalPeers")
    payload.pop("displayedPeers")

    parsed = parse_read(command, json.dumps(payload).encode())

    assert parsed["completeness"] == "UNKNOWN"
    assert parsed["total_peers"] is None


@pytest.mark.parametrize(
    "overrides",
    [{"vrfName": "blue"}, {"peers": []}],
)
def test_parse_peer_summary_rejects_unconfirmed_scope(overrides) -> None:
    command = compile_read(request(READ_BGP_PEER_STATUS))
    with pytest.raises(ValueError):
        parse_read(command, summary_response(**overrides))


def test_parse_peer_summary_does_not_invent_a_confirmed_vrf_when_header_is_minimal() -> None:
    # 回显不给 vrfName / vrfId 是“没给出身份”而不是“身份矛盾”：作用域由已校验的
    # argv 保证，vrf 输出取 command.vrf，不伪造“已确认”（与单邻居详情同一纪律）。
    command = compile_read(request(READ_BGP_PEER_STATUS))

    payload = parse_read(
        command, summary_response(vrfName=None, vrfId=None)
    )

    assert payload["vrf"] == "default"
    assert payload["afi_safi"] == "ipv4-unicast"


def test_parse_peer_summary_reports_non_default_vrf_and_afi() -> None:
    command = compile_read(
        request(
            READ_BGP_PEER_STATUS,
            scope=ReadScope(vrf="blue", afi_safi="ipv6"),
        )
    )
    raw = json.dumps(
        {
            "vrfId": 10,
            "vrfName": "blue",
            "routerId": "192.0.2.1",
            "localAS": 65000,
            "peers": {
                "2001:db8::2": {"remoteAs": 65001, "state": "Established"},
            },
            "totalPeers": 1,
            "displayedPeers": 1,
        }
    ).encode()

    payload = parse_read(command, raw)

    assert payload["vrf"] == "blue"
    assert payload["afi_safi"] == "ipv6-unicast"
    assert payload["peers"] == [
        {"peer": "2001:db8::2", "remote_as": 65001, "state": "Established"}
    ]


def test_compile_and_parse_non_default_vrf_route() -> None:
    command = compile_read(
        request(
            READ_BGP_ROUTE,
            scope=ReadScope(vrf="blue", afi_safi="ipv6", table="loc_rib"),
            args={"prefix": "2001:db8::/32"},
        )
    )

    assert command.command == (
        "show bgp vrf blue ipv6 unicast 2001:db8::/32 longer-prefixes json"
    )
    assert str(command.prefix) == "2001:db8::/32"
    assert command.vrf == "blue"
    assert command.afi_safi == "ipv6"

    raw = json.dumps(
        {
            "vrfId": 10,
            "vrfName": "blue",
            "tableVersion": 12,
            "routerId": "192.0.2.1",
            "localAS": 65000,
            "routes": {
                "2001:db8::/32": [
                    {
                        "network": "2001:db8::",
                        "prefix": "2001:db8::",
                        "prefixLen": 32,
                        "bestpath": True,
                        "valid": True,
                    }
                ]
            },
        }
    ).encode()

    payload = parse_read(command, raw)

    assert payload["scope"] == {
        "device": "CE",
        "vrf": "blue",
        "afi_safi": "ipv6",
        "table": "loc_rib",
        "prefix": "2001:db8::/32",
        "semantics": "exact_prefix",
    }
    assert payload["routes"] == [{"prefix": "2001:db8::/32"}]
    assert payload["completeness"] == "COMPLETE"


def test_parse_route_keeps_only_requested_prefix() -> None:
    command = compile_read(request(READ_BGP_ROUTE))
    raw = route_response(
        {
            "192.0.2.0/24": [path("192.0.2.0", 24, bestpath=True)],
            "192.0.2.0/25": [path("192.0.2.0", 25, bestpath=True)],
        }
    )

    payload = parse_read(command, raw)

    assert payload["scope"] == {
        "device": "CE",
        "vrf": "default",
        "afi_safi": "ipv4",
        "table": "loc_rib",
        "prefix": "192.0.2.0/24",
        "semantics": "exact_prefix",
    }
    assert payload["selection"] == "selected"
    assert payload["routes"] == [{"prefix": "192.0.2.0/24"}]
    assert payload["completeness"] == "COMPLETE"


@pytest.mark.parametrize("reported_prefix", ["192.0.2.0", "192.0.3.0"])
def test_parse_route_validates_frr_cidr_echo(reported_prefix: str) -> None:
    command = compile_read(request(READ_BGP_ROUTE))
    raw = route_response({
        "192.0.2.0/24": [{
            **path("192.0.2.0/24", 24, bestpath=True),
            "prefix": reported_prefix,
        }],
    })

    if reported_prefix != "192.0.2.0":
        with pytest.raises(ValueError, match="not recognisable"):
            parse_read(command, raw)
        return
    assert parse_read(command, raw)["routes"] == [{"prefix": "192.0.2.0/24"}]


def test_parse_route_absence_is_reported_as_empty_collection() -> None:
    command = compile_read(request(READ_BGP_ROUTE))

    payload = parse_read(command, route_response({}))

    assert payload["routes"] == []
    assert payload["completeness"] == "COMPLETE"


def test_parse_route_ignores_non_selected_paths() -> None:
    command = compile_read(request(READ_BGP_ROUTE))
    raw = route_response(
        {
            "192.0.2.0/24": [
                path("192.0.2.0", 24, bestpath=True),
                path("192.0.2.0", 24, bestpath=False),
            ]
        }
    )

    assert parse_read(command, raw)["routes"] == [{"prefix": "192.0.2.0/24"}]


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"[]",
        route_response({"10.0.0.0/8": [path("10.0.0.0", 8, bestpath=True)]}),
        route_response({"192.0.2.0/24": [path("192.0.2.0", 24, bestpath=True, valid=False)]}),
    ],
)
def test_parse_route_rejects_unrecognised_output(raw: bytes) -> None:
    command = compile_read(request(READ_BGP_ROUTE))
    with pytest.raises(ValueError):
        parse_read(command, raw)


def test_parse_route_accepts_a_minimal_empty_view_without_fabricating_identity() -> None:
    # 回显给出 vrfName 且等于请求 VRF、但没有 vrfId：这不是“身份矛盾”，而是
    # “身份未逐项确认”。作用域由已校验的 argv 保证，空 routes 仍表达“该前缀无
    # 路由”（负向事实），其安全性由能力层的闭域声明与 coverage 独立把关。
    command = compile_read(request(READ_BGP_ROUTE))
    raw = json.dumps({"vrfName": "default", "routes": {}}).encode()

    payload = parse_read(command, raw)

    assert payload["scope"]["vrf"] == "default"
    assert payload["routes"] == []
    assert payload["completeness"] == "COMPLETE"


def test_containerlab_adapter_satisfies_read_gateway_protocol() -> None:
    from anthill.network.adapters.containerlab import ContainerlabReadGateway
    from anthill.network.gateway import ReadGateway

    adapter = ContainerlabReadGateway(
        ContainerlabTopology(LAB, frozenset({"ce"})), DockerExecTransport()
    )

    assert isinstance(adapter, ReadGateway)


# ----------------------------------------------------------------- snapshot ---


def test_lab_snapshot_is_deterministic_per_attach() -> None:
    from datetime import UTC, datetime

    from anthill.network.containerlab import LabSnapshot

    moment = datetime(2026, 11, 21, 1, 2, 3, 456789, tzinfo=UTC)
    snapshot = LabSnapshot.at_attach(LAB, "engine-1", moment)

    assert snapshot.config_epoch == f"clab:{LAB}:engine-1"
    # 秒级精度：同一接入会话内多次读取共享同一 state_epoch。
    assert snapshot.state_epoch == f"clab:{LAB}:engine-1@2026-11-21T01:02:03+00:00"
    assert snapshot.stamp() == {
        "config_epoch": snapshot.config_epoch,
        "state_epoch": snapshot.state_epoch,
    }
