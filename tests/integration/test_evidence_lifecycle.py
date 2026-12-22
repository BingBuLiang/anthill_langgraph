"""Evidence selection, independent views and reverse sharing on the final SDK wire."""

import json
from collections import Counter

from test_ca_a_structural_discovery import read, run_captures
from test_runtime_evaluation import CANDIDATE, CASE, GDA, HVA, WAIT
from test_structural_assertions_k4 import SCOPING

from anthill.host.history import delivery_receipt
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def select(*pairs, oid="O1"):
    return "record_evidence", {"observation_id": oid, "line_ranges": list(pairs)}


def restore():
    return "read_observation", {"purpose": "Verify output.", "observation": "O1", "lines": [1, 4]}


def check_pairs(messages):
    pending = []
    for row in messages:
        if row["role"] == "assistant":
            assert not pending
            pending.extend(c["id"] for c in row.get("tool_calls", []))
        elif row["role"] == "tool":
            assert row["tool_call_id"] == pending.pop(0)
        else:
            assert not pending
    assert not pending


async def test_batch_selection_keeps_prior_windows(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "selection.db")
    wires = []
    raw = "放弃-header\r\nkeep-first\r\nprivate-middle\nkeep-last"
    other = "independent-unsorted-output"
    captures = {"EXAMPLE": {"ip addr": raw, "ip route": other}}

    turns = Counter()

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                return [CANDIDATE]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1"}), WAIT]
            return [WAIT]
        assert role == HVA
        wire = wires[-1]["messages"]
        check_pairs(wire)
        shown = str(wire)
        view = ctx["projection"]
        if n == 1:
            return [read("ip addr"), read("ip route")]
        if n == 2:
            assert other in shown and "private-middle" in shown
            return [select([2, 2], [4, 5])]
        if n == 3:
            assert view["feedback"][0]["outcome"] == "REJECTED"
            assert "private-middle" in shown
            with store.transaction(write=False) as tx:
                assert not tx.spans(CASE)
            return [select([2, 2], [4, 4], [2, 2])]
        if n == 4:
            assert other in shown and "private-middle" in shown and "放弃" in shown
            assert shown.count("keep-first") == shown.count("keep-last") == 1
            assert view["feedback"][0]["result"]["evidence_refs"] == ["E1", "E2"]
            assert not view.get("evidence_bodies")
            assert {"E1", "E2"} <= set(view["material_refs"])
            assert [raw.encode()[a:b].decode() for a, b in
                    (r["byte_range"] for r in view["evidence_index"])] == ["keep-first\r\n", "keep-last"]
            old = next(json.loads(m["content"])["result"] for m in wire if m["role"] == "tool")
            assert old["text"] == raw and "restore" not in old
            return [select(oid="O2"), restore()]
        if n == 5:
            assert other in shown and "private-middle" in shown
            assert shown.count("keep-first") == 1
            empty, reread = view["feedback"]
            assert empty["outcome"] == "EXECUTED"
            assert empty["result"]["status"] == "UNCHANGED"
            assert empty["result"]["evidence_refs"] == []
            assert "No new evidence" in empty["result"]["message"]
            assert reread["result"]["status"] == "OK" and reread["result"]["text"] == raw
            return [select([3, 3]), ("record_claims", {"claims": [
                {"statement": "First sample.", "sources": ["E1"]}]})]
        if n == 6:
            assert "放弃" in shown and shown.count("private-middle") == 1
            assert view["feedback"][1]["outcome"] == "EXECUTED"
            assert set(view["material_refs"]) >= {"E1", "E2", "E3"}
            return [select([1, 2], [2, 3], [2, 2]), select([], oid="O2")]
        if n == 7:
            assert view["feedback"][0]["result"]["evidence_refs"] == ["E4", "E5", "E1"]
            assert view["feedback"][1]["outcome"] == "REJECTED"
        return [WAIT]

    _, _, reads = await run_captures(store, monkeypatch, respond, captures, submitted=wires)
    assert turns[HVA] >= 7 and len(reads) == 2
    with store.transaction(write=False) as tx:
        assert len(tx.spans(CASE, limit=-1)) == 5
        events = tx.diagnosis_events(CASE)
        assert next(e["result"]["text"] for e in events if e["kind"] == "action" and e.get("name") == "read_cli") == raw
        assert all("text" not in e.get("result", {}) for e in events if e.get("name") == "record_evidence")


