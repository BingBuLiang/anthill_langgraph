"""Exercise selective delivery on the serialized SDK request with a local transport."""

import json
from collections import Counter

import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import CASE, GDA, HVA, WAIT
from test_structural_assertions_k4 import SCOPING, interface, record_nodes

from anthill.host.history import delivery_receipt
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.tools import recover_cognition


@pytest.mark.parametrize("pressure", [False, True])
async def test_selective_evidence_delivery(tmp_path, monkeypatch, pressure):
    store = SQLiteDomainStore(tmp_path / "shared.db")
    submitted = []
    turns = Counter()
    command = "display interface brief"
    lines = ["alpha-up", "beta-down", "delta-loss", "gamma-log"]
    captures = {"A": {command: "\r\n".join(lines)}}

    def count(messages, tools):
        if pressure and "evidence_bodies" in messages[-1]["content"]:
            actor = json.loads(messages[-1]["content"])["capability"]
            if actor in {GDA, HVA} and not turns[actor]:
                return 8192
        return 100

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
                assert messages.count(lines[0]) == 2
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
                assert item["device"] == "A" and item["command"] == command
                if item["consumption"] == "INDEX_ONLY":
                    assert set(item) == {
                        "version_ref", "observation_id", "device", "command",
                        "consumption", "referenceable",
                    }
                    assert item["referenceable"] is False
                else:
                    assert item["coverage"] == "PARTIAL" and item["negative_proof"] == "OPEN_WORLD"
                    assert item["version"]["observed_at"]
            if actor == GDA:
                expected = {"E1"}
                [summary] = view["observation_summary"]
                if pressure:
                    assert "visible_ranges" not in summary
                else:
                    assert summary["visible_ranges"] == [[0, len(lines[0] + "\r\n")]]
                derived = next(row for row in view["evidence_index"] if row["version_ref"] == "E3")
                assert derived["consumption"] == "INDEX_ONLY" and not derived["referenceable"]
                assert "E3" not in view["material_refs"]
                assert all(item["ref"] != "E3" for item in view.get("undelivered", ()))
            bodies = view.get("evidence_bodies", [])
            assert {r["material_ref"] for r in bodies} == (set() if pressure else expected)
            for i, line in enumerate(lines, 1):
                assert messages.count(line) == int(not pressure and f"E{i}" in expected)
            if actor == HVA and pressure:
                for row in view["evidence_index"]:
                    assert not row["referenceable"] and row["consumption"] == "INDEX_ONLY"
                assert "inspect_evidence" in {t["function"]["name"] for t in submitted[-1]["tools"]}
            for row in bodies:
                assert row["device"] == "A" and row["command"] == command
            assert not view.get("cognition", {}).get("nodes") or actor == HVA
            if actor == GDA:
                return [inspect(i) for i in (range(1, 5) if pressure else [2, 3, 4])]
            return [inspect(2), inspect(999)]
        if actor == GDA:
            if n == 2:
                assert feedback[0]["result"]["status"] == "CURRENT", feedback
                return [("record_hypotheses", {"hypotheses": [
                    {"mechanism": "Port A loses traffic.", "sources": ["E1", "E3"]},
                    {"mechanism": "Port B is unavailable.", "sources": ["E2"]}]})]
            if n == 3:
                assert feedback[0]["outcome"] == "EXECUTED", feedback
                request = {"receiver": HVA, "hypothesis": "H1", "references": ["E4"]}
                return [("request", request), WAIT]
            if n == 4:
                report = ctx["events"][0]["message"]
                assert report["primitive"] == "REPORT"
                [claim] = report["references"]
                return [("revise_hypothesis", {
                    "ref": report["hypothesis"], "sources": ["E1", claim],
                    "mechanism": "Port A drops traffic despite its link being up.",
                })]
            if n == 5:
                assert feedback[0]["outcome"] == "EXECUTED", feedback
                current = feedback[0]["result"]["current"]
                return [("request", {"receiver": HVA, "hypothesis": current}), WAIT]
            return [WAIT]
        assert actor == HVA
        if ctx["inbound"] == ["Q2"]:
            assert messages.count(lines[2]) == (2 if pressure else 1)
            return [WAIT]
        if n == 2:
            assert feedback[0]["result"]["text"] == "beta-down\r\n"
            assert feedback[1]["outcome"] == "REJECTED"
            assert messages.count(lines[1]) == 1
            if pressure:
                return [inspect(3)]
        if n == (3 if pressure else 2):
            assert "E3" in view["material_refs"]
            return [("record_claims", {"claims": [
                {"name": "loss", "statement": "Loss observed.", "sources": ["E3"]}]})]
        [claim] = feedback[0]["result"]["claims"]
        return [("report", {"request_id": ctx["inbound"][0], "references": [claim],
                            "coverage": "PARTIAL", "verdict": "SUPPORTED",
                            "reason": "Only the loss was observed."}), WAIT]

    _, contexts, physical = await run_captures(
        store, monkeypatch, respond, captures, root=SCOPING, submitted=submitted,
        allow_model_raw_output=True, provider_options={"provider_input_token_count": count},
    )
    assert physical == [("A", command)]
    assert turns[GDA] >= 5 and turns[HVA] >= 3
    gda = next(c["instance_handle"] for c in contexts if c["capability"] == GDA)
    hva = next(c["instance_handle"] for c in contexts if c["capability"] == HVA)
    with store.transaction(write=False) as tx:
        deliveries = [e for _, e in tx.actor_events(CASE, gda, kinds=("delivery",))]
        assert [{pin for _, pin in e.get("dependencies", ())} for e in deliveries] == [
            {"E1"}, {"E3"}, set(),
        ]
        assert delivery_receipt(tx, CASE, hva, "E2")
        assert bool(delivery_receipt(tx, CASE, hva, "E4")) == (not pressure)
        assert len(tx.spans(CASE)) == 4
        graph = recover_cognition(tx, CASE)["T0"]
        [claim] = graph.claims.values()
        hypothesis = graph.hypothesis(graph.communication_ids()["H1"])
        assert claim.producer.role == HVA and hypothesis.producer.role == GDA
        # The revised request reaches E3 only through the verifier's Claim.
        assert hypothesis.version == 2
        assert {
            edge.source.ref for edge in graph.relations
            if edge.target.ref == hypothesis.ref and edge.target.version == hypothesis.version
        } == {"E1", claim.ref}
        [review] = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "invoked"
                    and e["actor"] == hva and e["bindings"].get("report") == "Q2"]
        assert {pin for _, pin in review["basis"]["dependencies"]} == {"E1", "E3"}


