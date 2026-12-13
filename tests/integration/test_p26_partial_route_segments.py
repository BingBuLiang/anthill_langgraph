"""Reported route candidates on the actual native wire do not create observed forwarding."""

from anthill.contracts.enums import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_ca_a_structural_discovery import DEVICE, ROUTE, query, read, run_captures
from test_runtime_evaluation import CASE, WAIT


def path(routing_context):
    return query("FIND_PATH", path_query={
        "kind": "ROUTE_CANDIDATE", "routing_context": routing_context, "destination": "203.0.113.5",
        "start": {"object_type": "DEVICE", "identity": {"device": DEVICE}},
    })


async def test_named_route_context_keeps_partial_candidate_out_of_forwarding_authority(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "path.db")
    step = 0
    seen = {}

    def respond(context):
        nonlocal step
        step += 1
        if step == 1:
            return [read("ip route")]
        if step == 2:
            return [path("main"), path("unobserved-vrf")]
        if step == 3:
            observed, absent = context["workbench"]["feedback"]
            local = observed["result"]["path_result"]
            assert local["completeness"] == "PARTIAL"
            assert not local.get("paths")
            assert local.get("operational_status", "UNVERIFIED") == "UNVERIFIED"
            [candidate] = local["route_candidates"]
            assert candidate["report"]["observer"] == DEVICE
            assert candidate["report"]["routing_context"] == "main"
            assert candidate["report"]["next_hop"] == "192.0.2.1"
            assert candidate["observation_refs"]
            seen["report"] = candidate["report_ref"]
            no_path = absent["result"]["path_result"]
            assert no_path.get("completeness", "UNKNOWN") == "UNKNOWN"
            assert not no_path.get("route_candidates") and not no_path.get("paths")
        return [WAIT]

    result, _, reads = await run_captures(store, monkeypatch, respond, {DEVICE: {"ip route": ROUTE}})
    assert result.status is CaseStatus.STOPPED and reads == [(DEVICE, "ip route")]
    with store.transaction(write=False) as tx:
        topology = tx.topology(CASE)
        assert seen["report"] in topology.edges
        assert not any(edge.relation_type in {"FLOW_TRANSITION", "ACTUAL_FORWARDING"}
                       for edge in topology.edges.values())
