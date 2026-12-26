"""Case-local Evidence references on the production SDK, graph and archive paths."""

import json
from collections import Counter

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_evidence_lifecycle import select
from test_runtime_evaluation import CASE, GDA, HVA, WAIT
from test_structural_assertions_k4 import SCOPING, interface, record_nodes
from test_working_set_ws18 import ranges, timeline

from anthill.evidence.pool import register_span
from anthill.host import loop, runtime
from anthill.host.history import delivery_receipt, material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.tools import recover_cognition
from tests.archive_fixture import archive_case


def block(size, lines, marker):
    width = size // lines
    return (marker * (width - 1) + "\n") * (lines - 1) + marker * (size % lines + width - 1) + "\n"


async def test_scoping_cites_evicted_q37_ranges_without_reloading(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "scope.db")
    wires = []
    a = block(770, 21, "a")
    b = "".join(block(size, count, marker) for size, count, marker in (
        (2332, 60, "b"), (2368, 60, "c"), (2613, 60, "d"), (883, 25, "e"), (5493, 100, "f"),
    ))
    captures = {f"N{i}": {"ip addr": {5: a, 14: b}.get(i, f"{i}\nx\ny\nz\n")} for i in range(1, 15)}
    steps = [
        [read("ip addr", f"N{i}") for i in range(1, 6)],
        [select([1, 1], [2, 2], [3, 3], [4, 4]), *[read("ip addr", f"N{i}") for i in range(6, 10)]],
        [read("ip addr", f"N{i}") for i in range(10, 15)],
        [("read_observation", {"purpose": "Verify output.", "observation": "O14", "byte_range": [8192, 13689]})],
        [select([1, 21], oid="O5")],
        [record_nodes(["E5"], interface("A"))],
        [select([1, 60], [61, 120], [121, 180], [181, 205], oid="O14")],
        [record_nodes(["E6", "E7", "E8", "E9"], interface("B"))],
        [("handoff", {"receiver": GDA, "references": ["A"]})],
    ]

    def respond(ctx):
        if ctx["capability"] == GDA:
            return [WAIT]
        n = len(wires)
        view = ctx["projection"]
        if n in (6, 8):
            expected = {"E5"} if n == 6 else {"E6", "E7", "E8", "E9"}
            index = {row["version_ref"]: row for row in view["evidence_index"]}
            assert not expected.intersection(view["material_refs"])
            assert all(index[k]["consumption"] == "INDEX_ONLY" and not index[k]["referenceable"] for k in expected)
            wire = json.dumps(wires[-1]["messages"])
            assert "a" * 30 not in wire
            if n == 8:
                assert all(c * 30 not in wire for c in "bcde") and "f" * 30 in wire
        if n in (7, 9):
            assert view["feedback"][0]["status"] == "UPDATED"
        return steps[n - 1]

    _, _, reads = await run_captures(store, monkeypatch, respond, captures, root=SCOPING, submitted=wires)
    assert len(reads) == 14
    _, _, attempts = timeline(store, "A1")
    assert ("O5", 0, 770) in ranges(attempts[1])
    assert ("O14", 0, 13689) in ranges(attempts[4])
    assert not any(oid == "O5" for oid, _, _ in ranges(attempts[5]))
    assert [r for r in ranges(attempts[7]) if r[0] == "O14"] == [("O14", 8196, 13689)]
    with store.transaction(write=False) as tx:
        spans = [tx.span(CASE, f"E{i}") for i in range(5, 10)]
        assert [(s.start_byte, s.end_byte) for s in spans] == [
            (0, 770), (0, 2332), (2332, 4700), (4700, 7313), (7313, 8196),
        ]
        assert not any(delivery_receipt(tx, CASE, "A1", s.span_id) for s in spans)


