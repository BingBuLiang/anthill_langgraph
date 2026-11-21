r"""L1 任务初始化：InterpretTask -> ResolvePolicy -> TaskContract -> InitializeScope。

这些测试固定三件事：

1. $g$ 不等于 Question：输出格式、用户限制、报告上下文各自落到 $\omega,\pi,\eta$；
2. $\pi$ 只能被用户限制收窄，不能被 Question 扩大；
3. $\rho_0$ 由 $g+\eta+\pi$ 初始化，而不是从 Claim Plan 反推。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from anthill.case.interpretation import interpret_task
from anthill.case.policies.fault_targets import (
    ensure_decision_fault_target,
    ensure_hypothesis_fault_targets,
)
from anthill.case.policies.resolution import (
    HostPolicy,
    default_lab_host_policy,
    resolve_policy,
)
from anthill.case.scoping import grant_exact_targets, initialize_scope, revise_scope
from anthill.contracts.case import DiagnosisGoal, TaskContract
from anthill.contracts.errors import (
    ContractViolation,
    PermissionDenied,
    TaskInterpretationError,
)
from anthill.contracts.scopes import InvestigationTarget, ScopeExpansionRequest

_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
_BGP_NODES = frozenset({"CLIENT", "CE", "ISP", "ORIGIN", "SERVER"})
_OPERATIONS = frozenset({"READ_BGP_ROUTE", "READ_BGP_PEER_STATUS"})


def question(name: str) -> str:
    payload = json.loads((_EXAMPLES / f"{name}.json").read_text(encoding="utf-8"))
    return payload["task"]["question"]


def build_task(
    name: str,
    *,
    readable: set[str],
    deployed: set[str] | None = None,
    host_policy: HostPolicy | None = None,
    operations: frozenset[str] = _OPERATIONS,
    text: str | None = None,
) -> TaskContract:
    r"""按真实顺序构造契约：解释 -> 核定 -> 冻结。"""
    interpretation = interpret_task(text or question(name))
    deployed_devices = deployed or readable
    policy = resolve_policy(
        deployed_devices=deployed_devices,
        host_policy=host_policy
        or default_lab_host_policy(
            deployed_devices=deployed_devices, registered_operations=operations
        ),
        user_constraints=interpretation.requested_constraints,
        cli_requested_devices=readable,
        registered_operations=operations,
    )
    return TaskContract(
        question=interpretation.question,
        goal=interpretation.goal,
        readable_devices=policy.readable_devices,
        denied_read_devices=policy.denied_read_devices,
        excluded_fault_targets=policy.excluded_fault_targets,
        allowed_operations=policy.allowed_operations,
        denied_operations=policy.denied_operations,
        output_spec=interpretation.output_spec,
        reported_context=interpretation.reported_context,
    )


# --------------------------------------------------------------- interpretation


def test_bgp_question_yields_one_symptom_and_a_structured_output_spec() -> None:
    interpretation = interpret_task(question("ebgp_evidence_p0_f1"))

    assert len(interpretation.goal.symptoms) == 1
    symptom = interpretation.goal.symptoms[0]
    assert "unreachable" in symptom.description
    assert "10.10.10.10" in symptom.object_hints
    assert "client" in symptom.object_hints
    # 输出格式不进入 g，而是进入 omega。
    assert "fault-node" not in symptom.description

    spec = interpretation.output_spec
    assert spec is not None
    assert spec.fields == ("fault-node", "destination-IP", "fault-reason")
    assert spec.delimiter == ";"
    assert spec.one_fault_per_line is True
    assert spec.allowed_fault_reasons == (
        "route-advertisement",
        "export-policy",
        "import-policy",
        "route-selection-or-installation",
        "forwarding",
    )
    assert "ENGLISH_ONLY" in spec.formatting_constraints

    kinds = [item.kind.value for item in interpretation.reported_context]
    assert kinds.count("TOPOLOGY_HINT") == 2
    # 用户没有提出限制：pi_u 为空，不代表系统没有权限。
    assert interpretation.requested_constraints.excluded_fault_targets == frozenset()


def test_vrrp_question_separates_exclusion_from_output_variants() -> None:
    interpretation = interpret_task(question("vrrp_dual_master"))

    symptom = interpretation.goal.symptoms[0]
    assert "dual-master" in symptom.description
    assert {"Core_SW_01", "Core_SW_02", "Vlanif120"} <= set(symptom.object_hints)

    constraints = interpretation.requested_constraints
    assert constraints.excluded_fault_targets == frozenset({"Core_SW_02"})
    # “不要在 Core_SW_02 上找故障”不等于“禁止读取 Core_SW_02”。
    assert constraints.denied_read_devices == frozenset()

    spec = interpretation.output_spec
    assert spec is not None
    assert spec.fields == ("fault-node", "destination-IP", "fault-reason")
    assert spec.alternate_field_sets == (("fault-node", "fault-port", "fault-reason"),)
    # 用户没有列出原因闭集，不得编造类别。
    assert spec.allowed_fault_reasons == ()
    assert any("closed set" in note for note in interpretation.notes)

    kinds = [item.kind.value for item in interpretation.reported_context]
    assert kinds == ["INTENT_ASSUMPTION"]


def test_question_without_a_symptom_is_not_a_diagnosis_task() -> None:
    with pytest.raises(TaskInterpretationError) as excinfo:
        interpret_task("Output format: fault-node;fault-reason. Use English characters.")

    assert excinfo.value.code == "TASK_INTERPRETATION_INCOMPLETE"
    assert "no identifiable fault symptom" in str(excinfo.value)


# ---------------------------------------------------------------------- policy


def test_policy_narrows_with_cli_and_user_limits_only() -> None:
    interpretation = interpret_task(question("vrrp_dual_master"))

    policy = resolve_policy(
        deployed_devices={"CORE_SW_01", "CORE_SW_02", "AGG_SW_01"},
        host_policy=default_lab_host_policy(
            deployed_devices={"CORE_SW_01", "CORE_SW_02", "AGG_SW_01"},
            registered_operations=_OPERATIONS,
        ),
        user_constraints=interpretation.requested_constraints,
        cli_requested_devices={"core_sw_01"},
        registered_operations=_OPERATIONS,
    )

    assert policy.readable_devices == frozenset({"CORE_SW_01"})
    assert policy.excluded_fault_targets == frozenset({"CORE_SW_02"})
    assert policy.denied_read_devices == frozenset()


def test_policy_refuses_devices_outside_the_deployed_lab() -> None:
    interpretation = interpret_task("Destination is unreachable.")
    with pytest.raises(PermissionDenied, match="not deployed in this lab"):
        resolve_policy(
            deployed_devices={"CE"},
            host_policy=default_lab_host_policy(
                deployed_devices={"CE"}, registered_operations=_OPERATIONS
            ),
            user_constraints=interpretation.requested_constraints,
            cli_requested_devices={"RR1"},
            registered_operations=_OPERATIONS,
        )


def test_policy_refuses_a_question_that_restricts_to_unknown_devices() -> None:
    interpretation = interpret_task("Destination unreachable; only investigate RR9.")
    with pytest.raises(PermissionDenied, match="outside this lab"):
        resolve_policy(
            deployed_devices={"CE"},
            host_policy=default_lab_host_policy(
                deployed_devices={"CE"}, registered_operations=_OPERATIONS
            ),
            user_constraints=interpretation.requested_constraints,
            registered_operations=_OPERATIONS,
        )


def test_policy_refuses_when_no_operation_is_available() -> None:
    interpretation = interpret_task("Destination is unreachable.")
    with pytest.raises(PermissionDenied, match="no authorized read operation"):
        resolve_policy(
            deployed_devices={"CE"},
            host_policy=HostPolicy(
                readable_devices=frozenset({"CE"}),
                allowed_operations=frozenset({"READ_RUNNING_CONFIG"}),
            ),
            user_constraints=interpretation.requested_constraints,
            registered_operations=_OPERATIONS,
        )


def test_task_contract_rejects_conflicting_policy() -> None:
    goal = DiagnosisGoal.single_symptom("destination unreachable")
    with pytest.raises(ValidationError, match="overlaps denied_read_devices"):
        TaskContract(
            question="q",
            goal=goal,
            readable_devices=frozenset({"CE"}),
            denied_read_devices=frozenset({"CE"}),
        )
    with pytest.raises(ValidationError, match="overlaps denied_operations"):
        TaskContract(
            question="q",
            goal=goal,
            readable_devices=frozenset({"CE"}),
            allowed_operations=frozenset({"READ_BGP_ROUTE"}),
            denied_operations=frozenset({"READ_BGP_ROUTE"}),
        )


# ---------------------------------------------------------------------- scoping


def test_initial_scope_is_symptom_driven_not_plan_driven() -> None:
    task = build_task("ebgp_evidence_p0_f1", readable={"CE", "ISP"}, deployed=set(_BGP_NODES))

    scope = initialize_scope(task=task, case_id="case:bgp", known_topology=_BGP_NODES)

    # 症状指向 client，报告上下文给出 CE/ISP/ORIGIN 的连接顺序；
    # 足迹因此是“症状 + 上下文”在可读集合内的交集，而不是全部可读设备。
    assert scope.observation_targets == frozenset({"CE", "ISP"})
    assert scope.fault_search_targets == frozenset({"CE", "ISP"})
    # 用户提到但未获读取授权的设备留在 frontier，而不是被静默丢弃。
    assert {"CLIENT", "ORIGIN", "SERVER"} <= scope.frontier_targets
    assert "bgp" in scope.protocol_domains
    # 设备级足迹：初始化阶段不枚举精确目标。
    assert scope.targets == ()
    assert scope.revision == 0
    assert scope.task_contract_revision == task.revision
    assert "symptom-driven" in scope.rationale


def test_initial_scope_degrades_when_no_seed_is_readable() -> None:
    # 症状只提到一个地址，没有任何线索能绑定到已知设备。
    task = build_task(
        "ebgp_evidence_p0_f1",
        readable={"CE"},
        deployed=set(_BGP_NODES),
        text="Destination 10.9.9.9 is unreachable.",
    )

    scope = initialize_scope(task=task, case_id="case:bgp", known_topology=_BGP_NODES)

    assert scope.observation_targets == frozenset({"CE"})
    assert "degrades" in scope.rationale


def test_excluded_fault_target_keeps_read_access_but_loses_attribution() -> None:
    nodes = {"CORE_SW_01", "CORE_SW_02"}
    task = build_task("vrrp_dual_master", readable={"CORE_SW_01", "CORE_SW_02"}, deployed=nodes)

    assert task.can_read("CORE_SW_02") is True
    assert task.allows_fault_target("CORE_SW_02") is False

    scope = initialize_scope(task=task, case_id="case:vrrp", known_topology=nodes)
    assert scope.observation_targets == frozenset(nodes)
    assert scope.fault_search_targets == frozenset({"CORE_SW_01"})
    assert {"vrrp", "vlan"} <= set(scope.protocol_domains)

    with pytest.raises(PermissionDenied, match="EXCLUDED_FAULT_TARGET"):
        ensure_hypothesis_fault_targets(
            task, {"CORE_SW_01", "CORE_SW_02"}, hypothesis_id="h-vlan"
        )
    with pytest.raises(PermissionDenied, match="EXCLUDED_FAULT_TARGET"):
        ensure_decision_fault_target(task, "CORE_SW_02")
    # 允许把没被排除的设备作为归因目标。
    ensure_hypothesis_fault_targets(task, {"CORE_SW_01"}, hypothesis_id="h-vlan")


def test_grant_exact_targets_can_only_narrow_the_footprint() -> None:
    task = build_task("ebgp_evidence_p0_f1", readable={"CE", "ISP"}, deployed=set(_BGP_NODES))
    scope = initialize_scope(task=task, case_id="case:bgp", known_topology=_BGP_NODES)
    target = InvestigationTarget(
        device="CE", vrf="default", afi_safi="ipv4", table="loc_rib", prefix="10.10.10.0/24"
    )

    granted = grant_exact_targets(
        scope, (target,), scope_id="scope:case:bgp:0:grant", rationale="development plan"
    )

    assert granted.targets == (target,)
    assert granted.observation_targets == frozenset({"CE"})
    assert granted.admits(target) is True

    with pytest.raises(PermissionDenied, match="OUTSIDE_AUTHORIZED_SCOPE"):
        grant_exact_targets(
            scope,
            (InvestigationTarget(device="ORIGIN"),),
            scope_id="scope:case:bgp:0:grant2",
            rationale="out of footprint",
        )


def test_revise_scope_requires_authorization_and_a_reason() -> None:
    task = build_task("ebgp_evidence_p0_f1", readable={"CE", "ISP"}, deployed=set(_BGP_NODES))
    scope = initialize_scope(task=task, case_id="case:bgp", known_topology=_BGP_NODES)

    unauthorized = ScopeExpansionRequest(
        request_id="req-1",
        goal_id="goal-1",
        case_id=scope.case_id,
        current_scope_ref=scope.scope_id,
        proposed_targets=(InvestigationTarget(device="ORIGIN"),),
        rationale="VRRP dependency suspected",
    )
    with pytest.raises(PermissionDenied, match="OUTSIDE_AUTHORIZED_SCOPE"):
        revise_scope(scope, unauthorized, task=task)

    no_reason = ScopeExpansionRequest(
        request_id="req-2",
        goal_id="goal-1",
        case_id=scope.case_id,
        current_scope_ref=scope.scope_id,
        proposed_targets=(InvestigationTarget(device="ISP"),),
        rationale=" ",
    )
    with pytest.raises(ContractViolation, match="UNJUSTIFIED_SCOPE_EXPANSION"):
        revise_scope(scope, no_reason, task=task)

    allowed = ScopeExpansionRequest(
        request_id="req-3",
        goal_id="goal-1",
        case_id=scope.case_id,
        current_scope_ref=scope.scope_id,
        proposed_targets=(InvestigationTarget(device="ISP"),),
        rationale="the CE route depends on the ISP advertisement",
    )
    revised = revise_scope(scope, allowed, task=task)

    assert revised.revision == scope.revision + 1
    assert revised.observation_targets == frozenset({"CE", "ISP"})
    assert revised.scope_id == scope.scope_id
    # 扩域只扩大足迹，不凭空枚举精确目标。
    assert revised.targets == ()
    assert "ISP" not in revised.frontier_targets
