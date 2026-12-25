from anthill.context.cognition import project_knowledge
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.records import BoundRef, Claim, CognitionCommit, Hypothesis, Producer, Relation
from anthill.topology.pool import TopologyPool, UpsertNode
from anthill.topology.versions import topology_version


def test_fallback_filters_stale_topology_without_granting_reference():
    case = "case"
    pool = TopologyPool(case_id=case)
    pool.apply(UpsertNode(id="r", type="router", basis="observed", sources=["E1"]))
    ref = "topology:node:r"
    version = topology_version(pool.citation_basis()[ref])
    producer = Producer(role="diagnosis.general", instance_handle="g")
    claim = BoundRef(ref="claim:c", version=1)
    hyp = BoundRef(ref="hyp:h", version=1)
    ground = Relation(source=BoundRef(ref=ref, version=version), target=claim,
                      relation="GROUNDS", producer=producer)
    support = Relation(source=claim, target=hyp, relation="SUPPORTS",
                       reason="supports hypothesis", producer=producer)
    state = EpistemicState(case_id=case, task_id="task")
    state.record_cognition(CognitionCommit(case_id=case, producer=producer, invocation="t", tool_call_id="1",
        request_digest="digest", claims=(Claim(ref=claim.ref, version=1, statement="c", producer=producer),),
        hypotheses=(Hypothesis(ref=hyp.ref, version=1, mechanism="h", producer=producer),),
        relations=(ground, support)))

    def view(can_view=lambda _: True):
        return project_knowledge("diagnosis.general", topology=pool, state=state,
                                 can_view=can_view, evidence_index=lambda _: None)["cognition"]

    assert {r["ref"] for r in view()["relations"]} == {ground.ref, support.ref}
    restricted = view(lambda pin: not pin.startswith(ref + "@"))
    assert ground.ref not in {r["ref"] for r in restricted["relations"]}
    assert support.ref in {r["ref"] for r in restricted["relations"]}
    assert "claim:c@1" in restricted["unavailable_dependencies_of"]

    pool.apply(UpsertNode(id="r", type="router", basis="observed", sources=["E2"], note="new"))
    assert topology_version(pool.citation_basis()[ref]) != version
    stale = view()
    assert support.ref not in {r["ref"] for r in stale["relations"]}
    assert ground.ref not in {r["ref"] for r in stale["relations"]}
