import pytest

from anthill.context.cognition import incoming_relations
from anthill.reasoning.export import cognition_view
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.provenance import trace
from anthill.reasoning.records import BoundRef, Claim, CognitionCommit, Hypothesis, Producer, Relation


P = Producer(role="diagnosis.general", instance_handle="g")
C = BoundRef(ref="claim:c", version=1)
D = BoundRef(ref="claim:d", version=1)
H = BoundRef(ref="hyp:h", version=1)


def relation(source, target, kind="GROUNDS"):
    return Relation(source=source, target=target, relation=kind,
                    reason=None if kind == "GROUNDS" else "observed", producer=P)


def graph(extra=()):
    s = EpistemicState(case_id="case", task_id="task")
    e1 = BoundRef(ref="E1", version="E1")
    grounding = relation(e1, C)
    supports = relation(C, H, "SUPPORTS")
    refutes = relation(C, H, "REFUTES")
    commit = CognitionCommit(case_id="case", producer=P, invocation="turn", tool_call_id="1",
                             request_digest="digest", claims=(
                                 Claim(ref=C.ref, version=1, statement="c", producer=P),
                                 Claim(ref=D.ref, version=1, statement="d", producer=P)),
                             hypotheses=(Hypothesis(ref=H.ref, version=1, mechanism="h", producer=P),),
                             relations=(grounding, supports, refutes, *extra))
    s.record_cognition(commit)
    return s, grounding, supports, refutes


def material(ref):
    return ref if ref in {"E1", "E2"} else None


@pytest.mark.parametrize("alternative", [False, True])
def test_retraction_updates_current_relations_and_projection_but_keeps_history(alternative):
    extra = (relation(BoundRef(ref="E2", version="E2"), C),) if alternative else ()
    state, ground, support, refute = graph(extra)
    state.retract(ground.ref, "g", "withdrawn")
    current = {r.ref for r in state.current_relations(material)}
    assert (support.ref in current) is alternative
    assert (refute.ref in current) is alternative
    assert ground.ref not in current
    assert {support.ref, refute.ref, ground.ref} <= {r.ref for r in state.relations}
    assert {support.ref, refute.ref} <= {r.ref for r in state.active_relations}
    projected = {r.ref for r in incoming_relations(state, material)["hyp:h@1"]}
    assert (support.ref in projected) is alternative
    exported = {r["ref"] for r in cognition_view(state, lambda ref, _: material(ref))["relations"]}
    assert (support.ref in exported) is alternative
    current_trace = trace(state, H, material=material)
    assert (support.ref in {r.ref for r in current_trace.relations}) is alternative
    assert support.ref in {r.ref for r in trace(state, H, historical=True).relations}


def test_transitive_factual_basis_and_cycles():
    e2 = BoundRef(ref="E2", version="E2")
    state, ground, support, _ = graph((relation(D, C), relation(C, D), relation(e2, D)))
    state.retract(ground.ref, "g", "withdrawn")
    assert support in state.current_relations(material)
    state.retract(relation(e2, D).ref, "g", "withdrawn")
    assert support not in state.current_relations(material)


@pytest.mark.parametrize("kind", ["SUPPORTS", "REFUTES"])
def test_direction_does_not_supply_positive_factual_basis(kind):
    state, ground, support, _ = graph((relation(BoundRef(ref="E2", version="E2"), C, kind),))
    state.retract(ground.ref, "g", "withdrawn")
    assert support not in state.current_relations(material)


def test_grounded_claim_support_does_not_supply_factual_basis():
    state, ground, support, _ = graph((relation(BoundRef(ref="E2", version="E2"), D),
                                       relation(D, C, "SUPPORTS")))
    state.retract(ground.ref, "g", "withdrawn")
    assert support not in state.current_relations(material)


@pytest.mark.parametrize("basis", ["none", "evidence", "topology", "stale_topology"])
def test_cycle_claim_edges_follow_live_grounding_across_consumers(basis):
    c_to_d, d_to_c = relation(C, D), relation(D, C)
    topology = BoundRef(ref="topology:node:r", version="v1")
    roots = {
        "none": (),
        "evidence": (relation(BoundRef(ref="E2", version="E2"), D),),
        "topology": (relation(topology, D),),
        "stale_topology": (relation(topology, D),),
    }
    state, ground, support, _ = graph((c_to_d, d_to_c, *roots[basis]))
    state.retract(ground.ref, "g", "withdrawn")
    resolve = lambda ref: (("v2" if basis == "stale_topology" else "v1")
                           if ref == topology.ref else material(ref))
    expected = basis in {"evidence", "topology"}
    cycle = {c_to_d.ref, d_to_c.ref}
    current = {edge.ref for edge in state.current_relations(resolve)}
    projected = {edge.ref for edges in incoming_relations(state, resolve).values() for edge in edges}
    exported = {row["ref"] for row in cognition_view(state, lambda ref, _: resolve(ref))["relations"]}
    traced = {edge.ref for edge in trace(state, C, material=resolve).relations}
    # Result admission intersects delivered refs with this same current-relation set.
    result_admissible = current & cycle
    for visible in (current, projected, exported, result_admissible):
        assert bool(cycle & visible) is expected
        if expected:
            assert cycle <= visible
    assert (d_to_c.ref in traced) is expected
    assert cycle <= {edge.ref for edge in state.relations}
    assert cycle <= {edge.ref for edge in state.active_relations}
    assert ground.ref in state.retracted and ground.ref not in current
    historical = {edge.ref for edge in trace(state, C, historical=True).relations}
    assert cycle <= historical
    assert (support.ref in current) is expected


def test_current_topology_is_factual_basis_and_stale_topology_is_not():
    topo = BoundRef(ref="topology:node:r", version="v1")
    state, ground, support, _ = graph((relation(topo, C),))
    state.retract(ground.ref, "g", "withdrawn")
    current = lambda ref: "v1" if ref == topo.ref else material(ref)
    stale = lambda ref: "v2" if ref == topo.ref else material(ref)
    assert support in state.current_relations(current)
    assert support in incoming_relations(state, current)["hyp:h@1"]
    assert support not in state.current_relations(stale)
    assert support not in incoming_relations(state, stale).get("hyp:h@1", ())
