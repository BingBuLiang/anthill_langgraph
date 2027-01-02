"""Runtime regression for native claim updates."""
from collections import Counter

import pytest

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from test_runtime_evaluation import CASE, FACT, GDA, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose


async def test_update_claim_runtime_versions_and_partial_failure(tmp_path, monkeypatch):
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
            return [("read_evidence", {"evidence_id": FACT})]
        n -= 1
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
        assert [a["feedback"]["status"] for a in actions] == ["RECORDED", "UNCHANGED", "PARTIAL_SUCCESS", "FAILED"]
        assert [actions[i]["feedback"]["claims"] for i in (0, 1, 2)] == [["C1@1"], ["C1@1"], ["C1@2"]]
        assert actions[2]["feedback"]["errors"][0]["path"] == "claims[1].sources[0]"
        assert actions[3]["feedback"]["errors"][0]["current_ref"] == "C1@2"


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
            return [("read_evidence", {"evidence_id": FACT})]
        n -= 1
        if n == 1:
            return [("update_claim", {"claims": [{"statement": "observed state", "sources": ["E1"]}]})]
        if n == 2:
            [claim] = ctx["projection"]["cognition"]["other_claims"]
            [source] = claim["sources"]
            assert source["ref"] == "E1" and source["relation_ref"] == "rel:1"
            return [("retract_relation", {"relation_ref": source["relation_ref"],
                                          "reason": "incorrect basis"})]
        if n == 3:
            [claim] = ctx["projection"]["cognition"]["other_claims"]
            assert claim["ref"] == "C1@1" and not claim.get("sources")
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
            return [("read_evidence", {"evidence_id": FACT})]
        n -= 1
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
async def test_direct_evidence_relations_are_independent_and_native(tmp_path, monkeypatch, kind):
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
            return [("read_evidence", {"evidence_id": FACT})]
        n -= 1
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
        assert [a["feedback"]["status"] for a in actions] == ["PARTIAL_SUCCESS", "UNCHANGED", "UNCHANGED", "FAILED", "FAILED", "FAILED", "FAILED", "FAILED"]
        assert actions[0]["feedback"]["errors"][0]["path"] == "relations[1].source"
        assert "observation_id" not in actions[0]["feedback"]["errors"][0]
        assert "line_ranges" not in actions[0]["feedback"]["errors"][0]
        assert actions[0]["feedback"]["relations_added"] == 2
        assert actions[1]["feedback"]["relations_added"] == 0
        assert actions[2]["feedback"]["relations_added"] == 0
        assert actions[3]["feedback"]["errors"][0]["path"] == "relations[0].target"
        assert actions[4]["feedback"]["errors"][0]["path"] == "relations[0].source"
        assert actions[4]["feedback"]["errors"][0]["reference"] == "C1@1"
        assert "nested relations" in actions[4]["feedback"]["errors"][0]["message"]
        assert all(action["feedback"]["errors"][0]["path"] == "relations[0].target" for action in actions[5:7])
        assert actions[7]["feedback"]["errors"][0]["path"] == "relations[0].relation"
        commits = [e for e in events if e["kind"] == "cognition_committed" and e["payload"]["producer"]["role"] == HVA]
        assert len(commits) == 3
        assert len(commits[0]["payload"]["claims"]) == 1
        assert all(not e["payload"]["claims"] for e in commits[1:])
        [edge] = commits[1]["payload"]["relations"]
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
        assert "read_evidence" in action["feedback"]["errors"][0]["message"]
        assert action["feedback"]["errors"][0]["observation_id"] == "O1"
        assert action["feedback"]["errors"][0]["line_ranges"] == [[2, 3]]
        assert not any(e["kind"] == "cognition_committed" and e["payload"]["producer"]["role"] == HVA
                       for e in tx.diagnosis_events(CASE))


