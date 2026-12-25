"""Native relation retraction through the production runtime."""
from collections import Counter

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph
from test_runtime_evaluation import CASE, FACT, GDA, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose


async def test_retraction_feedback_delivery_and_replay(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "retract.db")
    turns = Counter()
    views = []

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
        views.append(ctx["projection"].get("cognition", {}))
        if n == 1:
            return [("update_claim", {"claims": [{"statement": "observed state", "sources": ["E1"]}]}),
                    ("retract_relation", {"relation_ref": "rel:1", "reason": "not yet delivered"})]
        if n == 2:
            return [("retract_relation", {"relation_ref": "rel:999", "reason": "not delivered"}),
                    ("retract_relation", {"relation_ref": "rel:1", "reason": "   "}),
                    ("retract_relation", {"relation_ref": "rel:1", "reason": "incorrect basis"})]
        if n == 3:
            return [("retract_relation", {"relation_ref": "rel:1", "reason": "incorrect basis"})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    assert any(edge["ref"] == "rel:1" and edge["relation"] == "GROUNDS"
               for view in views for edge in view.get("relations", ()))
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("name") == "retract_relation"]
        feedback = [a["feedback"] for a in actions]
        assert [f["status"] for f in feedback] == ["FAILED", "FAILED", "FAILED", "RETRACTED", "UNCHANGED"]
        assert all(set(f) == {"status", "message"} and f["message"] for f in feedback[:3])
        assert feedback[3:] == [{"status": "RETRACTED"}, {"status": "UNCHANGED"}]
        assert all("not a delivered relation" in feedback[i]["message"] for i in (0, 1))
        assert len([e for e in events if e["kind"] == "relation_retracted"]) == 1
        graph = load_task_graph(tx, CASE, actions[0]["actor"])
        ref = graph.relation_ids()["rel:1"]
        assert ref in graph.retracted
        assert ref in {edge.ref for edge in graph.relations}
        assert ref not in {edge.ref for edge in graph.active_relations}


async def test_other_instance_cannot_retract_delivered_relation(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "ownership.db")
    turns = Counter()
    attempts = []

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
            relations = ctx["projection"].get("cognition", {}).get("relations", ())
            if relations and not attempts:
                attempts.append(relations[0]["ref"])
                return [("retract_relation", {"relation_ref": attempts[0], "reason": "incorrect"}), WAIT]
            return [WAIT]
        if n == 1:
            return [("update_claim", {"claims": [{"statement": "observed state", "sources": ["E1"]}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("name") == "retract_relation"]
        assert len(actions) == 1
        assert actions[0]["feedback"]["status"] == "FAILED"
        assert "originating" in actions[0]["feedback"]["message"]
        assert not [e for e in events if e["kind"] == "relation_retracted"]


async def test_retraction_write_failure_rolls_back(tmp_path, monkeypatch):
    from anthill.contracts.errors import ContractViolation
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction

    store = SQLiteDomainStore(tmp_path / "rollback.db")
    turns = Counter()
    original = DomainTransaction.record

    def fail_after_record(tx, case_id, **event):
        result = original(tx, case_id, **event)
        if event.get("kind") == "relation_retracted":
            raise ContractViolation("INJECTED_RETRACTION_FAILURE")
        return result

    monkeypatch.setattr(DomainTransaction, "record", fail_after_record)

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
            return [("update_claim", {"claims": [{"statement": "observed state", "sources": ["E1"]}]})]
        if n == 2:
            return [("retract_relation", {"relation_ref": "rel:1", "reason": "incorrect"})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        action = next(e for e in events if e.get("name") == "retract_relation")
        assert action["feedback"]["status"] == "FAILED"
        assert not [e for e in events if e["kind"] == "relation_retracted"]
        graph = load_task_graph(tx, CASE, action["actor"])
        assert graph.relation_ids()["rel:1"] not in graph.retracted
