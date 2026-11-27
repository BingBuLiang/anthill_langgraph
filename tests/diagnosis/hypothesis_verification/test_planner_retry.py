r"""P2：Verifier 结构化输出失败的**有界纠正重试**。

缺陷来源：`ModelVerificationPlanner.propose_next` 此前把模型的单次结构化输出
（`propose`）直接透传；一旦 Schema 校验失败（`ModelCallFailed` / `ValidationError`）
就立刻失败，Agent 随即以 `PLANNER_MODEL_FAILED` 整轮中止——没有任何重试。

本文件钉住修复后的行为契约：

- 默认“首次尝试 + 1 次纠正”（`structured_retries=1`，可配置为其它值）；
- 纠正把**前一次失败文本**追加进指令，让第二次调用成为真正不同的模型输入
  （去重由此顺带成立：同一失败事件不重复纠正）；
- 失败可纠正（Schema 校验 / 不完整响应 / 瞬时模型调用）才重试；
  `LLM_INPUT_LIMIT` / `LLM_CASE_DEADLINE` 等终局性失败不重试；
- 重试**不重置预算**（每次尝试照常消耗一次 LLM 调用）**不扩权**（复用同一
  payload，`allowed_operations` / `exact_targets` 原样）、**不伪造**（计划只由
  模型产出并通过 Schema，纠正只提供提示、不代填任何字段）；
- 只有成功且 Schema 通过的计划会被 `record`；纠正次数用尽后的失败原样上抛，
  Agent 仍以 `PLANNER_MODEL_FAILED` 收尾（见 `agent._run` 的终止语义）。
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from pydantic import BaseModel, JsonValue, ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.context_pack import ContextPack
from anthill.case.orchestration.verification_admission import issue_verification_assignment
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.enums import BudgetResource, NegativeProofStatus
from anthill.contracts.goals import VerificationGoal, VerificationTurnProposal
from anthill.contracts.network import ReadScope
from anthill.contracts.scopes import InvestigationScope, InvestigationTarget
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.hypothesis_verification.planner import (
    ModelVerificationPlanner,
    VerificationProgress,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import READ_BGP_ROUTE, BgpRouteCapability, CapabilityRegistry
from anthill.verification.checkers.runtime import MemoryFindingStore, VerificationRuntime
from anthill.verification.requirements import EvidenceRequirementResolver

NOW = datetime(2026, 11, 21, tzinfo=UTC)
PREFIX = "10.10.10.0/24"
READ_SCOPE = ReadScope(vrf="default", afi_safi="ipv4", table="loc_rib")


def proposal_dict() -> dict:
    return {"action": {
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
                            "prefix": PREFIX,
                        },
                    },
                    "scope": {"device": "CE"},
                },
            }
        ],
    }}


def harness() -> tuple[object, VerificationRuntime, object]:
    """构造 `ModelVerificationPlanner` 所需的 assignment 与 runtime（最小自立环境）。"""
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
    route_capability = BgpRouteCapability(
        parser_version="parser",
        semantic_model_version="route-v1",
        negative_proof=NegativeProofStatus.CLOSED_WORLD,
    )
    registry = CapabilityRegistry([route_capability])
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
    runtime = VerificationRuntime(
        resolver=EvidenceRequirementResolver(registry),
        ledger=InMemoryEvidenceLedger(),
        store=MemoryFindingStore(),
        parser_versions=frozenset({"parser"}),
    )
    context = Mock(spec=ContextPack)
    context.model_dump.return_value = {}
    return assignment, runtime, context


def build_planner(model, assignment, runtime, context, *, structured_retries=1) -> ModelVerificationPlanner:
    recorded: list[tuple[str, dict[str, JsonValue]]] = []
    planner = ModelVerificationPlanner(
        model, assignment, runtime, context,
        record=lambda event, value: recorded.append((event, value)),
        structured_retries=structured_retries,
    )
    planner._recorded = recorded  # type: ignore[attr-defined]
    return planner


async def _propose_once(planner: ModelVerificationPlanner) -> VerificationTurnProposal:
    goal = VerificationGoal.model_validate(
        {
            "goal_id": "goal",
            "case_id": "case",
            "diagnosis_revision": 1,
            "question": "question",
            "purpose": "DISCOVER_DEPENDENCY",
            "requested_scope_ref": "scope",
            "evaluation_context_ref": "context",
            "expected_decision_impact": "Resolve the exact target route.",
        }
    )
    progress = VerificationProgress(rounds=0, findings=(), gaps=())
    return await planner.propose_next(goal, progress)


class SuccessOnSecondAttempt:
    """第一次返回结构化错误，第二次返回合法计划。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.records = []

    async def propose(self, role: str, instructions: str, payload: object, schema) -> BaseModel:
        self.calls.append((instructions, payload))
        if len(self.calls) == 1:
            raise ModelCallFailed("INVALID_MODEL_OUTPUT: claims.0.args.selection:missing")
        return schema.model_validate(proposal_dict())


