"""Topology observations are not proof of forwarding or inferred end-to-end behavior."""

from collections import Counter

from test_p4_a_2_vertical_slices import RecordEnvironment, read
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_positive_local_observation_does_not_create_data_plane_paths(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "paths.db")
    environment = RecordEnvironment()
    counts = Counter()

    def respond(ctx):
        counts[GDA] += 1
        n = counts[GDA]
        if n == 1:
            return [read()]
        if n == 2:
            [observation] = ctx["workbench"]["feedback"]
            assert observation["outcome"] == "EXECUTED", observation
            start = {"object_type": "DEVICE", "identity": {"device": "EXAMPLE"}}
            return [
                (
                    "query_topology",
                    {"mode": "FIND_PATH", "path_query": {"kind": kind, "start": start}},
                )
                for kind in ("DATA_OBSERVED", "DATA_DERIVED")
            ]
        if n == 3:
            feedback = ctx["workbench"]["feedback"]
            assert len(feedback) == 2
            for event in feedback:
                assert event["outcome"] == "EXECUTED", event
                result = event["result"]["path_result"]
                assert not result.get("paths") and not result.get("route_candidates")
                assert result["gaps"][0]["reason"] == "CAPABILITY_GAP"
        return [WAIT]

    await diagnose(store, monkeypatch, respond, environment=environment)
    assert len(environment.adapter.calls) == 1
    with store.transaction(write=False) as tx:
        assert tx.observations(CASE) and tx.evidence(CASE)
        assert not any(
            e.relation_type == "FLOW_TRANSITION" for e in tx.topology(CASE).edges.values()
        )
