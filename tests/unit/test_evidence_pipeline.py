from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest

from anthill.host.permissions import ReadPermissionPolicy
from anthill.contracts.base import StrictModel
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.errors import ContractViolation
from anthill.network.reads import ReadRequest, ReadScope
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.observations import ObservationRecord
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import DomainClosure, ParseStatus, CoverageCompleteness, Coverage
from anthill.evidence.observations import ObservationStatus
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    BgpRouteCapability,
    CapabilityEvidenceDraft,
    CapabilityReadResult,
    CapabilityRegistry,
)
from anthill.network.gateway import GatekeepingReadGateway

TIME = datetime(2026, 1, 20, tzinfo=UTC)


def route_request(**updates) -> ReadRequest:
    return ReadRequest(
        **(
            {
                "request_id": "route-1",
                "case_id": "case-1",
                "operation": READ_BGP_ROUTE,
                "device": "CE",
                "scope": ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib"),
                "args": {"prefix": "192.0.2.0/24"},
            }
            | updates
        )
    )


def route_payload(
    *, present: bool = False, completeness: CoverageCompleteness = CoverageCompleteness.COMPLETE
) -> dict:
    return {
        "scope": {
            "device": "CE",
            "vrf": "default",
            "afi_safi": "ipv4",
            "table": "loc_rib",
            "prefix": "192.0.2.0/24",
        },
        "routes": [{"prefix": "192.0.2.0/24"}] if present else [],
        "completeness": completeness,
        "config_epoch": "C1",
        "state_epoch": "S1",
    }


def pipeline(
    fixture: FakeResponse, negative_proof: DomainClosure = DomainClosure.CLOSED_WORLD
) -> tuple[
    GatekeepingReadGateway, FakeReadGateway, InMemoryObservationStore, CapabilityRegistry
]:
    adapter = FakeReadGateway({("CE", READ_BGP_ROUTE): fixture})
    capabilities = CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="fake-1",
                semantic_model_version="bgp-1",
                negative_proof=negative_proof,
            )
        ]
    )
    case = CaseRecord(
        case_id="case-1",
        task=TaskContract(
            question="Where is the route?",
            goal=DiagnosisGoal.single_symptom("route missing"),
            readable_devices=frozenset({"CE"}),
        ),
    )
    observations = InMemoryObservationStore()
    gateway = GatekeepingReadGateway(
        adapter, case=case, capabilities=capabilities, observations=observations,
        # 显式的测试策略：本用例只注册一个能力，宽口径由测试自己声明。
        permissions=ReadPermissionPolicy(set(capabilities.operations)),
    )
    return gateway, adapter, observations, capabilities


async def test_truncated_observation_cannot_supply_complete_coverage() -> None:
    gateway, _, _, registry = pipeline(FakeResponse(payload=route_payload()))
    request = route_request()
    observation = (await gateway.read(request)).model_copy(update={"truncated": True})

    assert observation.truncated and not observation.usable_stdout


@pytest.mark.parametrize(
    ("payload", "negative_proof", "expected"),
    [
        ({}, DomainClosure.CLOSED_WORLD, None),
        (
            route_payload(completeness=CoverageCompleteness.PARTIAL),
            DomainClosure.CLOSED_WORLD,
            None,
        ),
        (route_payload(), DomainClosure.UNKNOWN, None),
        (route_payload(), DomainClosure.OPEN_WORLD, None),
        (route_payload(), DomainClosure.CLOSED_WORLD, False),
        (
            route_payload(present=True, completeness=CoverageCompleteness.PARTIAL),
            DomainClosure.UNKNOWN,
            True,
        ),
    ],
)
async def test_success_coverage_controls_absence(payload, negative_proof, expected) -> None:
    gateway, _, observations, registry = pipeline(FakeResponse(payload=payload), negative_proof)
    request = route_request()
    observation = await gateway.read(request)

    assert observations.get(observation.observation_id) == observation
    assert observation.status is ObservationStatus.SUCCEEDED
    if not payload:
        with pytest.raises(ContractViolation):
            registry.get(request.operation).interpret_payload(request, observation.payload)
        return
    result = registry.get(request.operation).interpret_payload(request,observation.payload)
    if expected is None:
        assert result.evidence == ()
        assert result.status is ParseStatus.INCOMPLETE
    else:
        (record,) = result.evidence
        assert result.coverage == record.coverage
        assert result.status is (
            ParseStatus.ACQUIRED if expected is False else ParseStatus.INCOMPLETE
        )
        assert record.fact == {
        "prefix": "192.0.2.0/24", "present": expected,
        **({"observed_prefixes": ["192.0.2.0/24"]} if expected else {}),
    }


