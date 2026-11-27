r"""P2-3：结构化失败原因（observation.error_code）逐层上浮，且永不等于“命题为假”。

**三层语义（消息必须逐层可见）**

1. **观测层**：`ObservationRecord.error_code` 保留原始工具错误码（`OUTPUT_TRUNCATED`、
   `TIMEOUT` 等），失败状态不再是“空”而是带原因。
2. **解释层**：`interpret_result` 的非 `SUCCEEDED` 分支把 `error_code` 搬进
   `InterpretationResult.error_code`，不再把执行失败折叠成“无细节的取证状态”。
3. **验证层**：智能体把取证失败原因追加进**被准入 Claim** 的 `UNKNOWN`
   `Finding.unresolved_reason`（格式 `ACQUISITION_FAILED[<status>]: <error_code>`），
   并**持久化**到 Finding store，让下游 ContextPack/L4 从 store 读取时也能看到。

**安全边界（本组用例钉住）**

- 无证据 ≠ 命题为假：注解后 `assertion_truth` 仍是 `UNKNOWN`，绝不改写成 FALSE，
  也不伪造负向证据（`evidence_refs` 保持为空）；
- 只注解被准入 Claim 的 UNKNOWN Finding（拒绝/阻塞的不碰）；
- 每条 Claim 只注解一次（去重）；
- 失败原因不是网络事实，不能拿去支撑任何 TRUE/FALSE 判定。
"""

from datetime import UTC, datetime, timedelta

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import issue_verification_assignment
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.enums import (
    BudgetResource,
    EvidenceReadStatus,
    NegativeProofStatus,
    ObservationStatus,
    TruthValue,
)
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.goals import (
    GoalResolutionStatus,
    VerificationGoal,
    VerificationTurnProposal,
)
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.hypothesis_verification import (
    FakeVerificationPlanner,
    HypothesisVerificationAgent,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore, ObservationRecord
from anthill.network.adapters.fake import FakeReadGateway, FakeResponse
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.network.gateway import GatekeepingReadGateway
from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
from anthill.verification.requirements import EvidenceQueryOption, EvidenceRequirementResolver

NOW = datetime(2026, 11, 22, tzinfo=UTC)
PREFIX = "10.10.10.0/24"
READ_SCOPE = ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib")
CONTEXT = EvaluationContext(config_epoch="C1", state_epoch="S1", checker_model_version="route-v1")


# --------------------------------------------------------------------------- #
# 1. 解释层：非 SUCCEEDED 观测把 error_code 上浮到 InterpretationResult
# --------------------------------------------------------------------------- #


def _registry() -> CapabilityRegistry:
    return CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="parser",
                semantic_model_version="route-v1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            )
        ]
    )


def _request(*, request_id: str = "req") -> ReadRequest:
    return ReadRequest(
        request_id=request_id,
        case_id="case",
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=READ_SCOPE,
        args={"prefix": PREFIX},
    )


def _failing_observation(
    *, status: ObservationStatus, error_code: str | None
) -> ObservationRecord:
    request = _request()
    return ObservationRecord(
        observation_id="obs:fail",
        request_id=request.request_id,
        case_id=request.case_id,
        device=request.device,
        operation=request.operation,
        status=status,
        collected_at=NOW,
        payload={},
        error_code=error_code,
        request=request,
        truncated=(error_code == "OUTPUT_TRUNCATED"),
    )


@pytest.mark.parametrize(
    ("status", "error_code", "expected_read_status"),
    [
        (ObservationStatus.FAILED, "OUTPUT_TRUNCATED", EvidenceReadStatus.ERROR),
        (ObservationStatus.TIMED_OUT, "TIMEOUT", EvidenceReadStatus.ERROR),
        (ObservationStatus.PERMISSION_DENIED, "PERMISSION_DENIED", EvidenceReadStatus.BLOCKED),
        (ObservationStatus.UNSUPPORTED, "OPERATION_UNSUPPORTED", EvidenceReadStatus.UNSUPPORTED),
    ],
)
def test_error_code_rises_into_interpretation_result(
    status, error_code, expected_read_status
) -> None:
    """取证的物理失败带着原始 error_code 上浮，不折叠成“没细节的取证状态”。"""
    request = _request()
    observation = _failing_observation(status=status, error_code=error_code)

    result = ObservationInterpreter(_registry()).interpret_result(request, observation)

    assert result.status is expected_read_status
    assert result.error_code == error_code
    assert result.records == ()


