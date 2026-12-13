r"""L1 任务初始化：InterpretTask -> ResolvePolicy -> TaskContract -> InitializeScope。

这些测试固定四件事：

1. $g$ 不等于 Question：输出格式、用户限制、报告上下文各自落到 $\omega,\pi,\eta$；
2. $\pi$ 只能被用户限制收窄，不能被 Question 扩大；
3. $\rho_0$ 由 $g+\eta+\pi$ 初始化，而不是从 Claim Plan 反推；
4. 绑定不上可读设备时，$\rho_0$ 保持空足迹（`DISCOVERY_REQUIRED`），
   而不是退化成“全部可读设备”；空足迹也不能成为读取授权。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from anthill.entrypoints.interpretation import (
    draft_interpretation,
    infer_protocol_domains,
    object_hints,
)
from anthill.reasoning.fault_targets import (
    ensure_decision_fault_target,
    ensure_hypothesis_fault_targets,
)
from anthill.host.policy import (
    HostPolicy,
    default_lab_host_policy,
    resolve_policy,
)
from anthill.host.scope import grant_exact_targets, initialize_scope, revise_scope
from anthill.case.records import DiagnosisGoal, TaskContract
from anthill.case.errors import TaskInterpretationError
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.scopes import (
    InvestigationScope,
    InvestigationTarget,
    ScopeExpansionRequest,
    ScopeReadiness,
)
from anthill.agents.scoping.gaps import InterpretationGap, detect_gaps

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
    interpretation = draft_interpretation(text or question(name)).require_goal()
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


def test_ctbench_output_examples_are_not_symptoms() -> None:
    path = _EXAMPLES.parent / "CTBench_question/q1_full_question_information.json"
    text = json.loads(path.read_text(encoding="utf-8"))["question"]["text"]
    interpretation = draft_interpretation(text).require_goal()

    assert [s.description for s in interpretation.goal.symptoms] == [
        "Core_SW_01 and Core_SW_02 corresponding Vlanif120 VRRP dual-master root cause."
    ]
    assert interpretation.question == text


def test_ctbench_q37_extracts_reported_access_failure() -> None:
    path = _EXAMPLES.parent / "CTBench_question/q37_full_question_information.json"
    text = json.loads(path.read_text(encoding="utf-8"))["question"]["text"]
    interpretation = draft_interpretation(text).require_goal()

    [symptom] = interpretation.goal.symptoms
    assert symptom.description.startswith(
        "Access from EMPLOYEE_WIFI_CLIENT02 to GoogleWebServer01(114.114.114.114) fails,"
    )
    assert symptom.symptom_type.value == "REACHABILITY_FAILURE"
    assert {"EMPLOYEE_WIFI_CLIENT02", "GoogleWebServer01", "114.114.114.114"} <= set(
        symptom.object_hints
    )
    assert interpretation.question == text


def test_output_examples_do_not_mask_following_real_symptom() -> None:
    text = (
        "Fault root causes include: (1) missing static route; (2) interface IP error.\n"
        "Route fault examples:\nR1;192.0.2.1;missing static route\n"
        "Port fault examples:\nR2;GE1/0/1;interface IP error\n"
        "Router CE is unreachable."
    )
    interpretation = draft_interpretation(text).require_goal()
    assert [s.description for s in interpretation.goal.symptoms] == [
        "Router CE is unreachable."
    ]


def test_policy_filters_exclusions_against_inventory_case_insensitively() -> None:
    interpretation = draft_interpretation(
        "Router CE is unreachable. Do not look for faults on device Core_SW_02."
    ).require_goal()
    policy = resolve_policy(
        deployed_devices={"ce", "core_sw_02"},
        host_policy=HostPolicy(
            readable_devices=frozenset({"CE", "CORE_SW_02"}),
            excluded_fault_targets=frozenset({"DEVICE", "core_sw_02"}),
            allowed_operations=_OPERATIONS,
        ),
        user_constraints=interpretation.requested_constraints,
        registered_operations=_OPERATIONS,
    )
    assert policy.excluded_fault_targets == frozenset({"CORE_SW_02"})
    assert policy.readable_devices == frozenset({"CE", "CORE_SW_02"})


def test_bgp_question_yields_one_symptom_and_a_structured_output_spec() -> None:
    interpretation = draft_interpretation(question("ebgp_evidence_p0_f1")).require_goal()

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


def test_ctbench_natural_language_field_sets_are_complete() -> None:
    interpretation = draft_interpretation(
        "Output format requirements: each line represents one fault. "
        "Route fault output format: fault node;destination IP;fault root cause.\n"
        "Port fault output format: fault node;fault port;fault root cause.\n"
        "Core_SW_01 and Core_SW_02 Vlanif120 VRRP dual-master."
    ).require_goal()
    spec = interpretation.output_spec
    assert spec is not None
    assert spec.fields == ("fault-node", "destination-IP", "fault-reason")
    assert spec.alternate_field_sets == (("fault-node", "fault-port", "fault-reason"),)
    assert spec.one_fault_per_line


def test_vrrp_question_separates_exclusion_from_output_variants() -> None:
    interpretation = draft_interpretation(question("vrrp_dual_master")).require_goal()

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


def test_object_parser_does_not_extract_prepositions_as_objects() -> None:
    # `firewall in this question` 曾被解析成对象线索 "in"：普通虚词不是设备身份。
    hints = object_hints(
        "Huawei firewall in this question is not planned to deploy NAT functionality."
    )
    assert "in" not in hints
    assert hints == ()
    # 但不能靠“首字母大写”过滤：小写设备名仍然要能被识别。
    assert "ce" in object_hints("The router ce lost its BGP session.")


def test_unrelated_nat_intent_does_not_add_a_protocol_domain() -> None:
    interpretation = draft_interpretation(question("vrrp_dual_master")).require_goal()

    domains = infer_protocol_domains(
        goal=interpretation.goal,
        reported_context=interpretation.reported_context,
    )

    # “不部署 NAT”是设计意图，不是本次症状涉及的协议。
    assert domains == frozenset({"vrrp", "vlan"})
    assert "nat" not in domains


def test_output_spec_does_not_determine_protocol() -> None:
    interpretation = draft_interpretation(question("ebgp_evidence_p0_f1")).require_goal()

    spec = interpretation.output_spec
    assert spec is not None
    assert "import-policy" in spec.allowed_fault_reasons

    # 用户给出的故障类别闭集是答案空间，不是网络事实：`import-policy` 既可能是
    # BGP 的导入策略，也可能是别的导入机制。Question 全文没提协议，因此 Π 为空。
    assert (
        infer_protocol_domains(
            goal=interpretation.goal,
            reported_context=interpretation.reported_context,
        )
        == frozenset()
    )
    # 保留闭集本身：它是输出约束，与协议域推断无关。
    assert spec.allowed_fault_reasons == (
        "route-advertisement",
        "export-policy",
        "import-policy",
        "route-selection-or-installation",
        "forwarding",
    )


def test_missing_protocol_does_not_block_a_ready_scope() -> None:
    task = build_task(
        "ebgp_evidence_p0_f1",
        readable={"CE"},
        deployed=set(_BGP_NODES),
        text="Destination 10.9.9.9 is unreachable from CE.",
    )

    scope = initialize_scope(task=task, case_id="case:bgp", known_topology=_BGP_NODES)

    # 知道要查 CE，但不知道涉及哪个协议：这是合法的可调查状态。
    assert scope.observation_targets == frozenset({"CE"})
    assert scope.protocol_domains == frozenset()
    assert scope.readiness is ScopeReadiness.READY
    assert scope.readiness_detail == ""

    # 协议未知只是上下文缺口：报告它，但不阻塞、也不让范围失去就绪状态。
    gaps = detect_gaps(
        draft_interpretation(task.question),
        known_devices=_BGP_NODES,
        readable_devices={"CE"},
    )
    assert InterpretationGap.NO_PROTOCOL_DOMAIN in gaps
    assert all(gap.blocking is False for gap in gaps)


def test_question_without_a_symptom_is_not_a_diagnosis_task() -> None:
    with pytest.raises(TaskInterpretationError) as excinfo:
        draft_interpretation("Output format: fault-node;fault-reason. Use English characters.").require_goal()

    assert excinfo.value.code == "TASK_INTERPRETATION_INCOMPLETE"
    assert "no identifiable fault symptom" in str(excinfo.value)


# ---------------------------------------------------------------------- policy


def test_policy_narrows_with_cli_and_user_limits_only() -> None:
    interpretation = draft_interpretation(question("vrrp_dual_master")).require_goal()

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
    interpretation = draft_interpretation("Destination is unreachable.").require_goal()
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
    interpretation = draft_interpretation("Destination unreachable; only investigate RR9.").require_goal()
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
    interpretation = draft_interpretation("Destination is unreachable.").require_goal()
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
    # 这份 Question 从未说 BGP（`route-advertisement` 等只是 ω 的故障类别）：
    # 协议域为空是正确结果，不能靠答案空间反推网络事实。
    assert scope.protocol_domains == frozenset()
    # 设备级足迹：初始化阶段不枚举精确目标。
    assert scope.targets == ()
    assert scope.revision == 0
    assert scope.task_contract_revision == task.revision
    assert "symptom-driven" in scope.rationale
    assert scope.readiness is ScopeReadiness.READY
    assert scope.readiness_detail == ""


def test_unknown_device_never_expands_to_all_readable_devices() -> None:
    # 症状只提到一个地址，没有任何线索能绑定到已知设备。
    task = build_task(
        "ebgp_evidence_p0_f1",
        readable={"CE"},
        deployed=set(_BGP_NODES),
        text="Destination 10.9.9.9 is unreachable.",
    )

    scope = initialize_scope(task=task, case_id="case:bgp", known_topology=_BGP_NODES)

    # 绑定失败不允许把足迹放宽成“全部可读设备”：那会把未知对象伪装成已知。
    assert scope.observation_targets == frozenset()
    assert scope.fault_search_targets == frozenset()
    assert "stays empty" in scope.rationale
    assert scope.readiness is ScopeReadiness.DISCOVERY_REQUIRED


def test_empty_scope_has_discovery_required_status() -> None:
    task = build_task(
        "ebgp_evidence_p0_f1",
        readable={"CE"},
        deployed=set(_BGP_NODES),
        text="The internal business system cannot reach an external service.",
    )

    scope = initialize_scope(task=task, case_id="case:bgp", known_topology=_BGP_NODES)

    assert scope.observation_targets == frozenset()
    assert scope.readiness is ScopeReadiness.DISCOVERY_REQUIRED
    # 非就绪状态必须说明下一步缺什么，否则只是给空范围换个名字。
    assert "discovery" in scope.readiness_detail
    assert scope.revision == 0


def test_empty_scope_cannot_admit_device_read() -> None:
    task = build_task("ebgp_evidence_p0_f1", readable={"CE", "ISP"}, deployed=set(_BGP_NODES))
    scope = initialize_scope(task=task, case_id="case:bgp", known_topology=_BGP_NODES)
    assert scope.ready is True

    empty = initialize_scope(
        task=build_task(
            "ebgp_evidence_p0_f1",
            readable={"CE", "ISP"},
            deployed=set(_BGP_NODES),
            text="Destination 10.9.9.9 is unreachable.",
        ),
        case_id="case:bgp",
        known_topology=_BGP_NODES,
    )

    target = InvestigationTarget(device="CE", vrf="default", prefix="10.9.9.0/24")
    assert empty.observes("CE") is False
    assert empty.admits(target) is False
    # 空范围不是许可证：签发精确目标必须先扩域，而不是顺手放行。
    with pytest.raises(ContractViolation, match="SCOPE_NOT_READY"):
        grant_exact_targets(
            empty, (target,), scope_id="scope:case:bgp:0:grant", rationale="guessing"
        )


def test_non_ready_scope_cannot_grant_even_with_a_footprint() -> None:
    # 对象已知、但没有合法的下一步：足迹非空，状态仍是 BLOCKED。
    blocked = InvestigationScope(
        scope_id="scope",
        case_id="case",
        revision=0,
        observation_targets=frozenset({"CE"}),
        readiness=ScopeReadiness.BLOCKED,
        readiness_detail="NO_AUTHORIZED_DISCOVERY_PATH",
    )
    target = InvestigationTarget(device="CE", vrf="default", prefix="10.9.9.0/24")
    # admits() 只回答“是否在观察范围内”，不回答“还能不能查”。
    assert blocked.admits(target) is True
    with pytest.raises(ContractViolation, match="SCOPE_NOT_READY"):
        grant_exact_targets(
            blocked, (target,), scope_id="scope:blocked:grant", rationale="no next step"
        )


def test_scope_readiness_is_a_one_way_constraint() -> None:
    # READY 必须有对象：否则“可调查”就是一句空话。
    with pytest.raises(ValidationError, match="READY scope must observe"):
        InvestigationScope(
            scope_id="scope", case_id="case", revision=0, readiness=ScopeReadiness.READY
        )
    # 非 READY 必须说明原因，否则只是给范围换了个名字。
    with pytest.raises(ValidationError, match="needs a readiness_detail"):
        InvestigationScope(
            scope_id="scope", case_id="case", revision=0, readiness=ScopeReadiness.BLOCKED
        )
    # READY 是默认状态，因此空足迹必须显式声明非就绪。
    with pytest.raises(ValidationError, match="READY scope must observe"):
        InvestigationScope(scope_id="scope", case_id="case", revision=0)

    declared = InvestigationScope(
        scope_id="scope",
        case_id="case",
        revision=0,
        readiness=ScopeReadiness.DISCOVERY_REQUIRED,
        readiness_detail="object discovery has not run yet",
    )
    assert declared.ready is False
    assert declared.targets == ()

    # 但反向不成立：足迹非空也可以是 BLOCKED——对象已知，却没有合法可用的下一步。
    blocked = InvestigationScope(
        scope_id="scope",
        case_id="case",
        revision=0,
        observation_targets=frozenset({"CE"}),
        readiness=ScopeReadiness.BLOCKED,
        readiness_detail="no capability supports this device and the budget is exhausted",
    )
    assert blocked.ready is False
    assert blocked.observation_targets == frozenset({"CE"})


def test_excluded_fault_target_keeps_read_access_but_loses_attribution() -> None:
    nodes = {"CORE_SW_01", "CORE_SW_02"}
    task = build_task("vrrp_dual_master", readable={"CORE_SW_01", "CORE_SW_02"}, deployed=nodes)

    assert task.can_read("CORE_SW_02") is True
    assert task.allows_fault_target("CORE_SW_02") is False

    scope = initialize_scope(task=task, case_id="case:vrrp", known_topology=nodes)
    assert scope.observation_targets == frozenset(nodes)
    assert scope.fault_search_targets == frozenset({"CORE_SW_01"})
    assert {"vrrp", "vlan"} <= set(scope.protocol_domains)
    assert "nat" not in scope.protocol_domains
    assert scope.readiness is ScopeReadiness.READY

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
    # 从一个只含 CE 的范围出发：ISP 虽然可读，但尚未进入足迹，扩域才有实际内容。
    scope = InvestigationScope(
        scope_id="scope:case:bgp:0",
        case_id="case:bgp",
        revision=0,
        observation_targets=frozenset({"CE"}),
        rationale="initial symptom-driven scope",
    )

    unauthorized = ScopeExpansionRequest(
        request_id="req-1",
        goal_id="goal-1",
        case_id=scope.case_id,
        current_scope_ref=scope.scope_id,
        base_revision=scope.revision,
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
        base_revision=scope.revision,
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
        base_revision=scope.revision,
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
