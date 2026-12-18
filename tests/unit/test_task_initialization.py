"""Interpretation, Task safety and static task initialization."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from anthill.agents.scoping.gaps import detect_gaps
from anthill.case.records import DiagnosisGoal, TaskContract
from anthill.contracts.errors import PermissionDenied
from anthill.entrypoints.interpretation import (
    TaskInterpretationError,
    draft_interpretation,
    extract_seeds,
    normalize_device_name,
    object_hints,
)
from anthill.host.policy import (
    HostPolicy,
    default_read_policy,
    resolve_policy,
)

_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
_BGP_NODES = frozenset({"CLIENT", "CE", "ISP", "ORIGIN", "SERVER"})
_OPERATIONS = frozenset({"READ_CLI"})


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
        or default_read_policy(
            deployed_devices=deployed_devices
        ),
        user_constraints=interpretation.requested_constraints,
        cli_requested_devices=readable,
    )
    return TaskContract(
        question=interpretation.question,
        scope_seeds=extract_seeds(goal=interpretation.goal, question=interpretation.question),
        goal=interpretation.goal,
        readable_devices=policy.readable_devices,
        denied_read_devices=policy.denied_read_devices,
        excluded_fault_targets=policy.excluded_fault_targets,
        allowed_operations=policy.allowed_operations,
        denied_operations=policy.denied_operations,
        output_spec=interpretation.output_spec,
    )


# --------------------------------------------------------------- interpretation


def test_long_symptoms_keep_distinct_endings() -> None:
    prefix = "R1 is down " + "during maintenance " * 110
    symptoms = [prefix + "on VLAN 120.", prefix + "on VLAN 121."]
    goal = draft_interpretation("\n".join(symptoms)).require_goal().goal

    assert [item.description for item in goal.symptoms] == symptoms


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



def test_object_parser_does_not_extract_prepositions_as_objects() -> None:
    # `firewall in this question` 曾被解析成对象线索 "in"：普通虚词不是设备身份。
    hints = object_hints(
        "Huawei firewall in this question is not planned to deploy NAT functionality."
    )
    assert "in" not in hints
    assert hints == ()
    # 但不能靠“首字母大写”过滤：小写设备名仍然要能被识别。
    assert "ce" in object_hints("The router ce lost its BGP session.")


def test_missing_protocol_does_not_block_a_ready_scope() -> None:
    task = build_task(
        "ebgp_evidence_p0_f1",
        readable={"CE"},
        deployed=set(_BGP_NODES),
        text="Destination 10.9.9.9 is unreachable from CE.",
    )

    assert "CE" in task.scope_seeds
    gaps = detect_gaps(
        draft_interpretation(task.question),
        known_devices=_BGP_NODES,
        readable_devices={"CE"},
    )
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
        host_policy=default_read_policy(
            deployed_devices={"CORE_SW_01", "CORE_SW_02", "AGG_SW_01"},
        ),
        user_constraints=interpretation.requested_constraints,
        cli_requested_devices={"core_sw_01"},
    )

    assert policy.readable_devices == frozenset({"CORE_SW_01"})
    assert policy.excluded_fault_targets == frozenset({"CORE_SW_02"})
    assert policy.denied_read_devices == frozenset()


def test_policy_refuses_devices_outside_the_deployed_lab() -> None:
    interpretation = draft_interpretation("Destination is unreachable.").require_goal()
    with pytest.raises(PermissionDenied, match="not deployed in this lab"):
        resolve_policy(
            deployed_devices={"CE"},
            host_policy=default_read_policy(
                deployed_devices={"CE"},
            ),
            user_constraints=interpretation.requested_constraints,
            cli_requested_devices={"RR1"},
        )


def test_policy_refuses_a_question_that_restricts_to_unknown_devices() -> None:
    interpretation = draft_interpretation("Destination unreachable; only investigate RR9.").require_goal()
    with pytest.raises(PermissionDenied, match="outside this lab"):
        resolve_policy(
            deployed_devices={"CE"},
            host_policy=default_read_policy(
                deployed_devices={"CE"},
            ),
            user_constraints=interpretation.requested_constraints,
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
            allowed_operations=frozenset({"READ_CLI"}),
            denied_operations=frozenset({"READ_CLI"}),
        )


# ---------------------------------------------------------------------- scoping


def test_initial_scope_is_symptom_driven_not_plan_driven() -> None:
    task = build_task("ebgp_evidence_p0_f1", readable={"CE", "ISP"}, deployed=set(_BGP_NODES))

    hints = {normalize_device_name(seed) for seed in task.scope_seeds}
    assert hints & task.readable_devices == {"CE", "ISP"}
    assert {"CLIENT", "ORIGIN", "SERVER"} <= hints - task.readable_devices


def test_unknown_device_never_expands_to_all_readable_devices() -> None:
    # 症状只提到一个地址，没有任何线索能绑定到已知设备。
    task = build_task(
        "ebgp_evidence_p0_f1",
        readable={"CE"},
        deployed=set(_BGP_NODES),
        text="Destination 10.9.9.9 is unreachable.",
    )

    assert not set(task.scope_seeds) & task.readable_devices
    assert task.readable_devices == {"CE"}


def test_generic_symptom_does_not_assign_a_device() -> None:
    task = build_task(
        "ebgp_evidence_p0_f1",
        readable={"CE"},
        deployed=set(_BGP_NODES),
        text="The internal business system cannot reach an external service.",
    )

    assert not set(task.scope_seeds) & task.readable_devices
    assert task.readable_devices == {"CE"}


def test_excluded_fault_target_keeps_read_access_but_loses_attribution() -> None:
    nodes = {"CORE_SW_01", "CORE_SW_02"}
    task = build_task("vrrp_dual_master", readable={"CORE_SW_01", "CORE_SW_02"}, deployed=nodes)

    assert ("CORE_SW_02" in task.readable_devices) is True
    assert task.allows_fault_target("CORE_SW_02") is False

    assert task.allowed_fault_targets == {"CORE_SW_01"}

    with pytest.raises(PermissionDenied, match="EXCLUDED_FAULT_TARGET"):
        task.require_fault_targets({"CORE_SW_01", "CORE_SW_02"})
    with pytest.raises(PermissionDenied, match="EXCLUDED_FAULT_TARGET"):
        task.require_fault_targets(["CORE_SW_02"])
    # 允许把没被排除的设备作为归因目标。
    task.require_fault_targets({"CORE_SW_01"})


def test_unclassified_symptom_does_not_block_initialization():
    text = "Packet loss between CE and ISP."
    draft = draft_interpretation(text)
    assert not detect_gaps(draft, known_devices=_BGP_NODES, readable_devices=("CE", "ISP"))
    task = build_task("packet loss", readable={"CE", "ISP"}, text=text)
    symptom, = task.goal.symptoms
    assert symptom.description == task.question == text
    assert set(symptom.object_hints) == {"CE", "ISP"}
    assert set(symptom.model_dump()) == {"symptom_id", "description", "object_hints"}
