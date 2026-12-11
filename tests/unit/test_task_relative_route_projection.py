from anthill.case.context_pack import _select_relation_groups
from anthill.contracts.claims import ObjectRef
from anthill.contracts.relations import RouteNextHopRef, object_fingerprint
from anthill.contracts.scoping import TopologySupport
from anthill.network.topology_query import EdgeQuery, EdgeUse, TopologySelection, edge_detail


def report(index, device, vrf, prefix, via, *, valid="CURRENT"):
    left = ObjectRef(object_type="DEVICE", identity={"device":device})
    right = RouteNextHopRef(kind="RIB_NEXT_HOP", observer=device, routing_context=vrf,
                            prefix=prefix, next_hop=via)
    ref = f"edge:{index}"
    row = EdgeUse(TopologySupport(edge_ref=ref, origin="OBSERVATION_DERIVED",
                                  applicability=valid, observation_refs=(f"obs:{index}",)),
                  ("ROUTE_NEXT_HOP", object_fingerprint(left), object_fingerprint(right)),
                  left,right,(),left,right,{}, {})
    return EdgeQuery(edge_detail([row], (), ()), (row,))


def test_alternatives_remain_scoped_and_sparse_without_global_route_or_nat_inference():
    # No live identities, all examples from RFC 5737. One unknown lookup
    # instance cannot legitimately turn these into one forwarding table.
    groups = (
        report("a", "CE", "blue", "203.0.113.0/24", "192.0.2.1"),
        report("b", "CE", "blue", "203.0.113.0/24", "192.0.2.2"),
        report("local-transit", "CE", "blue", "192.0.2.0/24", "192.0.2.7"),
        report("different-vrf-transit", "CE", "red", "192.0.2.0/24", "192.0.2.9"),
        report("different-observer-transit", "PE", "blue", "192.0.2.0/24", "192.0.2.8"),
        report("red", "CE", "red", "203.0.113.0/24", "198.51.100.1"),
        report("other-default", "NOT-INVESTIGATED", "blue", "0.0.0.0/0", "198.51.100.12"),
        report("explicit", "PE", "green", "198.51.100.0/24", "192.0.2.8"),
        report("expired", "CE", "blue", "0.0.0.0/0", "192.0.2.6", valid="INVALIDATED"),
    )
    items = _select_relation_groups(TopologySelection(groups), {"ce"}, {"edge:explicit","edge:expired"},
                                    {"obs:red"}, {"203.0.113.7"}, research=True,
                                    task_hints={"203.0.113.7"}, observers={"ce"},
                                    acquired={"edge:different-vrf-transit","edge:different-observer-transit"},
                                    route_scopes={("ce","blue",None)})
    ids = [g.summary.id for g in items]
    assert ids[0] == "edge:explicit"
    assert set(ids) == {"edge:explicit","edge:a","edge:b","edge:red","edge:local-transit"}
    assert max(ids.index("edge:a"),ids.index("edge:b")) < ids.index("edge:red")
    assert {g.summary.target_object.routing_context for g in items} == {"green","blue","red"}
    assert all(g.summary.basis == "REPORTED" and g.summary.resolution == "UNRESOLVED" for g in items)
    assert all(not g.summary.binding_refs and not g.summary.resolves for g in items)
