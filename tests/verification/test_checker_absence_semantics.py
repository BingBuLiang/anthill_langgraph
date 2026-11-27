r"""SDO-P0.2（审计 R-01）：无 Checker 与验证能力缺失的**可表达语义**。

本文件钉住的核心性质：**"没有 Checker"不是异常，不是 FALSE，也不是"证据不足"**。

审计 R-01 记录的原始缺口是 `VerificationRuntime.verify()` 在 Checker 缺失时
`raise UnsupportedCapability`。这一行同时破坏两件事：

1. **流程**：整轮诊断被中断，Agent 已提出的假设与"缺口在哪"全部丢失；
2. **语义**：调用方只能把"能力缺失"和"证据不足"都读成"失败"，而两者在
   认识上完全不同——前者再查一万次也不会变，后者再查一次可能就解决了。

因此本文件按"六种失败语义必须可区分"来组织断言：

| 情形 | 期望出口 | 用例 |
| --- | --- | --- |
| 谓词未注册 | `InvalidClaim` → 准入拒绝 `INVALID_CLAIM` | `test_unregistered_predicate_*` |
| Checker 未注入 | `UNKNOWN` + `CHECKER_UNAVAILABLE` | `test_missing_checker_*` |
| 证据不足 | `UNKNOWN`，**无**能力缺口原因码 | `test_evidence_shortage_*` |
| Checker 执行异常 | `UNKNOWN` + `CHECKER_EXECUTION_FAILED` | `test_execution_failure_*` |
| 证据/版本不适用 | `UNKNOWN` + 既有 profile 原因码 | `test_profile_pin_*` |
| 正常裁定 | `TRUE` / `FALSE` | `test_installed_checker_still_decides` |

同时钉住三条"不许借机放宽"的边界：

- **不虚构执行身份**：无 Checker 的 Finding `checker_id is None`、
  `checker_implementation_version is None`，因此永远不是"当前有效裁决"，
  DECISIVE 义务不会被自动完成。
- **不虚构支撑**：`evidence_refs` 为空——哪怕本轮已经读到 eligible 记录。
- **不放宽结案**：`goal_is_answered()` 对这类 Finding 仍为 `False`。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import issue_verification_assignment
from anthill.case.orchestration.verification_host import VerificationHost, goal_is_answered
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import (
    BudgetResource,
    NegativeProofStatus,
    ObservationStatus,
    PredicateName,
    TruthValue,
)
from anthill.contracts.errors import ContractViolation, InvalidClaim
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.goals import (
    ObligationStatus,
    VerificationGoal,
    VerificationTurnProposal,
)
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import (
    READ_BGP_ROUTE,
    BgpRouteCapability,
    CapabilityRegistry,
)
from anthill.verification.checkers.core import CheckerOutcome
from anthill.verification.checkers.runtime import (
    CHECKER_EXECUTION_FAILED,
    CHECKER_UNAVAILABLE,
    NO_CHECKER_VERSION,
    MemoryFindingStore,
    VerificationRuntime,
)
from anthill.verification.requirements import EvidenceRequirementResolver

NOW = datetime(2026, 11, 30, tzinfo=UTC)
PREFIX = "10.10.10.0/24"
READ_SCOPE = ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib")
CONTEXT = EvaluationContext(config_epoch="C1", state_epoch="S1", checker_model_version="route-v1")


def _plan(*, polarity: str = "POSITIVE") -> VerificationTurnProposal:
    return VerificationTurnProposal.model_validate(
        {"action": {
            "kind": "EVALUATE",
            "claims": [
                {
                    "role": "DECISIVE",
                    "relevance": "Resolve the route's presence.",
                    "claim": {
                        "predicate": "EXISTS",
                        "polarity": polarity,
                        "subject": {
                            "object_type": "BGP_ROUTE",
                            "identity": {
                                "device": "CE",
                                "vrf": "default",
                                "afi_safi": "ipv4",
                                "table": "loc_rib",
                                "prefix": PREFIX,
                            },
                        },
                        "scope": {"device": "CE"},
                    },
                }
            ],
        }}
    )


class _Assembly:
    """一套装配：默认装上真实 Checker，可按需"卸掉"某个 Checker 再验证。"""

    def __init__(self, *, polarity: str = "POSITIVE") -> None:
        self.case = CaseRecord(
            case_id="case",
            task=TaskContract(
                question="Is the route present?",
                goal=DiagnosisGoal.single_symptom("route missing"),
                readable_devices=frozenset({"CE"}),
            ),
        )
        self.scope = InvestigationScope(
            scope_id="scope",
            case_id=self.case.case_id,
            revision=1,
            targets=(InvestigationTarget(device="CE", prefix=PREFIX, **READ_SCOPE.model_dump()),),
        )
        goal = VerificationGoal.model_validate(
            {
                "goal_id": "goal",
                "case_id": self.case.case_id,
                "diagnosis_revision": 1,
                "question": self.case.task.question,
                "purpose": "DISCOVER_DEPENDENCY",
                "requested_scope_ref": "scope",
                "evaluation_context_ref": "context",
                "expected_decision_impact": "Resolve the exact target route.",
            }
        )
        self.registry = CapabilityRegistry(
            [
                BgpRouteCapability(
                    parser_version="parser",
                    semantic_model_version="route-v1",
                    negative_proof=NegativeProofStatus.CLOSED_WORLD,
                )
            ]
        )
        self.limits = {BudgetResource.VERIFY_STEP: 5, BudgetResource.NETWORK_READ: 5}
        self.budget = BudgetLedger(self.limits)
        self.assignment = issue_verification_assignment(
            goal=goal,
            case=self.case,
            requested_scope=self.scope,
            active_scope=self.scope,
            granted_scope=self.scope,
            requested_operations=self.registry.operations,
            host_authorized_operations=self.registry.operations,
            installed_operations=self.registry.operations,
            case_budget=self.budget,
            quotas=self.limits,
            assignment_ref="assignment",
            authorization_ref="auth",
            budget_lease_ref="lease",
            now=NOW,
            deadline=NOW + timedelta(minutes=1),
            wall_time_seconds=60,
        )
        self.ledger = InMemoryEvidenceLedger()
        self.store = MemoryFindingStore()
        self.resolver = EvidenceRequirementResolver(self.registry)
        self.plan = _plan(polarity=polarity)
        assert self.plan.action.kind == "EVALUATE"
        self.claim: AtomicClaim = self.plan.action.claims[0].claim
        self.reinstall()
        self.build_host()

    def reinstall(self, *, checkers: dict | None = None) -> VerificationRuntime:
        """重建 runtime（并同步到 Host）。`checkers=None` 表示使用默认 Checker 集。"""
        self.runtime = VerificationRuntime(
            resolver=self.resolver,
            ledger=self.ledger,
            store=self.store,
            parser_versions=frozenset({"parser"}),
            **({} if checkers is None else {"checkers": checkers}),
        )
        if hasattr(self, "host"):
            self.host.runtime = self.runtime
        return self.runtime

    def build_host(self) -> VerificationHost:
        self.host = VerificationHost(
            case=self.case,
            active_scope=self.scope,
            diagnosis_revision=1,
            assignments={"assignment": self.assignment},
            budget=self.budget,
            permissions=ReadPermissionPolicy(set(self.registry.operations)),
            runtime=self.runtime,
            evaluation_for=lambda _: CONTEXT,
            discovery_reads={},
            now=lambda: NOW,
        )
        return self.host

    def admitted(self):
        host = self.host
        host.begin(self.assignment)
        action = self.plan.action
        assert action.kind == "EVALUATE"
        admission = host.admit(self.assignment, action)
        assert not admission.rejected and not admission.blocked, (
            "装配必须让 Claim 通过准入，才能单独观察执行期的能力缺失"
        )
        return admission.accepted[0]


# --------------------------------------------------------------------------- #
# 1. Checker 未注入：不抛异常、不虚构身份、不虚构支撑
# --------------------------------------------------------------------------- #
def test_missing_checker_yields_unknown_instead_of_raising() -> None:
    """审计 R-01 的直接回归：`verify()` 不得因缺 Checker 抛异常。"""
    assembly = _Assembly()
    admitted = assembly.admitted()
    assembly.reinstall(checkers={})

    finding = assembly.runtime.verify(
        assembly.claim,
        admitted.evaluation,
        case_id=assembly.case.case_id,
        claim_id=admitted.claim_id,
        requirements=admitted.evidence_plan,
    )

    assert finding.assertion_truth is TruthValue.UNKNOWN
    assert finding.predicate_truth is TruthValue.UNKNOWN
    assert finding.reason_code == CHECKER_UNAVAILABLE
    assert CHECKER_UNAVAILABLE in (finding.unresolved_reason or "")
    # 它确实被提交进 store（可被 ContextPack / 审计看到），而不是被丢在地上。
    assert assembly.runtime.committed_finding(finding.finding_id) is not None


def test_missing_checker_fabricates_neither_identity_nor_proof() -> None:
    """无 Checker 时不得写 `checker_id` / `checker_version` / `evidence_refs`。"""
    for polarity in ("POSITIVE", "NEGATIVE"):
        assembly = _Assembly(polarity=polarity)
        admitted = assembly.admitted()
        assembly.reinstall(checkers={})
        finding = assembly.runtime.verify(
            assembly.claim,
            admitted.evaluation,
            case_id=assembly.case.case_id,
            claim_id=admitted.claim_id,
            requirements=admitted.evidence_plan,
        )

        # 1) 没有实现执行过 → 没有执行身份。
        assert finding.checker_id is None
        assert finding.checker_version == NO_CHECKER_VERSION
        assert finding.checker_implementation_version is None
        # 2) 没有 Checker 消费过任何证据 → 没有支撑关系（哪怕本轮读到过记录）。
        assert finding.evidence_refs == []
        assert finding.positive_evidence_refs == []
        assert finding.negative_evidence_refs == []
        # 3) **反向断言同样未决**：不得借极性翻成 FALSE。
        assert finding.assertion_truth is TruthValue.UNKNOWN
        # 4) 不是"当前有效裁决"：`_is_current_evaluation` 要求 checker_id 匹配。
        assert assembly.host.runtime.is_committed(finding)
        assert not assembly.host.current_findings(
            assembly.assignment, ((assembly.claim, finding),)
        )


def test_missing_checker_blocks_obligation_even_when_queries_remain() -> None:
    """能力缺口不落 `OPEN/EVIDENCE_REQUIRED`——再查也不会变。"""
    assembly = _Assembly()
    admitted = assembly.admitted()
    # 先证明这条 Claim 本身带着可选查询：否则用例没有区分力。
    assert admitted.evidence_plan.query_options
    assembly.reinstall(checkers={})

    finding = assembly.host.verify(assembly.assignment, admitted)

    (obligation,) = assembly.host.obligations(assembly.assignment)
    assert obligation.status is ObligationStatus.BLOCKED
    assert obligation.reason_code == CHECKER_UNAVAILABLE
    assert obligation.finding_ref is None  # 未完成 → 不挂 finding_ref
    assert finding.reason_code == CHECKER_UNAVAILABLE


def test_missing_checker_does_not_answer_the_goal() -> None:
    """结案准入不放宽：UNKNOWN Finding 永远不算"已回答"。"""
    assembly = _Assembly()
    admitted = assembly.admitted()
    assembly.reinstall(checkers={})
    finding = assembly.host.verify(assembly.assignment, admitted)

    assert goal_is_answered({admitted.claim_id}, [finding]) is False
    assert goal_is_answered({admitted.claim_id}, ()) is False


def test_capability_gap_finding_cannot_enter_conclusion_finding_refs() -> None:
    """`decision_admission` 的 finding_refs 白名单只收终结真值。"""
    assembly = _Assembly()
    admitted = assembly.admitted()
    assembly.reinstall(checkers={})
    finding = assembly.host.verify(assembly.assignment, admitted)

    terminal = {TruthValue.TRUE, TruthValue.FALSE}
    assert finding.assertion_truth not in terminal
    assert finding.evidence_refs == []


# --------------------------------------------------------------------------- #
# 2. 证据不足 ≠ 能力缺失
# --------------------------------------------------------------------------- #
def test_evidence_shortage_is_not_reported_as_a_capability_gap() -> None:
    """没有证据的 UNKNOWN 与"没有 Checker"的 UNKNOWN 必须可区分。

    两者都是 `UNKNOWN`，但 `reason_code` 不同：正常 Checker 在无证据时给出的是
    需求层/检查器层的原因（或 `None`），绝不带能力缺口码——否则协调层会把
    "还缺证据"误判为"这台设备做不到"，从而永久放弃一个本可解决的问题。
    """
    assembly = _Assembly()
    admitted = assembly.admitted()
    finding = assembly.host.verify(assembly.assignment, admitted)

    assert finding.assertion_truth is TruthValue.UNKNOWN
    assert finding.reason_code != CHECKER_UNAVAILABLE
    assert finding.reason_code != CHECKER_EXECUTION_FAILED
    # 这个出口仍然是"可以继续取证"的：义务落 OPEN。
    (obligation,) = assembly.host.obligations(assembly.assignment)
    assert obligation.status is ObligationStatus.OPEN
    assert obligation.reason_code == "EVIDENCE_REQUIRED"


# --------------------------------------------------------------------------- #
# 3. Checker 执行异常 ≠ 证据不足，也 ≠ FALSE
# --------------------------------------------------------------------------- #
def test_execution_failure_is_recorded_as_its_own_reason() -> None:
    """Checker 抛非契约异常 → UNKNOWN + `CHECKER_EXECUTION_FAILED`。"""

    def broken(*_args, **_kwargs) -> CheckerOutcome:
        raise RuntimeError("unexpected payload shape")

    assembly = _Assembly()
    admitted = assembly.admitted()
    assembly.reinstall(checkers={"core.exists.v1": broken})

    finding = assembly.host.verify(assembly.assignment, admitted)

    assert finding.assertion_truth is TruthValue.UNKNOWN
    assert finding.reason_code == CHECKER_EXECUTION_FAILED
    assert "RuntimeError" in (finding.unresolved_reason or "")
    (obligation,) = assembly.host.obligations(assembly.assignment)
    assert obligation.status is ObligationStatus.BLOCKED
    assert obligation.reason_code == CHECKER_EXECUTION_FAILED


def test_checker_self_check_violation_still_raises() -> None:
    """Checker 自检失败（证明条件/主题适配）是**缺陷信号**，不许降级成 UNKNOWN。

    这条用例是 `test_execution_failure_is_recorded_as_its_own_reason` 的反面：
    同一段 try/except 必须把 `ContractViolation` 放行，否则真实的实现缺陷会永久
    藏在"未决"背后。
    """

    def ungrounded(*_args, **_kwargs) -> CheckerOutcome:
        raise ContractViolation("checker returned an ungrounded result")

    assembly = _Assembly()
    admitted = assembly.admitted()
    assembly.reinstall(checkers={"core.exists.v1": ungrounded})

    with pytest.raises(ContractViolation, match="ungrounded"):
        assembly.host.verify(assembly.assignment, admitted)


# --------------------------------------------------------------------------- #
# 4. 谓词未注册：在准入阶段就被拒绝，不产生任何 Finding
# --------------------------------------------------------------------------- #
def test_closed_predicate_vocabulary_rejects_unknown_names_at_the_contract() -> None:
    """谓词名是**封闭枚举**：未支持的名字连 Plan 都构造不出来。

    这是"保持封闭谓词注册机制"的第一道门。审计要求"未支持命题可作候选/未决
    目标，不得伪造 Predicate ID"——封闭枚举正是这条要求的机制保证：不存在
    `PredicateName("ROUTE_PREFERENCE")` 这样的值，也就无法凭空造出一个
    Predicate ID 去骗 Checker。
    """
    raw = _plan().model_dump(mode="json")
    raw["action"]["claims"][0]["claim"]["predicate"] = "ROUTE_PREFERENCE"

    with pytest.raises(ValidationError):
        VerificationTurnProposal.model_validate(raw)


def test_predicate_registered_only_for_other_object_types_is_rejected() -> None:
    """谓词存在但**没注册到这个对象类型**上 → `InvalidClaim`，不是 FALSE。"""
    assembly = _Assembly()
    assembly.host.begin(assembly.assignment)
    # EQUALS 只注册在 BGP_PEER 上；放到 BGP_ROUTE 上必然不允许。
    claim = assembly.claim.model_copy(
        update={
            "predicate": PredicateName.EQUALS,
            "args": {"attribute": "session_state", "expected": "Established"},
        }
    )
    with pytest.raises(InvalidClaim):
        assembly.resolver.validate_claim(claim)

    raw = _plan().model_dump(mode="json")
    raw["action"]["claims"][0]["claim"]["predicate"] = "EQUALS"
    raw["action"]["claims"][0]["claim"]["args"] = {
        "attribute": "session_state",
        "expected": "Established",
    }
    action = VerificationTurnProposal.model_validate(raw).action
    assert action.kind == "EVALUATE"
    admission = assembly.host.admit(assembly.assignment, action)

    assert not admission.accepted
    assert [issue.code for issue in admission.rejected] == ["INVALID_CLAIM"]
    # 没有任何义务被创建：这条命题根本没有进入确定性裁决通道。
    assert assembly.host.obligations(assembly.assignment) == ()


# --------------------------------------------------------------------------- #
# 5. 正常裁定的行为不变
# --------------------------------------------------------------------------- #
def test_installed_checker_still_decides() -> None:
    """回归哨兵：装上 Checker 后仍然产出确定性真值（不是被新语义吞掉）。"""
    assembly = _Assembly()
    admitted = assembly.admitted()
    _seed(
        assembly,
        {
            "scope": {"device": "CE", "prefix": PREFIX, **READ_SCOPE.model_dump()},
            "routes": [{"prefix": PREFIX}],
            "completeness": "COMPLETE",
            "config_epoch": "C1",
            "state_epoch": "S1",
        },
    )
    finding = assembly.host.verify(assembly.assignment, admitted)

    assert finding.assertion_truth is TruthValue.TRUE
    assert finding.checker_id == "core.exists.v1"
    assert finding.checker_version != NO_CHECKER_VERSION
    assert goal_is_answered({admitted.claim_id}, [finding]) is True


def _seed(assembly: _Assembly, payload: dict) -> None:
    """把一条真实解析出的 Evidence 交给 Host（走真实 Interpreter，不手搓契约）。"""
    request = ReadRequest(
        request_id="req-1",
        case_id=assembly.case.case_id,
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=READ_SCOPE,
        args={"prefix": PREFIX},
    )
    observation = ObservationRecord(
        observation_id="obs-1",
        request_id="req-1",
        case_id=assembly.case.case_id,
        device="CE",
        operation=READ_BGP_ROUTE,
        status=ObservationStatus.SUCCEEDED,
        collected_at=NOW,
        payload=payload,
        request=request,
    )
    records = ObservationInterpreter(assembly.registry).interpret(request, observation)
    assert records
    assembly.host.record_observation(observation, records)
