"""Exercise the Scoping overview and supplemental request on the offline SDK wire."""

from collections import Counter

from test_ca_a_structural_discovery import run_captures
from test_diagnostic_ledger import handoff
from test_runtime_evaluation import CASE, GDA, WAIT
from test_structural_assertions_k4 import SCOPING, record_nodes

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_scoping_overview_and_request(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "adjacency.db")
    calls = Counter()
    graph = record_nodes(
        ["task:question"], *(dict(id=d, type="device") for d in "ABC"),
        basis="unresolved", note="Check both links.",
        relations=[dict(source=a, relation="physical_link", target=b,
                        properties={"port": port}) for a, b, port in [
                            ("A", "B", "P1"), ("B", "C", "P2"),
                        ]],
    )

    def respond(ctx):
        role = ctx["capability"]
        calls[role] += 1
        n = calls[role]
        if role == SCOPING:
            if n == 1:
                return [graph]
            if n == 2:
                return [handoff("e1")]
            return [("report", {"request_id": ctx["inbound"][0], "reason": "No new link."}), WAIT]
        assert role == GDA
        if n == 1:
            return [("request", {"receiver": "Scoping", "targets": ["e1"]}), WAIT]
        return [WAIT]

    _, wires, _ = await run_captures(
        store, monkeypatch, respond, {d: {"ip addr": "sample"} for d in "ABC"},
        root=SCOPING, question="C cannot reach A.",
    )
    _, initial, requested = [w["projection"] for w in wires if w["capability"] == SCOPING]
    for projection in (initial, requested):
        visible = projection["topology"]
        assert set(visible) == {"scope", "root_basis", "components"}
        assert visible["root_basis"] == "question_mention"
        [component] = visible["components"]
        assert component["root"] == "C"
        assert [m["id"] for m in component["members"]] == ["C", "B", "A"]
    assert "detail" not in str(initial["topology"])
    assert not set(initial["material_refs"]) & {"A", "B", "C", "e1", "e2"}
    assert set(requested["material_refs"]) & {"A", "B", "C", "e1", "e2"} == {"A", "B", "e1"}
    c, b, a = requested["topology"]["components"][0]["members"]
    assert all(m["supports"][0]["basis"] == "unresolved" for m in (a, b, c))
    assert "properties" not in a["neighbors"]["physical_link"][0]
    assert [(n["edge"], n["at"], n["properties"]["port"]["value"])
            for n in b["neighbors"]["physical_link"]] == [
        ("e2", "source", "P2"), ("e1", "target", "P1"),
    ]
    for topology in [initial["topology"], requested["topology"]]:
        assert str(topology).count("P1") == str(topology).count("P2") == 1
    general = [w["projection"]["topology"] for w in wires if w["capability"] == GDA]
    assert len(general) >= 2
    for topology in general:
        [component] = topology["components"]
        assert [node["id"] for node in component["members"]] == ["A", "B"]
        assert [n["edge"] for m in component["members"]
                for n in m["neighbors"]["physical_link"]] == ["e1", "e1"]
    with store.transaction(write=False) as tx:
        archived = {row["id"] for event in tx.diagnosis_events(CASE)
                    if event["kind"] == "topology_archived" for row in event["entities"].values()}
    assert archived == {"A", "B", "e1"}


async def test_retracted_link_splits_components(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "retract.db")
    steps = [
        record_nodes(
            ["task:question"], *(dict(id=d, type="device") for d in "ABC"),
            basis="unresolved", note="Check both links.",
            relations=[dict(source=a, relation="physical_link", target=b)
                       for a, b in ("AB", "BC")],
        ),
        ("correct_topology", {"corrections": [
            {"action": "retract", "relation_id": "e2", "reason": "Wrong peer."},
        ]}),
        handoff("e1"),
    ]

    def respond(ctx):
        return [steps.pop(0)] if ctx["capability"] == SCOPING else [WAIT]

    _, wires, _ = await run_captures(
        store, monkeypatch, respond, {d: {"ip addr": "sample"} for d in "ABC"},
        root=SCOPING, question="C cannot reach A.",
    )
    _, before, after = [w["projection"]["topology"] for w in wires if w["capability"] == SCOPING]
    assert len(before["components"]) == 1
    isolated, linked = after["components"]
    support = [{"sources": ["task:question"], "basis": "unresolved", "note": "Check both links."}]
    assert isolated == {"root": "C", "members": [
        {"id": "C", "type": "device", "neighbors": {}, "supports": support}]}
    assert [m["id"] for m in linked["members"]] == ["A", "B"]
    assert [m["neighbors"]["physical_link"] for m in linked["members"]] == [
        [{"peer": "B", "edge": "e1", "at": "source", "supports": support}],
        [{"peer": "A", "edge": "e1", "at": "target"}],
    ]
