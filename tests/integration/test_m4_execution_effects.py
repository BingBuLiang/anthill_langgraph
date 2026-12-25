"""Cognition progress uses committed execution facts, not public feedback."""

import json

from anthill.context.feedback import repetition_feedback
from anthill.host.legacy_contract import recovery_progress
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from test_runtime_evaluation import CASE, WAIT, diagnose


def test_cognition_effect_overrides_public_feedback():
    def action(changed, feedback):
        return {"name": "update_claim", "outcome": "EXECUTED", "feedback": feedback,
                "runtime_facts": {"cognition_changed": changed}}

    assert recovery_progress(action(True, {"status": "FAILED"}))
    assert not recovery_progress(action(False, {"status": "RECORDED"}))

    def history(changed, statuses):
        exchanges, journal = [], []
        for i, status in enumerate(statuses):
            turn = str(i)
            event = {**action(changed, {"status": status}), "turn": turn, "ordinal": 0}
            reply = {"tool_calls": [{"id": turn, "function": {
                "name": "update_claim", "arguments": json.dumps({"claims": []})}}]}
            exchanges.append((reply, [event]))
            journal.append(dict(event, kind="action", actor="A"))
        return repetition_feedback(exchanges, journal=journal, actor="A")

    assert history(True, ["FAILED"] * 3) is None
    assert history(False, ["RECORDED", "FAILED", "UNCHANGED"])["count"] == 3