@pytest.mark.parametrize("target", ["left", "e1"])
async def test_handoff_source_locators_survive_restore(tmp_path, monkeypatch, target):
    from anthill.agents.registry import AgentRoleRegistry
    from anthill.case.records import current_epochs
    from anthill.host.budget import BudgetResource
    from anthill.host.executor import runtime_hooks

    path = tmp_path / "sources.db"
    store = SQLiteDomainStore(path)
    command = "display interface brief"
    raw = "link-up\nold-value\nnew-value\n"
    turns = Counter()
    steps = [
        [read(command, "A")],
        [("record_evidence", {"observation_id": "O1", "line_ranges": [[i, i]]})
         for i in range(1, 4)],
        [record_nodes(["E1", "E2"], interface("left", properties={"x": 0, "y": 0}),
                      interface("right"),
                      relations=[dict(source="left", relation="link", target="right")])],
        [query()],
        [("correct_topology", {"basis": "observed", "sources": ["E3"], "replace_properties": [
            {"node_id": "left", "property": "x", "value": 1}]})],
        [query()],
        [("handoff", {"receiver": GDA, "references": [target]})],
    ]
    expected = {"E1", "E2", "E3"} if target == "left" else {"E1", "E2"}

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == SCOPING:
            return steps[n - 1]
        view = ctx["projection"]
        top = view["topology"]
        if target == "e1":
            assert [e["id"] for e in top["edges"]] == ["e1"]
            assert {node["id"] for node in top["nodes"]} == {"left", "right"}
        else:
            [node] = top["nodes"]
            assert node["properties"]["x"][0]["sources"] == ["E3"]
            assert node["supports"][0]["sources"] == ["E1", "E2"]
        index = view["evidence_index"]
        assert {r["version_ref"] for r in index} == expected
        if n <= 3:
            assert not view.get("evidence_bodies")
            assert not expected.intersection(view["material_refs"])
            assert all(not r["referenceable"] and r["consumption"] == "INDEX_ONLY" for r in index)
            if n == 1:
                return [("search_evidence", {"observation_id": "O1"})]
            if n == 2:
                assert len(view["feedback"][0]["result"]["matches"]) == 3
                return [query()]
            return [("inspect_evidence", {"ref": "E1"})]
        assert "E1" in view["material_refs"]
        assert {r["version_ref"] for r in index if r["referenceable"]} == {"E1"}
        if n == 4:
            result = view["feedback"][0]["result"]
            assert result["text"] == "link-up\n"
            assert result["coverage"] == "PARTIAL" and result["negative_proof"] == "OPEN_WORLD"
            assert result["version"]["observed_at"] and result["coverage_domain"]
            assert result["truncated"] is False and "capture_complete" in result
            return [query()]
        return [WAIT]

    _, contexts, reads = await run_captures(store, monkeypatch, respond, {"A": {command: raw}},
                                           root=SCOPING, allow_model_raw_output=True)
    assert reads == [("A", command)] and turns[GDA] >= 5
    actor = next(ctx["instance_handle"] for ctx in contexts if ctx["capability"] == GDA)
    with SQLiteDomainStore(path).transaction(write=False) as tx:
        assert tx.budget(CASE)[1].used[BudgetResource.MODEL_RAW_BYTES] == len(raw + "link-up\n")
        assert delivery_receipt(tx, CASE, actor, "E1")
        assert not any(delivery_receipt(tx, CASE, actor, pin) for pin in ("E2", "E3"))
        deliveries = tx.actor_events(CASE, actor, kinds=("delivery",))
        assert not any(e.get("dependencies") for _, e in deliveries)
        hooks = runtime_hooks(roles=AgentRoleRegistry.from_package(), read_gateway=None,
                              epochs=current_epochs(tx, CASE), allow_model_raw_output=True)
        restored = hooks["project"](tx, CASE, actor, tx.history(CASE, actor), events=[])
        assert {r["version_ref"] for r in restored["evidence_index"]} == expected
        assert expected.intersection(restored["material_refs"]) == {"E1"}
        [event] = [{"sequence": seq, "message": tx.message(CASE, row["message_id"])}
                   for seq, row in tx.confirmed(CASE, actor) if "message_id" in row]
        replay = hooks["project"](tx, CASE, actor, tx.history(CASE, actor), events=[event])
        assert not replay["source_revision"]["dependencies"]
        assert replay["material_refs"] == restored["material_refs"]
        assert replay["source_revision"]["presentation"]["evidence_states"].count("RESIDENT") == 1