def test_succeeded_observation_has_no_error_code_and_parses() -> None:
    """成功观测的 `error_code` 为 `None`，正常走解析路径。"""
    request = _request()
    observation = _failing_observation(
        status=ObservationStatus.SUCCEEDED,
        error_code=None,
    ).model_copy(
        update={
            "payload": {
                "scope": {"device": "CE", "prefix": PREFIX, **READ_SCOPE.model_dump()},
                "routes": [{"prefix": PREFIX}],
                "completeness": "COMPLETE",
                "config_epoch": "C1",
                "state_epoch": "S1",
            }
        }
    )

    result = ObservationInterpreter(_registry()).interpret_result(request, observation)

    assert result.error_code is None
    assert result.records != ()


# --------------------------------------------------------------------------- #
# 2. 验证层：取证失败注解进 Finding.unresolved_reason 并持久化
# --------------------------------------------------------------------------- #


def _proposal(*, prefix: str = PREFIX) -> VerificationTurnProposal:
    return VerificationTurnProposal.model_validate(
        {"action": {
            "kind": "EVALUATE",
            "claims": [
                {
                    "role": "DECISIVE",
                    "relevance": "Resolve the route's presence.",
                    "claim": {
                        "predicate": "EXISTS",
                        "subject": {
                            "object_type": "BGP_ROUTE",
                            "identity": {
                                "device": "CE",
                                "vrf": "default",
                                "afi_safi": "ipv4",
                                "table": "loc_rib",
                                "prefix": prefix,
                            },
                        },
                        "scope": {"device": "CE"},
                    },
                }
            ],
        }}
    )


def _ok_payload() -> dict:
    return {
        "scope": {"device": "CE", "prefix": PREFIX, **READ_SCOPE.model_dump()},
        "routes": [{"prefix": PREFIX}],
        "completeness": "COMPLETE",
        "config_epoch": "C1",
        "state_epoch": "S1",
    }


def _setup(*, failing: FakeResponse | None):
    case = CaseRecord(
        case_id="case",
        task=TaskContract(
            question="Is the route present?",
            goal=DiagnosisGoal.single_symptom("route missing"),
            readable_devices=frozenset({"CE"}),
        ),
    )
    scope = InvestigationScope(
        scope_id="scope",
        case_id=case.case_id,
        revision=1,
        targets=(InvestigationTarget(device="CE", prefix=PREFIX, **READ_SCOPE.model_dump()),),
    )
    goal = VerificationGoal.model_validate(
        {
            "goal_id": "goal",
            "case_id": case.case_id,
            "diagnosis_revision": 1,
            "question": case.task.question,
            "purpose": "DISCOVER_DEPENDENCY",
            "requested_scope_ref": "scope",
            "evaluation_context_ref": "context",
            "expected_decision_impact": "Resolve the exact target route.",
        }
    )
    registry = _registry()
    limits = {BudgetResource.VERIFY_STEP: 5, BudgetResource.NETWORK_READ: 5}
    budget = BudgetLedger(limits)
    assignment = issue_verification_assignment(
        goal=goal,
        case=case,
        requested_scope=scope,
        active_scope=scope,
        granted_scope=scope,
        requested_operations=registry.operations,
        host_authorized_operations=registry.operations,
        installed_operations=registry.operations,
        case_budget=budget,
        quotas=limits,
        assignment_ref="assignment",
        authorization_ref="auth",
        budget_lease_ref="lease",
        now=NOW,
        deadline=NOW + timedelta(minutes=1),
        wall_time_seconds=60,
    )
    ledger = InMemoryEvidenceLedger()
    store = MemoryFindingStore()
    resolver = EvidenceRequirementResolver(registry)
    runtime = VerificationRuntime(
        resolver=resolver,
        ledger=ledger,
        store=store,
        parser_versions=frozenset({"parser"}),
    )
    permissions = ReadPermissionPolicy(set(registry.operations))
    host = VerificationHost(
        case=case,
        active_scope=scope,
        diagnosis_revision=1,
        assignments={"assignment": assignment},
        budget=budget,
        permissions=permissions,
        runtime=runtime,
        evaluation_for=lambda _: CONTEXT,
        discovery_reads={
            "Read the approved target": EvidenceQueryOption(
                operation=READ_BGP_ROUTE,
                device="CE",
                scope=READ_SCOPE,
                args={"prefix": PREFIX},
                need_ids=["discovery"],
            )
        },
        now=lambda: NOW,
    )
    if failing is not None:
        adapter = FakeReadGateway(
            {("CE", READ_BGP_ROUTE): failing},
        )
    else:
        adapter = FakeReadGateway({("CE", READ_BGP_ROUTE): _ok_payload()})
    observations = InMemoryObservationStore()
    gateway = GatekeepingReadGateway(
        adapter,
        case=case,
        capabilities=registry,
        observations=observations,
        permissions=permissions,
    )
    interpreter = ObservationInterpreter(registry)
    planner = FakeVerificationPlanner([_proposal()])
    agent = HypothesisVerificationAgent(
        planner=planner,
        host=host,
        gateway=gateway,
        interpreter=interpreter,
        max_rounds=12,
    )
    return host, agent, store, assignment


