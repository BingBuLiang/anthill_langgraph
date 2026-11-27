r"""Phase 3：精确失败归因 + Finding 更新边界（决定性内容不可变、身份哈希一致）。

**§6.2 精确归因（无语言相似度猜测）**：一条失败的只读请求按 `(operation, device,
scope, args)` 反查 `evidence_plan.query_options`，只注解**真正依赖这条查询**的被准入
Claim 的 UNKNOWN Finding；同轮里依赖其它查询的 Claim 不会被串上无关原因；Discovery
读取（不服务任何 Claim 义务）传空集，不注解任何 Claim。

**§6.3 失败事件幂等/失败历史**：同一失效事件对同一条 Finding 只注解一次；**不同**
失败事件（如先 `TIMEOUT` 后 `PERMISSION_DENIED`）各自落条（结构性失败历史），不因
“该 Claim 已注解过”被整段丢弃。后续成功取证产出新的确定性 Finding，历史注解随旧
Finding 保留（“失败历史 vs 已解决”）。

**§6.6 决定性内容不可变 / 身份哈希一致**：`finding_id = vf-sha256([case_id,
decisive])`，`unresolved_reason` 不参与哈希；`_decisive_content` 与身份哈希载荷逐字
一致。`put_if_absent` 遇决定性内容碰撞必须报契约错误；`replace` 只允许更新
`unresolved_reason`，任何决定性字段变更都被拒绝；注解永不触碰真值/证据引用/身份。
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import issue_verification_assignment
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.enums import (
    BudgetResource,
    NegativeProofStatus,
    ObservationStatus,
    TruthValue,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import VerificationGoal, VerificationTurnProposal
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.hypothesis_verification import (
    FakeVerificationPlanner,
    HypothesisVerificationAgent,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore, ObservationRecord
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.network.gateway import GatekeepingReadGateway
from anthill.verification.checkers.runtime import (
    MemoryFindingStore,
    VerificationRuntime,
    _decisive_content,
)
from anthill.verification.requirements import EvidenceRequirementResolver

NOW = datetime(2026, 11, 22, tzinfo=UTC)
PREFIX_A = "10.10.10.0/24"
PREFIX_B = "10.10.20.0/24"
READ_SCOPE = ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib")
CONTEXT = EvaluationContext(config_epoch="C1", state_epoch="S1", checker_model_version="route-v1")


# --------------------------------------------------------------------------- #
# 构造工具
# --------------------------------------------------------------------------- #
def _plan(*, prefixes: tuple[str, ...]) -> VerificationTurnProposal:
    claims = []
    for prefix in prefixes:
        claims.append(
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
        )
    return VerificationTurnProposal.model_validate(
        {"action": {"kind": "EVALUATE", "claims": claims}}
    )


def _claim(prefix: str) -> AtomicClaim:
    action = _plan(prefixes=(prefix,)).action
    assert action.kind == "EVALUATE"
    return action.claims[0].claim


def _dual_plan(prefix: str) -> VerificationTurnProposal:
    """同一目标上的两条**不同**命题（正/负极性）共享同一条查询选项。

    正负断言因极性不同不会被 admission 去重，但二者的 `evidence_plan.query_options`
    键完全一致 —— 用于验证“同一条查询被多条 Claim 义务依赖”的精确归因。
    """
    base = {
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
    }
    return VerificationTurnProposal.model_validate(
        {"action": {
            "kind": "EVALUATE",
            "claims": [
                {
                    "role": "DECISIVE",
                    "relevance": "The route is present.",
                    "claim": {"predicate": "EXISTS", **base, "polarity": "POSITIVE"},
                },
                {
                    "role": "DECISIVE",
                    "relevance": "The route is absent.",
                    "claim": {"predicate": "EXISTS", **base, "polarity": "NEGATIVE"},
                },
            ],
        }}
    )


def _payload(prefix: str, *, present: bool, partial: bool = False) -> dict:
    return {
        "scope": {"device": "CE", "prefix": prefix, **READ_SCOPE.model_dump()},
        "routes": [{"prefix": prefix}] if present else [],
        "completeness": "PARTIAL" if partial else "COMPLETE",
        "config_epoch": "C1",
        "state_epoch": "S1",
    }


class _SelectiveFailAdapter:
    """按请求参数（prefix）选择性失败的只读适配器。

    用于“只让某一条查询失败、另一条成功/部分成功”的精确归因用例：同一
    `(device, operation)` 下按 `args["prefix"]` 分派，避免把不同前缀的失败混淆。
    """

    def __init__(
        self,
        *,
        fail_prefix: str,
        error_code: str = "TIMEOUT",
        ok_partial: bool = False,
    ) -> None:
        self.fail_prefix = fail_prefix
        self.error_code = error_code
        self.ok_partial = ok_partial
        self.calls: list[ReadRequest] = []
        self._seen: set[str] = set()

    async def read(self, request: ReadRequest) -> ObservationRecord:
        self.calls.append(request.model_copy(deep=True))
        prefix = (request.args or {}).get("prefix")
        observation_id = f"obs:{request.request_id}"
        if request.request_id in self._seen:
            observation_id = f"obs:retry:{uuid4()}"
        self._seen.add(request.request_id)
        if prefix == self.fail_prefix:
            return ObservationRecord(
                observation_id=observation_id,
                request_id=request.request_id,
                case_id=request.case_id,
                device=request.device,
                operation=request.operation,
                status=ObservationStatus.TIMED_OUT,
                collected_at=NOW,
                payload={},
                error_code=self.error_code,
                request=request,
            )
        return ObservationRecord(
            observation_id=observation_id,
            request_id=request.request_id,
            case_id=request.case_id,
            device=request.device,
            operation=request.operation,
            status=ObservationStatus.SUCCEEDED,
            collected_at=NOW,
            payload=_payload(prefix, present=not self.ok_partial, partial=self.ok_partial),
            request=request,
        )


def _harness(plans: list[VerificationTurnProposal], adapter) -> tuple:
    case = CaseRecord(
        case_id="case",
        task=TaskContract(
            question="Are both routes present?",
            goal=DiagnosisGoal.single_symptom("routes missing"),
            readable_devices=frozenset({"CE"}),
        ),
    )
    scope = InvestigationScope(
        scope_id="scope",
        case_id=case.case_id,
        revision=1,
        targets=(
            InvestigationTarget(device="CE", prefix=PREFIX_A, **READ_SCOPE.model_dump()),
            InvestigationTarget(device="CE", prefix=PREFIX_B, **READ_SCOPE.model_dump()),
        ),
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
    registry = CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="parser",
                semantic_model_version="route-v1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            )
        ]
    )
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
        discovery_reads={},
        now=lambda: NOW,
    )
    observations = InMemoryObservationStore()
    gateway = GatekeepingReadGateway(
        adapter,
        case=case,
        capabilities=registry,
        observations=observations,
        permissions=permissions,
    )
    interpreter = ObservationInterpreter(registry)
    planner = FakeVerificationPlanner(plans)
    agent = HypothesisVerificationAgent(
        planner=planner,
        host=host,
        gateway=gateway,
        interpreter=interpreter,
        max_rounds=12,
    )
    return host, agent, store, assignment


# --------------------------------------------------------------------------- #
# §6.2 精确归因：Host 在授权时记录关联的 Claim 义务
# --------------------------------------------------------------------------- #
def _read_request(prefix: str) -> ReadRequest:
    return ReadRequest(
        request_id="req",
        case_id="case",
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=READ_SCOPE,
        args={"prefix": prefix},
    )


def test_claims_served_by_returns_only_the_serving_claim() -> None:
    """按 (operation, device, scope, args) 反查：请求只命中它服务的 Claim。"""
    plans = [_plan(prefixes=(PREFIX_A, PREFIX_B))]
    host, agent, _, assignment = _harness(plans, FakeReadGateway({("CE", READ_BGP_ROUTE): {}}))
    host.begin(assignment)
    admission = host.admit(assignment, plans[0].action)
    assert len(admission.accepted) == 2
    (a, b) = admission.accepted
    assert a.claim_id != b.claim_id

    request_a, reason = host.next_authorized_read(assignment, (a,))
    assert request_a is not None, reason
    request_b, reason = host.next_authorized_read(assignment, (b,))
    assert request_b is not None, reason
    served_a = host.read_claims(assignment, request_a)
    served_b = host.read_claims(assignment, request_b)
    assert served_a == frozenset({a.claim_id})
    assert served_b == frozenset({b.claim_id})
    assert served_a != served_b


def test_claims_served_by_returns_all_claims_sharing_the_query() -> None:
    """同一条查询被多条 Claim 义务依赖时，全部返回（不丢服务对象）。"""
    shared = _dual_plan(PREFIX_A)
    host, _, _, assignment = _harness([shared], FakeReadGateway({("CE", READ_BGP_ROUTE): {}}))
    host.begin(assignment)
    admission = host.admit(assignment, shared.action)
    assert len(admission.accepted) == 2
    ids = {item.claim_id for item in admission.accepted}
    option_keys = {
        (
            option.operation,
            option.device,
            option.args.get("prefix"),
        )
        for item in admission.accepted
        for option in item.evidence_plan.query_options
    }
    # 两条 Claim 的查询选项键一致（共享同一条查询）。
    assert len(option_keys) == 1

    request, reason = host.next_authorized_read(assignment, admission.accepted)
    assert request is not None, reason
    served = host.read_claims(assignment, request)
    assert served == frozenset(ids)


def test_claims_served_by_is_empty_for_non_claim_request() -> None:
    """不服务任何 Claim 义务的查询（Discovery 读取）返回空集 → 不注解任何 Claim。"""
    plans = [_plan(prefixes=(PREFIX_A,))]
    host, _, _, assignment = _harness(plans, FakeReadGateway({("CE", READ_BGP_ROUTE): {}}))
    host.begin(assignment)
    host.admit(assignment, plans[0].action)
    orphan = ReadRequest(
        request_id="discovery",
        case_id="case",
        device="CE",
        operation=READ_BGP_ROUTE,
        scope=READ_SCOPE,
        args={"prefix": "192.0.2.0/24"},
    )
    assert not host.read_claims(assignment, orphan)


# --------------------------------------------------------------------------- #
# §6.2 / §6.6 端到端：失败只注解服务的 Claim；无关 UNKNOWN 不串
# --------------------------------------------------------------------------- #
async def test_failing_read_annotates_only_the_served_claim() -> None:
    """只有 A 前缀读失败：A 的 UNKNOWN Finding 被注解，B 的所有版本保持干净。"""
    plans = [_plan(prefixes=(PREFIX_A, PREFIX_B)), _plan(prefixes=(PREFIX_A, PREFIX_B))]
    host, agent, store, _ = _harness(plans, _SelectiveFailAdapter(fail_prefix=PREFIX_A))

    report = await host.delegate("assignment", agent)

    findings = [f for f in (store.get(ref) for ref in report.finding_refs) if f is not None]
    annotated = [f for f in findings if "ACQUISITION_FAILED" in (f.unresolved_reason or "")]
    clean = [f for f in findings if "ACQUISITION_FAILED" not in (f.unresolved_reason or "")]
    assert len(annotated) == 1
    assert annotated[0].assertion_truth is TruthValue.UNKNOWN
    # B 的全部版本（含多轮失败历史 / 最终已解决 TRUE）都没有失败注解。
    assert clean
    assert all("ACQUISITION_FAILED" not in (f.unresolved_reason or "") for f in clean)
    assert any(
        f.claim_id != annotated[0].claim_id and f.assertion_truth is TruthValue.TRUE
        for f in clean
    )


async def test_unrelated_unknown_claim_stays_unannotated() -> None:
    """A 失败被注解为 UNKNOWN；B 成功但不充分（PARTIAL）→ UNKNOWN 且不带失败原因。"""
    plans = [_plan(prefixes=(PREFIX_A, PREFIX_B)), _plan(prefixes=(PREFIX_A, PREFIX_B))]
    host, agent, store, _ = _harness(
        plans, _SelectiveFailAdapter(fail_prefix=PREFIX_A, ok_partial=True)
    )

    report = await host.delegate("assignment", agent)

    findings = [f for f in (store.get(ref) for ref in report.finding_refs) if f is not None]
    assert findings
    annotated = [f for f in findings if "ACQUISITION_FAILED" in (f.unresolved_reason or "")]
    unannotated = [f for f in findings if "ACQUISITION_FAILED" not in (f.unresolved_reason or "")]
    # 关键负例：只有失败查询服务的 Claim 被注解；无关 UNKNOWN Claim 完全干净。
    assert len(annotated) == 1
    assert all(f.assertion_truth is TruthValue.UNKNOWN for f in annotated)
    assert unannotated
    assert all(
        f.assertion_truth is TruthValue.UNKNOWN
        and "ACQUISITION_FAILED" not in (f.unresolved_reason or "")
        for f in unannotated
    )
    assert any(f.claim_id != annotated[0].claim_id for f in unannotated)


# --------------------------------------------------------------------------- #
# §6.3 失败事件幂等 / 失败历史 vs 已解决
# --------------------------------------------------------------------------- #
async def test_same_failure_event_annotates_once() -> None:
    """一次失败的读取事件只注解一次：`unresolved_reason` 里原因文本只出现一次。"""
    plans = [_plan(prefixes=(PREFIX_A,))]
    host, agent, store, _ = _harness(plans, _SelectiveFailAdapter(fail_prefix=PREFIX_A))

    report = await host.delegate("assignment", agent)
    findings = [f for f in (store.get(ref) for ref in report.finding_refs) if f is not None]
    assert findings
    for finding in findings:
        reason = finding.unresolved_reason or ""
        assert reason.count("ACQUISITION_FAILED") == 1
        assert "ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT" in reason


def test_multi_attempt_failure_history_accumulates_structured_reasons() -> None:
    """不同失败事件各自落条（失败历史），不因“已注解”被整段丢弃。"""
    store = MemoryFindingStore()
    base = _unknown_finding(unresolved_reason=None)
    store.put_if_absent(base)

    event1 = base.model_copy(
        update={"unresolved_reason": "ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT"}
    )
    committed1 = store.replace(event1)
    assert "ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT" in committed1.unresolved_reason

    # 第二个失败事件（PERMISSION_DENIED）：追加而非覆盖历史。
    event2 = committed1.model_copy(
        update={
            "unresolved_reason": (
                f"{committed1.unresolved_reason}; ACQUISITION_FAILED[FAILED]: PERMISSION_DENIED"
            )
        }
    )
    merged = store.replace(event2)
    assert "ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT" in merged.unresolved_reason
    assert "ACQUISITION_FAILED[FAILED]: PERMISSION_DENIED" in merged.unresolved_reason


async def test_resolved_finding_has_distinct_identity_and_keeps_failure_history() -> None:
    """失败历史 vs 已解决：注解 UNKNOWN 与后续确定性 TRUE 以不同身份共存于 store。

    `unresolved_reason` 不参与身份哈希 → 注解前后 finding_id 不变；真值变化
    （UNKNOWN→TRUE）产生全新 finding_id，旧注解随历史保留，新 Finding 无失败原因。
    """
    plans = [_plan(prefixes=(PREFIX_A,)), _plan(prefixes=(PREFIX_A,))]
    host, agent, store, assignment = _harness(
        plans, _SelectiveFailAdapter(fail_prefix=PREFIX_A)
    )
    await host.delegate("assignment", agent)

    annotated = [
        f
        for f in store.all()
        if f.assertion_truth is TruthValue.UNKNOWN
        and "ACQUISITION_FAILED" in (f.unresolved_reason or "")
    ]
    assert annotated
    unknown_id = annotated[0].finding_id

    # 第二阶段：绕过 Host 预算，直接注入真实证据并用 Runtime 重新验证同一 Claim。
    claim = _claim(PREFIX_A)
    request = _read_request(PREFIX_A)
    interpreter = ObservationInterpreter(host.runtime.resolver.capabilities)
    seed = FakeReadGateway({("CE", READ_BGP_ROUTE): _payload(PREFIX_A, present=True)})
    for record in interpreter.interpret(request, await seed.read(request)):
        host.runtime.ledger.append_once(record)

    claim_plan = host.runtime.resolver.resolve(
        claim,
        CONTEXT,
        case_id="case",
        evidence=host.runtime.ledger.active_for_case("case"),
    )
    resolved = host.runtime.verify(
        claim,
        CONTEXT,
        case_id="case",
        claim_id="claim:resolved",
        requirements=claim_plan,
    )
    assert resolved.assertion_truth is TruthValue.TRUE
    assert resolved.finding_id != unknown_id
    assert "ACQUISITION_FAILED" not in (resolved.unresolved_reason or "")
    # 历史保留：注解过的 UNKNOWN 仍在 store 中，未被新 Finding 覆盖。
    old = store.get(unknown_id)
    assert old is not None
    assert old.assertion_truth is TruthValue.UNKNOWN


def test_committed_finding_replays_idempotently() -> None:
    """已提交 Finding 幂等回放：`put_if_absent` 不新建重复记录、不加重复注解。"""
    store = MemoryFindingStore()
    base = _unknown_finding(unresolved_reason=None)
    store.put_if_absent(base)
    annotated = base.model_copy(
        update={"unresolved_reason": "ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT"}
    )
    store.replace(annotated)

    replayed = store.put_if_absent(annotated)
    assert replayed.finding_id == annotated.finding_id
    assert sum(1 for f in store.all() if f.finding_id == annotated.finding_id) == 1


# --------------------------------------------------------------------------- #
# §6.6 决定性内容不可变 / 身份哈希一致
# --------------------------------------------------------------------------- #
def _unknown_finding(
    *,
    claim_id: str = "claim:x",
    unresolved_reason: str | None = None,
    truth: TruthValue = TruthValue.UNKNOWN,
) -> VerificationFinding:
    return VerificationFinding(
        finding_id="vf-test",
        claim_id=claim_id,
        evaluation=CONTEXT,
        predicate_truth=truth,
        assertion_truth=truth,
        evidence_refs=[],
        positive_evidence_refs=[],
        negative_evidence_refs=[],
        excluded_evidence_refs=[],
        missing_requirements=["r"],
        missing_facts=["m"],
        unresolved_reason=unresolved_reason,
        checker_version="core.exists.v1",
    )


def test_finding_id_stable_across_unresolved_reason_annotation() -> None:
    """注解（只改 unresolved_reason）不改变决定性内容：身份哈希一致。"""
    base = _unknown_finding(unresolved_reason="no evidence")
    annotated = base.model_copy(
        update={"unresolved_reason": "no evidence; ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT"}
    )
    assert _decisive_content(base) == _decisive_content(annotated)


def test_finding_id_changes_when_decisive_content_changes() -> None:
    """决定性内容变化（真值 UNKNOWN→TRUE）⇒ 全新身份，即使 unresolved_reason 相同。"""
    unknown = _unknown_finding(unresolved_reason="same reason")
    resolved = unknown.model_copy(
        update={
            "predicate_truth": TruthValue.TRUE,
            "assertion_truth": TruthValue.TRUE,
            "positive_evidence_refs": ["ev:1"],
            "evidence_refs": ["ev:1"],
        }
    )
    assert _decisive_content(unknown) != _decisive_content(resolved)


def test_put_if_absent_rejects_decisive_collision() -> None:
    """同一 finding_id + 决定性内容不同 ⇒ 身份碰撞，必须报契约错误。"""
    store = MemoryFindingStore()
    original = _unknown_finding(claim_id="claim:same")
    store.put_if_absent(original)

    imposter = original.model_copy(
        update={
            "assertion_truth": TruthValue.TRUE,
            "predicate_truth": TruthValue.TRUE,
            "positive_evidence_refs": ["ev:forged"],
        }
    )
    with pytest.raises(ContractViolation, match="finding ID collision"):
        store.put_if_absent(imposter)


def test_put_if_absent_allows_same_content_resubmission() -> None:
    """同一(标识, 决定性内容) 重复提交 → 返回已入库副本，不产生内容碰撞。"""
    store = MemoryFindingStore()
    original = _unknown_finding(unresolved_reason="annotated")
    store.put_if_absent(original)
    again = original.model_copy(update={"unresolved_reason": "annotated; more context"})
    stored = store.put_if_absent(again)
    assert stored.finding_id == original.finding_id
    assert _decisive_content(stored) == _decisive_content(original)


def test_replace_rejects_decisive_change() -> None:
    """replace 只允许更新 unresolved_reason；改决定性内容必须报契约错误。"""
    store = MemoryFindingStore()
    store.put_if_absent(_unknown_finding(unresolved_reason=None))

    tampered = _unknown_finding(
        unresolved_reason="ANNOTATED", truth=TruthValue.FALSE
    ).model_copy(
        update={"negative_evidence_refs": ["ev:fake-absence"], "evidence_refs": ["ev:fake-absence"]}
    )
    with pytest.raises(ContractViolation, match="must not alter decisive"):
        store.replace(tampered)


def test_replace_accepts_unresolved_reason_only_update() -> None:
    """注解通道（只追加原因）被允许：replace 只改 unresolved_reason 时通过。"""
    store = MemoryFindingStore()
    original = _unknown_finding(unresolved_reason=None)
    store.put_if_absent(original)

    annotated = original.model_copy(
        update={"unresolved_reason": "ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT"}
    )
    updated = store.replace(annotated)
    assert updated.unresolved_reason == "ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT"
    assert updated.finding_id == original.finding_id


def test_annotation_never_touches_decisive_or_truth_fields() -> None:
    """注解只追加原因文本：真值仍 UNKNOWN、无正负证据、决定性内容逐字段不变。"""
    store = MemoryFindingStore()
    base = _unknown_finding(unresolved_reason=None)
    store.put_if_absent(base)

    annotated = base.model_copy(
        update={"unresolved_reason": "ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT"}
    )
    updated = store.replace(annotated)

    assert updated.assertion_truth is TruthValue.UNKNOWN
    assert updated.predicate_truth is TruthValue.UNKNOWN
    assert updated.evidence_refs == []
    assert updated.positive_evidence_refs == []
    assert updated.negative_evidence_refs == []
    assert _decisive_content(updated) == _decisive_content(base)


async def test_current_finding_is_rechecked_after_new_evidence_and_invalidation() -> None:
    from anthill.contracts.goals import ObligationStatus
    from anthill.evidence.ledger import InvalidationKind

    plan = _plan(prefixes=(PREFIX_A,))
    host, _, store, assignment = _harness([plan], FakeReadGateway({}))
    host.begin(assignment)
    interpreter = ObservationInterpreter(host.runtime.resolver.capabilities)
    request = _read_request(PREFIX_A)
    adapter = FakeReadGateway({("CE", READ_BGP_ROUTE): _payload(PREFIX_A, present=True)})
    observation = await adapter.read(request)
    (witness,) = interpreter.interpret(request, observation)
    host.record_observation(observation, (witness,))
    (admitted,) = host.admit(assignment, plan.action).accepted
    finding = host.verify(assignment, admitted)
    current = ((admitted.proposal.claim, finding),)
    assert finding.assertion_truth is TruthValue.TRUE
    assert host.current_findings(assignment, current) == (finding,)
    assert host.goal_answered(assignment, (finding,))
    forged = finding.model_copy(update={"assertion_truth": TruthValue.FALSE})
    assert not host.goal_answered(assignment, (forged,))
    tampered = finding.model_copy(update={"checker_version": "unexpected"})
    assert not host.current_findings(assignment, ((admitted.proposal.claim, tampered),))

    (completed,) = host.obligations(assignment)
    assert completed.status is ObligationStatus.DISCHARGED

    opposing = witness.model_copy(update={
        "evidence_id": "opposing", "fact": {**witness.fact, "present": False},
    })
    host.runtime.ledger.append_once(opposing)
    assert not host.current_findings(assignment, current)
    assert not host.goal_answered(assignment, (finding,))
    (invalidated,) = host.obligations(assignment)
    assert invalidated.status is ObligationStatus.INVALIDATED
    assert invalidated.transitions[-1].basis_ref == finding.finding_id
    (updated,) = host.admit(assignment, plan.action).accepted
    conflict = host.verify(assignment, updated)
    assert conflict.assertion_truth is TruthValue.INCONSISTENT
    assert not host.goal_answered(assignment, (conflict,))

    host.runtime.ledger.mark_invalid(
        witness.evidence_id, "source error", kind=InvalidationKind.RELIABILITY,
    )
    assert not host.current_findings(assignment, current)
    assert store.get(finding.finding_id) == finding
    assert store.get(conflict.finding_id) == conflict
    (refreshed,) = host.admit(assignment, plan.action).accepted
    current_result = host.verify(assignment, refreshed)
    assert current_result.assertion_truth is TruthValue.FALSE
    (recompleted,) = host.obligations(assignment)
    assert recompleted.obligation_id == completed.obligation_id
    assert recompleted.finding_ref == current_result.finding_id
    assert current_result.evidence_reasons[witness.evidence_id] == "LEDGER.EVIDENCE_INVALID"
    assert current_result.claim_id == finding.claim_id
    historical = host.runtime.verify(
        admitted.proposal.claim,
        admitted.evaluation.model_copy(update={"target_time": witness.version.observed_at}),
        case_id="case", claim_id=finding.claim_id, requirements=refreshed.evidence_plan,
    )
    assert historical.assertion_truth is TruthValue.FALSE
    assert historical.evidence_reasons[witness.evidence_id] == "LEDGER.EVIDENCE_INVALID"


async def test_historical_admission_reuses_only_a_scoped_superseded_observation() -> None:
    from anthill.evidence.ledger import InvalidationKind

    plan = _plan(prefixes=(PREFIX_A,))
    host, _, _, assignment = _harness([plan], FakeReadGateway({}))
    host.begin(assignment)
    request = _read_request(PREFIX_A)
    adapter = FakeReadGateway({("CE", READ_BGP_ROUTE): _payload(PREFIX_A, present=True)})
    observation = await adapter.read(request)
    interpreter = ObservationInterpreter(host.runtime.resolver.capabilities)
    (record,) = interpreter.interpret(request, observation)
    host.record_observation(observation, (record,))
    host.runtime.ledger.mark_invalid(
        record.evidence_id, "replaced", kind=InvalidationKind.SUPERSEDED,
    )
    (current,) = host.admit(assignment, plan.action).accepted
    assert host.verify(assignment, current).assertion_truth is TruthValue.UNKNOWN

    host.evaluation_for = lambda _: CONTEXT.model_copy(
        update={"target_time": record.version.observed_at}
    )
    (historical,) = host.admit(assignment, plan.action).accepted
    assert not historical.evidence_plan.query_options
    result = host.verify(assignment, historical)
    assert result.assertion_truth is TruthValue.TRUE
    assert result.evidence_refs == [record.evidence_id]
    assert host.goal_answered(assignment, (result,))
