"""Unavailable graph dependencies at the actual model-input boundary."""

import json
from collections import Counter

import pytest

from anthill.context import projection
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph
from test_runtime_evaluation import CASE, GDA, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose


@pytest.mark.parametrize("hidden", ["source", "relation"])
async def test_unavailable_dependencies_use_only_visible_public_ids(tmp_path, monkeypatch, hidden):
    store = SQLiteDomainStore(tmp_path / "unavailable.db")
    turns, submitted = Counter(), []
    original = projection.project_knowledge
    secret = {}

    def restricted(role, **kwargs):
        state = kwargs["state"]
        ids = state.communication_ids()
        relations = state.relation_ids()
        if "C1" in ids and "rel:2" in relations:
            secret.update(source=ids["C1"], relation=relations["rel:2"])
            forbidden = f'{secret["source"]}@1' if hidden == "source" else secret["relation"]
            can_view = kwargs["can_view"]
            kwargs["can_view"] = lambda pin: pin != forbidden and can_view(pin)
        return original(role, **kwargs)

    monkeypatch.setattr(projection, "project_knowledge", restricted)

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE, ("update_hypothesis", {"hypotheses": [{"mechanism": "fault"}]})]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1@1", "references": ["E1"]}), WAIT]
            return [WAIT]
        if n == 1:
            return [("update_claim", {"claims": [{"statement": "source", "sources": ["E1"]}]})]
        if n == 2:
            return [("update_claim", {"claims": [{"statement": "target", "sources": ["C1@1"]}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=submitted)
    contexts = [json.loads(body["messages"][-1]["content"]) for body in submitted]
    views = [c["projection"]["cognition"] for c in contexts if c["capability"] == HVA
             and c["projection"]["cognition"]["unavailable_dependencies_of"]]
    assert views and secret
    view = views[-1]
    assert view["unavailable_dependencies_of"] == ["C2@1"]
    assert "C2@1" in {n["version_ref"] for n in view["nodes"]}
    assert "rel:2" not in {r["ref"] for r in view["relations"]}
    assert secret["relation"] not in json.dumps(view)
    if hidden == "source":
        assert secret["source"] not in json.dumps(view)
        assert "C1@1" not in json.dumps(view)


@pytest.mark.parametrize("cycle", [False, True])
async def test_lost_root_or_unrooted_cycle_is_limited_in_model_input(tmp_path, monkeypatch, cycle):
    store = SQLiteDomainStore(tmp_path / "cycle.db")
    turns, submitted = Counter(), []

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE, ("update_hypothesis", {"hypotheses": [{"mechanism": "fault"}]})]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1@1", "references": ["E1"]}), WAIT]
            return [WAIT]
        if n == 1:
            return [("update_claim", {"claims": [{"statement": "first", "sources": ["E1"]}]})]
        if n == 2:
            return [("update_claim", {"claims": [{"statement": "second", "sources": ["C1@1"]}]})]
        if n == 3 and cycle:
            return [("update_claim", {"claims": [{"ref": "C1@1", "sources": ["C2@1"]}]})]
        if n == (4 if cycle else 3):
            return [("retract_relation", {"relation_ref": "rel:1", "reason": "withdrawn"})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=submitted)
    contexts = [json.loads(body["messages"][-1]["content"]) for body in submitted]
    views = [c["projection"]["cognition"] for c in contexts if c["capability"] == HVA]
    view = views[-1]
    assert set(view["unavailable_dependencies_of"]) == ({"C1@1", "C2@1"} if cycle else {"C2@1"})
    absent = ("rel:1", "rel:2", "rel:3") if cycle else ("rel:1", "rel:2")
    assert set(absent).isdisjoint(r["ref"] for r in view["relations"])
    with store.transaction(write=False) as tx:
        state = load_task_graph(tx, CASE, tx.execution(CASE)[0])
        internal = state.relation_ids()
        assert all(internal[ref] not in json.dumps(view) for ref in absent)
