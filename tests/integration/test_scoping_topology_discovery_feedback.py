"""Incremental topology advice: real production Host and SDK, no live transport."""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from anthill.context.feedback import topology_discovery_feedback
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_ca_a_structural_discovery import ADDRESS, query, read, run_captures
from test_runtime_evaluation import CASE, WAIT, feedback_from_wire

SCOPING = "diagnosis.scoping"
FEEDBACK = "investigation_feedback"
COMMAND = "ip addr"
DEVICES = tuple(f"EDGE{i}" for i in range(1, 7))
NOTICE = "TOPOLOGY_UPDATE_SUGGESTED"


@pytest.mark.parametrize(("root", "warn"), [
    (SCOPING, True), ("diagnosis.general", False),
])
async def test_topology_advice_on_actual_sdk_once_per_new_batch(
    tmp_path, monkeypatch, root, warn,
):
    store = SQLiteDomainStore(tmp_path / "topology-advice.sqlite3")
    wires = []

    def respond(ctx):
        turn = len(wires)
        notice = ctx.get(FEEDBACK)
        if warn and turn in (2, 4):
            assert notice["kind"] == NOTICE
            assert notice["new_observations_since_topology_update"] == (3 if turn == 2 else 6)
            assert "otherwise continue" in notice["guidance"]
            menu = {item["function"]["name"] for item in wires[-1]["tools"]}
            assert {"read_cli", "record_topology", "correct_topology", "handoff", "wait"} <= menu
            prompt = wires[-1]["messages"][0]["content"]
            assert "协议状态、逻辑邻接和转发推断不作为物理连接写入" in prompt
            assert "不开展故障诊断" in prompt
            structure = next(t["function"] for t in wires[-1]["tools"]
                             if t["function"]["name"] == "record_topology")
            description = " ".join(structure["description"].split())
            assert "merged automatically" in description and "incrementally" in description
            assert "PARTIAL keeps valid items" in description
            assert "sources" in structure["parameters"]["required"]
            assert "unresolved" in structure["parameters"]["properties"]["basis"]["description"]
            assert "record_topology" in notice["guidance"] and "correct_topology" in notice["guidance"]
        else:
            assert notice is None
        if turn == 1:
            return [read(COMMAND, d) for d in DEVICES[:3]]
        if turn == 2:
            return [query()]
        if turn == 3:
            return [read(COMMAND, d) for d in DEVICES[3:]]
        return [WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {d: {COMMAND: ADDRESS} for d in DEVICES},
        root=root, submitted=wires,
    )
    assert len(wires) == (7 if warn else 5)
    if warn:
        for wire in wires[4:]:
            assert [t["function"]["name"] for t in wire["tools"]] == ["handoff"]
    assert len(reads) == 6
    with store.transaction(write=False) as tx:
        assert not tx.topology(CASE).nodes


async def test_only_real_topology_delta_resets_new_observation_count(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "topology-reset.sqlite3")
    wires = []
    uncertain = {"id": DEVICES[0], "type": "device"}
    unsupported = {**uncertain, "op": "not_an_operation"}

    def write(*nodes):
        return "record_topology", {
            "sources": ["task:question"], "basis": "unresolved",
            "note": "Candidate device; connectivity is not yet confirmed.", "nodes": list(nodes),
        }

    def respond(ctx):
        n = len(wires)
        hint = ctx.get(FEEDBACK)
        if n == 6:
            assert hint["kind"] == NOTICE
            assert hint["new_observations_since_topology_update"] == 3
        else:
            assert hint is None
        if n == 1:
            return [read(COMMAND, d) for d in DEVICES[:2]]
        if n == 2:
            return [write(unsupported, uncertain), read(COMMAND, DEVICES[2])]
        if n == 3:
            write_result, _ = feedback_from_wire(ctx, wires[-1])
            result = write_result["result"]
            assert result["status"] == "PARTIAL" and result["nodes_changed"] == 1
            assert result["errors"][0]["path"].startswith("nodes[0]")
            return [write(uncertain, unsupported), read(COMMAND, DEVICES[2]),
                    read(COMMAND, DEVICES[5]), read("display version", DEVICES[0]), query()]
        if n == 4:
            noop, cached, failed, denied, _ = feedback_from_wire(ctx, wires[-1])
            result = noop["result"]
            assert result["status"] == "PARTIAL" and result["nodes_changed"] == 0
            assert result["errors"][0]["path"].startswith("nodes[1]")
            assert cached["result"]["reused"] and "physical_reads" not in cached["result"]
            assert (failed["result"].get("status") != "SUCCEEDED"
                    or failed["result"].get("cli_status") == "COMMAND_ERROR")
            assert denied["outcome"] == "REJECTED"
            return [read(COMMAND, DEVICES[3])]
        if n == 5:
            return [write(unsupported), read(COMMAND, DEVICES[4])]
        if n == 6:
            return [query()]
        return [WAIT]

    captures = {d: {COMMAND: ADDRESS} for d in DEVICES}
    captures[DEVICES[5]][COMMAND] = "Error: Unrecognized command found at '^' position.\n"
    _, _, reads = await run_captures(
        store, monkeypatch, respond, captures, root=SCOPING, submitted=wires,
    )
    assert len(wires) == 10  # Initial WAIT triggers handoff and two correction attempts.
    for wire in wires[7:]:
        assert [t["function"]["name"] for t in wire["tools"]] == ["handoff"]
    assert len(reads) == 6  # Five useful captures plus one actual CLI error, no cache redispatch.
    with store.transaction(write=False) as tx:
        assert set(tx.topology(CASE).nodes) == {DEVICES[0]}


def test_q37_original_action_prefixes_first_suggest_update_on_sdk_round_three():
    default = Path(".anthill/ctbench/20261214-152106-Q37-RCA1-error")
    archive = Path(os.environ.get("ANTHILL_TOPOLOGY_DISCOVERY_Q37_TRACE", default)).resolve()
    if not (archive / "state.sqlite3").is_file():
        pytest.skip("The private Q37 SDK/SQLite archive is not available.")
    with sqlite3.connect((archive / "state.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        journal = [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM diagnosis_events ORDER BY sequence"
        )]
    round_number = 0
    advisory_rounds = {}
    for i, event in enumerate(journal):
        if event["kind"] != "invoked":
            continue
        round_number += 1
        if event["actor"] != SCOPING:
            continue
        request = json.loads((archive / "sdk" / f"{round_number:04d}-request.json").read_text())
        current = json.loads(request["body"]["messages"][-1]["content"])
        assert current["capability"] == SCOPING and FEEDBACK not in current
        if notice := topology_discovery_feedback(journal[:i], SCOPING):
            advisory_rounds[round_number] = notice["new_observations_since_topology_update"]
    assert advisory_rounds == {3: 3, 5: 7, 6: 11, 7: 13, 8: 17, 9: 20, 10: 22, 11: 24, 12: 27}
    assert all(n < 15 for n in advisory_rounds)  # No repeated advice during the failed-read loop.
    assert 26 not in advisory_rounds  # #25 committed actual topology changes.
