"""Offline E–C–H acceptance. The material resolver represents the caller's current grants."""

import json
import sqlite3
import subprocess
import sys

import pytest
from pydantic import ValidationError

from anthill.contracts.errors import ContractViolation
from anthill.reasoning.cognition import stage_cognition
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.provenance import trace
from anthill.reasoning.records import BoundRef, CognitionCommit, Producer

G = Producer(role="diagnosis.general", instance_handle="g")
V = Producer(role="diagnosis.verifier", instance_handle="v")
T = "topology:node:r"
M = {"E1": "E1", "E2": "E2", T: "t"}
C = {"ref": "local:c", "statement": "port down"}
H = {"ref": "local:h", "mechanism": "filter", "fault_targets": ["r", "s"]}


def edge(source, target, kind="GROUNDS", reason=None):
    return dict(source_ref=source, target_ref=target, relation=kind, reason=reason)


def bind(ref, field, version, kind):
    if ref.endswith(f"@{version}"):
        return ref.rpartition("@")[0]
    raise ContractViolation("not delivered")


def write(s, n, actor=G, material=M, validate_relations=None, **data):
    def resolve(ref, field):
        if ref not in material:
            raise ContractViolation("unavailable")
        return BoundRef(ref=ref, version=material[ref])

    return stage_cognition(
        s,
        data,
        producer=actor,
        tool_call=("turn", str(n)),
        allowed_targets={"r", "s"},
        resolve_material=resolve,
        validate_relations=validate_relations,
        bind_version=bind,
        citation_receipts=lambda ref, field: ("receipt:1",),
    )


@pytest.fixture
def s():
    return EpistemicState(task_id="T0", case_id="case")


def test_t01_to_t07_and_t24(s):
    edges = [edge("E1", "local:h", k, "observed") for k in ("GROUNDS", "SUPPORTS", "REFUTES")]
    a = write(s, 1, hypotheses=[H], claims=[C], relations=edges + [edges[0]])
    c, h = a.claims[0], a.hypotheses[0]
    assert (c.statement, c.version, c.producer) == ("port down", 1, G)
    assert (h.mechanism, h.fault_targets, h.producer, h.version) == ("filter", ("r", "s"), G, 1)
    assert c.ref.startswith("claim:") and h.ref.startswith("hyp:")
    assert len(s.relations) == 3
    assert {r.relation for r in s.relations} == {"GROUNDS", "SUPPORTS", "REFUTES"}
    for kind in ("SUPPORTS", "REFUTES"):
        with pytest.raises((ContractViolation, ValidationError)):
            write(s, 2, relations=[edge("E1", h.ref + "@1", kind)])
    write(s, 3, relations=[edge("E1", c.ref + "@1", "REFUTES", "observed")])
    proof = trace(s, BoundRef(ref=c.ref, version=1), material=M.get)
    assert [r.relation for r in proof.relations] == ["REFUTES"]


def test_t08_to_t14(s):
    a = write(s, 1, hypotheses=[H], claims=[C], relations=[edge("local:c", "local:h")])
    c, h = a.claims[0].ref, a.hypotheses[0].ref
    write(
        s,
        2,
        claims=[dict(ref=c + "@1", statement="up")],
        hypotheses=[dict(ref=h + "@1", mechanism="new")],
    )
    with pytest.raises(ContractViolation):
        write(s, 6, relations=[edge(c + "@1", h + "@1")])
    write(s, 7, relations=[edge(c + "@2", h + "@2")])
    assert s.claim_at(c, 1) == a.claims[0] and s.claim_at(c, 2).statement == "up"
    assert s.hypothesis_at(h, 1) == a.hypotheses[0] and s.hypothesis(h).version == 2
    assert len(s.relations) == 2
    assert [(r.source.version, r.target.version) for r in s.current_relations(M.get)] == [(2, 2)]
    write(s, 3, hypotheses=[dict(ref=h + "@2", fault_targets=["s"])])
    for n in (4, 5):
        write(
            s,
            n,
            hypotheses=[
                dict(ref=h + "@3", mechanism="new", rationale="detail", basis_refs=["E1"])
            ],
        )
    assert s.explanation(h, 3) == "detail" and s.explanation(h, 2) is None
    assert s.hypothesis(h).version == 3 and len(s.current_relations(M.get)) == 1
    assert not s.current_relations({}.get)
    assert trace(s, BoundRef(ref=h, version=1), historical=True).claims == (
        BoundRef(ref=c, version=1),
    )
    with pytest.raises(ContractViolation):
        trace(s, BoundRef(ref=h, version=1), material=M.get)


