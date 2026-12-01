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

import pytest
from pydantic import ValidationError

from anthill.case.orchestration.diagnosis import _cli_admission_issue, _review_turn
from anthill.contracts.case import DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpochMatch,
    FindingSummary,
    PackContextNeeds,
    PackNetworkContext,
    PackScope,
    PackTaskConstraints,
)
from anthill.contracts.enums import ObjectType, PredicateName, TruthValue
from anthill.contracts.errors import CliCommandDenied
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.scopes import ScopeReadiness
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    DiagnosisTurn,
    Hypothesis,
    HypothesisAdmissionIssue,
)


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
        network_context=PackNetworkContext(revision=0, relevant_relations=()),
        context_needs=PackContextNeeds(revision=0),
        evidence_summary=(),
        finding_summary=finding_summaries,
        available_capabilities=(),
        budget_stage="VERIFICATION",
        remaining_budget={},
    )


def _turn(*, hypotheses: tuple[Hypothesis, ...]) -> DiagnosisTurn:
    return DiagnosisTurn(
        hypotheses=hypotheses,
        critical_unknowns=(),
        action=AbstainAction(reason="unit-test abstain placeholder"),
    )


def _hypothesis(
    ref: str, *, fault_targets=(), finding_refs=(), assessment="PROPOSED"
) -> Hypothesis:
    return Hypothesis(
        ref=ref,
        mechanism=f"{ref} mechanism",
        rationale=f"{ref} rationale",
        assessment=assessment,
        supports=({"meaning": "Evidence from the comparison device", "basis_ids": finding_refs},)
        if finding_refs else (),
        fault_targets=fault_targets,
    )


def test_proposed_hypothesis_naming_excluded_fault_target_is_rejected_structured() -> None:
    task = _task()
    verdict = _review_turn(
        _turn(hypotheses=(_hypothesis("H1", fault_targets=("ISP",)),)),
        context=_pack(),
        task=task,
        known_hypotheses=set(),
        revision=0,
        required_stop=None,
    )
    assert verdict is not None
    assert verdict.reason == "EXCLUDED_FAULT_TARGET"
    assert verdict.rejected_hypothesis_refs == ("H1",)
    assert verdict.rejected_fault_targets == ("ISP",)
    assert verdict.constraints == ("ISP",)

    # 反馈是结构化且可直接交给模型下一轮修复的 JSON。
    assert isinstance(verdict.feedback, dict)
    issue = HypothesisAdmissionIssue.model_validate(verdict.feedback)
    assert issue.code == "EXCLUDED_FAULT_TARGET"
    assert issue.rejected_hypothesis_refs == ("H1",)
    assert issue.rejected_fault_targets == ("ISP",)
    assert issue.constraints == ("ISP",)
    assert issue.retryable is True
    assert "evidence" in issue.reason and "fault target" in issue.reason


def test_revision_retained_hypothesis_cannot_bypass_excluded_fault_target() -> None:
    # RETAINED 是对已受理假设的修订：ref 必须在已知集合里，且该路径也过闸。
    task = _task()
    verdict = _review_turn(
        _turn(hypotheses=(_hypothesis("H1", fault_targets=("ISP",), assessment="RETAINED"),)),
        context=_pack(),
        task=task,
        known_hypotheses={"H1"},
        revision=1,
        required_stop=None,
    )
    assert verdict is not None
    assert verdict.reason == "EXCLUDED_FAULT_TARGET"
    assert verdict.rejected_hypothesis_refs == ("H1",)
    assert verdict.rejected_fault_targets == ("ISP",)


def test_excluded_device_evidence_source_is_not_rejected() -> None:
    # 假设引用“被排除设备 ISP 上”的 Finding 作为证据来源，但 fault_targets 不指向它：
    # 这是合法背景，不构成归因。只有 fault_targets 才受 E 约束。
    task = _task()
    verdict = _review_turn(
        _turn(
            hypotheses=(
                _hypothesis(
                    "H1",
                    fault_targets=(),
                    finding_refs=("finding:isp",),
                ),
            )
        ),
        context=_pack(finding_summaries=(_finding_summary("finding:isp", "ISP"),)),
        task=task,
        known_hypotheses=set(),
        revision=0,
        required_stop=None,
    )
    assert verdict is None


def test_denied_read_device_is_not_an_attribution_rejection() -> None:
    # 读 ≠ 归因：被剥夺读取权的设备（D_read）不等于排除归因（E）。
    # 本闸门只校验 E；D_read 由读取授权层负责，不在假设准入处误拒。
    task = _task(excluded=frozenset({"CORE1"}), denied_read=frozenset({"CORE2"}))
    verdict = _review_turn(
        _turn(hypotheses=(_hypothesis("H1", fault_targets=("CORE2",)),)),
        context=_pack(),
        task=task,
        known_hypotheses=set(),
        revision=0,
        required_stop=None,
    )
    assert verdict is None


def test_mixed_targets_reject_only_the_excluded_device() -> None:
    task = _task()
    verdict = _review_turn(
        _turn(hypotheses=(_hypothesis("H1", fault_targets=("CE", "ISP")),)),
        context=_pack(),
        task=task,
        known_hypotheses=set(),
        revision=0,
        required_stop=None,
    )
    assert verdict is not None
    assert verdict.rejected_fault_targets == ("ISP",)
    assert verdict.constraints == ("ISP",)


def test_hypothesis_fault_targets_are_structured_and_unique() -> None:
    with pytest.raises(ValidationError, match="fault_targets must be unique"):
        _hypothesis("H1", fault_targets=("ISP", "ISP"))
    # 空 fault_targets 合法：不是每一条假设都必须点名归因设备。
    assert _hypothesis("H2").fault_targets == ()


def test_hypothesis_accepts_ten_fault_targets() -> None:
    targets = tuple(f"DEVICE_{index}" for index in range(10))
    assert _hypothesis("H1", fault_targets=targets).fault_targets == targets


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


def test_issue_does_not_lose_rejected_objects_across_serialization() -> None:
    issue = HypothesisAdmissionIssue(
        code="EXCLUDED_FAULT_TARGET",
        rejected_hypothesis_refs=("H1",),
        rejected_fault_targets=("ISP",),
        constraints=("ISP",),
        reason="EXCLUDED_FAULT_TARGET: repair and re-propose.",
    )
    restored = HypothesisAdmissionIssue.model_validate_json(issue.model_dump_json())
    assert restored == issue
    assert restored.rejected_fault_targets == ("ISP",)
