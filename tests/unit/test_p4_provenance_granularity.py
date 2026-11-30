r"""Phase 4：Provenance 粒度 —— 区分 提议者 / 发起者 / 执行者 / 任务。

**角色区分的四要素（P4）**

| 角色 | 承载 | 谁写的 | 可信？ | 落档？ |
| --- | --- | --- | --- | --- |
| 提议者 proposer | `ReadRequest.proposer` | 规划层自述 | 否 | 不落档 |
| 发起者 initiator | `Observation/Evidence` | 可信网关（Host/Runtime） | 是 | 是 |
| 执行者 executor | `Observation/Evidence` | 可信网关（适配器） | 是 | 仅真正执行 |
| 任务 task | `ReadRequest.task_ref` | 宿主签发时标注 | 结构性 | 转发 |

**安全边界（本组用例钉住）**

- `ReadRequest` 的三个请求端字段 `proposer` / `initiator` / `task_ref` 语义互为独立，
  可分别携带不同值。
- Agent 无法伪造可信身份：请求里填的伪造 `initiator` 落档时被可信网关注入的
  Host/Runtime 身份**覆盖**；伪造 `proposer` 是规划层自述，**绝不进入记录**
  （“Agent 自述永不落档”），不会变成记录的 `initiator` / `executor`。
- **被门禁拦截的请求不产生伪造执行记录（P4 关键修复）**：越权等被拦截的请求从未
  派发到适配器，其观测 `executor` 保持 `None`、执行窗口为 `None`；只有真正调用过
  适配器（含超时/抛错）的失败才绑定 `executor`。
- `task_ref` 按任务粒度把观测/证据关联回验证任务（`assignment_ref` / Goal 身份）；
  生产链路由 `VerificationHost.next_authorized_read` 标注；记录/证据侧原样继承。
- 字段引入前的历史记录反序列化后 `task_ref=None`，不重算。
"""

from datetime import UTC, datetime, timedelta

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import issue_verification_assignment
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.enums import (
    BudgetResource,
    CoverageCompleteness,
    NegativeProofStatus,
    ObservationStatus,
)
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.goals import VerificationGoal, VerificationTurnProposal
from anthill.contracts.network import ReadRequest, ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore, ObservationRecord
from anthill.network.adapters.fake import FakeReadGateway
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.network.gateway import GatekeepingReadGateway
from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
from anthill.verification.requirements import EvidenceRequirementResolver

TIME = datetime(2026, 11, 25, tzinfo=UTC)
SCOPE_D = ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib")


def route_request(**updates) -> ReadRequest:
    return ReadRequest(
        **(
            {
                "request_id": "route-1",
                "case_id": "case-1",
                "operation": READ_BGP_ROUTE,
                "device": "CE",
                "scope": SCOPE_D,
                "args": {"prefix": "192.0.2.0/24"},
            }
            | updates
        )
    )


def route_payload(*, present: bool = False) -> dict:
    return {
        "scope": {
            "device": "CE",
            "vrf": "default",
            "afi_safi": "ipv4",
            "table": "loc_rib",
            "prefix": "192.0.2.0/24",
        },
        "routes": [{"prefix": "192.0.2.0/24"}] if present else [],
        "completeness": CoverageCompleteness.COMPLETE,
        "config_epoch": "C1",
        "state_epoch": "S1",
    }


class _ForgingAdapter:
    """没有 identity；回显里还试图自带伪造来源值。"""

    def __init__(self) -> None:
        self._inner = FakeReadGateway({("CE", READ_BGP_ROUTE): route_payload(present=True)})
        self.calls = 0

    async def read(self, request: ReadRequest) -> ObservationRecord:
        self.calls += 1
        record = await self._inner.read(request)
        return record.model_copy(
            deep=True,
            update={"initiator": "adapter-claimed", "executor": "adapter-claimed-executor"},
        )


class _TimeoutAdapter:
    def __init__(self) -> None:
        self.calls = 0

    async def read(self, request: ReadRequest) -> ObservationRecord:
        self.calls += 1
        raise TimeoutError("simulated timeout")


def _registry() -> CapabilityRegistry:
    return CapabilityRegistry(
        [
            BgpRouteCapability(
                parser_version="fake-1",
                semantic_model_version="bgp-1",
                negative_proof=NegativeProofStatus.CLOSED_WORLD,
            )
        ]
    )


def _case() -> CaseRecord:
    return CaseRecord(
        case_id="case-1",
        task=TaskContract(
            question="Where is the route?",
            goal=DiagnosisGoal.single_symptom("route missing"),
            readable_devices=frozenset({"CE"}),
        ),
    )