async def test_three_writers_one_pool_and_reverse_report(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "roles.db")
    wires, turns = [], Counter()
    raw = "scope-item\ngeneral-item\nverifier-item\nuntouched-item"

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        view = ctx["projection"]
        feedback = view["feedback"]
        sent = str(wires[-1]["messages"])
        menu = {t["function"]["name"]: t["function"] for t in wires[-1]["tools"]}
        assert {"search_evidence", "record_evidence", "inspect_evidence", "read_observation"} <= menu.keys()
        assert set(menu["record_evidence"]["parameters"]["required"]) == {"observation_id", "line_ranges"}
        if role == SCOPING:
            if n == 1:
                return [read("ip addr")]
            if n == 2:
                return [select([1, 1])]
            assert n == 3 and "untouched-item" in sent
            return [("handoff", {"receiver": GDA, "references": ["E1"]})]
        if role == GDA:
            if n == 1:
                assert "scope-item" in sent and "general-item" not in sent
                return [restore()]
            if n == 2:
                return [select([1, 1], [2, 2])]
            if n == 3:
                assert feedback[0]["result"]["evidence_refs"] == ["E1", "E2"]
                assert "untouched-item" in sent
                return [restore(), ("record_hypotheses", {"hypotheses": [
                    {"mechanism": "Check the second item.", "sources": ["E2"]}]})]
            if n == 4:
                assert "untouched-item" in sent
                return [("request", {"receiver": HVA, "hypothesis": "H1"}), WAIT]
            if n == 5:
                assert "untouched-item" in sent  # HVA selection leaves GDA's window intact.
                assert ctx["events"][0]["message"]["primitive"] == "REPORT"
                assert "E3" in view["material_refs"]
                return [select(), ("inspect_evidence", {"ref": "E3"})]
            if n == 6:
                assert "untouched-item" in sent and sent.count("verifier-item") == 1
                assert "E3" in view["material_refs"]
                pieces = view["evidence_bodies"]
                assert [b["text"] for b in pieces] == ["scope-item\ngeneral-item\n", "untouched-item"]
                assert all(b["observation_id"] == "O1" for b in pieces)
                assert feedback[0]["result"]["evidence_refs"] == []
                assert feedback[1]["result"]["text"] == "verifier-item\n"
            return [WAIT]
        assert role == HVA
        if n == 1:
            assert "general-item" in sent and "scope-item" not in sent
            return [("search_evidence", {"purpose": "Find saved spans.", "device": "EXAMPLE", "observation_id": "O1"})]
        if n == 2:
            assert [m["ref"] for m in feedback[0]["result"]["matches"]] == ["E1", "E2"]
            assert "scope-item" not in sent
            return [restore()]
        if n == 3:
            assert "untouched-item" in sent
            return [select([3, 3], [2, 2])]
        if n == 4:
            assert "untouched-item" in sent
            assert feedback[0]["result"]["evidence_refs"] == ["E3", "E2"]
            return [("record_claims", {"claims": [
                {"statement": "Third item verified.", "sources": ["E3"]}]})]
        assert n == 5
        return [("report", {"request_id": "Q1", "references": ["C1"], "coverage": "PARTIAL",
                            "verdict": "SUPPORTED", "reason": "Third item only."}), WAIT]

    _, _, reads = await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": raw}},
                                      submitted=wires, root=SCOPING)
    assert turns[GDA] >= 6 and len(reads) == 1
    with store.transaction(write=False) as tx:
        assert len(tx.spans(CASE)) == 3
        assert delivery_receipt(tx, CASE, tx.execution(CASE)[0], "E3")
        assert tx.instances(CASE)[tx.span(CASE, "E3").initiator]["capability"] == SCOPING
        assert {tx.instances(CASE)[e["actor"]]["capability"] for e in tx.diagnosis_events(CASE)
                if e.get("name") == "record_evidence"} == {SCOPING, GDA, HVA}


async def test_registered_evidence_role_without_diagnosis_tools(tmp_path, monkeypatch):
    from dataclasses import replace

    from anthill.agents.registry import AgentRoleRegistry

    registry = AgentRoleRegistry.from_package()
    extra = replace(registry.get(GDA), definition_id="fixture.reader", tool_tags=(
        "read_cli", "read_observation", "record_evidence", "search_evidence", "inspect_evidence",
        "wait",
    ))
    roles = AgentRoleRegistry([*(registry.get(role) for role in registry.ids()), extra])
    store = SQLiteDomainStore(tmp_path / "extra.db")
    wires = []

    def respond(ctx):
        assert ctx["capability"] == extra.definition_id
        view = ctx["projection"]
        if len(wires) == 1:
            return [read("ip addr")]
        if len(wires) == 2:
            return [select([1, 1])]
        if len(wires) == 3:
            assert "E1" in view["material_refs"] and "first-record" in str(wires[-1]["messages"])
            assert "second-record" in str(wires[-1]["messages"])
            return [("search_evidence", {"purpose": "Find saved spans."}), ("inspect_evidence", {"ref": "E1"})]
        if len(wires) == 4:
            assert view["feedback"][0]["result"]["matches"][0]["ref"] == "E1"
            assert view["feedback"][1]["result"]["text"] == "first-record\n"
        return [WAIT]

    await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "first-record\nsecond-record"}},
                       submitted=wires, roles=roles, root=extra.definition_id)
    assert len(wires) >= 4


async def test_empty_selection_does_not_skip_unread_lines(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "pages.db")
    wires = []
    raw = "A" * 8191 + "\nthird-page-marker\n"

    def respond(ctx):
        n = len(wires)
        view = ctx["projection"]
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            assert view["feedback"][0]["result"]["lines_read"] == [1, 1]
            assert "third-page-marker" not in str(wires[-1])
            return [select()]
        if n == 3:
            assert "A" * 100 in str(wires[-1])
            assert view["feedback"][0]["result"]["status"] == "UNCHANGED"
            assert not view["evidence_index"]
            return [("read_observation", {"purpose": "Verify output.", "observation": "O1", "lines": [2, 2]})]
        if n == 4:
            assert view["feedback"][0]["result"]["lines_read"] == [2, 2]
            return [select([2, 2])]
        if n == 5:
            assert "E1" in view["material_refs"] and str(wires[-1]).count("third-page-marker") == 1
            assert not view.get("evidence_bodies")
            assert view["evidence_index"][0]["coverage"] == "PARTIAL"
            assert "A" * 100 in str(wires[-1])
        return [WAIT]

    await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": raw}}, submitted=wires)
    assert len(wires) >= 5
