"""M4 end-to-end revision and correction through the real runtime and mock SDK."""

from collections import Counter

from anthill.host.history import formal_reports
from anthill.host.legacy_contract import recovery_progress
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph
from test_runtime_evaluation import (
    CASE, GDA, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose, stored_pin,
)


async def test_report_pins_revision_and_relation_correction(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "journey.db")
    turns = Counter()
    seen = []
    submitted = []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        seen.append((role, n, ctx))
        if role == GDA:
            if n == 1:
                append_observation(store, data=b"interface is down")
                return [RECORD_SAMPLE, ("update_hypothesis", {"hypotheses": [{"mechanism": "interface is down"}]})]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1@1", "references": ["E1"],
                                     "instruction": "Verify initial hypothesis"}), WAIT]
            if n == 3:
                append_observation(store, data=b"interface is up")
                return [("record_evidence", {"observation_id": "O2", "line_ranges": [[1, 1]]})]
            if n == 4:
                return [("update_hypothesis", {"hypotheses": [{"ref": "H1@1", "mechanism": "interface is up",
                                                                  "sources": ["E2"]}]})]
            if n == 5:
                return [("request", {"receiver": HVA, "hypothesis": "H1@2", "references": ["E2"],
                                     "instruction": "Verify revised hypothesis"}), WAIT]
            return [WAIT]
        if ctx["inbound"] == ["Q1"]:
            if n == 1:
                return [("update_claim", {"claims": [{"statement": "interface is down", "sources": ["E1"],
                    "relations": [{"target": "H1@1", "relation": "SUPPORTS", "reason": "observed down"}]}]})]
            return [("report", {"request_id": "Q1", "references": ["C1@1"], "coverage": "PARTIAL",
                                "verdict": "SUPPORTED", "reason": "interface observed down"}), WAIT]
        if ctx["inbound"] == ["Q2"]:
            if n == 3:
                return [("retract_relation", {"relation_ref": "rel:2", "reason": "initial interpretation was wrong"})]
            if n == 4:
                return [("update_claim", {"claims": [{"ref": "C1@1", "relations": [
                    {"target": "H1@2", "relation": "REFUTES", "reason": "down conflicts with up"}]}]})]
            return [("report", {"request_id": "Q2", "references": ["C1@1"], "coverage": "PARTIAL",
                                "verdict": "REFUTED", "reason": "the earlier observation conflicts"}), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=submitted)
    schemas = {t["function"]["name"]: t["function"]["parameters"]
               for body in submitted for t in body["tools"]}
    assert schemas["update_hypothesis"]["$defs"]["HypothesisUpdate"]["properties"]["ref"]["pattern"].startswith("^H")
    claim_schema = schemas["update_claim"]["$defs"]
    assert {"statement", "sources", "relations", "ref"} <= set(claim_schema["ClaimUpdate"]["properties"])
    assert set(claim_schema["ClaimRelation"]["properties"]["relation"]["enum"]) == {"SUPPORTS", "REFUTES"}
    assert set(schemas["retract_relation"]["required"]) == {"relation_ref", "reason"}

    verifier_views = {n: ctx for role, n, ctx in seen if role == HVA}
    assert verifier_views[2]["projection"]["feedback"][0]["status"] == "RECORDED"
    assert verifier_views[4]["projection"]["feedback"][0]["status"] == "RETRACTED"
    assert verifier_views[5]["projection"]["feedback"][0]["relations_added"] == 1
    before = verifier_views[2]["projection"]["cognition"]
    after = verifier_views[5]["projection"]["cognition"]
    assert {r["ref"] for r in before["relations"]} == {"rel:1", "rel:2"}
    assert {r["ref"] for r in after["relations"]} == {"rel:1", "rel:3", "rel:4"}
    assert any(n.get("version_ref") == "C1@1" and n.get("statement") == "interface is down"
               for n in after["nodes"])
    assert next(r for r in after["relations"] if r["ref"] == "rel:4")["relation"] == "REFUTES"
    assert verifier_views[3]["events"][0]["message"]["hypothesis"] == "H1@2"
    gda_report = next(ctx for role, n, ctx in seen if role == GDA and n == 3)["events"][0]["message"]
    assert gda_report["hypothesis"] == "H1@1" and gda_report["verdict"] == "SUPPORTED"
    pin1, pin2 = stored_pin(store, "H1@1"), stored_pin(store, "H1@2")
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("kind") == "action"]
        cognitive = [e for e in actions if e["name"] in {"update_claim", "update_hypothesis", "retract_relation"}]
        assert [e["runtime_facts"]["cognition_changed"] for e in cognitive] == [True] * 5
        assert all(recovery_progress(e) for e in cognitive)
        updates = [e["feedback"] for e in actions if e["name"] == "update_hypothesis"]
        assert updates == [
            {"status": "UPDATED", "hypotheses": [{"ref": "H1@1", "outcome": "CREATED"}]},
            {"status": "UPDATED", "hypotheses": [{"ref": "H1@2", "outcome": "REVISED"}]},
        ]
        reports = list(formal_reports(tx, CASE))
        assert [(r["request_id"], r["hypothesis"], r["verdict"]) for r in reports] == [
            ("Q1", pin1, "SUPPORTED"), ("Q2", pin2, "REFUTED")]
        assert list(reports[0]["claim_basis"].values())[0]["evidence"] == ["E1"]
        graph = load_task_graph(tx, CASE, tx.execution(CASE)[0])
        ids = graph.relation_ids()
        relations = {r.ref: r for r in graph.relations}
        assert [relations[ids[k]].relation for k in ("rel:1", "rel:2", "rel:3", "rel:4")] == [
            "GROUNDS", "SUPPORTS", "GROUNDS", "REFUTES"]
        assert ids["rel:2"] in graph.retracted
        assert {ids["rel:1"], ids["rel:4"]} <= {r.ref for r in graph.active_relations}
        assert len([e for e in events if e["kind"] == "relation_retracted"]) == 1


