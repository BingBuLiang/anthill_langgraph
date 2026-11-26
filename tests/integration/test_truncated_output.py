r"""T05：截断输出只能提供有界正向见证，不能构成负向证明。

**三个事实分开**

| 事实 | 承载 | 本题的断言 |
| --- | --- | --- |
| 传输完成状态 | `ObservationRecord.status` | 打捞成功仍是 `SUCCEEDED`；
  打捞失败仍是 `FAILED` + `OUTPUT_TRUNCATED` |
| 传输截断标记 | `ObservationRecord.truncated` | 打捞成功时为 `True`，诊断信息不丢 |
| 解析完整性 | `payload["completeness"]` | 打捞结果恒为 `PARTIAL` |

因此：截断但已见完整目标条目 → 可以支持 `TRUE`；
截断未见目标 / 截断到不可解析 → 只能失败或 `UNKNOWN`，**不能**支持 `FALSE`。
"""

import json

import pytest

from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    EvidenceReadStatus,
    NegativeProofStatus,
    ObservationStatus,
    TruthValue,
)
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.network.adapters.containerlab import ContainerlabReadGateway
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    READ_DEVICE_CONFIG,
    BgpRouteCapability,
    CapabilityRegistry,
    ConfigSnapshotResponse,
    DeviceConfigCapability,
)
from anthill.network.containerlab import DockerExecTransport
from anthill.network.environment import LabEnvironment
from anthill.network.frr import (
    CONFIG_PARSER_VERSION,
    CONFIG_SEMANTIC_MODEL_VERSION,
    READ_BGP_PEER_STATUS,
    compile_read,
    salvage_truncated_read,
)
from anthill.verification.args import ExistsArgs
from anthill.verification.checkers.core import EvidenceBundle, check_exists
from anthill.verification.objects import BgpRouteIdentity

LAB = "ebgp-evidence-p0"
ENDPOINT = "ssh://server4"
ENGINE_ID = "engine-abc"
CONTAINER_ID = "a" * 64
NODES = ("client", "ce", "isp", "origin", "server")
PREFIX = "10.10.10.0/24"
#: 传输层字节上限：足够容纳头部与一条完整路径，不足以容纳全部输出。
STREAM_LIMIT = 640


def ps_row(node: str) -> str:
    return json.dumps([f"clab-{LAB}-{node}", LAB, node])


def inspect_row(node: str = "ce") -> str:
    return json.dumps(
        [
            CONTAINER_ID,
            f"/clab-{LAB}-{node}",
            "frrouting/frr@sha256:990e83490108b686fd6df3b1cafa6bdbb2714acb00eedb9a89693946f46f45ce",
            "running",
            LAB,
            node,
        ]
    )


def path(prefix: str = PREFIX, *, bestpath: bool = True, valid: bool = True) -> dict:
    return {
        "valid": valid,
        "bestpath": bestpath,
        "network": prefix.split("/")[0],
        "prefixLen": int(prefix.split("/")[1]),
        "nexthops": [{"ip": "192.0.2.2"}],
    }


def filler_prefixes(count: int) -> dict:
    """构造一批不属于目标前缀的条目，用来把输出撑过传输上限。"""
    return {
        f"192.0.{index // 256}.{index % 256}/32": [path(f"192.0.{index // 256}.{index % 256}/32")]
        for index in range(count)
    }


def document(routes: dict) -> bytes:
    return json.dumps(
        {
            "vrfId": 0,
            "vrfName": "default",
            "tableVersion": 7,
            "routerId": "10.10.10.1",
            "localAS": 65010,
            "routes": routes,
        },
        separators=(",", ":"),
    ).encode()
    # 与真实 FRR 输出一致：紧凑分隔符，没有多余空格。


def route_request(**updates) -> ReadRequest:
    return ReadRequest(
        **(
            {
                "request_id": "route-1",
                "case_id": "case-1",
                "device": "CE",
                "operation": READ_BGP_ROUTE,
                "scope": ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
                "args": {"prefix": PREFIX},
            }
            | updates
        )
    )


def truncate_to_first(raw: bytes, marker: bytes, extra: int = 0) -> bytes:
    """把回显截断到 marker 之后 `extra` 字节处。"""
    index = raw.find(marker)
    assert index >= 0, marker
    return raw[: index + len(marker) + extra]


# ---------------------------------------------------------------------------
# 1. 打捞函数本身：只认“证明得了自己完整”的条目
# ---------------------------------------------------------------------------


