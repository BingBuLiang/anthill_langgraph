"""Exercise actual role menus, dispatch, delivery and delegation on the offline SDK wire."""

from collections import Counter

import pytest
from test_ca_a_structural_discovery import ADDRESS, run_captures
from test_p4_a_2_vertical_slices import RecordEnvironment
from test_runtime_evaluation import (
    CANDIDATE, CASE, GDA, HVA, WAIT, diagnose, inconclusive, stored_pin,
)

from anthill.host.budget import BudgetResource
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import READ_CLI
from anthill.reasoning.graph import EpistemicState

SCOPE = "diagnosis.scoping"
DEVICE = "EXAMPLE"
CAPTURES = {DEVICE: {"ip addr": ADDRESS}}
CLI = {"device": DEVICE, "command": "ip addr", "purpose": "Check local addressing."}


def sdk_menu(wire, ctx):
    functions = [tool["function"] for tool in wire["tools"]]
    menu = {fn["name"]: fn["parameters"] for fn in functions}
    assert len(menu) == len(functions)
    assert not menu.keys() & {
        "cancel", "read_network", "restore_evidence", "recall",
        "assert_structure", "propose_result", "finish",
    }
    for fn in functions:
        assert fn["description"].strip()
        for obj in [fn["parameters"], *fn["parameters"].get("$defs", {}).values()]:
            for field, schema in obj.get("properties", {}).items():
                assert schema.get("description"), (fn["name"], field)
    role = ctx["capability"]
    assert "topology" in ctx["projection"]
    assert ("cognition" in ctx["projection"]) == (role != SCOPE)
    for name in ("record_topology", "correct_topology"):
        assert (name in menu) == (role == SCOPE)
    for name in ("record_hypotheses", "revise_hypothesis", "save_diagnosis", "finish_diagnosis"):
        assert (name in menu) == (role == GDA)
    assert ("retract_relation" in menu) == (role in {GDA, HVA})
    assert ("record_claims" in menu) == (role == HVA)
    assert ("request" in menu) == (role != SCOPE)
    assert ("handoff" in menu) == (role == SCOPE and ctx["owner"] == ctx["instance_handle"])
    assert {"wait", "inform",
            "query_topology", "load_skill", "inspect_evidence", "read_observation",
            "search_observations", "search_evidence", "record_evidence", "recall_context"} <= menu.keys()
    assert not menu["wait"]["properties"]
    assert ("report" in menu) == bool(ctx["inbound"])
    assert ("cancel_request" in menu) == bool(ctx["outbound"])
    return menu


@pytest.mark.parametrize("mode", ["snapshot", "dynamic"])
async def test_role_adapter_and_task_intersection_reaches_the_sdk_and_adapter(
    tmp_path, monkeypatch, mode,
):
    store = SQLiteDomainStore(tmp_path / "menus.db")
    submitted, turns = [], Counter()
    static = mode == "snapshot"
    command = CLI if static else {**CLI, "command": "show version"}

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if "handoff" in ctx:
            return [("handoff", {"receiver": GDA, "references": []})]
        menu = sdk_menu(submitted[-1], ctx)
        assert "read_cli" in menu
        assert ("list_commands" in menu) == static
        assert "read_network_state" not in menu
        fields = set(menu["read_cli"]["properties"])
        expected = {"device", "command", "purpose"}
        if role != SCOPE:
            expected.add("hypothesis_refs")
        if not static:
            expected.add("refresh_reason")
        assert fields == expected
        assert set(menu["read_cli"]["required"]) == {"device", "command", "purpose"}
        if role == GDA:
            if n == 1:
                return [CANDIDATE]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1", "instruction": "Check scope only."}), WAIT]
            return [WAIT]
        if role == HVA:
            return [inconclusive(ctx["inbound"][0], "No independent conclusion."), WAIT]
        assert role == SCOPE
        feedback = ctx["projection"]["feedback"]
        if n == 1:
            # Hidden fields and unsupported operations must also be rejected at execution.
            invalid = []
            invalid.append(("read_cli", {**command, "hypothesis_refs": []}))
            if static:
                invalid.append(("read_cli", {**command, "refresh_reason": "Try again."}))
            else:
                invalid.append(("read_cli", {**command, "args": {"unexpected": True}}))
            return invalid
        if n == 2:
            assert feedback and all(row["outcome"] == "REJECTED" for row in feedback)
            return [("read_cli", command)]
        if n == 3:
            assert feedback and all(row["outcome"] == "EXECUTED" for row in feedback)
            if static:
                return [("read_cli", {**command, "purpose": "Check a different symptom."})]
            return [("read_cli", {
                **command, "refresh_reason": "Check for a state change.",
            })]
        assert n == 4
        [reply] = feedback
        assert reply["outcome"] == "EXECUTED"
        if static:
            result = reply["result"]
            assert result["raw_delivery"] == "ATTACHED" and result["text"]
            assert result["reused"] and result["physical_reads"] == 0
        return [("handoff", {"receiver": GDA, "references": []})]

    if static:
        result, _, reads = await run_captures(
            store, monkeypatch, respond, CAPTURES, root=SCOPE,
            submitted=submitted, allow_model_raw_output=True,
        )
        assert reads == [(DEVICE, "ip addr")]
        expected_reads = [READ_CLI]
    else:
        env = RecordEnvironment()
        allowed = {READ_CLI}
        result, _ = await diagnose(
            store, monkeypatch, respond, root=SCOPE, environment=env,
            submitted=submitted, allow_model_raw_output=True,
            host_policy=HostPolicy(readable_devices=frozenset({DEVICE}),
                                   allowed_operations=frozenset(allowed)),
        )
        expected_reads = ["show version"] * 2
        assert [req.command for req in env.adapter.calls] == expected_reads
    assert result.termination and result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert set(turns) == {SCOPE, GDA, HVA}
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == len(expected_reads)
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == len(expected_reads)
        assert tx.handoff_count(CASE) == 1 and not tx.relations(CASE)