async def test_execution_facts_and_recovery_in_journey(tmp_path, monkeypatch):
    import pytest
    from anthill.context.feedback import repetition_feedback
    from anthill.host import loop, runtime
    from anthill.infrastructure.storage.sqlite_store import DomainTransaction

    store = SQLiteDomainStore(tmp_path / "effects-journey.db")
    turns = Counter()
    captured = []
    run, end_turn = runtime.run_case, DomainTransaction.end_turn

    def interrupted(tx, case, turn):
        actions = tx.actions(case, turn)
        if not captured and len(actions) == 3 and all(a["name"] == "update_claim" for a in actions):
            captured.extend(actions)
            raise RuntimeError("interrupt after committed actions")
        return end_turn(tx, case, turn)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(DomainTransaction, "end_turn", interrupted)
            with pytest.raises(RuntimeError, match="interrupt after committed actions"):
                await run(db, case, **kwargs)
        with SQLiteDomainStore(db.path).transaction(write=False) as tx:
            assert not tx.turn(case, captured[0]["turn"])[2]
            assert list(tx.actions(case, captured[0]["turn"])) == captured
        return await run(SQLiteDomainStore(db.path), case, **(kwargs | {"recover": True}))

    monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                create = ("update_hypothesis", {"hypotheses": [{"mechanism": "fault A"}]})
                return [RECORD_SAMPLE, create, create]
            if n == 2:
                basis = ("update_hypothesis", {"hypotheses": [{"ref": "H1@1", "sources": ["E1"]}]})
                return [basis, basis]
            if n == 3:
                return [("update_hypothesis", {"hypotheses": [{"ref": "H1@1", "mechanism": "fault B"}]}),
                        ("update_hypothesis", {"hypotheses": [{"ref": "H1@1", "mechanism": "stale"}]})]
            if n == 4:
                return [("request", {"receiver": HVA, "hypothesis": "H1@2", "references": ["E1"]}), WAIT]
            return [WAIT]
        if n == 1:
            return [("update_claim", {"claims": [{"statement": "observed", "sources": ["E1"],
                "relations": [{"target": "H1@2", "relation": "SUPPORTS", "reason": "observed"}]}]})]
        if n == 2:
            return [("retract_relation", {"relation_ref": "rel:3", "reason": "wrong direction"}),
                    ("retract_relation", {"relation_ref": "rel:3", "reason": "wrong direction"})]
        if n == 3:
            direction = ("update_claim", {"claims": [{"ref": "C1@1", "relations": [
                {"target": "H1@2", "relation": "REFUTES", "reason": "observed"}]}]})
            return [direction, direction, ("update_claim", {"claims": [
                {"statement": "valid", "sources": ["E1"]},
                {"statement": "invalid", "sources": ["E999"]}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with SQLiteDomainStore(store.path).transaction() as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("kind") == "action"]
        hypotheses = [a for a in actions if a["name"] == "update_hypothesis"]
        claims = [a for a in actions if a["name"] == "update_claim"]
        retractions = [a for a in actions if a["name"] == "retract_relation"]
        for group, expected in ((hypotheses, [True, False, True, False, True, False]),
                                (claims, [True, True, False, False]),
                                (retractions, [True, False])):
            assert [a["runtime_facts"]["cognition_changed"] for a in group] == expected
            assert [recovery_progress(a) for a in group] == expected
        assert [a["feedback"]["status"] for a in claims] == ["RECORDED", "RECORDED", "UNCHANGED", "FAILED"]
        assert [a["feedback"]["status"] for a in retractions] == ["RETRACTED", "UNCHANGED"]
        assert claims[1:] == captured
        assert len({a["turn"] for a in captured}) == 1
        assert len({a["ordinal"] for a in captured}) == 3
        for action in captured:
            assert loop.dispatch(tx, CASE, action["turn"], action["ordinal"],
                                 roles=None, authorize=None, resolve=None) == action
        assert len([e for e in events if e["kind"] == "relation_retracted"]) == 1
        commits = [e for e in events if e["kind"] == "cognition_committed"]
        assert {claim["statement"] for e in commits for claim in e["payload"]["claims"]} == {"observed"}

        def repetition(action):
            reply = tx.turn(CASE, action["turn"])[1]
            call = reply["tool_calls"][action["ordinal"]]
            history, journal = [], []
            for i in range(3):
                event = {**action, "turn": str(i), "ordinal": 0}
                history.append((dict(tool_calls=[call]), [event]))
                journal.append(event)
            return repetition_feedback(history, journal=journal, actor=action["actor"])

        assert repetition(hypotheses[0]) is None
        assert repetition(hypotheses[1])["count"] == 3
        assert repetition(claims[-1])["count"] == 3
        assert repetition(retractions[-1])["count"] == 3