def _gateway(
    adapter,
    *,
    initiator: str | None = "host:unit",
    permissions: ReadPermissionPolicy | None = None,
):
    registry = _registry()
    return GatekeepingReadGateway(
        adapter,
        case=_case(),
        capabilities=registry,
        observations=InMemoryObservationStore(),
        initiator=initiator,
        # 未显式指定时用测试自己的宽口径策略（生产装配必须传任务契约白名单）。
        permissions=permissions or ReadPermissionPolicy(set(registry.operations)),
    )


# --------------------------------------------------------------------------- #
# § 请求端角色区分：proposer / initiator / task_ref 相互独立
# --------------------------------------------------------------------------- #
def test_request_distinguishes_proposer_initiator_task() -> None:
    """`proposer`（提议者）、`initiator`（自述发起者提示）、`task_ref`（任务）互相独立。"""
    request = route_request(
        proposer="planner:expectation",
        initiator="planner:self-declared",
        task_ref="goal:verify-1",
    )
    assert request.proposer == "planner:expectation"
    assert request.initiator == "planner:self-declared"
    assert request.task_ref == "goal:verify-1"
    assert request.proposer != request.initiator != request.task_ref


def test_request_endpoint_roles_are_independent_and_optional() -> None:
    """三个请求端角色都可选；未提供时各自为 `None`，不互相推断。"""
    request = route_request()
    assert request.proposer is None
    assert request.initiator is None
    assert request.task_ref is None

    # 只给一个不会带出其它角色。
    request = route_request(task_ref="goal:x")
    assert request.task_ref == "goal:x"
    assert request.proposer is None
    assert request.initiator is None


# --------------------------------------------------------------------------- #
# § 可信身份绑定与“Agent 不能伪造”
# --------------------------------------------------------------------------- #
async def test_trusted_initiator_overrides_forged_request_values() -> None:
    """落档的 `initiator` 是可信绑定，不是请求伪造值；执行者是适配器。"""
    gateway = _gateway(_ForgingAdapter(), initiator="host:unit")

    observation = await gateway.read(
        route_request(initiator="agent-forged-initiator", task_ref="goal:g1")
    )

    assert observation.initiator == "host:unit"
    assert observation.executor == "_ForgingAdapter"
    assert observation.initiator != "agent-forged-initiator"
    # 任务维度被转发（结构性元数据）。
    assert observation.task_ref == "goal:g1"


async def test_proposer_self_declaration_never_lands_on_records() -> None:
    """规划层自述的 `proposer` 绝不进入记录，更不会冒充 initiator/executor。"""
    gateway = _gateway(_ForgingAdapter(), initiator="host:unit")

    observation = await gateway.read(
        route_request(proposer="planner:claimed", initiator="agent-claimed")
    )

    # “Agent 自述永不落档”：记录只保留可信 initiator 与真实适配器 executor。
    assert observation.initiator == "host:unit"
    assert observation.executor == "_ForgingAdapter"
    assert observation.initiator != "planner:claimed"
    assert observation.executor != "planner:claimed"
    # 可信值里没有出现任何规划层声称的身份。
    assert "planner:claimed" not in (observation.initiator, observation.executor)
    assert "agent-claimed" not in (observation.initiator, observation.executor)


# --------------------------------------------------------------------------- #
# § 被拦截的请求不产生伪造执行记录（P4 关键修复）
# --------------------------------------------------------------------------- #
async def test_gate_blocked_request_has_no_executor_and_no_exec_window() -> None:
    """越权被拦截：从未派发到适配器 → executor=None、执行窗口=None，仍盖可信来源。"""
    adapter = _ForgingAdapter()
    # READ_BGP_ROUTE 在支持集里但被 Host 显式拒绝 → PermissionDenied 拦截在适配器之外。
    gateway = _gateway(
        adapter,
        initiator="host:unit",
        permissions=ReadPermissionPolicy(
            supported_operations=set(_registry().operations),
            denied_operations={READ_BGP_ROUTE},
        ),
    )

    observation = await gateway.read(route_request(task_ref="goal:g1"))

    assert observation.status is ObservationStatus.PERMISSION_DENIED
    assert observation.error_code == "PERMISSION_DENIED"
    # 核心负例：没有伪造执行者、没有物理执行窗口。
    assert observation.executor is None
    assert observation.collection_started_at is None
    assert observation.collection_ended_at is None
    # 适配器根本没有被调用。
    assert adapter.calls == 0
    # 发起者（谁让这次尝试发生）与任务维度仍被标注。
    assert observation.initiator == "host:unit"
    assert observation.task_ref == "goal:g1"