@pytest.mark.parametrize(
    ("dimension", "value"),
    [("vrf", "other"), ("afi_safi", "ipv6"), ("table", "adj_rib_in"), ("prefix", "192.0.2.0/25")],
)
async def test_response_outside_requested_scope_is_rejected(dimension, value) -> None:
    payload = route_payload()
    payload["scope"][dimension] = value
    if dimension == "afi_safi":
        payload["scope"]["prefix"] = "2001:db8::/32"
    gateway, _, observations, registry = pipeline(FakeResponse(payload=payload))
    request = route_request()
    observation = await gateway.read(request)

    with pytest.raises(ContractViolation, match="route response|route scope|query semantics"):
        registry.get(request.operation).interpret_payload(request,observation.payload)
    assert observations.get(observation.observation_id) == observation


@pytest.mark.parametrize("status", [ObservationStatus.SUCCEEDED, ObservationStatus.FAILED])
async def test_error_output_is_archived_without_route_evidence(status) -> None:
    payload = {"raw": "Error"}
    gateway, _, observations, registry = pipeline(FakeResponse(status=status, payload=payload))
    request = route_request()
    observation = await gateway.read(request)

    if status is ObservationStatus.SUCCEEDED:
        with pytest.raises(ContractViolation):
            registry.get(request.operation).interpret_payload(request,observation.payload)
    else:
        assert not observation.usable_stdout
    assert observations.get(observation.observation_id) == observation
    assert observation.payload == payload


@pytest.mark.parametrize(
    ("updates", "status", "code"),
    [
        ({"case_id": "other"}, ObservationStatus.PERMISSION_DENIED, "PERMISSION_DENIED"),
        ({"device": "PE"}, ObservationStatus.PERMISSION_DENIED, "PERMISSION_DENIED"),
        ({"operation": "UNKNOWN"}, ObservationStatus.UNSUPPORTED, "UNSUPPORTED_OPERATION"),
        ({"args": {}}, ObservationStatus.FAILED, "INVALID_REQUEST"),
        ({"args": {"prefix": False}}, ObservationStatus.FAILED, "INVALID_REQUEST"),
        ({"args": {"prefix": "2001:db8::/32"}}, ObservationStatus.FAILED, "INVALID_REQUEST"),
    ],
)
async def test_gatekeeping_blocks_and_records_invalid_reads(updates, status, code) -> None:
    gateway, adapter, observations, registry = pipeline(FakeResponse(payload=route_payload()))
    request = route_request(**updates)
    observation = await gateway.read(request)

    assert adapter.calls == []
    assert observation.status is status
    assert observation.error_code == code
    assert observations.get(observation.observation_id) == observation
    assert not observation.usable_stdout


async def test_gateway_archives_adapter_timeout(monkeypatch) -> None:
    gateway, adapter, observations, registry = pipeline(FakeResponse())

    async def timeout(request: ReadRequest) -> None:
        raise TimeoutError

    monkeypatch.setattr(adapter, "read", timeout)
    request = route_request()
    observation = await gateway.read(request)

    assert observation.status is ObservationStatus.TIMED_OUT
    assert observations.get(observation.observation_id) == observation
    assert not observation.usable_stdout