def test_a_complete_target_path_survives_truncation_as_partial() -> None:
    raw = document({PREFIX: [path()], **filler_prefixes(50)})
    command = compile_read(route_request())

    salvaged = salvage_truncated_read(command, raw)

    assert salvaged is not None
    assert salvaged["routes"] == [{"prefix": PREFIX}]
    # 关键：完整性只能是 PARTIAL —— 后面还有没读到的内容。
    assert salvaged["completeness"] == CoverageCompleteness.PARTIAL.value
    assert salvaged["scope"]["prefix"] == PREFIX


def test_truncation_before_the_target_array_salvages_nothing() -> None:
    """目标前缀的数组根本没进入保留前缀：不能返回空 routes（那会被读成“没有”）。"""
    raw = document({**filler_prefixes(80), PREFIX: [path()]})
    cut = truncate_to_first(raw, b'"routes":{', extra=200)
    assert b'"10.10.10.0/24"' not in cut

    assert salvage_truncated_read(compile_read(route_request()), cut) is None


def test_truncation_inside_the_first_path_salvages_nothing() -> None:
    """对象被切成一半时字段可能缺一半，不能拿来用。"""
    raw = document({PREFIX: [path()]})
    cut = truncate_to_first(raw, b'"10.10.10.0/24":[', extra=20)

    assert salvage_truncated_read(compile_read(route_request()), cut) is None


def test_truncation_without_a_confirmable_vrf_header_salvages_nothing() -> None:
    """确认不了 default VRF，就无法证明这段回显来自被请求的表。"""
    raw = document({PREFIX: [path()]})
    cut = raw[raw.index(b'"routes"') :]  # 丢掉 vrfId / vrfName 头

    assert salvage_truncated_read(compile_read(route_request()), cut) is None


def test_a_non_default_vrf_header_is_refused() -> None:
    raw = json.dumps(
        {
            "vrfId": 3,
            "vrfName": "blue",
            "routes": {PREFIX: [path()]},
        }
    ).encode()

    assert salvage_truncated_read(compile_read(route_request()), raw) is None


def test_a_malformed_complete_path_is_rejected_rather_than_skipped() -> None:
    """收全了但形状不认识：整体放弃，不“跳过坏记录继续用好的”。"""
    broken = dict(path(), network="10.99.99.0")
    raw = document({PREFIX: [broken], **filler_prefixes(4)})

    assert salvage_truncated_read(compile_read(route_request()), raw) is None


def test_a_complete_path_for_another_prefix_is_not_salvaged() -> None:
    """前缀不匹配：打捞函数只在自己请求的那个键下找条目。"""
    other = "10.10.20.0/24"
    raw = document({other: [path(other)]})

    assert salvage_truncated_read(compile_read(route_request()), raw) is None


def test_a_path_that_is_not_the_best_path_never_becomes_a_witness() -> None:
    raw = document({PREFIX: [path(bestpath=False)], **filler_prefixes(4)})

    salvaged = salvage_truncated_read(compile_read(route_request()), raw)

    assert salvaged is not None
    assert salvaged["routes"] == []
    assert salvaged["completeness"] == CoverageCompleteness.PARTIAL.value


def test_peer_summary_truncation_is_not_salvaged_yet() -> None:
    """邻居摘要是“地址 → 对象”的映射，当前没有逐条打捞路径，保持失败。"""
    request = ReadRequest(
        request_id="peer-1",
        case_id="case-1",
        device="CE",
        operation=READ_BGP_PEER_STATUS,
        scope=ReadScope(vrf="default", afi_safi="ipv4"),
    )
    raw = json.dumps(
        {
            "vrfId": 0,
            "vrfName": "default",
            "peers": {"192.0.2.2": {"remoteAs": 65001, "state": "Established"}},
            "totalPeers": 1,
            "displayedPeers": 1,
        }
    ).encode()

    assert salvage_truncated_read(compile_read(request), raw) is None


# ---------------------------------------------------------------------------
# 2. 端到端：真实传输层截断 -> 有界正向见证
# ---------------------------------------------------------------------------


def write_dotenv(tmp_path, monkeypatch, docker_cli) -> object:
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


def scenario(stdout: str) -> dict:
    return {
        "endpoint": ENDPOINT,
        "info": {"stdout": json.dumps(ENGINE_ID)},
        "ps": {"stdout": "\n".join(ps_row(node) for node in NODES) + "\n"},
        "inspect": {"stdout": inspect_row()},
        "exec": {"stdout": stdout},
    }


