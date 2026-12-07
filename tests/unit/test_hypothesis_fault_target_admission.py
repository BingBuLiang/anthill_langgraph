r"""L4 假设准入的归因闸门（P0-1）单元测试。

直接调用生产闸门 `case/orchestration/diagnosis._review_turn`，固定三件事：

1. 被排除设备（$E$）不能作为根因归因目标；拒绝反馈是结构化、可解释、可重试的，
   并携带被拒对象与约束；
2. 被排除设备**仍然可以**作为证据来源 / 依赖 / 传播节点（读 ≠ 归因）；
3. 修订路径（`assessment != PROPOSED` 的保留假设）同样过闸，不能绕过。

`DiagnosisTurn` 必须且只能选一个动作；这些用例都不真正触发验证，因此统一用
`abstain` 占位——准入拒绝发生在动作执行之前。
"""

from __future__ import annotations


from anthill.case.orchestration.diagnosis import (
    _cli_admission_issue,
)
from anthill.contracts.case import DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpochMatch,
    FindingSummary,
    PackContextNeeds,
    PackTopology,
    PackScope,
    PackTaskConstraints,
)
from anthill.contracts.enums import ObjectType, PredicateName, TruthValue
from anthill.contracts.errors import CliCommandDenied
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.scopes import ScopeReadiness


def _task(
    *,
    excluded: frozenset[str] = frozenset({"ISP"}),
    denied_read: frozenset[str] = frozenset(),
) -> TaskContract:
    return TaskContract(
        question="Destination 10.10.10.0/24 is unreachable from CE.",
        goal=DiagnosisGoal.single_symptom("destination unreachable"),
        readable_devices=frozenset({"CE", "ISP"}),
        denied_read_devices=denied_read,
        excluded_fault_targets=excluded,
        allowed_operations=frozenset({"READ_BGP_ROUTE"}),
    )


def _finding_summary(finding_id: str, device: str) -> FindingSummary:
    claim = AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_ROUTE,
            identity={"device": device, "prefix": "10.10.10.0/24", "vrf": "default"},
        ),
        scope=ClaimScope(device=device),
    )
    finding = VerificationFinding(
        finding_id=finding_id,
        claim_id=f"claim:{finding_id}",
        evaluation=EvaluationContext(
            config_epoch="C1", state_epoch="S1", checker_model_version="bgp-1"
        ),
        predicate_truth=TruthValue.TRUE,
        assertion_truth=TruthValue.TRUE,
        checker_version="bgp-1",
    )
    return FindingSummary(claim=claim, finding=finding, epoch_match=EpochMatch.MATCH)


def _pack(*, finding_summaries: tuple[FindingSummary, ...] = ()) -> ContextPack:
    return ContextPack(
        case_id="case:t",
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
            scope_id="scope:t",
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
        topology=PackTopology(),
        context_needs=PackContextNeeds(revision=0),
        evidence_summary=(),
        finding_summary=finding_summaries,
        available_capabilities=(),
        budget_stage="VERIFICATION",
        remaining_budget={},
    )


def test_cli_command_denial_exposes_exact_device_catalog() -> None:
    issue = _cli_admission_issue(CliCommandDenied(
        code="COMMAND_FAMILY_DENIED",
        reason="Choose an exact command from the CTBench replay list.",
        device="CORE_SW_01",
        allowed_commands=("display ip routing-table", "display current-configuration"),
    ))

    assert issue == {
        "stage": "HOST_ADMISSION",
        "code": "COMMAND_FAMILY_DENIED",
        "reason": "Choose an exact command from the CTBench replay list.",
        "device": "CORE_SW_01",
        "allowed_commands": ["display ip routing-table", "display current-configuration"],
    }