@pytest.mark.parametrize("mode", ["unique", "cached", "two_requests"])
async def test_hva_read_association_never_decides_truth_and_only_the_caller_cancels(
    tmp_path, monkeypatch, mode,
):
    store = SQLiteDomainStore(tmp_path / "delegation.db")
    submitted, turns, targets, requests = [], Counter(), [], []
    reason = "Withdraw this investigation."
    multiple = mode in {"two_requests"}

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        menu = sdk_menu(submitted[-1], ctx)
        if role == HVA:
            if n == 1:
                graph = ctx["projection"]["cognition"]
                assert {node["version_ref"] for node in graph["nodes"]} == set(targets)
                requests.extend(ctx["inbound"])
                assert requests == ["Q1"]
                assert "cancel_request" not in menu
                return [
                    ("cancel_request", {"request_id": requests[0], "reason": reason}),
                    ("read_cli", CLI), WAIT,
                ]
            if multiple and n == 2:
                assert ctx["inbound"] == ["Q2"]
                requests.extend(ctx["inbound"])
            return [WAIT]
        assert role == GDA
        if n == 1:
            hypotheses = [{"mechanism": "The local interface is down."}]
            if multiple:
                hypotheses.append({"mechanism": "The route is missing."})
            record = ("record_hypotheses", {"hypotheses": hypotheses})
            return [record, ("read_cli", CLI)] if mode == "cached" else [record]
        if n == 2:
            targets.extend(ctx["projection"]["feedback"][0]["result"]["hypotheses"])
            return [("request", {"receiver": HVA, "hypothesis": ref, "instruction": "Review independently."})
                    for ref in targets] + [WAIT]
        if n == 3:
            assert set(ctx["outbound"]) == set(requests)
            assert set(menu["cancel_request"]["properties"]) == {"request_id", "reason"}
            assert "request_id" in menu["cancel_request"]["required"]
            return [("cancel_request", {"request_id": rid, "reason": reason})
                    for rid in requests] + [WAIT]
        return [WAIT]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, CAPTURES, submitted=submitted, allow_model_raw_output=True,
    )
    assert result.termination and result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert reads == [(DEVICE, "ip addr")]
    targets = [stored_pin(store, pin) for pin in targets]
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        [obs] = tx.observations(CASE)
        matches = [e for e in events if e["kind"] == "read_attribution" and tx.instances(CASE)[e["actor"]]["capability"] == HVA]
        if multiple:
            assert requests == ["Q1", "Q2"]
            [binding] = matches
            assert binding["hypothesis_refs"] == targets[:1]
            assert binding["actor"] == tx.message(CASE, "Q1")["receiver"]
            assert binding["actor"] != tx.message(CASE, "Q2")["receiver"]
        else:
            [binding] = matches
            assert binding["hypothesis_refs"] == targets
            assert binding["observation_id"] == obs.observation_id
        assert not EpistemicState.from_events(CASE, events, task_id="T0").relations
        cancellations = [e for e in events
                         if e["kind"] == "action" and e["name"] == "cancel_request"]
        assert [e["outcome"] for e in cancellations] == ["REJECTED"] + ["ACCEPTED"] * len(requests)
        closures = [e for e in events if e["kind"] == "closed"]
        assert {str(row["request_id"]) for row in closures} == set(requests)
        assert all(row["outcome"] == "CANCELLED" and row["reason"] == reason for row in closures)
        assert not tx.relations(CASE)


async def test_evidence_writers_cannot_invoke_scoping_topology_writes(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "topology-permissions.db")
    submitted, turns = [], Counter()
    writes = {"record_topology", "correct_topology"}

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        menu = sdk_menu(submitted[-1], ctx)
        assert not writes.intersection(menu)
        if turns[role] == 1:
            return [
                ("record_topology", {"nodes": [{"id": "boundary", "type": "unknown"}],
                                     "basis": "unresolved", "sources": ["task:question"],
                                     "note": "Unknown boundary."}),
                ("correct_topology", {}),
            ]
        if turns[role] == 2:
            rejected = ctx["projection"]["feedback"]
            assert {row["name"] for row in rejected} == writes
            for row in rejected:
                assert row["outcome"] == "REJECTED"
                assert row["detail"][0]["field_path"] == "function.name"
            if role == HVA:
                return [inconclusive(ctx["inbound"][0], "No independent evidence."), WAIT]
            return [CANDIDATE]
        if role == GDA and turns[role] == 3:
            return [("request", {"receiver": HVA, "hypothesis": "H1"}), WAIT]
        return [WAIT]

    await run_captures(store, monkeypatch, respond, CAPTURES, submitted=submitted)
    assert turns[GDA] >= 3 and turns[HVA] >= 2
    with store.transaction(write=False) as tx:
        topology = tx.topology(CASE)
        assert not topology.nodes and not topology.edges
        assert not any("_topology_transition" in e.get("result", {})
                       for e in tx.diagnosis_events(CASE) if e["kind"] == "action")
