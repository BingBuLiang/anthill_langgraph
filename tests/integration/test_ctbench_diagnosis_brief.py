"""Offline checks for the public CTBench task presented to the diagnosis agent."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from anthill.agents.registry import AgentRoleRegistry
from anthill.agents.workspace import WorkspaceConfig
from anthill.ctbench.case import CTBenchCase, diagnosis_brief
from anthill.ctbench.output import benchmark_output
from anthill.host.harness import assignment
from anthill.host.history import GENERAL, SCOPING, VERIFIER

DATA = Path(__file__).resolve().parents[2] / "CTBench_question"


@pytest.mark.parametrize(
    "number, symptom, constraint",
    [
        (1, "Vlanif120 VRRP dual-master", "do not look for faults on device Core_SW_02."),
        (37, "EMPLOYEE_WIFI_CLIENT02", "focus only on route faults."),
    ],
)
def test_public_brief_preserves_question_and_output(number, symptom, constraint):
    case = CTBenchCase.load(DATA / f"q{number}_full_question_information.json")
    raw = case.question
    brief = diagnosis_brief(raw)
    task = SimpleNamespace(question=raw, goal=SimpleNamespace(symptoms=[]))
    prompt = assignment(task, GENERAL, [], False, brief)
    assert prompt["question"] == raw
    assert not {"constraints", "root_cause_categories", "output_requirements"} & prompt.keys()
    assert brief["question"] == raw.splitlines()[-1].split(" Constraint:")[0]
    assert symptom in prompt["question"]
    assert brief["constraints"] == [
        constraint,
        "Do not consider deploying NAT functions on Huawei firewalls in this question.",
    ]
    labels = benchmark_output(raw).adapter_options
    for family, field in (("Route", "destination-IP"), ("Port", "fault-port")):
        text = brief["root_cause_categories"][family]
        assert tuple(re.split(r";? ?\(\d+\) ", text)[1:]) == labels[field]
        assert text not in brief["question"]
        assert text in prompt["question"]
    output = brief["output_requirements"]
    assert raw.splitlines()[0] in output
    assert all(line in output for line in raw.splitlines()[4:-1])
    assert (
        "If multiple fault root causes exist, output each additional cause on a new line." in output
    )
    assert case.public_payload()["question"] == raw
    for role in (SCOPING, VERIFIER):
        assert assignment(task, role, [], False, brief) == assignment(task, role, [], False)


def test_unknown_or_ambiguous_template_keeps_every_line():
    raw = CTBenchCase.load(DATA / "q37_full_question_information.json").question
    for question in (
        "A link failed.",
        raw + "\nOther symptoms.",
        raw.replace("Port fault examples:", ""),
    ):
        brief = diagnosis_brief(question)
        assert not brief
        assert (
            assignment(SimpleNamespace(question=question), GENERAL, [], False, brief)["question"]
            == question
        )
    new_problem = "Peer sessions fail on Router-X."
    other = raw.rsplit("\n", 1)[0] + "\n" + new_problem
    assert diagnosis_brief(other)["question"] == new_problem


def test_gda_summarizes_original_question_before_investigating_in_same_response():
    config = WorkspaceConfig(workspace_enabled=True, bash_enabled=True)
    system = AgentRoleRegistry.from_package(workspace=config).get(GENERAL).instructions
    section = system.split("### 2.2 ", 1)[1].split("### 2.3 ", 1)[0]
    assert "完整阅读原题" in section
    assert "首次调用调查工具前" in section and "<assessment>" in section
    assert all(item in section for item in ("故障现象", "诊断条件", "交付目标"))
    assert "在同一次响应中" in section and "无需等待确认" in section
    assert "后续轮次" in section and "无需重复" in section


def test_gda_prioritizes_delegation_without_prescribing_a_case():
    config = WorkspaceConfig(workspace_enabled=True, bash_enabled=True)
    system = AgentRoleRegistry.from_package(workspace=config).get(GENERAL).instructions
    assert "按需结合逻辑拓扑、诊断账本和已有证据" in system
    assert "无需遍历全部材料" in system
    task = assignment(SimpleNamespace(question="Service unavailable"), GENERAL, [], False)
    assert "logical topology, ledger and existing evidence as needed" in task["assignment"]
    assert "优先调用 `update_hypothesis`" in system
    assert "委托 HVA，再推进其他相关调查" in system
    assert "均不产生逐项排查义务" in system
    assert "未处理项不阻塞假设创建和委托" in system
    assert "FULL_MECHANISM" in system and "SUPPORTED" in system
    assert all(token not in system for token in ("Core_SW_", "Vlanif120", "EMPLOYEE_WIFI_CLIENT02"))
    assert all(
        line.endswith(".")
        for line in system.split("## Diagnostic Workspace")[1].splitlines()
        if line
    )


def test_gda_keeps_path_example_and_incremental_decision_flow():
    config = WorkspaceConfig(workspace_enabled=True, bash_enabled=True)
    system = AgentRoleRegistry.from_package(workspace=config).get(GENERAL).instructions
    demo = system.split("### 1.4 ", 1)[1].split("## 2. ", 1)[0]
    assert "仅示意，不作本案证据或固定顺序" in demo
    assert "证伪条件" in demo and "立刻委托" in demo
    assert "在 HVA 验证 H1 期间" in demo and "回程路由" in demo and "新建 **H2**" in demo
    flow = system.split("### 2.1 ", 1)[1].split("### 2.2 ", 1)[0]
    assert re.findall(r"^(\d\. \[.+?\])", flow, re.MULTILINE) == [
        "1. [接收消息与工具反馈]",
        "2. [业务推演与故障域定界]",
        "3. [检查全局调查进展]",
        "4. [认知更新]",
        "5. [核对并保留依据]",
        "6. [行动路由]",
        "7. [反事实推理与全局覆盖检查]",
    ]
    assert "只执行受影响的步骤" in flow and "结案前" in flow
