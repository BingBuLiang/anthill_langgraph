r"""容器内 FRR 执行链路的端到端测试（假 Docker CLI）。

覆盖链路：

``.env`` -> `LabEnvironment` -> `connect()`（Engine 核对 + 节点发现）
-> `ContainerlabSession.gateway()` -> `GatekeepingReadGateway`
-> `docker inspect` 身份核对 -> `docker exec` FRR 查询
-> `ObservationRecord` -> 现有 `ObservationInterpreter` / `BgpRouteCapability`。

假 CLI 只替换 Docker 进程本身；argv 组装、超时、状态分类与解析都是真实代码。
"""

import json
from pathlib import Path

import pytest

from anthill.case.interpretation import UserTaskConstraints
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.policies.resolution import default_lab_host_policy, resolve_policy
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.enums import (
    EvidenceReadStatus,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.contracts.errors import UnsupportedCapability
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    BgpRouteCapability,
    CapabilityRegistry,
    containerlab_capabilities,
)
from anthill.network.containerlab import DockerExecTransport, LabConfigurationError
from anthill.network.environment import LabEnvironment
from anthill.network.frr import READ_BGP_PEER, READ_BGP_PEER_STATUS

LAB = "ebgp-evidence-p0"
ENDPOINT = "ssh://server4"
ENGINE_ID = "engine-abc"
CONTAINER_ID = "a" * 64
NODES = ("client", "ce", "isp", "origin", "server")


def ps_row(node: str) -> str:
    return json.dumps([f"clab-{LAB}-{node}", LAB, node])


def inspect_row(node: str, *, state: str = "running") -> str:
    return json.dumps(
        [
            CONTAINER_ID,
            f"/clab-{LAB}-{node}",
            "frrouting/frr@sha256:990e83490108b686fd6df3b1cafa6bdbb2714acb00eedb9a89693946f46f45ce",
            state,
            LAB,
            node,
        ]
    )


def route_json(prefix: str = "10.10.10.0/24") -> str:
    return json.dumps(
        {
            "vrfId": 0,
            "vrfName": "default",
            "tableVersion": 7,
            "routerId": "10.10.10.1",
            "defaultLocPrf": 100,
            "localAS": 65000,
            "routes": {
                prefix: [
                    {
                        "valid": True,
                        "bestpath": True,
                        "network": prefix.split("/")[0],
                        "prefixLen": int(prefix.split("/")[1]),
                        "nexthops": [{"ip": "192.0.2.2"}],
                    }
                ]
            },
        }
    )


def summary_json() -> str:
    return json.dumps(
        {
            "vrfId": 0,
            "vrfName": "default",
            "routerId": "10.10.10.1",
            "localAS": 65000,
            "peers": {
                "192.0.2.2": {"remoteAs": 65001, "state": "Established"},
                "192.0.2.6": {"remoteAs": 65002, "state": "Active"},
            },
            "totalPeers": 2,
            "displayedPeers": 2,
        }
    )


def peer_detail_json(peer: str = "192.0.2.2") -> str:
    r"""按实测 FRR 形状：顶层键是邻居地址，重置原因字段为 ``lastResetDueTo``。"""
    return json.dumps(
        {
            peer: {
                "bgpState": "Established",
                "remoteAs": 65001,
                "localAs": 65000,
                "lastResetDueTo": None,
            }
        }
    )


def scenario(**exec_step) -> dict:
    return {
        "endpoint": ENDPOINT,
        "info": {"stdout": json.dumps(ENGINE_ID)},
        "ps": {"stdout": "\n".join(ps_row(node) for node in NODES) + "\n"},
        "inspect": {"stdout": inspect_row("ce")},
        "exec": exec_step or {"stdout": route_json()},
    }


def write_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_cli: Path) -> Path:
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
        f"ANTHILL_DOCKER_ENDPOINT={ENDPOINT}\n"
        f"ANTHILL_DOCKER_ENGINE_ID={ENGINE_ID}\n"
        f"ANTHILL_DOCKER_CLI={docker_cli}\n",
        encoding="utf-8",
    )
    return path


def route_request(**updates) -> ReadRequest:
    return ReadRequest(
        **(
            {
                "request_id": "route-1",
                "case_id": "case-1",
                "device": "CE",
                "operation": READ_BGP_ROUTE,
                "scope": ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
                "args": {"prefix": "10.10.10.0/24"},
            }
            | updates
        )
    )


async def test_connect_checks_engine_and_discovers_lab_nodes(
    tmp_path, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario())
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )

    session = await environment.connect()

    assert session.engine_id == ENGINE_ID
    assert session.topology.lab_name == LAB
    assert session.topology.devices == frozenset({"CE", "CLIENT", "ISP", "ORIGIN", "SERVER"})
    calls = fake_docker.calls()
    assert calls[1][:8] == [
        "--host",
        ENDPOINT,
        "ps",
        "--all",
        "--filter",
        f"label=containerlab={LAB}",
        "--filter",
        "label=clab-node-name",
    ]
    assert calls[1][8] == "--format"


