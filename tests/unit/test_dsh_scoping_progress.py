import pytest

from anthill.contracts.errors import ContractViolation
from anthill.host.scoping import scoping_handoff
from anthill.infrastructure.agent_backends.harness import tool_batch
from anthill.infrastructure.agent_backends.messages_mock import completion


def test_scoping_material_and_knowledge_progress():
    journal = []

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
        progress = {}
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
    assert turn(duplicate) == (False, False, 0)
    assert turn(topology, read("D")) == (True, True, 0)


def test_only_forced_handoff_can_receive_off_menu_calls_for_rejection():
    data = "".join(completion(1, ("bash", {}), 0))
    for menu, forced in [({"handoff": {}}, False), ({}, True), ({"read_cli": {}}, True)]:
        with pytest.raises(ContractViolation, match="UNAVAILABLE_TOOL"):
            tool_batch(data, menu, forced_handoff=forced)
    assert tool_batch(data, {"handoff": {}}, forced_handoff=True)[0][0] == "bash"
