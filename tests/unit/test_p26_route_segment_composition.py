"""Safety and bounds for the query-only downstream route-neighborhood view."""
from time import monotonic

import pytest

from anthill.contracts.claims import ObjectRef
from anthill.contracts.paths import PathQuery
from anthill.contracts.relations import RouteNextHopRef, object_fingerprint
from anthill.contracts.scoping import TopologyEdgeDetail, TopologySupport
from anthill.network.path_reconstruction import reconstruct_path
from anthill.network.topology_query import EdgeQuery, EdgeUse, TopologySelection


def _endpoint(device, name="u1"):
    return ObjectRef(object_type="INTERFACE", identity={"device": device, "name": name})


def _route(reporter, name, *, prefix="0.0.0.0/0", context="default", endpoint=None, resolve=None):
    report=RouteNextHopRef(kind="RIB_NEXT_HOP", observer=reporter, routing_context=context,
                           prefix=prefix, next_hop="192.0.2.1", out_interface="u1")
    source=_endpoint(reporter)
    target=endpoint or report
    ref=f"route:{name}"
    support=TopologySupport(
        edge_ref=ref, origin="OBSERVATION_DERIVED", applicability="CURRENT",
        observation_refs=(f"obs:{name}",), material_refs=(f"material:{name}",),
    )
    resolution=resolve or ("RESOLVED" if endpoint else "UNRESOLVED")
    bindings=(f"binding:{name}",) if endpoint else ()
    row=EdgeUse(support,("ROUTE_NEXT_HOP",object_fingerprint(source),object_fingerprint(target)),
                source,target,(),source,report,{}, {},binding_refs=bindings)
    return EdgeQuery(TopologyEdgeDetail(
        id=ref, relation_type="ROUTE_NEXT_HOP", source_object=source, target_object=target,
        reported_target=report if endpoint else None, resolution=resolution, basis="REPORTED",
        sources=(support,), binding_refs=bindings,
    ), (row,))


def _binding(name, source, endpoint, status="CURRENT", origin="OBSERVATION_DERIVED"):
    ref=f"binding:{name}"
    report=f"route:{name}"
    left=_endpoint(source)
    support=TopologySupport(
        edge_ref=ref, origin=origin, applicability=status,
        observation_refs=("obs:local","obs:remote"), material_refs=("hosts-visible",),
    )
    row=EdgeUse(support,("REFERENCE_BINDING",object_fingerprint(left),object_fingerprint(endpoint)),
                left,endpoint,(),left,endpoint,{}, {},resolves=report)
    return EdgeQuery(TopologyEdgeDetail(
        id=ref, relation_type="REFERENCE_BINDING", source_object=left, target_object=endpoint,
        basis="DERIVED", resolves=report, sources=(support,),
    ), (row,))


def _query(**kwargs):
    return PathQuery.model_validate({
        "kind":"ROUTE_CANDIDATE", "routing_context":"default","destination":"203.0.113.50",
        "start":{"object_type":"DEVICE","identity":{"device":"A"}},**kwargs,
    })


def test_independent_segments_preserve_remote_context_and_stop_on_device_recurrence():
    b,c=_endpoint("B"),_endpoint("C")
    edges=(
        _route("A","a",endpoint=b), _binding("a","A",b),
        _route("B","b",context="red",endpoint=c), _binding("b","B",c),
        _route("B","b-unknown",context="unknown"),
        _route("C","c",context="blue",endpoint=_endpoint("A")), _binding("c","C",_endpoint("A")),
        _route("D","unrelated"),
    )
    result=reconstruct_path(_query(),TopologySelection(edges),lambda _:None)
    assert result.completeness=="PARTIAL" and result.operational_status=="UNVERIFIED" and not result.paths
    assert [c.report_ref for c in result.route_candidates]==["route:a"]
    assert [(s.after_report_ref,s.candidate.report_ref,s.candidate.report.routing_context,s.continuity)
            for s in result.related_route_segments]==[
        ("route:a","route:b","red","LOOKUP_CONTEXT_UNVERIFIED"),
        ("route:b","route:c","blue","LOOKUP_CONTEXT_UNVERIFIED"),
    ]
    for kw in ({"max_hops":1},{"max_paths":1}):
        limited=reconstruct_path(_query(**kw),TopologySelection(edges),lambda _:None)
        assert limited.search_limited and len(limited.related_route_segments)<2
    timed=reconstruct_path(_query(),TopologySelection(edges),lambda _:None,deadline=monotonic()-1)
    assert timed.search_limited and not timed.related_route_segments


@pytest.mark.parametrize("issue",("none","stale","proposal","ambiguous","wrong-target"))
def test_no_cross_observer_expansion_without_a_current_canonical_identity_witness(issue):
    b=_endpoint("B")
    route=_route("A","a",endpoint=b,resolve="AMBIGUOUS" if issue=="ambiguous" else None)
    if issue=="stale":
        bind=_binding("a","A",b,status="STALE")
    elif issue=="proposal":
        bind=_binding("a","A",b,origin="AGENT_PROPOSED")
    elif issue=="wrong-target":
        bind=_binding("a","A",_endpoint("B","other"))
    else:
        bind=_binding("a","A",b)
    projection=TopologySelection((route,_route("B","b"),*((bind,) if issue!="none" else ())))
    result=reconstruct_path(_query(),projection,lambda _:None)
    assert result.completeness=="PARTIAL" and not result.paths and not result.related_route_segments