async def test_first_attempt_schema_failure_then_correction_succeeds() -> None:
    assignment, runtime, context = harness()
    model = SuccessOnSecondAttempt()
    planner = build_planner(model, assignment, runtime, context)

    proposal = await _propose_once(planner)

    assert proposal.action.kind == "EVALUATE"
    # 两次模型调用；第二次指令携带纠正提示，第一次不带。
    assert len(model.calls) == 2
    first_instructions, second_instructions = model.calls[0][0], model.calls[1][0]
    assert "CORRECTIONS REQUIRED FROM A PRIOR PROPOSAL" not in first_instructions
    assert "CORRECTIONS REQUIRED FROM A PRIOR PROPOSAL" in second_instructions
    assert "INVALID_MODEL_OUTPUT: claims.0.args.selection:missing" in second_instructions
    # 只有成功的计划才被 record（一次）；失败尝试不入账。
    assert len(planner._recorded) == 1  # type: ignore[attr-defined]
    assert planner._recorded[0][0] == "verification_plan"  # type: ignore[attr-defined]


async def test_retry_reuses_the_exact_payload_without_widening_permissions() -> None:
    assignment, runtime, context = harness()
    model = SuccessOnSecondAttempt()
    planner = build_planner(model, assignment, runtime, context)

    await _propose_once(planner)

    # 重试必须复用同一 payload 对象：不重置预算、不扩权、不改变目标集合。
    assert len(model.calls) == 2
    first_payload, second_payload = model.calls[0][1], model.calls[1][1]
    assert first_payload is second_payload
    assert first_payload["allowed_operations"] == [READ_BGP_ROUTE]
    assert first_payload["exact_targets"] == [
        {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib", "prefix": PREFIX}
    ]
    assert second_payload is first_payload


async def test_persistent_failure_aborts_after_bounded_corrections() -> None:
    class AlwaysFails:
        def __init__(self) -> None:
            self.calls = 0
            self.records = []

        async def propose(self, role, instructions, payload, schema):
            self.calls += 1
            raise ModelCallFailed(f"INVALID_MODEL_OUTPUT: attempt {self.calls}:boom")

    assignment, runtime, context = harness()
    model = AlwaysFails()
    planner = build_planner(model, assignment, runtime, context)

    with pytest.raises(ModelCallFailed, match="INVALID_MODEL_OUTPUT"):
        await _propose_once(planner)

    # 默认“首次 + 1 次纠正”= 恰 2 次调用；不再无界。
    assert model.calls == 2
    assert not planner._recorded  # type: ignore[attr-defined]


async def test_disabled_retries_fail_immmediately() -> None:
    class FailOnce:
        def __init__(self) -> None:
            self.calls = 0

        async def propose(self, role, instructions, payload, schema):
            self.calls += 1
            raise ModelCallFailed("INCOMPLETE_MODEL_RESPONSE")

    assignment, runtime, context = harness()
    model = FailOnce()
    planner = build_planner(model, assignment, runtime, context, structured_retries=0)

    with pytest.raises(ModelCallFailed, match="INCOMPLETE_MODEL_RESPONSE"):
        await _propose_once(planner)
    assert model.calls == 1


async def test_terminal_failure_is_not_retried() -> None:
    class Terminal:
        def __init__(self) -> None:
            self.calls = 0

        async def propose(self, role, instructions, payload, schema):
            self.calls += 1
            raise ModelCallFailed("LLM_CASE_DEADLINE")

    assignment, runtime, context = harness()
    model = Terminal()
    planner = build_planner(model, assignment, runtime, context)

    with pytest.raises(ModelCallFailed, match="LLM_CASE_DEADLINE"):
        await _propose_once(planner)
    # 终局性失败：即使配置了纠正，也不重试。
    assert model.calls == 1


async def test_raw_pydantic_validation_error_is_retried() -> None:
    """后端未把 Schema 失败转成 ModelCallFailed 时，原生 ValidationError 也要有界重试。"""

    class RawValidation:
        def __init__(self) -> None:
            self.calls = 0

        async def propose(self, role: str, instructions: str, payload: object, schema):
            self.calls += 1
            if self.calls == 1:
                # 模拟一次野生的 pydantic ValidationError（缺 schema 必需字段）。
                raise ValidationError.from_exception_data(
                    "VerificationTurnProposal",
                    [{"type": "missing", "loc": ("action",), "input": {}}],
                )
            return schema.model_validate(proposal_dict())

    assignment, runtime, context = harness()
    model = RawValidation()
    planner = build_planner(model, assignment, runtime, context)

    proposal = await _propose_once(planner)
    assert proposal.action.kind == "EVALUATE"
    assert model.calls == 2


async def test_identical_failure_event_is_not_deduplicated_forever() -> None:
    """同一失败事件不重复纠正：即使配置了多次纠正，遇到同一错误码就停。"""

    assignment, runtime, context = harness()

    class StableFailure:
        def __init__(self) -> None:
            self.calls = 0

        async def propose(self, role, instructions, payload, schema):
            self.calls += 1
            raise ModelCallFailed("INVALID_MODEL_OUTPUT: claims.0.role:value")

    model = StableFailure()
    planner = build_planner(model, assignment, runtime, context, structured_retries=3)

    with pytest.raises(ModelCallFailed, match="INVALID_MODEL_OUTPUT"):
        await _propose_once(planner)

    # 去重：同一失败事件只纠正一次；第 2 次调用抛出，不进入第 3/4 次。
    assert model.calls == 2


def test_negative_retries_are_rejected() -> None:
    assignment, runtime, context = harness()
    with pytest.raises(ValueError, match="structured_retries"):
        build_planner(Mock(), assignment, runtime, context, structured_retries=-1)