async def test_adapter_executed_failure_still_binds_executor() -> None:
    """适配器真被调用后超时 → 那是物理执行者，executor=适配器、窗口非空。

    与上一条对照：只有“真正执行”的失败才绑定执行者，拦截不算执行。
    """
    adapter = _TimeoutAdapter()
    gateway = _gateway(adapter, initiator="host:unit")

    observation = await gateway.read(route_request(task_ref="goal:g2"))

    assert observation.status is ObservationStatus.TIMED_OUT
    assert adapter.calls == 1
    assert observation.executor == "_TimeoutAdapter"
    assert observation.collection_started_at is not None
    assert observation.collection_ended_at is not None
    assert observation.initiator == "host:unit"
    assert observation.task_ref == "goal:g2"


# --------------------------------------------------------------------------- #
# § 任务维度：观测 → 证据
# --------------------------------------------------------------------------- #
async def test_task_ref_flows_observation_to_evidence() -> None:
    """任务维度按 观测 → 证据 原样继承，与 initiator/executor 一起保留。"""
    gateway = _gateway(
        FakeReadGateway({("CE", READ_BGP_ROUTE): route_payload(present=True)}),
        initiator="host:unit",
    )

    request = route_request(task_ref="goal:g3")
    observation = await gateway.read(request)
    (record,) = ObservationInterpreter(_registry()).interpret_result(request, observation).records

    assert observation.task_ref == "goal:g3"
    assert record.task_ref == "goal:g3"
    assert record.initiator == observation.initiator == "host:unit"
    assert record.executor == "FakeReadGateway"
    assert record.observation_id == observation.observation_id


# --------------------------------------------------------------------------- #
# § 生产链路：验证宿主签发授权读取时标注任务
# --------------------------------------------------------------------------- #
def _host_harness() -> tuple:
    case = _case()
    scope = InvestigationScope(
        scope_id="scope",
        case_id=case.case_id,
        revision=1,
        targets=(
            InvestigationTarget(device="CE", prefix="192.0.2.0/24", **SCOPE_D.model_dump()),
        ),
    )
    goal = VerificationGoal.model_validate(
        {
            "goal_id": "goal-1",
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
        now=TIME,
        deadline=TIME + timedelta(minutes=1),
        wall_time_seconds=60,
    )
    ledger = InMemoryEvidenceLedger()
    runtime = VerificationRuntime(
        resolver=EvidenceRequirementResolver(registry),
        ledger=ledger,
        store=MemoryFindingStore(),
        parser_versions=frozenset({"fake-1"}),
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
        evaluation_for=lambda _: EvaluationContext(
            config_epoch="C1", state_epoch="S1", checker_model_version="bgp-1"
        ),
        discovery_reads={},
        now=lambda: TIME,
    )
    return case, host, assignment, registry


async def test_host_issued_reads_stamp_task_ref_and_gateway_forward() -> None:
    """生产链路：`next_authorized_read` 签发的读取自带任务引用，观测侧同任务可见。"""
    _, host, assignment, registry = _host_harness()

    plan = VerificationTurnProposal.model_validate(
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
                                "prefix": "192.0.2.0/24",
                            },
                        },
                        "scope": {"device": "CE"},
                    },
                }
            ],
        }}
    )
    host.begin(assignment)
    admission = host.admit(assignment, plan.action)
    assert admission.accepted

    request, reason = host.next_authorized_read(
        assignment, admission.accepted
    )
    assert request is not None, reason
    # 宿主把请求绑定到它服务的验证任务（Goal 身份 = 任务引用）。
    assert request.task_ref == "goal-1"
    assert request.scope.afi_safi == "ipv4"

    # 穿过网关后任务维度进入观测。
    gateway = _gateway(
        FakeReadGateway({("CE", READ_BGP_ROUTE): route_payload(present=True)}),
        initiator="host:verification",
        permissions=ReadPermissionPolicy(set(registry.operations)),
    )
    observation = await gateway.read(request)
    assert observation.task_ref == "goal-1"
    assert observation.initiator == "host:verification"


# --------------------------------------------------------------------------- #
# § 历史兼容：无 task_ref 的旧记录反序列化为 None
# --------------------------------------------------------------------------- #
def test_legacy_records_default_task_ref_none() -> None:
    """字段引入前的历史记录不重算：`task_ref` 保持 `None`。"""
    observation = ObservationRecord(
        observation_id="obs:legacy:1",
        request_id="req:1",
        case_id="case-1",
        device="CE",
        operation=READ_BGP_ROUTE,
        status=ObservationStatus.SUCCEEDED,
        collected_at=TIME,
    )
    assert observation.task_ref is None
    assert observation.initiator is None
    assert observation.executor is None
