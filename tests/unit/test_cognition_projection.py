import json
from copy import deepcopy

import pytest

from anthill.context.cognition_projection import cognition_tree
from anthill.host.history import GENERAL, VERIFIER

AUTHOR = {"role": VERIFIER, "instance_handle": "A3"}
REVIEWER = {"role": VERIFIER, "instance_handle": "A4"}


def context(pins, edges, focus=None):
    def bound(pin):
        name, _, version = pin.partition("@")
        return {"ref": name, "version": int(version) if version else name}

    nodes = [
        {**bound(p), "version_ref": p, "producer": AUTHOR, "rationale": "basis",
         **({"mechanism": p} if p.startswith("H") else {"statement": "same"})}
        for p in pins
    ]
    relations = [
        {"ref": f"rel:{i}", "target": bound(t), "source": bound(s), "relation": kind,
         "producer": REVIEWER, "reason": None if kind == "GROUNDS" else f"why {i}"}
        for i, (s, kind, t) in enumerate(edges, 1)
    ]
    return {"capability": VERIFIER if focus else GENERAL, "instance_handle": "A4",
            "projection": {"cognition": {"nodes": nodes, "relations": relations, "focus": focus}}}


@pytest.mark.parametrize("focus", ["H1@1", "H2@1"])
def test_shared_claim_follows_assignment_and_keeps_each_edge(focus):
    ctx = context(["H2@1", "C2@1", "H1@1", "C1@1"], [
        ("C1@1", "SUPPORTS", "H1@1"), ("C1@1", "REFUTES", "H2@1"),
        ("C2@1", "GROUNDS", "C1@1"), ("E7", "GROUNDS", "C2@1"),
        ("E7", "GROUNDS", "C1@1"), ("E7", "REFUTES", "H2@1"),
    ], focus)
    frozen = deepcopy(ctx)
    tree = cognition_tree(ctx)
    assert ctx == frozen and cognition_tree(ctx) == tree
    assert tree["focus"] == tree["hypotheses"][0]["ref"] == focus
    roots = tree["hypotheses"] + tree["other_hypotheses"]
    for i, root in enumerate(roots):
        first = root["ref"] == "H1@1"
        child = root["supported_by" if first else "refuted_by"][0]
        assert child["ref"] == "C1@1"
        assert child["relation_ref"] == ("rel:1" if first else "rel:2")
        assert child["reason"] == ("why 1" if first else "why 2")
        assert child["relation_producer"] == REVIEWER
        if i:
            assert {"sources", "statement", "producer", "rationale"}.isdisjoint(child)
        else:
            assert child["producer"] == AUTHOR and child["rationale"] == "basis"
            premise, evidence = child["sources"]
            assert premise["statement"] == child["statement"]
            assert premise["sources"][0]["ref"] == evidence["ref"] == "E7"
    assert json.dumps(tree).count('"E7"') == 3


def test_report_priority_exact_version_and_result():
    ctx = context(["H10@1", "H2@1", "H3@2", "H1@1"], [])
    ctx["events"] = [{"message": {"primitive": "REPORT", "message_id": mid, "hypothesis": pin}}
                     for mid, pin in [("old", "H3@1"), ("new", "H10@1")]]
    ctx["projection"]["diagnostic_hypotheses"] = [
        {"version_ref": "H2@1", "in_current_result": True},
        {"version_ref": "H1@1", "reports": [{"applicable": True}]},
    ]
    roots = cognition_tree(ctx)["hypotheses"]
    assert [r["ref"] for r in roots] == ["H10@1", "H2@1", "H3@2", "H1@1"]
    assert roots[0]["incoming_reports"] == ["new"]
    assert "incoming_reports" not in roots[2]


def test_independent_diamond_versions_and_unavailable_dependency():
    ctx = context(["C1@1", "C1@2", "C2@1", "C3@1"], [
        ("C1@1", "GROUNDS", "C2@1"), ("C1@2", "GROUNDS", "C2@1"),
        ("C1@1", "GROUNDS", "C3@1"), ("C9@1", "GROUNDS", "C3@1"),
    ])
    ctx["projection"]["cognition"]["unavailable_dependencies_of"] = ["C1@2"]
    tree = cognition_tree(ctx)
    assert not tree["hypotheses"]
    left, right = tree["other_claims"]
    assert [n["ref"] for n in left["sources"] if n["statement"]] == ["C1@1", "C1@2"]
    assert right["sources"] == [{"ref": "C1@1", "relation_ref": "rel:3",
                                 "relation_producer": REVIEWER}]
    assert tree["unavailable_dependencies_of"] == ["C1@2", "C3@1"]
    assert "C9" not in json.dumps(tree)


def test_rootless_cycle_and_deep_chain_are_json_safe():
    pins = [f"C{i}@1" for i in range(1, 1201)]
    edges = [(p, "GROUNDS", q) for p, q in zip(pins[:-1], pins[1:], strict=True)]
    tree = cognition_tree(context(pins, [*edges, (pins[-1], "REFUTES", pins[0])]))
    wire = json.dumps(tree)
    assert json.loads(wire) == tree
    assert wire.count('"statement"') == wire.count('"relation_ref"') == len(pins)
    assert tree["continuations"] and len(tree["other_claims"]) == 1
