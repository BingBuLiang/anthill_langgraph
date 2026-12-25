from types import SimpleNamespace

from anthill.context.cognition import incoming_relations
from anthill.context.material_ranges import Ranges, Source, Span
from anthill.context.projection import _relation_material
from anthill.context.working_set import demand
from anthill.context.working_set_facts import Attempt, action_events, reconstruct
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.records import BoundRef, Claim, CognitionCommit, Hypothesis, Producer, Relation
from anthill.topology.versions import topology_version


def test_batch_hypothesis_feedback_keeps_every_new_and_old_range(monkeypatch):
    from anthill.context import working_set_facts as facts

    scope = ("case", "actor")
    source = Source("case", "obs", "digest", "stdout")
    spans = {f"E{i}": SimpleNamespace(observation_id="obs", blob_digest="digest", stream="stdout",
                                    start_byte=i * 10, end_byte=i * 10 + 5) for i in range(1, 4)}
    graph = SimpleNamespace(communication_ids=lambda: {"H1": "hyp:a", "H2": "hyp:b"},
                            active_relations=())
    evidence = {"hyp:a@1": {"E1"}, "hyp:a@2": {"E2"}, "hyp:b@1": {"E3"}}
    action = {"kind": "action", "actor": "actor", "turn": "t", "ordinal": 0,
              "name": "update_hypothesis", "outcome": "EXECUTED", "result": {},
              "feedback": {"status": "UPDATED", "hypotheses": [
                  {"ref": "H1@2", "outcome": "REVISED"},
                  {"ref": "H2@1", "outcome": "CREATED"}]}}
    tx = SimpleNamespace(actor_events=lambda *a, **kw: [], diagnosis_events=lambda _: [action],
                         span=lambda case, pin: spans[pin])
    monkeypatch.setattr(facts, "load_task_graph", lambda *a, **kw: graph)
    monkeypatch.setattr(facts, "direct_evidence", lambda pin, edges: evidence[pin])
    visible = Ranges(Span(source, i * 10, i * 10 + 5) for i in range(1, 4))
    attempts = [Attempt(scope, "t", visible, True)]
    events = list(action_events(tx, *scope, attempts))
    assert len(events) == 1 and events[0].identity == "feedback:t:0"
    assert events[0].kind == "revise"
    assert events[0].ranges == Ranges([Span(source, 20, 25), Span(source, 30, 35)])
    assert events[0].old == Ranges([Span(source, 10, 15)])
    reconstructed = reconstruct(scope, attempts, events)
    assert demand(reconstructed, 1, visible).keep == events[0].ranges
    consumed = attempts + [Attempt(scope, "next", visible, True, frozenset({events[0].identity}))]
    assert not reconstruct(scope, consumed, events).events


def test_projection_material_keeps_current_topology_grounded_claim():
    producer = Producer(role="diagnosis.general", instance_handle="g")
    key = "topology:node:r"
    row = {"id": "r", "type": "device"}
    top = BoundRef(ref=key, version=topology_version(row))
    claim = BoundRef(ref="claim:c", version=1)
    hyp = BoundRef(ref="hyp:h", version=1)
    ground = Relation(source=top, target=claim, relation="GROUNDS", producer=producer)
    support = Relation(source=claim, target=hyp, relation="SUPPORTS", reason="observed", producer=producer)
    state = EpistemicState(case_id="case", task_id="task")
    state.record_cognition(CognitionCommit(case_id="case", producer=producer, invocation="t", tool_call_id="1",
        request_digest="digest", claims=(Claim(ref=claim.ref, version=1, statement="c", producer=producer),),
        hypotheses=(Hypothesis(ref=hyp.ref, version=1, mechanism="h", producer=producer),),
        relations=(ground, support)))
    def material(tx, case, ref):
        return ref if ref == "E1" else None
    def lookup(structure):
        return lambda ref: _relation_material(ref, structure=structure, material=material, tx=None, case_id="case")
    assert support in incoming_relations(state, lookup({key: row}))["hyp:h@1"]
    assert support not in incoming_relations(state, lookup({key: {**row, "type": "interface"}})).get("hyp:h@1", ())
    assert support not in incoming_relations(state, lookup({})).get("hyp:h@1", ())
    assert lookup({key: row})("E1") == "E1"
