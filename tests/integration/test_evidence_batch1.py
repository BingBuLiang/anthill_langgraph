"""Exercise selective delivery on the serialized SDK request with a local transport."""

from collections import Counter

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import CASE, GDA, HVA, WAIT
from test_structural_assertions_k4 import SCOPING, interface, record_nodes

from anthill.host.history import delivery_receipt
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("pressure", [False, True])
async def test_selective_evidence_delivery(tmp_path, monkeypatch, pressure):
    store = SQLiteDomainStore(tmp_path / "shared.db")
    submitted = []
    turns = Counter()
    command = "display interface brief"
    lines = ["alpha-up", "beta-down", "delta-loss", "gamma-log"]
    captures = {"A": {command: "\r\n".join(lines)}}

    def count(messages, tools):
        return 8192 if pressure and len(submitted) in (6, 10) and "evidence_bodies" in str(messages) else 100

    def inspect(i):
        return "inspect_evidence", {"ref": f"E{i}"}

    def respond(ctx):
        actor = ctx["capability"]
        turns[actor] += 1
        n = turns[actor]
        view = ctx["projection"]
        feedback = view["feedback"]
        messages = str(submitted[-1]["messages"])
        assert "record_evidence" in {t["function"]["name"] for t in submitted[-1]["tools"]}
        if actor == SCOPING:
            if n == 1:
                return [read(command, "A"), ("load_skill", {"skill_id": "diagnostic.l3_reachability"})]
            if n == 2:
                assert view["loaded_skills"][0]["skill_id"] == "diagnostic.l3_reachability"
                assert not view["evidence_index"]
                assert feedback[0]["result"]["lines_read"] == [1, 4]
                assert "line_hints" not in feedback[0]["result"]
                assert feedback[0]["result"]["text"].splitlines()[1] == "beta-down"
                return [("record_evidence", {"observation_id": "O1", "line_ranges": [[i, i]]})
                        for i in range(1, 5)]
            if n == 3:
                assert [f["result"]["evidence_refs"][0] for f in feedback] == ["E1", "E2", "E3", "E4"]
                assert messages.count(lines[0]) == 1
                return [record_nodes(["E1", "E3"], interface("A"))]
            if n == 4:
                return [record_nodes(["E2"], interface("B"))]
            if n == 5:
                return [query()]
            assert n == 6, feedback
            return [("handoff", {"receiver": "GDA", "references": ["A", "E1"]})]
        if n == 1:
            assert not view.get("loaded_skills")
            expected = {"E1", "E3"} if actor == GDA else {"E1", "E3", "E4"}
            assert expected <= {row["version_ref"] for row in view["evidence_index"]}, view
            for item in view["evidence_index"]:
                assert item["coverage"] == "PARTIAL" and item["negative_proof"] == "OPEN_WORLD"
                assert item["device"] == "A" and item["command"] == command
                assert item["version"]["observed_at"]
            bodies = view.get("evidence_bodies", [])
            assert {r["material_ref"] for r in bodies} == (set() if pressure else expected)
            for i, line in enumerate(lines, 1):
                assert messages.count(line) == int(not pressure and f"E{i}" in expected)
            for row in bodies:
                assert row["device"] == "A" and row["command"] == command
            assert not view.get("cognition", {}).get("nodes") or actor == HVA
            if actor == GDA:
                return [inspect(i) for i in (range(1, 5) if pressure else [2, 4])]
            return [inspect(2), inspect(999)]
        if actor == GDA:
            if n == 2:
                assert feedback[0]["result"]["status"] == "CURRENT", feedback
                return [("record_claims", {"claims": [
                    {"name": "loss", "statement": "Loss observed.", "sources": ["E3"]}]})]
            if n == 3:
                claim = feedback[0]["result"]["claims"][0]
                return [("record_hypotheses", {"hypotheses": [
                    {"mechanism": "Port A loses traffic.", "sources": ["E1", claim]},
                    {"mechanism": "Port B is unavailable.", "sources": ["E2"]}]})]
            if n == 4:
                assert feedback[0]["outcome"] == "EXECUTED", feedback
                return [("request", {"receiver": "HVA", "hypothesis": "H1", "references": ["E4"]}), WAIT]
            return [WAIT]
        assert actor == HVA
        if n == 2:
            assert feedback[0]["result"]["text"] == "beta-down\r\n"
            assert feedback[1]["outcome"] == "REJECTED"
            assert messages.count(lines[1]) == 1
        return [WAIT]

    _, contexts, physical = await run_captures(
        store, monkeypatch, respond, captures, root=SCOPING, submitted=submitted,
        allow_model_raw_output=True, provider_options={"provider_input_token_count": count},
    )
    assert physical == [("A", command)]
    assert turns[HVA] >= 2
    hva = next(c["instance_handle"] for c in contexts if c["capability"] == HVA)
    with store.transaction(write=False) as tx:
        assert delivery_receipt(tx, CASE, hva, "E2")
        assert bool(delivery_receipt(tx, CASE, hva, "E4")) == (not pressure)
        assert len(tx.spans(CASE)) == 4
