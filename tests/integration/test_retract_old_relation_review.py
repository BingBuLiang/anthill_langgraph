"""Regression: delivered old relation IDs survive revision and runtime restart."""
from collections import Counter

import pytest

from anthill.host import loop, runtime
from anthill.context.checkpoint import _digest, checkpoint
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph
from test_runtime_evaluation import CASE, FACT, GDA, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose


async def test_delivered_old_ground_can_be_retracted_after_revision_and_restart(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "old-ground.db")
    turns = Counter()
    views = []
    interrupted = []
    run, end_turn = runtime.run_case, DomainTransaction.end_turn
    prepare = loop.prepare
    folded = []

    def seed(tx, case, actor, context, project, cost, **kwargs):
        revision = context["projection"]["source_revision"]
        units = revision["units"]
        state = checkpoint(tx, case, actor)
        if tx.instances(case)[actor]["capability"] == HVA and len(units) >= 3 and not folded:
            journal = list(tx.actor_events(case, actor, kinds=("response", "action", "delivery")))
            target = units[0][0]
            state.pop("checkpoint_ref")
            state.update(boundary=journal[-1][0], folded=[target])
            state["checkpoint_ref"] = _digest(case, actor, state)[:24]
            snapshot = {k: revision[k] for k in ("case", "topology", "execution", "units")}
            snapshot["dependencies"] = revision.get("dependencies", [])
            initial = cost(context)
            tx.record(case, kind="context_checkpoint", actor=actor, state=state,
                      source_boundary=snapshot, before_tokens=initial.tokens,
                      input_digest=initial.wire_digest,
                      digest=_digest(case, actor, [state, snapshot, initial.wire_digest]))
            view = project(tx, case, actor, tx.history(case, actor), events=context["events"])
            view.pop("skill_catalog", None)
            context = {**context, "projection": view}
            folded.append((target, checkpoint(tx, case, actor)))
        return prepare(tx, case, actor, context, project, cost, **kwargs)

    monkeypatch.setattr(loop, "prepare", seed)

    def interrupt(tx, case, turn):
        actions = tx.actions(case, turn)
        if not interrupted and any(a.get("name") == "retract_relation" and
                                   a.get("feedback") == {"status": "RETRACTED"} for a in actions):
            interrupted.append(True)
            raise RuntimeError("interrupt after retract")
        return end_turn(tx, case, turn)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(DomainTransaction, "end_turn", interrupt)
            with pytest.raises(RuntimeError, match="interrupt after retract"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **(kwargs | {"recover": True}))

    monkeypatch.setattr(runtime, "run_case", restart)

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
        views.append(ctx)
        if n == 1:
            return [("update_claim", {"claims": [{"statement": "first", "sources": ["E1"]}]})]
        if n == 2:
            return [("update_claim", {"claims": [{"ref": "C1@1", "statement": "revised", "sources": ["E1"]}]})]
        if n == 3:
            return [("query_topology", {"purpose": "Inspect the graph."})]
        if n == 4:
            return [("retract_relation", {"relation_ref": "rel:1", "reason": "old basis wrong"})]
        if n == 5:
            return [("retract_relation", {"relation_ref": "rel:1", "reason": "old basis wrong"})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    assert interrupted and folded
    assert folded[0][0] in folded[0][1]["folded"], folded
    # Decision-mode projection consumes folded turns without a legacy history_index.
    projected = [[(r["ref"], r["relation"]) for r in v["projection"].get("cognition", {}).get("relations", ())]
                 for v in views]
    assert ("rel:1", "GROUNDS") in projected[1]
    assert ("rel:2", "GROUNDS") in projected[2]
    assert ("rel:2", "GROUNDS") in projected[3]
    assert all(ref != "rel:1" for ref, _ in projected[2])
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        restored = checkpoint(tx, CASE, views[0]["instance_handle"], decision_mode=True)
        assert folded[0][0] in restored["folded"]
        assert any(e["kind"] == "context_checkpoint" and e["actor"] == views[0]["instance_handle"] for e in events)
        actions = [e for e in events if e.get("name") == "retract_relation"]
        assert [a["feedback"] for a in actions] == [{"status": "RETRACTED"}, {"status": "UNCHANGED"}]
        state = load_task_graph(tx, CASE, actions[0]["actor"])
        ids = state.relation_ids()
        assert {ids["rel:1"], ids["rel:2"]} <= material_delivered(tx, CASE, actions[0]["actor"])
        assert ids["rel:1"] in state.retracted and ids["rel:2"] not in state.retracted
        assert len([e for e in events if e["kind"] == "relation_retracted"]) == 1
        assert ids["rel:1"] in {r.ref for r in state.relations}