async def test_route_read_reaches_existing_evidence_pipeline(
    tmp_path, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(stdout=route_json()))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    session = await environment.connect()

    capabilities = CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="containerlab-frr-v1",
                semantic_model_version="bgp-1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            )
        ]
    )
    case = CaseRecord(
        case_id="case-1",
        task=TaskContract(
            question="is 10.10.10.0/24 reachable?",
            goal=DiagnosisGoal.single_symptom("10.10.10.0/24 unreachable"),
            readable_devices=frozenset({"CE"}),
        ),
    )
    observations = InMemoryObservationStore()
    gateway = session.gateway(
        case=case,
        capabilities=capabilities,
        observations=observations,
        # 显式的测试策略：本用例只验证"路由读取能进入既有证据管道"，
        # 所以把已注册能力整集作为可读集合（生产装配传任务契约白名单，
        # 见 SDO-P0.4 / 审计 R-10：权限策略不再有"漏传即全量"的默认值）。
        permissions=ReadPermissionPolicy(set(capabilities.operations)),
    )
    request = route_request()

    observation = await gateway.read(request)

    assert observation.status is ObservationStatus.SUCCEEDED, observation.payload
    assert observation.device == "CE"
    assert observations.get(observation.observation_id) == observation

    # Docker argv：exec 使用 inspect 核对的容器 ID，命令为固定模板。
    calls = fake_docker.calls()
    assert calls[2][2:5] == ["inspect", "--type", "container"]
    assert calls[2][-1] == f"clab-{LAB}-ce"
    assert calls[3] == [
        "--host",
        ENDPOINT,
        "exec",
        CONTAINER_ID,
        "vtysh",
        "-d",
        "bgpd",
        "-c",
        "show bgp vrf default ipv4 unicast 10.10.10.0/24 longer-prefixes json",
    ]

    result = ObservationInterpreter(capabilities).interpret_result(request, observation)
    assert result.status is EvidenceReadStatus.ACQUIRED
    assert len(result.records) == 1
    # /24 是真实网络前缀 → EXACT_PREFIX 证明域（身份域 + 查询语义段）。
    assert result.records[0].subject_key == json.dumps(
        ["BGP_ROUTE", "CE", "default", "ipv4", "loc_rib", "10.10.10.0/24", "exact_prefix"],
        separators=(",", ":"),
    )
    assert result.records[0].fact == {
        "prefix": "10.10.10.0/24", "present": True, "observed_prefixes": ["10.10.10.0/24"],
    }
    # 接入快照标签必须进入证据版本锚点，否则 L2 适用性检查会判为“版本未知”。
    assert session.snapshot is not None
    assert result.records[0].version.config_epoch == session.snapshot.config_epoch
    assert result.records[0].version.state_epoch == session.snapshot.state_epoch


async def test_peer_summary_reads_container_frr_cli(tmp_path, fake_docker, monkeypatch) -> None:
    fake_docker.configure(scenario(stdout=summary_json()))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    session = await environment.connect()
    request = ReadRequest(
        request_id="summary-1",
        case_id="case-1",
        device="ce",
        operation=READ_BGP_PEER_STATUS,
        scope=ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
    )

    observation = await session.adapter().read(request)

    assert observation.status is ObservationStatus.SUCCEEDED, observation.payload
    assert observation.payload["peers"] == [
        {"peer": "192.0.2.2", "remote_as": 65001, "state": "Established"},
        {"peer": "192.0.2.6", "remote_as": 65002, "state": "Active"},
    ]
    assert observation.payload["completeness"] == "COMPLETE"
    assert fake_docker.calls()[-1][-2:] == [
        "-c",
        "show bgp vrf default ipv4 unicast summary json",
    ]


async def test_peer_detail_reads_one_container_frr_session(
    tmp_path, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(stdout=peer_detail_json()))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    session = await environment.connect()
    request = ReadRequest(
        request_id="peer-1",
        case_id="case-1",
        device="ce",
        operation=READ_BGP_PEER,
        scope=ReadScope(vrf="default", afi_safi="ipv4"),
        args={"peer": "192.0.2.2"},
    )

    observation = await session.adapter().read(request)

    assert observation.status is ObservationStatus.SUCCEEDED, observation.payload
    assert observation.payload["peer"] == "192.0.2.2"
    assert observation.payload["bgp_state"] == "Established"
    assert observation.payload["completeness"] == "COMPLETE"
    # 精确查询必须只查一个邻居：命令里带着被请求的地址，而不是先枚举再挑。
    assert fake_docker.calls()[-1][-2:] == ["-c", "show bgp neighbors 192.0.2.2 json"]