@pytest.mark.parametrize("ref", ["ev:unknown", "ev:withheld", "E1@old", "ev:foreign"])
def test_t16_to_t18(s, ref):
    with pytest.raises(ContractViolation):
        write(s, 1, claims=[dict(C, basis_refs=[ref])])
    assert not s.claims


def test_t19_to_t23(s):
    a = write(
        s,
        1,
        claims=[
            dict(C, basis_refs=[T, "local:b"]),
            dict(ref="local:b", statement="peer", basis_refs=["local:c"]),
        ],
        hypotheses=[dict(H, basis_refs=["local:b"])],
    )
    root = BoundRef(ref=a.hypotheses[0].ref, version=1)
    assert not trace(s, root, material=M.get).evidence
    with pytest.raises(ContractViolation):
        write(s, 2, relations=[edge(T, root.ref + "@1", "SUPPORTS", "structure")])
    write(s, 3, relations=[edge("E1", a.claims[0].ref + "@1")])
    proof = trace(s, root, material=M.get)
    assert len(proof.claims) == 2 and len(proof.relations) == 5
    assert proof.evidence == (BoundRef(ref="E1", version="E1"),)
    assert all(r.producer == G for r in proof.relations)
    assert any(r.citation_receipt_ids == ("receipt:1",) for r in proof.relations)


def test_t25_to_t29(s):
    rows = [dict(C, ref=f"local:c{i}") for i in range(3)]
    with pytest.raises(ContractViolation):
        write(s, 1, claims=rows, relations=[edge("E1", "local:missing")])
    assert not s.claims
    a = write(s, 2, claims=rows, relations=[edge("E1", "local:c0", "REFUTES", "observed")])
    assert len(s.claims) == 3
    pin = a.claims[0].ref + "@1"
    with pytest.raises(ContractViolation):
        write(s, 3, V, claims=[dict(ref=pin, statement="edited")])
    write(s, 4, V, relations=[edge("E1", pin, "REFUTES", "observed")])
    assert {r.producer for r in s.relations} == {V, G}
    # Host checks configured tools. The graph enforces ownership for any admitted producer.
    other = Producer(role="fixture.writer", instance_handle="s")
    with pytest.raises(ContractViolation, match="COGNITION_EDIT_FORBIDDEN"):
        write(s, 5, other, claims=[dict(ref=pin, statement="edited")])
    assert write(s, 6, other, claims=[C]).claims[0].producer == other


def test_task_replay_rejects_unscoped_commits_and_excludes_other_tasks(s):
    commit = write(s, 1, hypotheses=[H])
    event = dict(kind="cognition_committed", payload=commit.model_dump(mode="json"))
    with pytest.raises(ContractViolation, match="UNSCOPED_COGNITION"):
        EpistemicState.from_events(s.case_id, [event], task_id="T0")
    events = [dict(event, task_id="T0")]
    assert EpistemicState.from_events(s.case_id, events, task_id="T0").hypothesis_refs
    assert not EpistemicState.from_events(s.case_id, events, task_id="T1").hypothesis_refs


def test_t30_to_t38(s, tmp_path):
    data = dict(
        hypotheses=[H, dict(H, ref="local:j", mechanism="second")],
        relations=[
            edge("E1", "local:h", "REFUTES", "negative"),
            edge("E1", "local:j", "SUPPORTS", "positive"),
        ],
    )
    a = write(s, 1, **data)
    assert write(s, 1, **data) == a
    with pytest.raises(ContractViolation):
        write(s, 1, claims=[C])
    assert len(s.hypothesis_refs) == 2 and len(s.relations) == 2
    assert [r.relation for r in s.relations] == ["REFUTES", "SUPPORTS"]
    assert len({r.source for r in s.relations}) == 1 and a.hypotheses[0].fault_targets == ("r", "s")
    path = tmp_path / "graph.db"
    db = sqlite3.connect(path)
    db.execute("create table events(payload text)")
    db.execute("insert into events values (?)", (a.model_dump_json(),))
    db.commit()
    db.close()
    db = sqlite3.connect(path)
    events = [
        dict(kind="cognition_committed", task_id="T0", payload=json.loads(row[0]))
        for row in db.execute("select * from events")
    ]
    db.close()
    restored = EpistemicState.from_events("case", events * 2, task_id="T0")
    assert restored.relations == s.relations and all(
        restored.hypothesis(h.ref) == h for h in a.hypotheses
    )
    bad = a.model_dump()
    bad.update(
        local_refs={},
        tool_call_id="other",
        hypotheses=(),
        claims=[dict(ref="claim:new", version=1, statement="new", producer=G)],
    )
    bad["relations"][0]["target"]["version"] = 9
    with pytest.raises(ContractViolation):
        restored.record_cognition(CognitionCommit.model_validate(bad))
    assert not restored.claims and restored.relations == s.relations