def capabilities() -> CapabilityRegistry:
    return CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="containerlab-frr-v1",
                semantic_model_version="bgp-route-v1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            )
        ]
    )


async def truncated_gateway(tmp_path, fake_docker, monkeypatch, stdout: str):
    fake_docker.configure(scenario(stdout))
    environment = LabEnvironment.from_env(
        dotenv_path=write_dotenv(tmp_path, monkeypatch, fake_docker.binary)
    )
    session = await environment.connect()
    transport = DockerExecTransport(
        ENDPOINT, executable=str(fake_docker.binary), max_stream_bytes=STREAM_LIMIT
    )
    return ContainerlabReadGateway(session.topology, transport, session.snapshot), session


async def test_truncated_read_keeps_the_witness_and_the_truncation_flag(
    tmp_path, fake_docker, monkeypatch
) -> None:
    raw = document({PREFIX: [path()], **filler_prefixes(80)}).decode("utf-8")
    gateway, session = await truncated_gateway(tmp_path, fake_docker, monkeypatch, raw)

    observation = await gateway.read(route_request())

    # 进程被截断保护中止，保留独立的部分解析结果。
    assert observation.status is ObservationStatus.FAILED
    assert observation.error_code == "OUTPUT_TRUNCATED"
    assert observation.normalization_status == "PARTIAL"
    assert observation.truncated is True
    assert observation.payload["completeness"] == CoverageCompleteness.PARTIAL.value
    assert observation.payload["routes"] == [{"prefix": PREFIX}]

    result = ObservationInterpreter(capabilities()).interpret_result(route_request(), observation)
    (record,) = result.records
    assert record.fact == {
        "prefix": PREFIX, "present": True, "observed_prefixes": [PREFIX],
    }
    assert record.coverage.completeness is CoverageCompleteness.PARTIAL
    # 部分覆盖不构成闭域负向证明。
    assert record.coverage.can_prove_absence(record.coverage.domain) is False

    checked = check_exists(
        BgpRouteIdentity(
            device="CE", vrf="default", afi_safi="ipv4", table="loc_rib", prefix=PREFIX
        ),
        ExistsArgs(),
        EvidenceBundle("case-1", (record,)),
        _evaluation(session),
        parser_versions=frozenset({"containerlab-frr-v1"}),
    )
    # 正向见证可以支持 TRUE。
    assert checked.predicate_truth is TruthValue.TRUE


async def test_truncated_read_without_the_target_stays_a_failure(
    tmp_path, fake_docker, monkeypatch
) -> None:
    raw = document({**filler_prefixes(80), PREFIX: [path()]}).decode("utf-8")
    gateway, _ = await truncated_gateway(tmp_path, fake_docker, monkeypatch, raw)

    observation = await gateway.read(route_request())

    assert observation.status is ObservationStatus.FAILED
    assert observation.error_code == "OUTPUT_TRUNCATED"
    assert ObservationInterpreter(capabilities()).interpret(route_request(), observation) == ()


def _evaluation(session) -> EvaluationContext:
    """评价上下文必须钉住本次接入的快照 epoch，否则证据不适用。"""
    assert session.snapshot is not None
    return EvaluationContext(
        config_epoch=session.snapshot.config_epoch,
        state_epoch=session.snapshot.state_epoch,
        checker_model_version="bgp-route-v1",
    )


# ---------------------------------------------------------------------------
# 3. 空结果 + 部分覆盖：绝不构成负向证明
# ---------------------------------------------------------------------------


def test_a_partial_empty_payload_cannot_become_an_absence_fact() -> None:
    capability = BgpRouteCapability(
        parser_version="containerlab-frr-v1",
        semantic_model_version="bgp-route-v1",
        negative_proof=NegativeProofStatus.CLOSED_WORLD,
    )
    payload = {
        "scope": {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib",
                  "prefix": PREFIX},
        "selection": "selected",
        "routes": [],
        "completeness": CoverageCompleteness.PARTIAL.value,
    }

    result = capability.interpret_payload(route_request(), payload)

    assert result.status is EvidenceReadStatus.INCOMPLETE
    assert result.evidence == ()


@pytest.mark.parametrize(
    "completeness", [CoverageCompleteness.PARTIAL, CoverageCompleteness.UNKNOWN]
)
def test_only_complete_coverage_may_prove_absence(completeness) -> None:
    capability = BgpRouteCapability(
        parser_version="containerlab-frr-v1",
        semantic_model_version="bgp-route-v1",
        negative_proof=NegativeProofStatus.CLOSED_WORLD,
    )
    payload = {
        "scope": {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib",
                  "prefix": PREFIX},
        "selection": "selected",
        "routes": [],
        "completeness": completeness.value,
    }

    assert capability.interpret_payload(route_request(), payload).evidence == ()