async def test_peer_detail_for_another_peer_is_not_normalized(
    tmp_path, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(stdout=peer_detail_json("192.0.2.9")))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    session = await environment.connect()
    request = ReadRequest(
        request_id="peer-1",
        case_id="case-1",
        device="ce",
        operation=READ_BGP_PEER,
        scope=ReadScope(vrf="default", afi_safi="ipv4"),
        args={"peer": "192.0.2.2"},
    )

    observation = await session.adapter().read(request)

    # 回显讲的是另一个邻居：记为回显不可识别，绝不把它当成目标 Peer 的状态。
    assert observation.status is ObservationStatus.SUCCEEDED
    assert observation.error_code is None
    assert observation.normalization_status == "FAILED"
    assert observation.normalization_error == "DEVICE_OUTPUT_UNRECOGNISED"
    assert "peer" not in observation.payload


async def test_missing_container_is_an_execution_failure(
    tmp_path, fake_docker, monkeypatch
) -> None:
    broken = scenario()
    broken["inspect"] = {
        "code": 1,
        "stderr": "Error: No such object: clab-ebgp-evidence-p0-ce\n",
    }
    fake_docker.configure(broken)
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    session = await environment.connect()

    observation = await session.adapter().read(route_request())

    assert observation.status is ObservationStatus.FAILED
    assert observation.error_code == "INSPECT_TARGET_NOT_FOUND"
    assert observation.payload["container"] == f"clab-{LAB}-ce"
    # 没有执行容器内命令：不可达绝不等于“该路由不存在”。
    assert not any("vtysh" in call for call in fake_docker.calls())


async def test_stopped_container_is_not_queried(tmp_path, fake_docker, monkeypatch) -> None:
    stopped = scenario()
    stopped["inspect"] = {"stdout": inspect_row("ce", state="exited")}
    fake_docker.configure(stopped)
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    session = await environment.connect()

    observation = await session.adapter().read(route_request())

    assert observation.status is ObservationStatus.FAILED
    assert observation.error_code == "DEVICE_NOT_RUNNING"
    assert len(fake_docker.calls()) == 3


async def test_engine_id_mismatch_stops_before_discovery(
    tmp_path, fake_docker, monkeypatch
) -> None:
    wrong = scenario()
    wrong["info"] = {"stdout": json.dumps("another-engine")}
    fake_docker.configure(wrong)
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )

    with pytest.raises(Exception, match="ANTHILL_DOCKER_ENGINE_ID"):
        await environment.connect()

    assert [call[2] for call in fake_docker.calls()] == ["info"]


async def test_command_timeout_is_not_reported_as_absence(
    tmp_path, fake_docker, monkeypatch
) -> None:
    fake_docker.configure(scenario(stdout=json.dumps({"routes": {}}), delay=3))
    environment = LabEnvironment(
        lab_name=LAB,
        docker_endpoint=ENDPOINT,
        engine_id=None,
        timeout=1.5,
        docker_cli=str(fake_docker.binary),
    )
    session = await environment.connect()

    observation = await session.adapter().read(route_request())

    assert observation.status is ObservationStatus.TIMED_OUT
    assert observation.error_code == "COMMAND_TIMEOUT"
    assert set(observation.payload) == {"command", "config_epoch", "state_epoch"}


async def test_unreachable_engine_is_configured_failure(fake_docker) -> None:
    fake_docker.configure(
        {
            "endpoint": ENDPOINT,
            "info": {
                "code": 1,
                "stderr": "failed to connect to the docker API at ssh://server4; "
                "check if the path is correct or if the daemon is running\n",
            },
        }
    )
    transport = DockerExecTransport(ENDPOINT, executable=str(fake_docker.binary))

    with pytest.raises(LabConfigurationError, match="CONNECTION_FAILED"):
        await transport.check_engine(ENGINE_ID)

    assert [call[2] for call in fake_docker.calls()] == ["info"]


async def test_device_outside_lab_is_unsupported(tmp_path, fake_docker, monkeypatch) -> None:
    fake_docker.configure(scenario())
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    session = await environment.connect()

    with pytest.raises(UnsupportedCapability):
        await session.adapter().read(route_request(device="RR1"))

    # 清单校验在 inspect 之前完成，不会探测实验之外的容器。
    assert len(fake_docker.calls()) == 2


