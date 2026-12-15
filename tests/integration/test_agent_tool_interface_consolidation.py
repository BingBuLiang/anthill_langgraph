"""Exercise actual role menus, dispatch, delivery and delegation on the offline SDK wire."""

from collections import Counter

import pytest
from test_ca_a_structural_discovery import ADDRESS, run_captures
from test_p4_a_2_vertical_slices import RecordEnvironment
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

from anthill.host.policy import HostPolicy
from anthill.host.resources import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_LLDP_NEIGHBORS, READ_VRRP_STATUS
from anthill.network.reads import READ_CLI
from anthill.reasoning.graph import EpistemicState

SCOPE = "diagnosis.scoping"
DEVICE = "EXAMPLE"
CAPTURES = {DEVICE: {"ip addr": ADDRESS}}
CLI = {"device": DEVICE, "command": "ip addr", "purpose": "Check local addressing."}
STATE = {"device": DEVICE, "operation": READ_LLDP_NEIGHBORS, "purpose": "Check neighbors."}


def sdk_menu(wire, ctx):
    functions = [tool["function"] for tool in wire["tools"]]
    menu = {fn["name"]: fn["parameters"] for fn in functions}
    assert len(menu) == len(functions)
    assert not menu.keys() & {
        "cancel", "read_network", "restore_evidence", "search_evidence", "recall",
        "assert_structure", "propose_result",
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
    for name in ("record_hypotheses", "revise_hypothesis", "save_diagnosis", "finish"):
        assert (name in menu) == (role == GDA)
    assert ("record_claims" in menu) == (role in {GDA, HVA})
    assert {"request", "wait", "inform",
            "query_topology", "load_skill", "inspect_evidence", "read_observation",
            "search_observations", "recall_context"} <= menu.keys()
    assert not menu["wait"]["properties"]
    assert ("report" in menu) == bool(ctx["inbound"])
    assert ("cancel_request" in menu) == bool(ctx["outbound"])
    return menu


@pytest.mark.parametrize("mode", ["snapshot", "mixed", "structured"])
async def test_role_adapter_and_task_intersection_reaches_the_sdk_and_adapter(
    tmp_path, monkeypatch, mode,
):
    store = SQLiteDomainStore(tmp_path / "menus.db")
    submitted, turns = [], Counter()
    static = mode == "snapshot"
    cli = mode != "structured"
    command = CLI if static else {**CLI, "command": "show version"}

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        menu = sdk_menu(submitted[-1], ctx)
        assert ("read_cli" in menu) == cli
        assert ("list_commands" in menu) == static
        assert ("read_network_state" in menu) != static
        if cli:
            fields = set(menu["read_cli"]["properties"])
            expected = {"device", "command", "purpose"}
            if role != SCOPE:
                expected.add("hypothesis_refs")
            if not static:
                expected.add("refresh_reason")
            assert fields == expected
            assert set(menu["read_cli"]["required"]) == {"device", "command", "purpose"}
        if not static:
            fields = menu["read_network_state"]["properties"]
            assert fields["operation"]["enum"] == [READ_LLDP_NEIGHBORS]
            assert {"device", "operation", "purpose", "scope", "args"} <= fields.keys()
        if role == GDA:
            if n == 1:
                return [("request", {"receiver": HVA, "content": "Check scope only."}), WAIT]
            return [WAIT]
        if role == HVA:
            return [("report", {"content": "No independent conclusion."}), WAIT]
        assert role == SCOPE
        feedback = ctx["projection"]["feedback"]
        if n == 1:
            # Hidden fields and unsupported operations must also be rejected at execution.
            invalid = []
            if cli:
                invalid.append(("read_cli", {**command, "hypothesis_refs": []}))
            if static:
                invalid.append(("read_cli", {**command, "refresh_reason": "Try again."}))
            else:
                invalid.extend([
                    ("read_network_state", {**STATE, "operation": READ_VRRP_STATUS}),
                    ("read_network_state", {**STATE, "args": {"unexpected": True}}),
                ])
            return invalid
        if n == 2:
            assert feedback and all(row["outcome"] == "REJECTED" for row in feedback)
            actions = [("read_cli", command)] if cli else []
            if not static:
                actions.append(("read_network_state", STATE))
            return actions
        if n == 3:
            assert feedback and all(row["outcome"] == "EXECUTED" for row in feedback)
            if static:
                return [("read_cli", {**command, "purpose": "Check a different symptom."})]
            return [("read_cli" if cli else "read_network_state", {
                **(command if cli else STATE), "refresh_reason": "Check for a state change.",
            })]
        assert n == 4
        [reply] = feedback
        assert reply["outcome"] == "EXECUTED"
        if static:
            result = reply["result"]
            assert "ALREADY_VISIBLE" in (result.get("status"), result.get("raw_delivery"))
        return [("handoff", {"receiver": GDA, "content": "The path remains unresolved."})]

    if static:
        result, _, reads = await run_captures(
            store, monkeypatch, respond, CAPTURES, root=SCOPE,
            submitted=submitted, allow_model_raw_output=True,
        )
        assert reads == [(DEVICE, "ip addr")]
        expected_reads = [READ_CLI]
    else:
        env = RecordEnvironment()
        # The Adapter has CLI and LLDP. The task also permits VRRP, but the Adapter does not.
        supported = frozenset({READ_CLI, READ_LLDP_NEIGHBORS})
        for target in (env, env.adapter):
            monkeypatch.setattr(target, "supported_operations", supported, raising=False)
        allowed = {READ_LLDP_NEIGHBORS, READ_VRRP_STATUS}
        if cli:
            allowed.add(READ_CLI)
        result, _ = await diagnose(
            store, monkeypatch, respond, root=SCOPE, environment=env,
            submitted=submitted, allow_model_raw_output=True,
            host_policy=HostPolicy(readable_devices=frozenset({DEVICE}),
                                   allowed_operations=frozenset(allowed)),
        )
        expected_reads = [READ_CLI, READ_LLDP_NEIGHBORS, READ_CLI] if cli else [
            READ_LLDP_NEIGHBORS, READ_LLDP_NEIGHBORS,
        ]
        assert [req.operation for req in env.adapter.calls] == expected_reads
    assert result.termination and result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert set(turns) == {SCOPE, GDA, HVA}
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == len(expected_reads)
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == len(expected_reads)
        assert tx.handoff_count(CASE) == 1 and not tx.relations(CASE)


@pytest.mark.parametrize("mode", ["unique", "cached", "two_targets", "two_requests"])
async def test_hva_read_association_never_decides_truth_and_only_the_caller_cancels(
    tmp_path, monkeypatch, mode,
):
    store = SQLiteDomainStore(tmp_path / "delegation.db")
    submitted, turns, targets, requests = [], Counter(), [], []
    reason = "Withdraw this investigation."
    multiple = mode in {"two_targets", "two_requests"}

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
                assert len(requests) == (2 if mode == "two_requests" else 1)
                assert "cancel_request" not in menu
                return [
                    ("cancel_request", {"request_id": requests[0], "reason": reason}),
                    ("read_cli", CLI), WAIT,
                ]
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
            groups = [[ref] for ref in targets] if mode == "two_requests" else [targets]
            return [("request", {"targets": group, "content": "Review independently."})
                    for group in groups] + [WAIT]
        if n == 3:
            assert set(ctx["outbound"]) == set(requests)
            assert set(menu["cancel_request"]["properties"]) == {"request_id", "reason"}
            if len(requests) == 1:
                return [("cancel_request", {"reason": reason}), WAIT]
            assert "request_id" in menu["cancel_request"]["required"]
            return [("cancel_request", {"request_id": rid, "reason": reason})
                    for rid in requests] + [WAIT]
        return [WAIT]

    result, _, reads = await run_captures(
        store, monkeypatch, respond, CAPTURES, submitted=submitted, allow_model_raw_output=True,
    )
    assert result.termination and result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert reads == [(DEVICE, "ip addr")]
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        [obs] = tx.observations(CASE)
        matches = [e for e in events if e["kind"] == "read_attribution" and e["actor"] == HVA]
        if multiple:
            assert not any(e["hypothesis_refs"] for e in matches)
        else:
            [binding] = matches
            assert binding["hypothesis_refs"] == targets
            assert binding["observation_id"] == obs.observation_id
        assert not EpistemicState.from_events(CASE, events).relations
        cancellations = [e for e in events
                         if e["kind"] == "action" and e["name"] == "cancel_request"]
        assert [e["outcome"] for e in cancellations] == ["REJECTED"] + ["ACCEPTED"] * len(requests)
        closures = [e for e in events if e["kind"] == "closed"]
        assert {str(row["request_id"]) for row in closures} == set(requests)
        assert all(row["outcome"] == "CANCELLED" and row["reason"] == reason for row in closures)
        assert not tx.relations(CASE)