async def test_fake_supports_multiple_reads_with_distinct_observation_lineage() -> None:
    capabilities = CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="fake-1",
                semantic_model_version="bgp-1",
                negative_proof=DomainClosure.CLOSED_WORLD,
            )
        ]
    )
    target = route_request()
    retry = route_request(request_id="route-2")
    later_payload = route_payload() | {"state_epoch": "S2"}
    adapter = FakeReadGateway(
        {
            ("CE", READ_BGP_ROUTE): FakeResponse(
                payload=route_payload(present=True), collected_at=TIME
            )
        },
        request_responses={
            (READ_BGP_ROUTE, retry.request_id): FakeResponse(
                payload=later_payload, collected_at=TIME + timedelta(seconds=1)
            )
        },
    )
    observations = InMemoryObservationStore()
    case = CaseRecord(
        case_id=target.case_id,
        task=TaskContract(
            question="Where is the route?",
            goal=DiagnosisGoal.single_symptom("route missing"),
            readable_devices=frozenset({"CE"}),
        ),
    )
    gateway = GatekeepingReadGateway(
        adapter, case=case, capabilities=capabilities, observations=observations,
        permissions=ReadPermissionPolicy(set(capabilities.operations)),
    )
    registry = capabilities

    initial_observation = await gateway.read(target)
    later_observation = await gateway.read(retry)
    repeat_observation = await gateway.read(retry)
    assert (
        len(
            {
                initial_observation.observation_id,
                later_observation.observation_id,
                repeat_observation.observation_id,
            }
        )
        == 3
    )
    for observation in (initial_observation, later_observation, repeat_observation):
        assert observations.get(observation.observation_id) == observation

    (initial,) = registry.get(target.operation).interpret_payload(target,initial_observation.payload).evidence
    (later,) = registry.get(retry.operation).interpret_payload(retry,later_observation.payload).evidence
    assert initial.fact["present"] is True
    assert later.fact["present"] is False
    assert initial_observation.version.observed_at < later_observation.version.observed_at
    assert initial_observation.version.state_epoch != later_observation.version.state_epoch
    assert initial_observation.observation_id != later_observation.observation_id


@pytest.mark.parametrize(
    "updates",
    [
        {"selection": "any"},
        {"routes": [{"prefix": "192.0.2.0/24", "selected": False}]},
        {"routes": [{"prefix": "192.0.2.0/24", "selected": 1}]},
    ],
)
async def test_route_response_contract_rejects_non_selected_payloads(updates) -> None:
    payload = route_payload(present=True) | updates
    gateway, _, _, registry = pipeline(FakeResponse(payload=payload))
    request = route_request()
    observation = await gateway.read(request)

    with pytest.raises(ContractViolation, match="route response|selected"):
        registry.get(request.operation).interpret_payload(request,observation.payload)


class _StaticResponse(StrictModel):
    value: int
    epoch: str | None = None


class _StaticCapability:
    # `ReadCapability` 把这些成员声明为 ClassVar，这里必须同样标注为 ClassVar，
    # 否则 pyright 会按实例属性推断，protocol 不匹配。
    operation: ClassVar[str] = "READ_STATIC"
    response_model: ClassVar[type[StrictModel]] = _StaticResponse
    evidence_kind: ClassVar[str] = "static-value"
    # 固定的静态读取不能用于发现：它既枚举不出对象，也没有可补齐的参数。
    # 也不声明协议域：它不描述任何具体协议。
    protocol_domains: ClassVar[frozenset[str]] = frozenset()
    required_parameters: ClassVar[tuple[str, ...]] = ()
    parser_version = "static-1"
    semantic_model_version = None

    def validate_request(self, request: ReadRequest) -> None:
        if request.operation != self.operation:
            raise ContractViolation("wrong operation")

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        body = _StaticResponse.model_validate(payload)
        coverage = Coverage(
            domain="static:1",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=DomainClosure.CLOSED_WORLD,
        )
        return CapabilityReadResult(
            status=ParseStatus.ACQUIRED,
            coverage=coverage,
            evidence=(
                CapabilityEvidenceDraft(
                    subject_key="static:1",
                    fact={"value": body.value},
                    coverage=coverage,
                    config_epoch=body.epoch,
                    state_epoch=body.epoch,
                ),
            ),
        )

def test_registry_uses_capability_result_schema_and_semantics() -> None:
    capabilities = CapabilityRegistry([_StaticCapability()])
    request = ReadRequest(
        request_id="static-1",
        case_id="case-1",
        device="CE",
        operation="READ_STATIC",
    )
    observation = ObservationRecord(
        observation_id="obs:static-1",
        request_id=request.request_id,
        case_id=request.case_id,
        device=request.device,
        operation=request.operation,
        status=ObservationStatus.SUCCEEDED,
        collected_at=TIME,
        payload={"value": 7, "epoch": "E1"},
        request=request,
    )

    result = capabilities.get(request.operation).interpret_payload(request,observation.payload)

    (record,) = result.evidence
    assert record.fact == {"value": 7}
    assert record.coverage.domain == "static:1"
    assert capabilities.get(request.operation).parser_version == "static-1"