# ---------------------------------------------------------------------------
# 4. P2-5 端到端：打捞成功不是失败、打捞失败带着结构化原因、配置部分解析
# ---------------------------------------------------------------------------


async def test_truncated_salvage_success_is_not_an_acquisition_failure(
    tmp_path, fake_docker, monkeypatch
) -> None:
    """传输截断后可打捞的正向见证仍可成为部分 Evidence。"""
    raw = document({PREFIX: [path()], **filler_prefixes(80)}).decode("utf-8")
    gateway, _ = await truncated_gateway(tmp_path, fake_docker, monkeypatch, raw)

    observation = await gateway.read(route_request())

    assert observation.status is ObservationStatus.FAILED
    assert observation.error_code == "OUTPUT_TRUNCATED"
    assert observation.normalization_status == "PARTIAL"
    assert observation.truncated is True
    result = ObservationInterpreter(capabilities()).interpret_result(
        route_request(), observation
    )
    # SALVAGE 成功是“有界正向见证”，不是取证失败：无 error_code，有证据草稿。
    assert result.error_code is None
    assert result.records != ()


async def test_truncated_read_failure_carries_output_truncated_error_code(
    tmp_path, fake_docker, monkeypatch
) -> None:
    """打捞失败：状态 FAILED + OUTPUT_TRUNCATED，error_code 上浮到 InterpretationResult。"""
    raw = document({**filler_prefixes(80), PREFIX: [path()]}).decode("utf-8")
    gateway, _ = await truncated_gateway(tmp_path, fake_docker, monkeypatch, raw)

    observation = await gateway.read(route_request())

    assert observation.status is ObservationStatus.FAILED
    assert observation.error_code == "OUTPUT_TRUNCATED"
    assert observation.truncated is True
    result = ObservationInterpreter(capabilities()).interpret_result(
        route_request(), observation
    )
    # 失败原因不丢、不折叠成“没有该对象”。
    assert result.status is EvidenceReadStatus.ERROR
    assert result.error_code == "OUTPUT_TRUNCATED"
    assert result.records == ()


def test_truncated_config_salvage_is_partial_explicit_config_not_default_derived() -> None:
    """截断的配置回显经打捞后：PARTIAL + EXPLICIT_CONFIG，绝不混入 DEFAULT_DERIVED。"""
    truncated_raw = b"""Building configuration...

Current configuration:
!
hostname ce
!
router bgp 65010
 bgp router-id 192.0.2.5
 neighbor 192.0.2.6 remote-as 65020
 !
 address-family ipv4 unicast
  neighbor 192.0.2.6 route-map FROM-ISP in
 exit-address-family
exit
!
ip prefix-list P seq 5 permit 10.10.10.0/24
!
route-map FROM-ISP deny 5
 match ip address prefix-list P
exit
"""
    request = ReadRequest(
        request_id="cfg-truncated",
        case_id="case-1",
        device="CE",
        operation=READ_DEVICE_CONFIG,
        scope=ReadScope(),
        args={"section": "bgp"},
    )
    command = compile_read(request)
    salvaged = salvage_truncated_read(command, truncated_raw)
    assert salvaged is not None

    snapshot = ConfigSnapshotResponse.model_validate(salvaged)
    assert snapshot.completeness == CoverageCompleteness.PARTIAL
    assert "salvaged_from_truncated_output" in snapshot.diagnostics

    capability = DeviceConfigCapability(
        parser_version=CONFIG_PARSER_VERSION,
        semantic_model_version=CONFIG_SEMANTIC_MODEL_VERSION,
    )
    result = capability.interpret_payload(request, salvaged)

    # 打捞出的闭合块是真实配置片段：EXPLICIT_CONFIG，且 PARTIAL 无法证明缺失。
    assert result.evidence
    assert all(
        draft.origin is EvidenceOrigin.EXPLICIT_CONFIG for draft in result.evidence
    )
    assert all(
        draft.origin is not EvidenceOrigin.DEFAULT_DERIVED for draft in result.evidence
    )
    assert result.coverage is not None
    assert result.coverage.completeness is CoverageCompleteness.PARTIAL
    assert result.coverage.can_prove_absence(result.coverage.domain) is False