async def test_failed_read_annotates_unknown_finding_with_reason() -> None:
    """读失败（OUTPUT_TRUNCATED）：Finding 保持 UNKNOWN，unresolved_reason 带上原因。"""
    host, agent, store, assignment = _setup(
        failing=FakeResponse(
            status=ObservationStatus.FAILED,
            error_code="OUTPUT_TRUNCATED",
            payload={"completeness": "PARTIAL"},
        )
    )

    report = await host.delegate("assignment", agent)
    (ref,) = report.finding_refs
    finding = store.get(ref)

    # 无证据不等于命题为假：真值仍是 UNKNOWN，证据引用为空，未伪造任何负向证据。
    assert finding is not None
    assert finding.assertion_truth is TruthValue.UNKNOWN
    assert finding.predicate_truth is TruthValue.UNKNOWN
    assert finding.negative_evidence_refs == []
    assert finding.evidence_refs == []
    assert "ACQUISITION_FAILED[FAILED]: OUTPUT_TRUNCATED" in (finding.unresolved_reason or "")
    # 报告层面的未决条件也带上该原因（L4 可直接消费的缺口面）。
    assert any("ACQUISITION_FAILED" in gap for gap in report.unresolved_conditions)


async def test_timed_out_read_annotates_with_timeout_reason() -> None:
    """超时（TIMEOUT）：注解携带 TIMED_OUT 状态与 TIMEOUT 错误码。"""
    host, agent, store, assignment = _setup(
        failing=FakeResponse(
            status=ObservationStatus.TIMED_OUT,
            error_code="TIMEOUT",
        )
    )

    report = await host.delegate("assignment", agent)
    (ref,) = report.finding_refs
    finding = store.get(ref)

    assert finding is not None
    assert finding.assertion_truth is TruthValue.UNKNOWN
    assert "ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT" in (finding.unresolved_reason or "")


async def test_successful_observed_truth_is_untouched_by_annotation() -> None:
    """读成功且解析出证据时，不注入任何失败注解（error_code 为 None 时不触发）。"""
    host, agent, store, assignment = _setup(failing=None)

    report = await host.delegate("assignment", agent)
    findings = [store.get(ref) for ref in report.finding_refs]
    findings = [finding for finding in findings if finding is not None]

    assert report.status in {
        GoalResolutionStatus.ANSWERED,
        GoalResolutionStatus.PARTIALLY_ANSWERED,
    }
    assert any(finding.assertion_truth is TruthValue.TRUE for finding in findings)
    assert all(
        "ACQUISITION_FAILED" not in (finding.unresolved_reason or "")
        for finding in findings
    )


def test_store_replace_requires_existing_finding():
    """注解归口只允许更新已提交的 Finding；对不存在的记录必须报契约错误。"""
    from anthill.contracts.errors import ContractViolation
    from anthill.contracts.findings import VerificationFinding

    store = MemoryFindingStore()
    ghost = VerificationFinding(
        finding_id="vf:nonexistent",
        claim_id="claim:x",
        evaluation=CONTEXT,
        predicate_truth=TruthValue.UNKNOWN,
        assertion_truth=TruthValue.UNKNOWN,
        evidence_refs=[],
        positive_evidence_refs=[],
        negative_evidence_refs=[],
        excluded_evidence_refs=[],
        missing_requirements=[],
        missing_facts=[],
        unresolved_reason="nothing",
        checker_version="core.exists.v1",
    )
    with pytest.raises(ContractViolation):
        store.replace(ghost)
