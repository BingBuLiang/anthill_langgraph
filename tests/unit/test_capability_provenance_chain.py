"""Network parsers match their registered operation and original request."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest

from anthill.contracts.base import StrictModel
from anthill.host.permissions import ReadPermissionPolicy
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.errors import ContractViolation
from anthill.network.reads import ReadRequest, ReadScope
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.observations import ObservationRecord
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import DomainClosure, ParseStatus, CoverageCompleteness, Coverage
from anthill.evidence.observations import ObservationStatus
from anthill.network.capabilities import (
    CapabilityEvidenceDraft,
    CapabilityReadResult,
    CapabilityRegistry,
)
from anthill.network.gateway import GatekeepingReadGateway

_CASE = "case:q11"
_OPERATION = "READ_ECHO"
_TIME = datetime(2026, 4, 1, tzinfo=UTC)


class _EchoPayload(StrictModel):
    value: str


class _EchoCapability:
    r"""最小能力：只声明 operation 与一个合法结果 Schema。

    它不是真实协议，存在的目的是让“解释器用哪个 operation 取能力”这件事可观测。
    """

    operation: ClassVar[str] = _OPERATION
    response_model: ClassVar[type[StrictModel]] = _EchoPayload
    evidence_kind: ClassVar[str] = "echo"
    # 回声不是任何 L1 协议观测，因此不声明协议域（空集 = 没有可见协议证据面）。
    protocol_domains: ClassVar[frozenset[str]] = frozenset()
    required_parameters: ClassVar[tuple[str, ...]] = ("device",)
    parser_version = "echo/1"
    semantic_model_version = "echo-model/1"

    def __init__(self) -> None:
        self.seen_operations: list[str] = []

    def validate_request(self, request: ReadRequest) -> None:
        self.seen_operations.append(request.operation)
        if request.operation != self.operation:
            raise ContractViolation("wrong operation")

    def interpret_payload(
        self, request: ReadRequest, payload: Mapping[str, Any]
    ) -> CapabilityReadResult:
        self.seen_operations.append(request.operation)
        return CapabilityReadResult(
            status=ParseStatus.ACQUIRED,
            coverage=Coverage(
                domain=f"{request.device}/echo",
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=DomainClosure.CLOSED_WORLD,
            ),
            evidence=(CapabilityEvidenceDraft(
                subject_key=json.dumps(["DEVICE", request.device]),
                fact={"value": str(payload.get("value", ""))},
                coverage=Coverage(
                    domain=f"{request.device}/echo",
                    completeness=CoverageCompleteness.COMPLETE,
                    negative_proof=DomainClosure.CLOSED_WORLD,
                ),
                config_epoch="cfg-1",
                state_epoch="state-1",
            ),),
        )

class _NamelessCapability(_EchoCapability):
    r"""操作标识为空的“能力”：注册表必须在构造时就拒绝它。"""

    operation: ClassVar[str] = ""


def _request(*, operation: str = _OPERATION, request_id: str = "req-1") -> ReadRequest:
    return ReadRequest(
        request_id=request_id,
        case_id=_CASE,
        operation=operation,
        device="CE",
        scope=ReadScope(),
        args={},
    )


def _case() -> CaseRecord:
    return CaseRecord(
        case_id=_CASE,
        task=TaskContract(
            question="Does the echo value exist?",
            goal=DiagnosisGoal.single_symptom("no value was observed"),
            readable_devices=frozenset({"CE"}),
        ),
    )


def _pipeline(
    capability: _EchoCapability | None = None,
) -> tuple[GatekeepingReadGateway, InMemoryObservationStore, CapabilityRegistry]:
    registry = CapabilityRegistry([capability or _EchoCapability()])
    observations = InMemoryObservationStore()
    adapter = FakeReadGateway({("CE", _OPERATION): FakeResponse(payload={"value": "ok"})})
    gateway = GatekeepingReadGateway(
        adapter, case=_case(), capabilities=registry, observations=observations,
        # 显式的测试策略（生产装配传任务契约白名单，见 SDO-P0.4 / R-10）。
        permissions=ReadPermissionPolicy(set(registry.operations)),
    )
    return gateway, observations, registry


def test_capability_registry_rejects_duplicate_operation() -> None:
    r"""键唯一是“request.operation 足以定位能力”的前提。"""
    with pytest.raises(ContractViolation, match="duplicate operation"):
        CapabilityRegistry([_EchoCapability(), _EchoCapability()])


def test_capability_registry_rejects_empty_operation() -> None:
    r"""空操作标识不能成为一个可被请求命中的键。"""
    with pytest.raises(ContractViolation, match="non-empty"):
        CapabilityRegistry([_NamelessCapability()])


async def test_registry_uses_the_registered_request_operation() -> None:
    r"""解释器按**请求的** operation 取能力，而不是按观测或猜测。"""
    capability = _EchoCapability()
    gateway, _, registry = _pipeline(capability)
    request = _request()

    observation = await gateway.read(request)
    result = registry.get(request.operation).interpret_payload(request, observation.payload)
    assert result.evidence
    assert capability.seen_operations == [_OPERATION, _OPERATION]


def test_observation_operation_must_match_request() -> None:
    r"""`matches_request()` 把 operation 纳入一致性：错位观测进不了可信证据。"""
    capability = _EchoCapability()
    request = _request()
    foreign = ObservationRecord(
        observation_id="obs:foreign",
        request_id=request.request_id,
        case_id=request.case_id,
        device=request.device,
        operation="READ_SOMETHING_ELSE",
        status=ObservationStatus.SUCCEEDED,
        collected_at=_TIME,
        payload={"value": "ok"},
    )

    assert not foreign.matches_request(request)
    assert capability.seen_operations == []