async def test_shared_claim_report_and_reverse_reference_across_restart(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "report.db")
    turns = Counter()
    wires = []
    actors = {}
    run, prepare = runtime.run_case, loop._prepare_turn

    def pause(*args, **kwargs):
        if turns[HVA] == 1:
            raise RuntimeError("pause after shared claim")
        return prepare(*args, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "_prepare_turn", pause)
            with pytest.raises(RuntimeError, match="pause after shared claim"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)

    shared = ("update_claim", {"claims": [{"statement": "Shared basis.", "sources": ["E1"]}]})

    def respond(ctx):
        role = ctx["capability"]
        actors[role] = ctx["instance_handle"]
        turns[role] += 1
        n = turns[role]
        view = ctx["projection"]
        index = {row["version_ref"]: row for row in view.get("evidence_index", [])}
        feedback = view["feedback"]
        wire = str(wires[-1]["messages"])
        if role == GDA:
            if n == 1:
                return [read("ip addr")]
            if n == 2:
                return [select([1, 1])]
            if n == 3:
                return [("update_hypothesis", {"hypotheses": [
                    {"mechanism": "Check route."}, {"mechanism": "Check link.", "sources": ["E1"]},
                ]})]
            if n == 4:
                return [("request", {"receiver": HVA, "hypothesis": "H1"}), WAIT]
            if n == 5:
                assert ctx["events"][0]["message"]["primitive"] == "REPORT"
                assert index["E2"]["consumption"] == "INDEX_ONLY" and not index["E2"]["referenceable"]
                assert "route-marker" not in wire and "E2" not in view["material_refs"]
                return [("update_hypothesis", {"hypotheses": [{"ref": "H2@1", "mechanism": "Recheck.", "sources": ["E2"]}]})]
            if n == 6:
                assert feedback[0]["status"] == "UPDATED", feedback
                assert "route-marker" not in wire
                return [("inspect_evidence", {"ref": "E2"})]
            if n == 7:
                assert feedback[0]["result"]["text"] == "route-marker\n"
                assert index["E2"]["consumption"] == "RESIDENT" and index["E2"]["referenceable"]
            return [WAIT]
        assert role == HVA
        if n <= 5:
            assert "owner-marker" not in wire and "E1" not in view["material_refs"]
            assert index["E1"]["consumption"] == "INDEX_ONLY" and not index["E1"]["referenceable"]
        if n == 1:
            return [shared, read("ip route")]
        if n == 2:
            assert feedback[0]["status"] == "FAILED", feedback
            assert any("inspect_evidence" in issue["message"] and "E1" in issue["message"]
                       for issue in feedback[0]["errors"])
            assert {x["communication_id"] for x in view["cognition"]["nodes"]} == {"H1", "H2"}
            return [select([1, 1], oid="O2")]
        if n == 3:
            return [("update_claim", {"claims": [{"statement": "Route.", "sources": ["E2"]}]})]
        if n == 4:
            assert feedback[0]["status"] == "RECORDED"
            assert feedback[0]["claims"] == ["C1@1"]
            return [shared]
        if n == 5:
            assert feedback[0]["status"] == "FAILED", feedback
            assert any("inspect_evidence" in issue["message"] and "E1" in issue["message"]
                       for issue in feedback[0]["errors"])
            assert ctx["inbound"] == ["Q1"]
            return [("inspect_evidence", {"ref": "E1"})]
        if n == 6:
            assert feedback[0]["result"]["text"] == "owner-marker\n"
            return [shared]
        assert n == 7
        assert feedback[0]["status"] == "RECORDED"
        refs = feedback[0]["claims"]
        assert refs == ["C2@1"]
        return [("report", {"request_id": "Q1", "references": refs, "coverage": "PARTIAL",
                            "verdict": "SUPPORTED", "reason": "Review C1 as well."}), WAIT]

    captures = {"EXAMPLE": {"ip addr": "owner-marker\n", "ip route": "route-marker\n"}}
    _, _, reads = await run_captures(store, monkeypatch, respond, captures, submitted=wires)
    assert len(reads) == 2 and turns[GDA] >= 7
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert delivery_receipt(tx, CASE, actors[GDA], "E1")
        assert delivery_receipt(tx, CASE, actors[HVA], "E1")
        assert delivery_receipt(tx, CASE, actors[HVA], "E2")
        assert delivery_receipt(tx, CASE, actors[GDA], "E2")
        graph = recover_cognition(tx, CASE)["T0"]
        unseen = [edge for edge in graph.relations if edge.source.ref in ("E1", "E2")
                  and edge.producer.instance_handle == actors[HVA if edge.source.ref == "E1" else GDA]]
        assert len(unseen) == 2
        for edge in unseen:
            assert bool(edge.citation_receipt_ids) == (edge.source.ref == "E1")


@pytest.mark.parametrize("failure", ["unknown", "foreign", "denied", "corrupt", "stale"])
async def test_unauthorized_or_invalid_evidence_never_binds(tmp_path, failure):
    store = SQLiteDomainStore(tmp_path / "rejected.db")
    record, call, context, actor, hooks = archive_case(store)
    case = "case:access"
    source = "case:other" if failure == "foreign" else case
    if source != case:
        record, *_ = archive_case(store, source)
    data = b"recorded bytes"
    row = record(device="OUTSIDE" if failure == "denied" else "CE", data=data,
                 epoch="old" if failure == "stale" else "cfg")
    with store.transaction() as tx:
        register_span(tx, source, "O1", row.raw_output_refs[0], 0, data)
    if failure == "corrupt":
        blob, = tmp_path.glob(f"*.raw_outputs/*/sha256/*/{row.raw_output_refs[0].digest}")
        blob.write_bytes(b"x" * len(data))
    with store.transaction(write=False) as tx:
        ref = "E999" if failure == "unknown" else "E1"
        assert hooks["resolve"](tx, case, actor, ref) is None
        assert not hooks["authorize"](tx, case, actor, "disclose", (HVA, ref))
        assert not material_delivered(tx, case, actor)
    result = await call("update_hypothesis", presented=context(), hypotheses=[{"mechanism": "Invalid.", "sources": [ref]}])
    assert result["outcome"] == "EXECUTED"
    assert result["feedback"]["status"] == "FAILED", result
    [issue] = result["feedback"]["errors"]
    assert issue["path"] == "hypotheses[0].sources[0]"
    assert ref in issue["message"] and "unavailable" in issue["message"]
    with store.transaction(write=False) as tx:
        graph = recover_cognition(tx, case)["T0"]
        assert not graph.hypothesis_refs and not graph.relations
