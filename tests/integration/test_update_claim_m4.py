"""Runtime regression for native claim updates."""
from collections import Counter

import pytest

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from test_runtime_evaluation import CASE, FACT, GDA, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose


async def test_update_claim_runtime_versions_and_atomic_failure(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "claims.db")
    turns = Counter()
    menus = []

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
            return [("update_claim", {"claims": [{"ref": "C1@1", "sources": ["E1"]}]})]
        if n == 3:
            return [("update_claim", {"claims": [{"ref": "C1@1", "statement": "changed", "sources": ["E1"]},
                                                 {"statement": "bad", "sources": ["E999"]}]})]
        if n == 4:
            return [("update_claim", {"claims": [{"ref": "C1@1", "statement": "changed", "sources": ["E1"]}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, menus=menus)
    with store.transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE) if e.get("name") == "update_claim"]
        assert [a["feedback"]["status"] for a in actions] == ["RECORDED", "UNCHANGED", "FAILED", "RECORDED"]
        assert [actions[i]["feedback"]["claims"] for i in (0, 1, 3)] == [["C1@1"], ["C1@1"], ["C1@2"]]
        assert actions[2]["feedback"]["errors"][0]["path"] == "claims[1].sources[0]"


async def test_retracted_basis_cannot_support_or_be_reactivated(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "retracted.db")
    turns = Counter()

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
            return [("retract_relation", {"relation_ref": "rel:1", "reason": "incorrect basis"})]
        if n == 3:
            return [("update_claim", {"claims": [{"ref": "C1@1", "relations": [
                {"target": "H1@1", "relation": "SUPPORTS", "reason": "observed"}]}]})]
        if n == 4:
            return [("update_claim", {"claims": [{"ref": "C1@1", "sources": ["E1"]}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        retract = [e for e in events if e.get("name") == "retract_relation"]
        actions = [e for e in events if e.get("name") == "update_claim"]
        assert retract[0]["feedback"] == {"status": "RETRACTED"}
        assert [a["feedback"]["status"] for a in actions] == ["RECORDED", "FAILED", "UNCHANGED"]
        assert actions[1]["feedback"]["errors"][0]["path"] == "claims[0].relations[0]"
        assert "inactive" in actions[2]["feedback"]["message"]
        commits = [e for e in events if e["kind"] == "cognition_committed" and e["payload"]["claims"]]
        assert not any(r["relation"] == "SUPPORTS" for e in commits for r in e["payload"]["relations"])


@pytest.mark.parametrize("kind", ["SUPPORTS", "REFUTES"])
async def test_direction_relation_does_not_replace_claim_ground(tmp_path, monkeypatch, kind):
    store = SQLiteDomainStore(tmp_path / "supports-not-ground.db")
    turns = Counter()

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
                {"statement": "second", "sources": ["E1"]}]})]
        if n == 2:
            return [("update_claim", {"claims": [{"ref": "C2@1", "relations": [
                {"target": "C1@1", "relation": kind, "reason": "related"}]}]})]
        if n == 3:
            return [("retract_relation", {"relation_ref": "rel:1", "reason": "invalid source"})]
        if n == 4:
            return [("update_claim", {"claims": [{"ref": "C1@1", "relations": [
                {"target": "H1@1", "relation": "SUPPORTS", "reason": "related"}]}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("name") == "update_claim"]
        assert [a["feedback"]["status"] for a in actions] == ["RECORDED", "RECORDED", "FAILED"]
        assert "factual source" in actions[-1]["feedback"]["errors"][0]["message"]
        assert [e for e in events if e.get("name") == "retract_relation"][0]["feedback"]["status"] == "RETRACTED"


@pytest.mark.parametrize("kind", ["SUPPORTS", "REFUTES"])
async def test_direct_evidence_relations_are_atomic_and_native(tmp_path, monkeypatch, kind):
    store = SQLiteDomainStore(tmp_path / "direct.db")
    turns = Counter()
    menus = []
    relation = {"source": "E1", "target": "H1@1", "relation": kind, "reason": "observed"}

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
            return [("update_claim", {"claims": [{"statement": "fact", "sources": ["E1"]}],
                                      "relations": [relation, {**relation, "source": "E999"}]})]
        if n == 2:
            return [("update_claim", {"relations": [relation]})]
        if n == 3:
            return [("update_claim", {"relations": [relation]})]
        if n == 4:
            return [("update_claim", {"relations": [{**relation, "target": "H2@1"}]})]
        if n == 5:
            return [("update_claim", {"relations": [{**relation, "source": "C1@1"}]})]
        if n == 6:
            return [("update_claim", {"relations": [{**relation, "target": "H1"}]})]
        if n == 7:
            return [("update_claim", {"relations": [{**relation, "target": "H1@2"}]})]
        if n == 8:
            return [("update_claim", {"relations": [{**relation, "relation": "GROUNDS"}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, menus=menus)
    assert all("record_claims" not in menu for menu in menus)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        actions = [e for e in events if e.get("name") == "update_claim"]
        assert [a["feedback"]["status"] for a in actions] == ["FAILED", "RECORDED", "UNCHANGED", "FAILED", "FAILED", "FAILED", "FAILED", "FAILED"]
        assert actions[0]["feedback"]["errors"][0]["path"] == "relations[1].source"
        assert "observation_id" not in actions[0]["feedback"]["errors"][0]
        assert "line_ranges" not in actions[0]["feedback"]["errors"][0]
        assert actions[1]["feedback"]["relations_added"] == 1
        assert actions[2]["feedback"]["relations_added"] == 0
        assert actions[3]["feedback"]["errors"][0]["path"] == "relations[0].target"
        assert actions[4]["feedback"]["errors"][0]["path"] == "relations[0].source"
        assert all(action["feedback"]["errors"][0]["path"] == "relations[0].target" for action in actions[5:7])
        assert actions[7]["feedback"]["errors"][0]["path"] == "relations[0].relation"
        commits = [e for e in events if e["kind"] == "cognition_committed" and e["payload"]["producer"]["role"] == HVA]
        assert len(commits) == 2
        assert all(not e["payload"]["claims"] for e in commits)
        [edge] = commits[0]["payload"]["relations"]
        assert edge["source"]["ref"] == "E1" and edge["relation"] == kind
        assert edge["citation_receipt_ids"]
        from anthill.host import loop
        from anthill.reasoning.tools import recover_cognition
        assert loop.dispatch(tx, CASE, actions[1]["turn"], actions[1]["ordinal"],
                             roles=None, authorize=None, resolve=None) == actions[1]
        graph = recover_cognition(tx, CASE)["T0"]
        assert any(row.source.ref == "E1" and row.relation == kind for row in graph.relations)
        from anthill.reasoning.provenance import trace
        hypothesis = graph.hypothesis_refs[0]
        target = graph.hypothesis(hypothesis)
        from anthill.reasoning.records import BoundRef
        ancestry = trace(graph, BoundRef(ref=target.ref, version=target.version),
                         material=lambda ref: ref if ref == "E1" else None)
        assert any(row.source.ref == "E1" and row.relation == kind for row in ancestry.relations)


async def test_direct_evidence_requires_full_content(tmp_path, monkeypatch):
    from test_factual_grounding import pressure

    store = SQLiteDomainStore(tmp_path / "unread.db")
    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store, data=b"first\nsecond\nthird\nfourth\n")
                return [("record_evidence", {"observation_id": "O1", "line_ranges": [[2, 3]]}),
                        ("update_hypothesis", {"hypotheses": [{"mechanism": "fault"}]})]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1", "references": [FACT]}), WAIT]
            return [WAIT]
        if n == 1:
            from anthill.host.budget import BudgetResource, reserve_tool
            with store.transaction() as tx:
                remaining = tx.budget(CASE)[1].available(BudgetResource.ARCHIVE_SCAN_BYTES)
                if remaining:
                    reserve_tool(tx, CASE, {BudgetResource.ARCHIVE_SCAN_BYTES: remaining},
                                 "test-exhaust-scan", settle=True)
                assert tx.budget(CASE)[1].available(BudgetResource.ARCHIVE_SCAN_BYTES) == 0
            return [("update_claim", {"relations": [{"source": "E1", "target": "H1@1",
                "relation": "REFUTES", "reason": "observed"}]})]
        if n == 2:
            return [("update_claim", {"relations": [{"source": "E1", "target": "H1@1",
                "relation": "REFUTES", "reason": "observed again"}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, provider_options=pressure(HVA))
    with store.transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE) if e.get("name") == "update_claim"]
        assert len(actions) == 2
        from anthill.host.budget import BudgetResource
        ledger = tx.budget(CASE)[1]
        assert ledger.available(BudgetResource.ARCHIVE_SCAN_BYTES) <= 26
        assert all(a["feedback"] == actions[0]["feedback"] for a in actions)
        action = actions[0]
        assert action["feedback"]["status"] == "FAILED"
        assert action["feedback"]["errors"][0]["path"] == "relations[0].source"
        assert "inspect_evidence" in action["feedback"]["errors"][0]["message"]
        assert action["feedback"]["errors"][0]["observation_id"] == "O1"
        assert action["feedback"]["errors"][0]["line_ranges"] == [[2, 3]]
        assert not any(e["kind"] == "cognition_committed" and e["payload"]["producer"]["role"] == HVA
                       for e in tx.diagnosis_events(CASE))