async def test_default_lab_gateway_distinguishes_access_capability_and_parameters(
    tmp_path, fake_docker, monkeypatch,
) -> None:
    data = scenario()
    inspect = json.loads(data["inspect"]["stdout"])
    inspect[2] = "alpine:3"
    data["inspect"]["stdout"] = json.dumps(inspect)
    fake_docker.configure(data)
    session = await LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary),
    ).connect()
    capabilities = containerlab_capabilities()
    policy = resolve_policy(
        deployed_devices=session.topology.devices, registered_operations=capabilities.operations,
        host_policy=default_lab_host_policy(
            deployed_devices=session.topology.devices,
            registered_operations=capabilities.operations,
        ),
        user_constraints=UserTaskConstraints(),
    )
    case = CaseRecord(
        case_id="case-1",
        task=TaskContract(
            question="Is the destination reachable?",
            goal=DiagnosisGoal.single_symptom("Unreachable"),
            **policy.model_dump(),
        ),
    )
    gateway = session.gateway(
        case=case,
        capabilities=capabilities,
        observations=InMemoryObservationStore(),
        # 用任务契约解析出的策略（本用例的检查重点是设备/操作/参数的**拒绝**分支，
        # 因此这里传的是生产形式而非整集放行）。
        permissions=ReadPermissionPolicy(
            case.task.allowed_operations, case.task.denied_operations
        ),
    )
    requests = [
        (route_request(device="UNDEPLOYED"), ObservationStatus.PERMISSION_DENIED),
        (route_request(operation="WRITE_DEVICE_CONFIG"), ObservationStatus.UNSUPPORTED),
        (
            route_request(operation=READ_DEVICE_CONFIG, args={"section": []}),
            ObservationStatus.FAILED,
        ),
        (route_request(), ObservationStatus.UNSUPPORTED),
    ]
    for index, (request, status) in enumerate(requests):
        request = request.model_copy(update={"request_id": f"request:{index}"})
        observation = await gateway.read(request)
        assert observation.status is status
        if index == 2:
            assert observation.error_code == "INVALID_REQUEST"
    assert [call[2] for call in fake_docker.calls()] == ["info", "ps", "inspect"]


@pytest.mark.parametrize(
    "mode", ["timeout", "truncated", "command-failed", "not-captured", "empty"],
)
async def test_transport_archives_actual_capture_before_normalization(
    tmp_path, fake_docker, monkeypatch, mode,
) -> None:
    from anthill.network.adapters.containerlab import ContainerlabReadGateway
    from anthill.network.raw_outputs import RawOutputStore

    prefix = b"\x1b[0m\r\n\xff"
    raw = prefix * 512 if mode == "truncated" else prefix
    options = {
        "timeout": {"stdout_hex": raw.hex(), "post_delay": 5},
        "truncated": {"stdout_hex": raw.hex()},
        "command-failed": {"stderr_hex": raw.hex(), "code": 1},
        "not-captured": {},
        "empty": {},
    }[mode]
    fake_docker.configure(scenario() | {"exec": options})
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    session = await environment.connect()
    output_store = RawOutputStore(tmp_path / "raw", "case-1")
    transport = DockerExecTransport(
        ENDPOINT, executable=str(fake_docker.binary), timeout=2.0,
        max_stream_bytes=1024 if mode == "truncated" else 4096,
    )
    if mode == "not-captured":
        original_exec = DockerExecTransport.exec_read_only

        async def not_started(self, *args):
            self._docker = str(tmp_path / "missing-docker")
            return await original_exec(self, *args)

        monkeypatch.setattr(DockerExecTransport, "exec_read_only", not_started)
    gateway = ContainerlabReadGateway(
        session.topology, transport, session.snapshot,
        raw_outputs=output_store, raw_only_operations=frozenset({"READ_BGP_ROUTE"}),
    )
    observation = await gateway.read(route_request())
    assert observation.normalization_status in {"NOT_ATTEMPTED", "UNSUPPORTED"}
    streams = {
        ref.stream: output_store.read_range(ref.digest, ref.captured_bytes, 0, ref.captured_bytes)
        for ref in observation.raw_output_refs
    }
    if mode == "timeout":
        assert observation.status is ObservationStatus.TIMED_OUT
        assert set(streams) == {"stdout"} and streams["stdout"].data == raw
        assert observation.raw_output_refs[0].capture_complete is False
    elif mode == "truncated":
        assert observation.truncated
        assert streams["stdout"].data == raw[:1024]
        assert observation.raw_output_refs[0].truncated
    elif mode == "command-failed":
        assert observation.status is ObservationStatus.FAILED
        assert streams["stderr"].data == raw
        assert all(ref.capture_complete is True for ref in observation.raw_output_refs)
    elif mode == "not-captured":
        assert observation.status is ObservationStatus.FAILED
        assert observation.raw_archive_status == "UNAVAILABLE" and not streams
    else:
        assert observation.status is ObservationStatus.SUCCEEDED
        assert {name: window.data for name, window in streams.items()} == {
            "stdout": b"", "stderr": b"",
        }
        assert all(ref.capture_complete is True for ref in observation.raw_output_refs)
        assert len(output_store.digests()) == 1
