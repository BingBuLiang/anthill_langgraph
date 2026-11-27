from collections.abc import Collection, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest

from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.base import StrictModel
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.discovery import DiscoveryIntent
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    EvidenceReadStatus,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.contracts.errors import ContractViolation, ObservationProcessingError
from anthill.contracts.evidence import Coverage, EvaluationContext
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.evidence.applicability import (
    EvidenceApplicability,
    assess_applicability,
    assess_joint_applicability,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger, source_observation_ids
from anthill.evidence.observations import InMemoryObservationStore, ObservationRecord
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    BgpRouteCapability,
    CapabilityEvidenceDraft,
    CapabilityReadResult,
    CapabilityRegistry,
    FactSummary,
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
    fixture: FakeResponse, negative_proof: NegativeProofStatus = NegativeProofStatus.CLOSED_WORLD
) -> tuple[
    GatekeepingReadGateway, FakeReadGateway, InMemoryObservationStore, ObservationInterpreter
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
    return gateway, adapter, observations, ObservationInterpreter(capabilities)


async def test_truncated_observation_cannot_supply_complete_coverage() -> None:
    gateway, _, _, interpreter = pipeline(FakeResponse(payload=route_payload()))
    request = route_request()
    observation = (await gateway.read(request)).model_copy(update={"truncated": True})

    with pytest.raises(ObservationProcessingError, match="cannot have complete coverage"):
        interpreter.interpret_result(request, observation)


@pytest.mark.parametrize(
    ("payload", "negative_proof", "expected"),
    [
        ({}, NegativeProofStatus.CLOSED_WORLD, None),
        (
            route_payload(completeness=CoverageCompleteness.PARTIAL),
            NegativeProofStatus.CLOSED_WORLD,
            None,
        ),
        (route_payload(), NegativeProofStatus.UNKNOWN, None),
        (route_payload(), NegativeProofStatus.OPEN_WORLD, None),
        (route_payload(), NegativeProofStatus.CLOSED_WORLD, False),
        (
            route_payload(present=True, completeness=CoverageCompleteness.PARTIAL),
            NegativeProofStatus.UNKNOWN,
            True,
        ),
    ],
)
async def test_success_coverage_controls_absence(payload, negative_proof, expected) -> None:
    gateway, _, observations, interpreter = pipeline(FakeResponse(payload=payload), negative_proof)
    request = route_request()
    observation = await gateway.read(request)

    assert observations.get(observation.observation_id) == observation
    assert observation.status is ObservationStatus.SUCCEEDED
    result = interpreter.interpret_result(request, observation)
    if expected is None:
        assert result.records == ()
        assert result.status is EvidenceReadStatus.INCOMPLETE
    else:
        (record,) = result.records
        assert result.coverage == record.coverage
        assert result.status is (
            EvidenceReadStatus.ACQUIRED if expected is False else EvidenceReadStatus.INCOMPLETE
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
    gateway, _, observations, interpreter = pipeline(FakeResponse(payload=payload))
    request = route_request()
    observation = await gateway.read(request)

    with pytest.raises(ObservationProcessingError, match="route response|route scope|query semantics"):
        interpreter.interpret(request, observation)
    assert observations.get(observation.observation_id) == observation


@pytest.mark.parametrize("status", [ObservationStatus.SUCCEEDED, ObservationStatus.FAILED])
async def test_error_output_is_archived_without_route_evidence(status) -> None:
    payload = {"raw": "Error"}
    gateway, _, observations, interpreter = pipeline(FakeResponse(status=status, payload=payload))
    request = route_request()
    observation = await gateway.read(request)

    if status is ObservationStatus.SUCCEEDED:
        with pytest.raises(ObservationProcessingError) as exc_info:
            interpreter.interpret(request, observation)
        assert exc_info.value.observation_id == observation.observation_id
    else:
        assert interpreter.interpret(request, observation) == ()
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
    gateway, adapter, observations, interpreter = pipeline(FakeResponse(payload=route_payload()))
    request = route_request(**updates)
    observation = await gateway.read(request)

    assert adapter.calls == []
    assert observation.status is status
    assert observation.error_code == code
    assert observations.get(observation.observation_id) == observation
    assert interpreter.interpret(request, observation) == ()


async def test_gateway_archives_adapter_timeout(monkeypatch) -> None:
    gateway, adapter, observations, interpreter = pipeline(FakeResponse())

    async def timeout(request: ReadRequest) -> None:
        raise TimeoutError

    monkeypatch.setattr(adapter, "read", timeout)
    request = route_request()
    observation = await gateway.read(request)

    assert observation.status is ObservationStatus.TIMED_OUT
    assert observations.get(observation.observation_id) == observation
    assert interpreter.interpret(request, observation) == ()


async def test_ledger_snapshots_records_and_preserves_lineage_and_validity_events() -> None:
    gateway, _, observations, interpreter = pipeline(FakeResponse(payload=route_payload()))
    request = route_request()
    observation = await gateway.read(request)
    (record,) = interpreter.interpret(request, observation)
    second_span = record.model_copy(update={"evidence_id": "another-span"}, deep=True)
    ledger = InMemoryEvidenceLedger()
    ledger.append_once(record)
    ledger.append_once(record.model_copy(deep=True))
    ledger.append_once(second_span)

    assert source_observation_ids(ledger.find(record.case_id, record.subject_key)) == {
        observation.observation_id
    }
    observation.payload["scope"]["vrf"] = "changed"
    archived = observations.get(observation.observation_id)
    assert archived is not None
    assert archived.payload["scope"]["vrf"] == "default"

    stored = ledger.get(record.evidence_id)
    assert stored is not None
    stored.fact["present"] = True
    assert ledger.get(record.evidence_id) == record
    record.fact["present"] = True
    with pytest.raises(ContractViolation, match="conflicting evidence ID"):
        ledger.append_once(record)

    event = ledger.mark_invalid(record.evidence_id, "epoch changed")
    assert ledger.invalidations(record.evidence_id) == (event,)
    assert ledger.get(record.evidence_id) is not None
    assert ledger.find(record.case_id, record.subject_key) == (second_span,)
    assert len(ledger.find(record.case_id, record.subject_key, include_invalid=True)) == 2


async def test_epoch_scope_and_time_control_evidence_reuse() -> None:
    gateway, _, _, interpreter = pipeline(
        FakeResponse(payload=route_payload(present=True), collected_at=TIME)
    )
    request = route_request()
    (record,) = interpreter.interpret(request, await gateway.read(request))
    context = EvaluationContext(config_epoch="C1", state_epoch="S1", checker_model_version="bgp-1")
    target = {"case_id": record.case_id, "subject_key": record.subject_key}

    assert assess_applicability(record, context, **target) is EvidenceApplicability.APPLICABLE
    for field, wrong_version in (
        ("config_epoch", "C2"),
        ("state_epoch", "S2"),
        ("checker_model_version", "bgp-2"),
    ):
        other = context.model_copy(update={field: wrong_version})
        assert assess_applicability(record, other, **target) is EvidenceApplicability.NOT_APPLICABLE

    for field in ("config_epoch", "state_epoch"):
        unknown = context.model_copy(update={field: None})
        assert assess_applicability(record, unknown, **target) is EvidenceApplicability.UNKNOWN
        unknown_record = record.model_copy(
            update={"version": record.version.model_copy(update={field: None})}
        )
        assert (
            assess_applicability(unknown_record, context, **target) is EvidenceApplicability.UNKNOWN
        )

    assert (
        assess_applicability(record, context, case_id=record.case_id, subject_key="other-vrf")
        is EvidenceApplicability.NOT_APPLICABLE
    )

    later_version = record.version.model_copy(update={"state_epoch": "S2"})
    later = record.model_copy(update={"version": later_version, "fact": {"present": False}})
    assert assess_joint_applicability(record, later) is EvidenceApplicability.NOT_APPLICABLE

    another_time = record.version.model_copy(update={"observed_at": TIME + timedelta(seconds=1)})
    later = record.model_copy(update={"version": another_time})
    # 两次不同瞬间的观测不是同一个时片：没有共同瞬间依据 → UNKNOWN（保守，
    # 不臆断矛盾，也不选边；高频震荡与“不是同刻”由版本标签区分，Checker 不猜）。
    assert assess_joint_applicability(record, later) is EvidenceApplicability.UNKNOWN
    assert assess_joint_applicability(record, record) is EvidenceApplicability.APPLICABLE


async def test_fake_supports_multiple_reads_with_distinct_observation_lineage() -> None:
    capabilities = CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="fake-1",
                semantic_model_version="bgp-1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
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
    interpreter = ObservationInterpreter(capabilities)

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

    (initial,) = interpreter.interpret(target, initial_observation)
    (later,) = interpreter.interpret(retry, later_observation)
    assert initial.fact["present"] is True
    assert later.fact["present"] is False
    # 时间不同（+1s）且状态版本不同：没有共同瞬间 → UNKNOWN（不是“同刻看到两个
    # 结果”的矛盾，也不是可复用的同一切片；发力于分离时间/版本的语义）。
    assert assess_joint_applicability(initial, later) is EvidenceApplicability.UNKNOWN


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
    gateway, _, _, interpreter = pipeline(FakeResponse(payload=payload))
    request = route_request()
    observation = await gateway.read(request)

    with pytest.raises(ObservationProcessingError, match="route response|selected"):
        interpreter.interpret(request, observation)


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
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset()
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
            negative_proof=NegativeProofStatus.CLOSED_WORLD,
        )
        return CapabilityReadResult(
            status=EvidenceReadStatus.ACQUIRED,
            coverage=coverage,
            evidence=(
                CapabilityEvidenceDraft(
                    subject_key="static:1",
                    fact={"value": body.value},
                    coverage=coverage,
                    config_epoch=body.epoch,
                    state_epoch=body.epoch,
                    origin=EvidenceOrigin.OBSERVED_STATE,
                ),
            ),
        )

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        # 能力必须自己决定哪些字段可展示；这里只有一个整数，没有任何列表要裁剪。
        value = fact.get("value")
        return FactSummary(fields={} if type(value) is not int else {"value": value})


def test_interpreter_uses_capability_result_schema_and_semantics() -> None:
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

    result = ObservationInterpreter(capabilities).interpret_result(request, observation)

    (record,) = result.records
    assert record.fact == {"value": 7}
    assert record.coverage.domain == "static:1"
    assert record.origin is EvidenceOrigin.OBSERVED_STATE
    assert record.parser_version == "static-1"
    assert record.semantic_model_version is None
    assert record.evidence_id == "ev:obs:static-1:static-value"