def test_t41_t42_t47():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
for name in ('host','agents','case','context'):
    sys.modules['anthill.'+name]=None
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.provenance import bind_decision_basis
from anthill.reasoning.cognition import stage_cognition
from anthill.reasoning.records import Producer
s=EpistemicState(task_id="T0", case_id='a')
c=stage_cognition(s,dict(claims=[dict(ref='local:x',statement='x')]),producer=Producer(role='diagnosis.general',instance_handle='i'),tool_call=('a','b'),allowed_targets=set(),bind_version=None,resolve_material=None)
assert EpistemicState.from_events('a',[dict(kind='cognition_committed',task_id='T0',payload=c.model_dump())],task_id='T0').claims==s.claims
""",
        ],
        check=True,
    )


def test_projection_preserves_older_counterarguments_and_separate_producers(s):
    from anthill.reasoning.export import cognition_view

    a = write(s, 1, claims=[C], relations=[edge("E1", "local:c", "REFUTES", "observed")])
    target = a.claims[0].ref + "@1"
    write(s, 2, V, relations=[edge("E1", target, "REFUTES", "observed")])
    for i in range(3, 55):
        write(
            s,
            i,
            claims=[dict(C, statement=f"new {i}")],
            relations=[edge("E2", target, "SUPPORTS", f"reason {i}")],
        )
    view = cognition_view(s, lambda ref, _: M.get(ref))
    assert len(view["relations"]) == len(s.relations) == 54
    assert len([n for n in view["nodes"] if n["kind"] == "claim"]) == len(s.claims)
    assert {
        r["producer"]["instance_handle"] for r in view["relations"] if r["relation"] == "REFUTES"
    } == {"g", "v"}


def test_replay_cannot_change_producer_across_consistent_versions(s):
    first = write(s, 1, claims=[C])
    ref = first.claims[0].ref
    second = write(s, 2, claims=[dict(ref=ref + "@1", statement="new")]).model_dump(mode="json")
    second["producer"] = second["claims"][0]["producer"] = V.model_dump()
    events = [dict(kind="cognition_committed", task_id="T0", payload=x) for x in [first.model_dump(mode="json"), second]]
    with pytest.raises(ContractViolation, match="COGNITION_OWNERSHIP"):
        EpistemicState.from_events("case", events, task_id="T0")


def test_schema_and_ownership_rejection_is_atomic(s):
    a = write(s, 1, claims=[C])
    raw = a.model_dump()
    for change in ({"case_id": "other"}, {"schema_version": 2}, {"producer": V.model_dump()}):
        with pytest.raises(ContractViolation):
            EpistemicState.from_events(
                "case", [dict(kind="cognition_committed", task_id="T0", payload=raw | change)], task_id="T0"
            )
    with pytest.raises(ContractViolation):
        write(s, 2, claims=[C | {"version": 8}])
    with pytest.raises(ContractViolation):
        write(s, 3, relations=[edge("E1", a.claims[0].ref + "@1") | {"producer": G.model_dump()}])
    assert not s.relations and len(s.claims) == 1


@pytest.mark.parametrize("scenario, expected", [
    ("withdraw-before", 0), ("withdraw-after", 0), ("reversed", 0),
    ("append", 0), ("repeat", 0), ("same-leaf", 0), ("independent", 1),
    ("withdraw-objection", 0), ("empty", 0), ("direct", 0),
    ("late-grounding", 0), ("claim-target", 0), ("live-direct", 1),
])
def test_refutation_original_paths(s, scenario, expected):
    from anthill.reasoning.provenance import active_refutations

    events = []

    def add(*relations, **data):
        commit = write(s, len(events), relations=list(relations), **data)
        events.append(dict(kind="cognition_committed", task_id=s.task_id,
                           payload=commit.model_dump(mode="json")))
        return commit

    def withdraw(row):
        assert s.retract(row.ref, "g", "invalid")
        events.append(dict(kind="relation_retracted", task_id=s.task_id,
                           actor="g", relation_ref=row.ref, reason="invalid"))

    initial = add(claims=[C, dict(C, ref="local:d")], hypotheses=[H])
    c, d = [x.ref + "@1" for x in initial.claims]
    h = initial.hypotheses[0].ref + "@1"
    objection = edge(c, h, "REFUTES", "contradiction")
    grounding = edge("E1", c)
    live = dict(M)
    if scenario == "direct":
        add(edge("E1", h, "REFUTES", "direct"))
        del live["E1"]
    elif scenario == "live-direct":
        add(edge("E1", h, "REFUTES", "direct"))
    elif scenario == "claim-target":
        add(grounding, edge(c, d, "REFUTES", "local objection"), edge(d, h))
    elif scenario in {"empty", "late-grounding"}:
        add(objection)
        if scenario == "late-grounding":
            add(grounding)
        assert any(r.relation == "REFUTES" for r in s.active_relations)
    elif scenario == "reversed":
        add(objection, grounding)
        del live["E1"]
    else:
        g, = add(grounding).relations
        if scenario == "withdraw-before":
            withdraw(g)
        if scenario == "independent":
            add(edge("E2", d), edge(d, c))
        r, = add(objection).relations
        if scenario in {"withdraw-after", "same-leaf"}:
            withdraw(g)
            if scenario == "same-leaf":
                add(edge("E1", d), edge(d, c))
        elif scenario == "withdraw-objection":
            withdraw(r)
        else:
            del live["E1"]
            if scenario in {"append", "repeat"}:
                add(edge("E2", c))
                if scenario == "repeat":
                    add(objection)
    replay = EpistemicState.from_events(s.case_id, events, task_id=s.task_id)
    assert len(list(active_refutations(replay, h, live.get, events))) == expected


@pytest.mark.parametrize("source", ["E1", "claim"])
@pytest.mark.parametrize("kind", ["GROUNDS", "SUPPORTS", "REFUTES"])
@pytest.mark.parametrize("target", ["claim", "hypothesis"])
@pytest.mark.parametrize("read", [False, True])
def test_new_relation_content_matrix(s, source, kind, target, read):
    from anthill.host.grounding import require_content
    from anthill.reasoning.provenance import check_directions

    first = write(s, 1, claims=[C], hypotheses=[H], relations=[edge("E1", "local:c")])
    src = first.claims[0].ref + "@1" if source == "claim" else source
    dst = first.hypotheses[0].ref + "@1" if target == "hypothesis" else "local:d"

    def validate(commit, fields):
        check_directions(s, commit, fields, lambda pin, field: M[pin.ref], M.get,
                         lambda refs: require_content(lambda ref, _=None: read, refs))

    def submit():
        write(s, 2, claims=[dict(C, ref="local:d")], validate_relations=validate,
              relations=[edge(src, dst, kind, "observed")])

    if not read and source == "E1" and (target == "claim" or kind != "GROUNDS"):
        with pytest.raises(ContractViolation, match="EVIDENCE_CONTENT_REQUIRED"):
            submit()
        assert len(s.claims) == len(s.relations) == 1
    else:
        submit()
        assert len(s.claims) == len(s.relations) == 2


def test_bound_evidence_cannot_resolve_to_delivered_topology(s, monkeypatch):
    from unittest.mock import Mock

    from anthill.reasoning import tools
    from anthill.topology.pool import TopologyPool, UpsertNode, content
    from anthill.topology.versions import entity_ref, topology_version

    first = write(s, 1, claims=[C], relations=[edge("E1", "local:c", "SUPPORTS", "fact")])
    c = first.claims[0].ref + "@1"
    pool = TopologyPool(case_id=s.case_id)
    pool.apply(UpsertNode(id="E1", type="interface", sources=["E2"], basis="observed"))
    key = entity_ref("node", "E1")
    basis = {key: content(pool.nodes["E1"])}
    delivered = {c, key + "@" + topology_version(basis[key])}
    tx = Mock()
    tx.instances.return_value = {"v": {"capability": V.role, "turn": "T2"}}
    tx.turn.return_value = ("v", {"tool_calls": [{"id": "c"}]}, False)
    tx.actions.return_value = []
    material = Mock(return_value=None)
    monkeypatch.setattr(tools, "load_task_graph", lambda *a: s)
    monkeypatch.setattr(tools, "material_delivered", lambda *a: delivered)
    monkeypatch.setattr(tools, "assigned_hypotheses", lambda *a: ())
    proposal = tools.RecordClaims.model_validate(dict(
        claims=[dict(statement="d", name="d")],
        relations=[dict(source=c, target="local:d", relation="SUPPORTS", reason="r")],
    ))
    with pytest.raises(ContractViolation, match="COGNITION_MATERIAL_NOT_DELIVERED"):
        tools.commit_cognition(tx, s.case_id, "v", proposal, material=material,
                               topology_basis=lambda: basis)
    material.assert_called_once_with(tx, s.case_id, "E1")
    tx.record.assert_not_called()
    assert len(s.claims) == len(s.relations) == 1
