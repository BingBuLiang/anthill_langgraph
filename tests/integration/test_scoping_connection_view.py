"""A current address candidate cannot rewrite a past query or create a physical link."""

import json
from collections import Counter
from pathlib import Path

from test_runtime_evaluation import CASE, GDA, WAIT, diagnose
from test_structural_assertions_k4 import SCOPING, records

from anthill.host.resources import BudgetResource
from anthill.network.reads import READ_CLI
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_new_address_candidate_does_not_block_historical_query_or_handoff(
    tmp_path, monkeypatch,
):
    capture_root = Path(__file__).resolve().parents[2] / "CTBench_question" / "37"
    core, other = "Core_SW_01", "FW_02"
    rib, interfaces = "display ip routing-table", "display ip interface brief"
    planned = [(core, rib), (core, interfaces), (other, interfaces)]
    query = ("query_topology", {"mode": "FIND_ADDRESS", "address": "10.1.200.5"})
    reply_by_capture = {
        (device, command): (
            capture_root / device / (command.replace(" ", "_") + ".txt")
        ).read_text()
        for device, command in planned
    }
    reads = []
    counts = Counter()
    note = "The next-hop identity remains unknown. Matching an address is not adjacency."

    class Replay:
        async def request(self, path, payload=None):
            if path.endswith("health"):
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                body = {"status": "success", "question_id": 37,
                        "devices": [core, other], "device_count": 2}
            else:
                key = payload["device_name"], payload["command"]
                reads.append(key)
                body = {"status": "success", "device_name": key[0],
                        "command_executed": key[1], "result": reply_by_capture[key]}
            return HTTPReply(200, json.dumps(body).encode())

    def read(device, command):
        return "read_cli", {"device": device.upper(), "command": command,
                            "purpose": "Read the recorded attachment."}

    def respond(ctx):
        role = ctx["capability"]
        counts[role] += 1
        if role == GDA:
            if counts[role] == 1:
                assert ctx["events"][0]["message"]["content"] == note
            return [WAIT]
        turn = counts[role]
        if turn == 1:
            return [("revise_scope", {
                "rationale": "Compare two authorized fixture devices.",
                "proposed_targets": [{"device": core.upper()}, {"device": other}],
            })]
        if turn == 2:
            return [read(core, rib), read(core, interfaces)]
        if turn == 3:
            return [query]
        if turn == 4:
            return [read(other, interfaces)]
        if turn == 5:
            return [query]
        return [("handoff", {"receiver": GDA, "content": note}), WAIT]

    store = SQLiteDomainStore(tmp_path / "case.db")
    catalog = {core.upper(): (rib, interfaces), other: (interfaces,)}
    env = CTBenchEnvironment(Replay(), 37, catalog)
    await diagnose(
        store, monkeypatch, respond, root=SCOPING, environment=env, allow_model_raw_output=True,
        host_policy=HostPolicy(
            readable_devices=frozenset(catalog), allowed_operations=frozenset({READ_CLI}),
        ),
        question=f"Next-hop service access from {core.upper()} is unreachable.",
    )
    assert reads == planned
    before, after = records(store, "query_topology")
    assert before["outcome"] == after["outcome"] == "EXECUTED"
    assert before["result"]["references"] and not before["result"]["nodes"]
    assert before["result"]["references"] == after["result"]["references"]
    assert any(n["object"]["identity"] == {"device": other, "name": "Eth-Trunk3"}
               for n in after["result"]["nodes"])
    with store.transaction(write=False) as tx:
        topology = tx.topology(CASE)
        assert not any(edge.relation_type.value in {"PHYSICAL_LINK", "REFERENCE_BINDING"}
                       for edge in topology.edges.values())
        assert tx.handoff_count(CASE) == 1
        assert tx.budget(CASE, "execution")[1].used[BudgetResource.NETWORK_READ] == 3
