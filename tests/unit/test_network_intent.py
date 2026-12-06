r"""网络意图模型 $\widehat I_t$（P0-2）单元测试。

固定三条硬规则与一个边界：

1. `TaskContract` 冻结不变：意图只是 $K^{\mathrm{core}}$ 的**只读投影**，从不写回；
2. 用户报告**不会自动升级**成 `EXPLICIT`：只有 `HOST_DECLARED` 来源能声明
   `EXPLICIT`，`derive_network_intents` 产出的永远是 `INFERRED / USER_REPORT`；
3. Agent 可以提议 `INFERRED`，但不能通过 `promote_intent` 升级为 `EXPLICIT`
   （双重拒绝：提议函数只生成 `INFERRED`，升级函数对非可信来源抛 `ContractViolation`）；
4. `UNKNOWN` 是合法状态；六个核心概念（Goal / Policy / ReportedContext /
   Intent / Observation/Evidence / Claim/Hypothesis）互不混同。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from anthill.case.intent import (
    derive_network_intents,
    promote_intent,
    propose_inferred_intent,
)
from anthill.contracts.case import (
    DiagnosisGoal,
    ReportedContextItem,
    ReportedContextKind,
    TaskContract,
)
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    PackContextNeeds,
    PackNetworkContext,
    PackScope,
    PackTaskConstraints,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.intent import (
    IntentCategory,
    IntentLevel,
    IntentOrigin,
    NetworkIntent,
)
from anthill.contracts.scopes import ScopeReadiness


def _task(
    *,
    reported_context: tuple[ReportedContextItem, ...] = (),
) -> TaskContract:
    return TaskContract(
        question="Destination 10.10.10.0/24 is unreachable from CE.",
        goal=DiagnosisGoal.single_symptom("destination unreachable"),
        readable_devices=frozenset({"CE", "CORE1"}),
        excluded_fault_targets=frozenset(),
        allowed_operations=frozenset({"READ_BGP_ROUTE"}),
        reported_context=reported_context,
    )


def _assumption(statement: str, *, index: int = 0) -> ReportedContextItem:
    return ReportedContextItem(
        kind=ReportedContextKind.INTENT_ASSUMPTION,
        statement=statement,
        source_text=f"question fragment {index}",
    )


def test_derive_projects_user_intent_assumption_as_inferred_not_explicit() -> None:
    task = _task(
        reported_context=(
            _assumption("Huawei firewall in this question is not planned to deploy NAT."),
        )
    )
    intents = derive_network_intents(task)
    assert len(intents) == 1
    intent = intents[0]
    assert intent.level is IntentLevel.INFERRED
    assert intent.origin is IntentOrigin.USER_REPORT
    assert intent.intent_id == "intent:0"
    assert intent.basis_refs == ("reported-context[0]",)
    assert intent.version == "task:0"
    assert "NAT" in intent.statement
    # 用户报告绝不带权威性：report 的投影永远不能是 EXPLICIT。
    assert intent.level is not IntentLevel.EXPLICIT


def test_derive_skips_non_intent_items_and_keeps_task_frozen() -> None:
    root_cause = ReportedContextItem(
        kind=ReportedContextKind.ROOT_CAUSE_HINT,
        statement="CE session flaps because of a missed customer",
        source_text="root cause hint text",
    )
    task = _task(reported_context=(root_cause, _assumption("no NAT planned."), root_cause))
    frozen_before = task.model_dump(mode="json")
    intents = derive_network_intents(task)
    assert [item.intent_id for item in intents] == ["intent:1"]
    assert task.model_dump(mode="json") == frozen_before


def test_derive_without_intent_assumptions_returns_empty() -> None:
    assert derive_network_intents(_task()) == ()


def test_user_report_cannot_be_marked_explicit_at_contract_level() -> None:
    # 即便跳过派生函数直接构造，校验器也强制：非 HOST_DECLARED 来源不能 EXPLICIT。
    with pytest.raises(ValidationError, match="EXPLICIT intent requires a trustable source"):
        NetworkIntent(
            intent_id="intent:0",
            level=IntentLevel.EXPLICIT,
            statement="NAT must not be deployed",
            origin=IntentOrigin.USER_REPORT,
        )


def test_host_declared_can_be_explicit() -> None:
    intent = NetworkIntent(
        intent_id="intent:x",
        level=IntentLevel.EXPLICIT,
        statement="VRRP virtual IP 10.10.10.254 binds to Vlanif120",
        origin=IntentOrigin.HOST_DECLARED,
        category=IntentCategory.REDUNDANCY,
        version="v1",
    )
    assert intent.level is IntentLevel.EXPLICIT
    assert intent.valid is True


def test_agent_proposal_is_inferred_and_cannot_upgrade_to_explicit() -> None:
    proposed = propose_inferred_intent(
        intent_id="intent:agent-1",
        statement="BGP session should be Established",
        category=IntentCategory.POLICY,
        basis_refs=("reported-context[2]",),
    )
    assert proposed.level is IntentLevel.INFERRED
    assert proposed.origin is IntentOrigin.AGENT_INFERENCE
    # 升级成 EXPLICIT 被显式拒绝（Agent 无权威性）。
    with pytest.raises(ContractViolation, match="INTENT_UPGRADE_DENIED"):
        promote_intent(proposed, level=IntentLevel.EXPLICIT)


def test_promote_unknown_is_legal_and_keeps_identity() -> None:
    proposed = propose_inferred_intent(intent_id="intent:u", statement="peering should work")
    moved = promote_intent(proposed, level=IntentLevel.UNKNOWN)
    assert moved.level is IntentLevel.UNKNOWN
    assert moved.intent_id == "intent:u"
    assert moved.origin is IntentOrigin.AGENT_INFERENCE


def test_unknown_intent_is_a_legal_explicit_state() -> None:
    intent = NetworkIntent(
        intent_id="intent:unknown",
        level=IntentLevel.UNKNOWN,
        statement="whether NAT is intended under VRRP is unresolved",
        origin=IntentOrigin.UNKNOWN,
    )
    assert intent.level is IntentLevel.UNKNOWN
    # UNKNOWN 也必须说明“什么不确定”，不允许空陈述。
    with pytest.raises(ValidationError):
        NetworkIntent(
            intent_id="intent:u2",
            level=IntentLevel.UNKNOWN,
            statement="   ",
        )


def test_basis_refs_unique_and_identity_stable() -> None:
    with pytest.raises(ValidationError, match="basis_refs must be unique"):
        NetworkIntent(
            intent_id="intent:x",
            level=IntentLevel.INFERRED,
            statement="s",
            origin=IntentOrigin.USER_REPORT,
            basis_refs=("a", "a"),
        )


def test_context_pack_carries_intents_and_round_trips() -> None:
    packed = ContextPack(
        case_id="case:i",
        diagnosis_goal=DiagnosisGoal.single_symptom("destination unreachable"),
        task_constraints=PackTaskConstraints(
            revision=0,
            readable_devices=(),
            denied_read_devices=(),
            excluded_fault_targets=(),
            allowed_operations=(),
            denied_operations=(),
        ),
        investigation_scope=PackScope(
            scope_id="scope:i",
            revision=0,
            readiness=ScopeReadiness.READY,
            readiness_detail="",
            observation_targets=(),
            fault_search_targets=(),
            frontier_targets=(),
            protocol_domains=(),
            candidate_domains=(),
        ),
        target_epochs=ContextEpochs(config_epoch="C1", state_epoch="S1"),
        network_context=PackNetworkContext(revision=0, relevant_relations=()),
        context_needs=PackContextNeeds(revision=0),
        network_intents=derive_network_intents(
            _task(reported_context=(_assumption("no NAT."),))
        ),
        evidence_summary=(),
        finding_summary=(),
        available_capabilities=(),
        budget_stage="INITIALIZATION",
        remaining_budget={},
    )
    restored = ContextPack.model_validate_json(packed.model_dump_json())
    assert restored == packed
    assert restored.network_intents[0].level is IntentLevel.INFERRED
    assert restored.network_intents[0].statement == "no NAT."