async def test_per_call_cognition_facts_survive_restart(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "effects.db")
    turns = 0

    def respond(ctx):
        nonlocal turns
        turns += 1
        if turns == 1:
            return [("update_hypothesis", {"hypotheses": [{"mechanism": "fault A"}]}),
                    ("update_hypothesis", {"hypotheses": [{"mechanism": "fault A"}]})]
        if turns == 2:
            return [("update_hypothesis", {"hypotheses": [{"ref": "H1@1", "mechanism": "fault B"}]}),
                    ("update_hypothesis", {"hypotheses": [{"ref": "H1@1", "mechanism": "fault C"}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE)
                   if e.get("kind") == "action" and e.get("name") == "update_hypothesis"]
        assert [a["runtime_facts"]["cognition_changed"] for a in actions] == [True, False, True, False]
        assert [recovery_progress(a) for a in actions] == [True, False, True, False]
        assert actions[0]["turn"] == actions[1]["turn"]
        assert actions[0]["ordinal"] != actions[1]["ordinal"]


async def test_invalid_native_updates_have_private_facts_after_runtime_recovery(tmp_path, monkeypatch):
    from collections import Counter
    import pytest
    from anthill.host import loop, runtime
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction
    from anthill.reasoning.tools import recover_cognition
    from test_runtime_evaluation import FACT, GDA, HVA, RECORD_SAMPLE, append_observation

    store = SQLiteDomainStore(tmp_path / "invalid-effects.db")
    run, end_turn = runtime.run_case, DomainTransaction.end_turn
    interrupted_actions = []

    def interrupt(tx, case, turn):
        actions = tx.actions(case, turn)
        invalid = [a for a in actions if a.get("name") in {"update_claim", "update_hypothesis"}
                   and a.get("feedback", {}).get("status") == "FAILED"]
        if invalid and not interrupted_actions:
            interrupted_actions.extend(invalid)
            raise RuntimeError("restart after invalid update")
        return end_turn(tx, case, turn)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(DomainTransaction, "end_turn", interrupt)
            with pytest.raises(RuntimeError, match="restart after invalid update"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE, ("update_hypothesis", {"hypotheses": [{"mechanism": 42}]})]
            if n == 2:
                return [("update_hypothesis", {"hypotheses": [{"mechanism": "fault"}]})]
            if n == 3:
                return [("request", {"receiver": HVA, "hypothesis": "H1", "references": [FACT]}), WAIT]
            return [WAIT]
        if n == 1:
            return [("update_claim", {"claims": [{"statement": 42, "sources": ["E1"]}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with SQLiteDomainStore(store.path).transaction() as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("name") in {"update_claim", "update_hypothesis"}
                   and e.get("feedback", {}).get("status") == "FAILED"]
        assert {a["name"] for a in actions} == {"update_claim", "update_hypothesis"}
        assert interrupted_actions and interrupted_actions[0] in actions
        assert len([e for e in events if e["kind"] == "cognition_committed"]) == 1
        assert recover_cognition(tx, CASE)["T0"].hypothesis_refs
        for action in actions:
            assert action["runtime_facts"] == {"cognition_changed": False}
            assert "cognition_changed" not in action["feedback"]
            assert not recovery_progress(action)
            assert not recovery_progress({**action, "feedback": {"status": "UPDATED"}})
            assert loop.dispatch(tx, CASE, action["turn"], action["ordinal"],
                                 roles=None, authorize=None, resolve=None) == action


def test_legacy_record_claims_preserves_progress_and_repetition():
    def event(status):
        return {"name": "record_claims", "outcome": "EXECUTED", "result": {"status": status}}

    assert recovery_progress(event("RECORDED"))
    assert not recovery_progress(event("UNCHANGED"))
    assert not recovery_progress(event("FAILED"))
    history, journal = [], []
    for i in range(3):
        turn = str(i)
        action = {**event("RECORDED"), "turn": turn, "ordinal": 0}
        reply = {"tool_calls": [{"id": turn, "function": {
            "name": "record_claims", "arguments": "{}"}}]}
        history.append((reply, [action]))
        journal.append(dict(action, kind="action", actor="A"))
    assert repetition_feedback(history, journal=journal, actor="A") is None


def test_retraction_call_identity_replay_and_old_events(monkeypatch):
    from types import SimpleNamespace
    from anthill.reasoning import tools
    from anthill.reasoning.proposals import RetractRelation

    class State:
        task_id = "task"
        retracted = {"old"}
        relations = [SimpleNamespace(ref=ref, producer=SimpleNamespace(instance_handle="A"))
                     for ref in ("r1", "r2", "old")]

        def relation_ids(self):
            return {"rel:1": "r1", "rel:2": "r2", "rel:3": "old"}

        def retract(self, ref, actor, reason):
            if ref in self.retracted:
                return False
            self.retracted.add(ref)
            return True

    class Transaction:
        events = [{"kind": "relation_retracted", "task_id": "task", "actor": "A",
                   "turn": "old-turn", "relation_ref": "old", "reason": "old reason"}]
        ordinal = 0

        def instances(self, case):
            return {"A": {"turn": "turn"}}

        def turn(self, case, turn):
            return "A", {"tool_calls": [{"id": "one"}, {"id": "two"}, {"id": "three"}]}, False

        def actions(self, case, turn):
            return [None] * self.ordinal

        def diagnosis_events(self, case):
            return tuple(self.events)

        def cognition_events(self, case, task):
            return tuple(self.events)

        def record(self, case, **event):
            self.events.append(event)

    state, tx = State(), Transaction()
    monkeypatch.setattr(tools, "require_current_basis", lambda *_: None)
    monkeypatch.setattr(tools, "load_task_graph", lambda *_: state)
    monkeypatch.setattr(tools, "material_delivered", lambda *_: {"r1", "r2", "old"})
    capability = tools.HypothesisCapability(tx, "case", "A", None, None)

    def execute(ref):
        return capability.effect(lambda: capability.retract(
            RetractRelation(relation_ref=ref, reason="incorrect")))

    assert execute("rel:1") == ({"status": "RETRACTED"}, {"cognition_changed": True})
    assert execute("rel:1") == ({"status": "RETRACTED"}, {"cognition_changed": True})
    tx.ordinal = 1
    assert execute("rel:2") == ({"status": "RETRACTED"}, {"cognition_changed": True})
    assert execute("rel:2") == ({"status": "RETRACTED"}, {"cognition_changed": True})
    tx.ordinal = 2
    assert execute("rel:1") == ({"status": "UNCHANGED"}, {"cognition_changed": False})
    assert [(e.get("tool_call_id"), e["relation_ref"]) for e in tx.events] == [
        (None, "old"), ("one", "r1"), ("two", "r2")]


async def test_retraction_same_turn_and_actual_replay(tmp_path, monkeypatch):
    from collections import Counter
    from anthill.reasoning.tools import RetractRelationTool
    from test_runtime_evaluation import FACT, GDA, HVA, RECORD_SAMPLE, append_observation

    store = SQLiteDomainStore(tmp_path / "retract-effects.db")
    turns = Counter()
    original = RetractRelationTool.execute
    replays = []

    def replay(tool, arguments, context):
        first = original(tool, arguments, context)
        second = original(tool, arguments, context)
        replays.append((first, second))
        return second

    monkeypatch.setattr(RetractRelationTool, "execute", replay)

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE, ("update_hypothesis", {"hypotheses": [{"mechanism": "fault"}]})]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1", "references": [FACT]}), WAIT]
            return [WAIT]
        if n == 1:
            return [("update_claim", {"claims": [
                {"statement": "first", "sources": ["E1"]},
                {"statement": "second", "sources": ["E1"]},
            ]})]
        if n == 2:
            return [("retract_relation", {"relation_ref": "rel:1", "reason": "wrong"}),
                    ("retract_relation", {"relation_ref": "rel:2", "reason": "wrong"}),
                    ("retract_relation", {"relation_ref": "rel:1", "reason": "wrong"})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("kind") == "action" and e.get("name") == "retract_relation"]
        withdrawn = [e for e in events if e["kind"] == "relation_retracted"]
        assert [a["runtime_facts"]["cognition_changed"] for a in actions] == [True, True, False]
        assert len({e["tool_call_id"] for e in withdrawn}) == len(withdrawn) == 2
        assert len({e["turn"] for e in withdrawn}) == 1
        assert all(first == second for first, second in replays)