async def test_partial_claim_graph_on_wire_and_replay(tmp_path, monkeypatch):
    from unittest.mock import patch

    from anthill.evidence import delivery
    from anthill.host import loop
    from anthill.host.legacy_contract import diagnostic_progress
    from anthill.reasoning import tools
    from anthill.reasoning.tools import recover_cognition

    commit = tools.commit_cognition
    reads = []

    def measured_commit(*args, **kwargs):
        with patch.object(delivery, "read_attempts", wraps=delivery.read_attempts) as attempts:
            result = commit(*args, **kwargs)
            reads.append(attempts.call_count)
            return result

    monkeypatch.setattr(tools, "commit_cognition", measured_commit)
    store = SQLiteDomainStore(tmp_path / "partial.db")
    turns = Counter()
    wires = []

    def link(target, kind="SUPPORTS"):
        return {"target": target, "relation": kind, "reason": "observed"}

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE,
                        ("update_hypothesis", {"hypotheses": [{"mechanism": "fault"}]}),
                        ("update_hypothesis", {"hypotheses": [{"mechanism": "outside assignment"}]})]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1@1", "references": [FACT]}), WAIT]
            return [WAIT]
        if n == 1:
            tool = next(t["function"] for t in wires[-1]["tools"] if t["function"]["name"] == "update_claim")
            assert tool["parameters"]["properties"]["claims"]["maxItems"] == 8
            assert "local:name" in tool["description"]
            return [("read_evidence", {"evidence_id": FACT})]
        if n == 2:
            return [("update_claim", {"claims": [
                {"name": "combined", "statement": "combined", "sources": ["local:a", "local:b"],
                 "relations": [link("H1@1"), link("H2@1"), link("local:a", "REFUTES")]},
                {"name": "a", "statement": "a", "sources": ["E1"], "relations": [link("local:b")]},
                {"name": "b", "statement": "b", "sources": ["local:a", "E1"]},
                {"name": "bad", "statement": "bad", "sources": ["E1", "E999"]},
                {"name": "later", "statement": "later", "sources": ["local:bad", "local:a"]},
                {"statement": "blocked", "sources": ["local:later"]},
                {"statement": None, "sources": ["E1"]},
            ]})]
        view = ctx["projection"]
        result = view["feedback"][0]
        graph = view["cognition"]
        assert graph["focus"] == graph["hypotheses"][0]["ref"] == "H1@1"
        assert graph["other_hypotheses"][0]["ref"] == "H2@1"
        assert "nodes" not in graph and "relations" not in graph
        pins, edges = [], []

        def visit(node):
            if "statement" in node or "mechanism" in node:
                pins.append(node["ref"])
            fields = {"sources": "GROUNDS", "supported_by": "SUPPORTS", "refuted_by": "REFUTES"}
            for field, kind in fields.items():
                for child in node.get(field, ()):
                    edges.append((child["ref"], node["ref"], kind))
                    visit(child)

        for root in graph["hypotheses"] + graph["other_hypotheses"] + graph["other_claims"]:
            visit(root)
        assert len(pins) == len(set(pins))
        if n == 3:
            assert result["status"] == "PARTIAL_SUCCESS"
            assert result["claims"] == ["C1@1", "C2@1", "C3@1"]
            assert [x["status"] for x in result["items"]] == [
                "SUCCESS", "SUCCESS", "SUCCESS", "FAILED", "BLOCKED", "BLOCKED", "FAILED"]
            assert result["items"][0]["ref"] == "C1@1" and result["items"][0]["name"] == "combined"
            assert [r["status"] for r in result["items"][0]["relations"]] == ["SUCCESS", "FAILED", "SUCCESS"]
            assert any("authorized scope" in e["message"] for e in result["errors"])
            assert {e["path"] for e in result["errors"]} == {
                "claims[0].relations[1].target", "claims[3].sources[1]", "claims[4].sources[0]",
                "claims[5].sources[0]", "claims[6].statement"}
            assert set(pins) == {"H1@1", "H2@1", "C1@1", "C2@1", "C3@1"}
            assert len(edges) == 8
            assert set(edges) == {
                ("E1", "C2@1", "GROUNDS"), ("E1", "C3@1", "GROUNDS"), ("C2@1", "C3@1", "GROUNDS"),
                ("C2@1", "C1@1", "GROUNDS"), ("C3@1", "C1@1", "GROUNDS"), ("C1@1", "H1@1", "SUPPORTS"),
                ("C1@1", "C2@1", "REFUTES"), ("C2@1", "C3@1", "SUPPORTS")}
            return [("update_claim", {"claims": [
                {"ref": "C2@1", "sources": ["C1@1"]},
                {"ref": "C3@1", "statement": "invalid edit", "sources": ["E999"]},
                {"statement": "fixed", "sources": ["C1@1", "E1"]},
            ]})]
        if n == 4:
            assert result["claims"] == ["C4@1"]
            assert set(pins) == {"H1@1", "H2@1", "C1@1", "C2@1", "C3@1", "C4@1"}
            assert any("circular" in e["message"] for e in result["errors"])
            return [("update_claim", {"claims": [
                {"ref": "C1@1", "relations": [link("H1@1"), link("H1@2")]},
                {"statement": "invalid", "sources": ["local:a"]},
            ]})]
        assert result["status"] == "PARTIAL_SUCCESS" and result["items"][0]["status"] == "UNCHANGED"
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    # Two hypotheses, two batches citing E1 (including retries), then a link-only edit.
    assert reads == [0, 0, 1, 1, 0]
    with store.transaction(write=False) as tx:
        actions = [e for e in tx.diagnosis_events(CASE) if e.get("name") == "update_claim"]
        assert [diagnostic_progress(e) for e in actions] == [True, True, False]
        first = actions[0]
        assert loop.dispatch(tx, CASE, first["turn"], first["ordinal"],
                             roles=None, authorize=None, resolve=None) == first
        assert len(recover_cognition(tx, CASE)["T0"].claims) == 4
