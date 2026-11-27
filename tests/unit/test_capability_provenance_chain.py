r"""Q11（T06-H）：Capability → Request → Observation → Evidence 的来源一致性。

**为什么不加运行期断言**

四条链环各有自己的约束来源：

```text
CapabilityRegistry 以 capability.operation 为唯一键
        ↓ get(request.operation)
ObservationRecord.matches_request() 核对 operation
        ↓
ObservationInterpreter 写入 EvidenceRecord.capability
```

在当前“以 operation 为键、无别名注册”的设计里
$\operatorname{op}(c)=\operatorname{op}(req)=\operatorname{op}(obs)$ 由结构保证，
再写一条 `assert` 只是同义反复；而且 `python -O` 会移除断言，它也不能充当安全
边界。因此这里用测试钉住结构约束本身，等真的引入 operation alias 时再回来
审视这组契约（届时 provenance 必须记录“实际执行语义”，不能靠字符串相等）。
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest

from anthill.contracts.base import StrictModel
from anthill.case.policies.permissions import ReadPermissionPolicy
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
from anthill.contracts.evidence import Coverage, EvidenceRecord
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore, ObservationRecord
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import (
    CapabilityEvidenceDraft,
    CapabilityReadResult,
    CapabilityRegistry,
    FactSummary,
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
    discovery_intents: ClassVar[frozenset[DiscoveryIntent]] = frozenset()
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
            status=EvidenceReadStatus.ACQUIRED,
            coverage=Coverage(
                domain=f"{request.device}/echo",
                completeness=CoverageCompleteness.COMPLETE,
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            ),
            evidence=(CapabilityEvidenceDraft(
                subject_key=json.dumps(["DEVICE", request.device]),
                fact={"value": str(payload.get("value", ""))},
                coverage=Coverage(
                    domain=f"{request.device}/echo",
                    completeness=CoverageCompleteness.COMPLETE,
                    negative_proof=NegativeProofStatus.CLOSED_WORLD,
                ),
                config_epoch="cfg-1",
                state_epoch="state-1",
                origin=EvidenceOrigin.OBSERVED_STATE,
            ),),
        )

    def summarize_fact(
        self, fact: Mapping[str, Any], *, limit: int, relevant: Collection[str] = ()
    ) -> FactSummary:
        return FactSummary(fields=dict(fact))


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
) -> tuple[GatekeepingReadGateway, InMemoryObservationStore, ObservationInterpreter]:
    registry = CapabilityRegistry([capability or _EchoCapability()])
    observations = InMemoryObservationStore()
    adapter = FakeReadGateway({("CE", _OPERATION): FakeResponse(payload={"value": "ok"})})
    gateway = GatekeepingReadGateway(
        adapter, case=_case(), capabilities=registry, observations=observations,
        # 显式的测试策略（生产装配传任务契约白名单，见 SDO-P0.4 / R-10）。
        permissions=ReadPermissionPolicy(set(registry.operations)),
    )
    return gateway, observations, ObservationInterpreter(registry)


def test_capability_registry_rejects_duplicate_operation() -> None:
    r"""键唯一是“request.operation 足以定位能力”的前提。"""
    with pytest.raises(ContractViolation, match="duplicate operation"):
        CapabilityRegistry([_EchoCapability(), _EchoCapability()])


def test_capability_registry_rejects_empty_operation() -> None:
    r"""空操作标识不能成为一个可被请求命中的键。"""
    with pytest.raises(ContractViolation, match="non-empty"):
        CapabilityRegistry([_NamelessCapability()])


async def test_interpreter_uses_the_registered_request_operation() -> None:
    r"""解释器按**请求的** operation 取能力，而不是按观测或猜测。"""
    capability = _EchoCapability()
    gateway, _, interpreter = _pipeline(capability)
    request = _request()

    observation = await gateway.read(request)
    result = interpreter.interpret_result(request, observation)

    assert capability.seen_operations == [_OPERATION, _OPERATION]
    (record,) = result.records
    assert record.capability == request.operation


def test_observation_operation_must_match_request() -> None:
    r"""`matches_request()` 把 operation 纳入一致性：错位观测进不了可信证据。"""
    capability = _EchoCapability()
    registry = CapabilityRegistry([capability])
    interpreter = ObservationInterpreter(registry)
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
    with pytest.raises(ObservationProcessingError, match="request mismatch"):
        interpreter.interpret_result(request, foreign)
    # 错位观测没有被解释，能力也就没有被调用。
    assert capability.seen_operations == []


async def test_new_gateway_evidence_carries_capability_provenance() -> None:
    r"""新证据必须带能力指纹，且与观测、请求三者一致。"""
    gateway, _, interpreter = _pipeline()
    request = _request()

    observation = await gateway.read(request)
    result = interpreter.interpret_result(request, observation)

    (record,) = result.records
    assert observation.operation == request.operation
    assert record.capability == observation.operation == _OPERATION
    assert record.parser_version == "echo/1"


def test_legacy_evidence_without_capability_is_still_loadable() -> None:
    r"""指纹字段引入前的记录没有 `capability`：照样能读，只是不展示事实摘要。"""
    legacy = EvidenceRecord(
        evidence_id="ev:legacy",
        observation_id="obs:legacy",
        case_id=_CASE,
        subject_key=json.dumps(["DEVICE", "CE"]),
        fact={"value": "ok"},
        coverage=Coverage(
            domain="CE/echo",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.OPEN_WORLD,
        ),
        version={"config_epoch": "cfg-1", "state_epoch": "state-1", "observed_at": _TIME},
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="echo/0",
    )

    assert legacy.capability is None
    # 旧记录序列化后再读入仍然合法：缺省值不是“任意能力”，而是“没有指纹”。
    restored = EvidenceRecord.model_validate(legacy.model_dump())
    assert restored == legacy

    ledger = InMemoryEvidenceLedger()
    ledger.append_once(restored)
    assert ledger.active_for_case(_CASE) == (restored,)
