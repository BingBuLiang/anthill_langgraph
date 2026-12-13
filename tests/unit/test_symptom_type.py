r"""P1-A：症状语义标签 `SymptomType` 的分类与接受规则。

这些测试固定四件事：

1. 标签描述“观察到什么”，不是根因，也不是协议事实；
2. 规则能从原文判定的类型，Agent 不能覆盖；
3. 规则判不出来时保留 `UNCLASSIFIED`，它不阻塞初始化；
4. $\omega$ 里的故障类别不参与症状分类。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anthill.entrypoints.interpretation import draft_interpretation
from anthill.agents.scoping.symptoms import accept_symptom_type, classify_symptom_type
from anthill.host.scope import initialize_scope
from anthill.contracts.case import SymptomType, TaskContract
from anthill.agents.scoping.gaps import InterpretationGap, detect_gaps

_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
_BGP_NODES = ("CLIENT", "CE", "ISP", "ORIGIN", "SERVER")


def question(name: str) -> str:
    payload = json.loads((_EXAMPLES / f"{name}.json").read_text(encoding="utf-8"))
    return payload["task"]["question"]


def test_bgp_f1_is_a_reachability_failure_not_a_bgp_symptom() -> None:
    interpretation = draft_interpretation(question("ebgp_evidence_p0_f1")).require_goal()

    symptom = interpretation.goal.symptoms[0]
    assert symptom.symptom_type is SymptomType.REACHABILITY_FAILURE
    # 输出规格里有 import-policy 等类别，但它们不能反过来决定症状类型。
    assert interpretation.output_spec is not None
    assert "import-policy" in interpretation.output_spec.allowed_fault_reasons
    assert all(
        "BGP" not in symptom_type.value for symptom_type in SymptomType
    ), "symptom types must not encode a protocol hypothesis"


def test_vrrp_example_is_classified_as_dual_master() -> None:
    interpretation = draft_interpretation(question("vrrp_dual_master")).require_goal()

    assert interpretation.goal.symptoms[0].symptom_type is SymptomType.VRRP_DUAL_MASTER


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Destination 10.10.10.10 is unreachable from CE.", SymptomType.REACHABILITY_FAILURE),
        ("CE has no matching route in the routing table.", SymptomType.ROUTE_ABSENCE),
        ("The OSPF neighbor on CE is not established.", SymptomType.NEIGHBORSHIP_FAILURE),
        ("GigabitEthernet0/0/1 is down on CE.", SymptomType.INTERFACE_DOWN),
        ("Core_SW_01 and Core_SW_02 出现双主。", SymptomType.VRRP_DUAL_MASTER),
        ("Packet loss between CE and ISP.", SymptomType.UNCLASSIFIED),
        ("业务偶尔异常", SymptomType.UNCLASSIFIED),
    ],
)
def test_rule_classification_is_conservative(text: str, expected: SymptomType) -> None:
    assert classify_symptom_type(text) is expected


def test_unclassified_symptom_does_not_block_initialization() -> None:
    text = "Packet loss between CE and ISP."
    draft = draft_interpretation(text)
    assert draft.goal is not None
    assert draft.goal.symptoms[0].symptom_type is SymptomType.UNCLASSIFIED

    # 规则给不出标签只是“可以请 Agent 补充”，不是阻塞缺口。
    gaps = detect_gaps(draft, known_devices=_BGP_NODES, readable_devices=("CE", "ISP"))
    assert InterpretationGap.UNCLASSIFIED_SYMPTOM in gaps
    assert all(gap.blocking is False for gap in gaps)

    task = TaskContract(
        question=text,
        goal=draft.goal,
        readable_devices=frozenset({"CE", "ISP"}),
        reported_context=draft.reported_context,
    )
    scope = initialize_scope(task=task, case_id="case:loss", known_topology=_BGP_NODES)
    assert scope.observation_targets == frozenset({"CE", "ISP"})
    assert scope.readiness.value == "READY"


def test_rules_win_over_agent_labels() -> None:
    # 规则能判定：Agent 更“具体”的标签不能覆盖它。
    assert (
        accept_symptom_type("Destination 10.0.0.1 is unreachable.", SymptomType.VRRP_DUAL_MASTER)
        is SymptomType.REACHABILITY_FAILURE
    )
    # 规则判不出：Agent 的标签被接受。
    assert (
        accept_symptom_type("业务偶尔异常", SymptomType.REACHABILITY_FAILURE)
        is SymptomType.REACHABILITY_FAILURE
    )
    # 双方都给不出：仍然是 UNCLASSIFIED。
    assert (
        accept_symptom_type("业务偶尔异常", SymptomType.UNCLASSIFIED)
        is SymptomType.UNCLASSIFIED
    )
