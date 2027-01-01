import json
from types import SimpleNamespace

import pytest

from anthill.contracts.errors import ContractViolation
from anthill.host.budget import BudgetLedger, BudgetResource
from anthill.host.knowledge_files import evidence_json
from anthill.host.scoping import scoping_handoff, scoping_reminder
from anthill.infrastructure.agent_backends.harness import tool_batch
from anthill.infrastructure.agent_backends.messages_mock import completion


def test_scoping_material_and_knowledge_progress():
    journal = []
    progress = {}

    def turn(*actions):
        journal.append(dict(kind="response", actor="A1", outcome="ACTIONS"))
        for name, feedback, facts in actions:
            journal.append(
                dict(
                    kind="action",
                    actor="A1",
                    outcome="EXECUTED",
                    name=name,
                    feedback=feedback,
                    runtime_facts=facts,
                )
            )
        progress.clear()
        scoping_handoff(journal, actor="A1", progress=progress)
        return (
            progress["new_material"],
            progress["knowledge_changed"],
            progress["material_rounds_without_write"],
        )

    def read(text, snapshot="S1"):
        return (
            "bash",
            dict(status="COMPLETED", snapshot_id=snapshot),
            dict(stdout=text, nonempty=bool(text)),
        )

    duplicate = ("record_evidence", dict(status="UNCHANGED"), dict(created_refs=[]))
    created = ("record_evidence", dict(status="CREATED"), dict(created_refs=["E1"]))
    topology = ("record_topology", dict(status="SUCCEEDED"), dict(topology_changed=True))
    assert turn(read("A"), read("B")) == (True, False, 1)
    assert turn(read("B"), duplicate, read("")) == (False, False, 1)
    assert turn(read("A", "S2")) == (True, False, 2)
    assert turn(read("C"), created) == (True, True, 0)
    assert progress["evidence_changed"] and not progress["topology_changed"]
    assert turn(duplicate) == (False, False, 0)
    assert turn(topology, read("D")) == (True, True, 0)
    assert progress["topology_changed"] and progress["rounds_without_topology_change"] == 0
    turn(read("E"), created, read("F"))
    assert progress["rounds_without_topology_change"] == 1
    turn(("record_topology", dict(status="UNCHANGED"), dict(topology_changed=False)))
    assert progress["rounds_without_topology_change"] == 2
    turn(("correct_topology", dict(status="UPDATED"), dict(topology_changed=True)), created)
    assert progress["topology_changed"] and progress["evidence_changed"]
    assert progress["rounds_without_topology_change"] == 0


def test_only_forced_handoff_can_receive_off_menu_calls_for_rejection():
    data = "".join(completion(1, ("bash", {}), 0))
    for menu, forced in [({"handoff": {}}, False), ({}, True), ({"read_cli": {}}, True)]:
        with pytest.raises(ContractViolation, match="UNAVAILABLE_TOOL"):
            tool_batch(data, menu, forced_handoff=forced)
    assert tool_batch(data, {"handoff": {}}, forced_handoff=True)[0][0] == "bash"


def test_topology_reminders_survive_evidence_writes_and_uncapped_calls():
    ledger = BudgetLedger({BudgetResource.LLM_CALL: None})
    topology = SimpleNamespace(nodes=["router"], edges=[])
    tx = SimpleNamespace(budget=lambda _: (None, ledger), topology=lambda _: topology)
    progress = dict(new_material=True, knowledge_changed=True, material_rounds_without_write=0)
    for rounds in range(1, 18):
        msg = scoping_reminder(tx, "case", dict(progress, rounds_without_topology_change=rounds))
        if rounds in (3, 5, 8, 16):
            assert f"No physical change in {rounds} rounds" in msg
            assert "Case calls" not in msg and "record_evidence" not in msg
            assert ("Prioritize handoff" in msg) == (rounds >= 8)
        else:
            assert msg is None
    topology.nodes.clear()
    progress.update(knowledge_changed=False, material_rounds_without_write=3)
    msg = scoping_reminder(tx, "case", dict(progress, rounds_without_topology_change=7))
    assert "record_topology" in msg and "hand off" not in msg


@pytest.mark.parametrize(("limit", "thresholds"), [(50, [15, 20, 25]), (37, [12, 15, 19])])
def test_scoping_budget_milestones_are_advisory(limit, thresholds):
    ledger = BudgetLedger({BudgetResource.LLM_CALL: limit})
    topology = SimpleNamespace(nodes=["router"], edges=[])
    tx = SimpleNamespace(budget=lambda _: (None, ledger), topology=lambda _: topology)
    progress = dict(new_material=False, rounds_without_topology_change=4)
    for used in range(1, limit):
        ledger.used[BudgetResource.LLM_CALL] = used
        msg = scoping_reminder(tx, "case", progress)
        if used in thresholds:
            assert f"{used}/{limit}" in msg
            assert ("independent verification" in msg) == (used >= thresholds[1])
            assert ("Prioritize handoff" in msg) == (used == thresholds[2])
        else:
            assert msg is None
        assert ledger.available(BudgetResource.LLM_CALL) == limit - used


def test_one_complete_evidence_locator_per_line():
    data = dict(revision=0, snapshot_id="snapshot", evidence={})
    assert json.loads(evidence_json(data)) == data
    for i in range(1, 25):
        data["evidence"][f"E{i}"] = dict(
            device="交换机", command='display "port"\nstatus', line_range=[i, i + 1], path=None
        )
    data["revision"] = len(data["evidence"])
    body = evidence_json(data)
    assert json.loads(body) == data
    rows = body.decode().splitlines()[1:-1]
    assert len(rows) == len(data["evidence"])
    for line, (ref, entry) in zip(rows, data["evidence"].items(), strict=True):
        assert json.loads("{" + line.rstrip(",") + "}") == {ref: entry}
