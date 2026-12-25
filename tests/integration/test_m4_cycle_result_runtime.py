"""Result revalidation after a factual root of a Claim cycle is withdrawn."""
from collections import Counter

import pytest

from anthill.contracts.errors import DomainError
from anthill.host.history import material_delivered
from anthill.host.results import _result_binder, _revalidate, valid_saved_results
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph
from test_runtime_evaluation import CASE, GDA, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose, proposal


@pytest.mark.parametrize("independent", [False, True])
async def test_cycle_result_revalidation(tmp_path, monkeypatch, independent):
    store = SQLiteDomainStore(tmp_path / "cycle-result.db")
    turns = Counter()
    observations = []
    reports = []
    views = []

    def check_result():
        with store.transaction(write=False) as tx:
            actor = tx.execution(CASE)[0]
            state = load_task_graph(tx, CASE, actor)
            rows = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "result_proposed"]
            valid = list(valid_saved_results(tx, tx.get(CASE), actor, rows,
                                             topology_basis=lambda _: {}, check_output=None))
            error = None
            try:
                _revalidate(rows[0], _result_binder(tx, tx.get(CASE), actor, lambda _: {}, None), 0)
            except DomainError as exc:
                error = str(exc)
            observations.append((state, material_delivered(tx, CASE, actor), rows, valid, error))

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            reports.extend(e["message"]["message_id"] for e in ctx["events"]
                           if "verdict" in e.get("message", {}))
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE, ("update_hypothesis", {"hypotheses": [{
                    "mechanism": "A closed state prevents the operation.", "fault_targets": ["EXAMPLE"]}]})]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1@1", "references": ["E1"]}), WAIT]
            if n == 3:
                action = proposal("H1@1", reports)
                action[1]["relation_refs"] = ["rel:2", "rel:4" if independent else "rel:3"]
                return [action]
            if n == 4:
                check_result()
                return [("request", {"receiver": HVA, "hypothesis": "H1@1", "references": ["E1"]}), WAIT]
            if n == 5:
                views.append(ctx["projection"]["cognition"])
                check_result()
            return [WAIT]
        if ctx["inbound"] == ["Q1"]:
            if n == 1:
                return [("update_claim", {"claims": [{"statement": "first", "sources": ["E1"]}]})]
            if n == 2:
                return [("update_claim", {"claims": [{"statement": "second", "sources":
                    ["C1@1", "E1"] if independent else ["C1@1"]}]})]
            if n == 3:
                return [("update_claim", {"claims": [{"ref": "C1@1", "sources": ["C2@1"]}]})]
            if n == 4:
                return [("update_claim", {"claims": [{"statement": "independent review", "sources": ["E1"]}]})]
            return [("report", {"request_id": "Q1", "references": ["C3@1"],
                                "coverage": "FULL_MECHANISM", "verdict": "SUPPORTED", "reason": "verified"}), WAIT]
        if ctx["inbound"] == ["Q2"]:
            if n == 6:
                return [("retract_relation", {"relation_ref": "rel:1", "reason": "withdrawn"})]
            return [("report", {"request_id": "Q2", "references": [], "coverage": "PARTIAL",
                                "verdict": "UNDETERMINED", "reason": "checking"}), WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    assert len(observations) == 2
    before, after = observations
    assert len(before[2]) == len(before[3]) == 1
    ids = after[0].relation_ids()
    cycle = {ids["rel:2"], ids["rel:4" if independent else "rel:3"]}
    assert cycle <= before[1]
    assert cycle <= {edge.ref for edge in after[0].relations}
    assert cycle <= {edge.ref for edge in after[0].active_relations}
    assert ids["rel:1"] in after[0].retracted
    current = {edge.ref for edge in after[0].current_relations(lambda ref: ref if ref == "E1" else None)}
    assert (cycle <= current) is independent
    displayed = {row["ref"] for row in views[0]["relations"]}
    expected_refs = {"rel:2", "rel:4" if independent else "rel:3"}
    assert (expected_refs <= displayed) is independent
    assert expected_refs.isdisjoint(displayed) is (not independent)
    assert cycle.isdisjoint(current) is (not independent)
    assert bool(after[3]) is independent
    assert after[4] is None if independent else "RELATION_NOT_CURRENT_OR_DELIVERED" in after[4]
