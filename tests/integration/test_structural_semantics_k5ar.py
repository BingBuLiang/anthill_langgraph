"""Typed structural semantics over actual SDK-delivered evidence windows."""

from types import SimpleNamespace

from test_runtime_evaluation import WAIT, diagnose
from test_structural_assertions_k4 import (
    SCOPING,
    StructuralEnvironment,
    archive_raw,
    assert_items,
    graph,
    item,
    records,
    restore,
)

from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_LLDP_NEIGHBORS

POLICY = HostPolicy(
    readable_devices=frozenset({"EXAMPLE", "OTHER"}),
    allowed_operations=frozenset({READ_LLDP_NEIGHBORS}),
)


async def test_open_notes_do_not_override_interface_state_or_imply_vrrp_absence(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "propositions.db")
    turn = 0

    def respond(ctx):
        nonlocal turn
        turn += 1
        if turn == 1:
            source = archive_raw(
                store, text="EXAMPLE interface eth0 is UP.\n"
                "EXAMPLE eth0 report did not list address failover.\n",
            )
            return [restore(source)]
        if turn == 2:
            [feedback] = ctx["workbench"]["feedback"]
            pin = feedback["result"]["material_ref"]
            return [assert_items(
                item(pin),
                item(pin, attributes={"physical_state": "down"}),
                item(pin, attributes={"failover_note": "Not reported in this capture."},
                     reason="The capture explicitly describes its limited coverage."),
            )]
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, root=SCOPING,
        environment=StructuralEnvironment(), host_policy=POLICY, allow_model_raw_output=True,
    )
    [submission] = records(store, "assert_structure")
    initial, contrary, note = submission["result"]["assertions"]
    assert initial["outcome"] == note["outcome"] == "WRITTEN"
    assert contrary["outcome"] == "INSUFFICIENT_BASIS"
    [node] = [node for node in graph(store).nodes.values()
              if node.object.identity.get("name") == "eth0"]
    assert node.attributes["open:failover_note"] == "Not reported in this capture."
    assert node.attributes.get("physical_state") != "down"
    assert "open:vrrp_configured" not in node.attributes and not graph(store).edges


async def test_route_mirrors_rejected_but_two_sided_interpretation_keeps_both_sources(
    tmp_path, monkeypatch,
):
    store = SQLiteDomainStore(tmp_path / "relations.db")
    env = StructuralEnvironment()
    env.topology = SimpleNamespace(
        lab_name="records", devices=frozenset({"EXAMPLE", "OTHER"}), device_capabilities={},
    )
    saved = []
    turn = 0
    reason = "This records a limited comparison of separately sourced local descriptions."

    def respond(ctx):
        nonlocal turn
        turn += 1
        if turn == 1:
            local = archive_raw(store, "local", "EXAMPLE interface eth0 is UP.\n")
            peer = archive_raw(store, "peer", "OTHER interface eth0 is UP.\n", device="OTHER")
            return [restore(local), restore(peer)]
        if turn == 2:
            saved.extend(e["result"]["material_ref"] for e in ctx["workbench"]["feedback"])
            local, peer = saved
            return [assert_items(
                item(local),
                item(peer, subject="OTHER interface eth0"),
            )]
        if turn == 3:
            local, peer = saved
            return [assert_items(
                item(local, attributes={"default_route_next_hop": "192.0.2.1"}, reason=reason),
                item(local, attributes={"has_route_to_192_0_2_1": False}, reason=reason),
                item(local, attributes={"gateway_owner": "OTHER"}, reason=reason),
                {
                    "subject": "EXAMPLE interface eth0", "target": "OTHER interface eth0",
                    "relation": "shares_reported_service_context",
                    "attributes": {"interpretation_scope": "local reports only"},
                    "basis_refs": [local, peer], "reason": reason,
                },
            )]
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, root=SCOPING, environment=env, host_policy=POLICY,
        allow_model_raw_output=True,
    )
    _, submitted = records(store, "assert_structure")
    scores = submitted["result"]["assertions"]
    assert [e.get("code") for e in scores[:3]] == [
        "STRUCTURAL_ROUTE_REQUIRES_CANONICAL_KEY", "STRUCTURAL_ROUTE_REQUIRES_CANONICAL_KEY",
        "STRUCTURAL_GATEWAY_RELATION_REQUIRED",
    ]
    assert scores[3]["assurance"] == "GROUNDED_INTERPRETATION"
    assert scores[3]["basis_indices"] == [0, 1]
    topology = graph(store)
    [relation] = topology.edges.values()
    assert relation.relation_label == "open:shares_reported_service_context"
    for sources in (relation.sources, relation.attribute_sources["open:interpretation_scope"]):
        assert {ref for source in sources for ref in source.refs} == set(saved)
        assert all(source.validation is None for source in sources)
    forbidden = {
        "open:default_route_next_hop", "open:has_route_to_192_0_2_1", "open:gateway_owner",
    }
    assert all(forbidden.isdisjoint(node.attributes) for node in topology.nodes.values())
