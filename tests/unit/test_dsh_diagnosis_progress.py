from types import SimpleNamespace

import pytest

from anthill.host.budget import BudgetLedger, BudgetResource
from anthill.host.harness import HarnessTools
from anthill.host.time_budget import DiagnosisPhase


def investigation(limit=100):
    tools = HarnessTools(None, "case", None, {}, None)
    tools.actor = "gda"
    tools.yielded = False
    tools.exploration_rounds = 0
    ledger = BudgetLedger({BudgetResource.LLM_CALL: limit}, used={BudgetResource.LLM_CALL: 22})
    tx = SimpleNamespace(
        budget=lambda _: (None, ledger),
        execution=lambda _: ("gda", {}),
        relations=lambda _: {},
    )
    return tools, tx


def turn(tools, tx, *actions):
    tools.diagnosis_advanced = False
    for i, action in enumerate(actions):
        tools.reminder = None
        last = i == len(actions) - 1
        tools.diagnosis_feedback(tx, action, last)
        if not last:
            assert tools.reminder is None
    return tools.reminder


def test_exploration_counts_decisions_even_with_new_material_and_ledger_writes():
    tools, tx = investigation()
    for n in range(1, 34):
        notice = turn(
            tools, tx,
            dict(name="bash", outcome="EXECUTED", runtime_facts=dict(stdout=str(n))),
            dict(name="record_evidence", outcome="EXECUTED", runtime_facts=dict(created_refs=[f"E{n}"])),
            dict(name="update_ledger", outcome="EXECUTED", feedback=dict(status="UPDATED")),
        )
        if n in (8, 16, 32):
            assert "22/100" in notice and f"{n} rounds" in notice
            assert ("Reserve calls" in notice) == (n >= 16)
            assert "If a mechanism is testable" in notice and "Otherwise" in notice
        else:
            assert notice is None


@pytest.mark.parametrize("action", [
    dict(name="update_hypothesis", outcome="EXECUTED", runtime_facts=dict(cognition_changed=True)),
    dict(name="save_diagnosis", outcome="EXECUTED", feedback=dict(status="SAVED")),
    dict(name="request", outcome="ACCEPTED"),
])
def test_diagnosis_progress_resets_across_batch(action):
    tools, tx = investigation()
    tools.exploration_rounds = 7
    read = dict(name="bash", outcome="EXECUTED")
    batch = (read, action) if action["name"] == "request" else (action, read)
    assert turn(tools, tx, *batch) is None
    assert tools.exploration_rounds == 0


def test_noop_and_rejected_actions_do_not_reset_or_force_a_hypothesis():
    tools, tx = investigation(None)
    tools.exploration_rounds = 6
    assert turn(tools, tx, dict(name="request", outcome="REJECTED")) is None
    notice = turn(tools, tx, dict(name="update_hypothesis", outcome="EXECUTED"))
    assert "8 rounds" in notice and "Case calls" not in notice


def test_no_exploration_prompt_during_delegation_or_finalization():
    tools, tx = investigation()
    tools.exploration_rounds = 7
    tx.relations = lambda _: {"Q": ("gda", "verifier")}
    assert turn(tools, tx, dict(name="bash")) is None
    tools.exploration_rounds = 15
    tx.relations = lambda _: {}
    tx.execution = lambda _: ("gda", dict(phase=DiagnosisPhase.FINALIZING))
    assert turn(tools, tx, dict(name="bash")) is None


def test_ledger_notice_prioritizes_active_questions_without_forcing_completion():
    tools, tx = investigation()
    tools.exploration_rounds = 7
    tools.pending_questions = 4
    notice = turn(tools, tx, dict(name="bash", outcome="EXECUTED"))
    assert "4 ledger questions" in notice and "INVESTIGATING" in notice
    tools.pending_questions = 0
    tools.exploration_rounds = 15
    assert "update_ledger" not in turn(tools, tx, dict(name="bash", outcome="EXECUTED"))
