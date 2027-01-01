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
    assert prompt["question"] == raw.splitlines()[-1].split(" Constraint:")[0]
    assert symptom in prompt["question"]
    assert prompt["constraints"] == [
        constraint,
        "Do not consider deploying NAT functions on Huawei firewalls in this question.",
    ]
    labels = benchmark_output(raw).adapter_options
    for family, field in (("Route", "destination-IP"), ("Port", "fault-port")):
        text = prompt["root_cause_categories"][family]
        assert tuple(re.split(r";? ?\(\d+\) ", text)[1:]) == labels[field]
        assert text not in prompt["question"]
    output = prompt["output_requirements"]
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
