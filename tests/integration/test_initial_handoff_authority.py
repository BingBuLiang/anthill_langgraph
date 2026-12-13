"""Source and terminal admission checks through the initial production handoff."""

from collections import Counter

import pytest
from test_p30_nested_resource_budget import READ, SCOPE, ReadEnvironment
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose

from anthill.contracts.enums import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("mode", ["missing", "valid", "invalidated"])
async def test_initial_handoff_source_admission_is_atomic(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "handoff.db")
    turns = Counter()
    accepted = "Only the local evidence is established."

    def respond(ctx):
        actor = ctx["instance_handle"]
        turns[ctx["capability"]] += 1
        n = turns[ctx["capability"]]
        if ctx["capability"] == GDA:
            if n == 1:
                assert not ctx["workbench"]["feedback"]
            assert all("observation_id" not in item for item in ctx["events"])
            return [WAIT]
        if n == 1:
            return [READ]
        if n == 2:
            pin = next(row["version_ref"] for row in ctx["workbench"]["evidence_summary"]
                       if "version_ref" in row)
            if mode == "missing":
                pin = "ev:reference-not-in-case"
            if mode == "invalidated":
                with store.transaction() as tx:
                    tx.mark_evidence_invalid(
                        CASE, pin.partition("@")[0], "Fixture source withdrawn",
                    )
            return [("handoff", {"receiver": GDA, "content": accepted, "references": [pin]}), WAIT]
        assert actor == starting_owner
        if n == 3:
            assert ctx["workbench"]["feedback"][0]["outcome"] == "REJECTED"
        return [WAIT]

    def bind(ctx):
        nonlocal starting_owner
        if ctx["capability"] == SCOPE and starting_owner is None:
            starting_owner = ctx["instance_handle"]
        return respond(ctx)

    starting_owner = None
    env = ReadEnvironment()
    _, wires = await diagnose(store, monkeypatch, bind, environment=env, root=SCOPE)
    assert len(env.backend.calls) == 1
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert tx.handoff_count(CASE) == int(mode == "valid")
        assert tx.budget(CASE, "execution")[1].used[BudgetResource.NETWORK_READ] == 1
        [attempt] = [e for e in events if e["kind"] == "action" and e["name"] == "handoff"]
        if mode == "valid":
            [sent] = [e for e in events if e["kind"] == "sent"]
            message = tx.message(CASE, sent["message_id"])
            assert message["sender"] == starting_owner and message["content"] == accepted
            assert message["references"] and message["references"][0].startswith("ev:")
            assert any(
                item.get("message") == message
                for wire in wires if wire["capability"] == GDA for item in wire["events"]
            )
        else:
            assert attempt["reason_code"] == "REFERENCE_DENIED"
            assert all(wire["capability"] == SCOPE for wire in wires)
            assert tx.execution(CASE)[0] == starting_owner
            assert len(tx.instances(CASE)) == 1
