"""Replay the Q37 rejected reads on the current CTBench gateway and native SDK."""
from json import dumps, loads
import os
from pathlib import Path
import sqlite3

import pytest

from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment, capture_commands
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.reads import READ_CLI

from test_ca_a_structural_discovery import RecordedInventory
from test_runtime_evaluation import CASE, WAIT, diagnose, feedback_from_wire


CISCO, HTTP, DNS = "BJHQ_CSR1000V_GW_01", "HQ_HTTP_SERVER_01", "HQ_DNS_SERVER_01"
DENIED = "SZ_CORE"
READABLE = frozenset({CISCO, HTTP, DNS})
QUESTION = Path(__file__).resolve().parents[2] / "CTBench_question" / "37"


def rejected_batches():
    trace = os.environ.get("ANTHILL_Q37_REPLAY_DIR")
    if not trace:
        calls = [("read_cli", {"device": device, "command": "display ip routing-table",
                              "purpose": "Determine how the device routes traffic."})
                 for device in (CISCO, HTTP, DNS)]
        return [calls] * 5
    archive = (Path(trace) / "state.sqlite3").resolve()
    with sqlite3.connect(archive.as_uri() + "?immutable=1", uri=True) as db:
        rows = db.execute("SELECT reply FROM model_turns WHERE reply IS NOT NULL ORDER BY rowid")
        replies = [loads(reply) for reply, in rows][15:20]
    batches = [[(call["function"]["name"], loads(call["function"]["arguments"]))
                for call in reply["tool_calls"]] for reply in replies]
    assert len(batches) == 5
    for batch in batches:
        assert [args["device"] for _, args in batch] == [CISCO, HTTP, DNS]
        assert all(name == "read_cli" for name, _ in batch)
    return batches


@pytest.mark.parametrize("workbench", [False, True])
async def test_q37_catalog_and_batch_feedback_on_actual_native_wire(
    tmp_path, monkeypatch, workbench,
):
    catalog = {device: commands for device, commands in capture_commands(QUESTION).items()
               if device in READABLE | {DENIED}}
    batches = rejected_batches()
    valid = "show ip route"
    assert valid in catalog[CISCO]
    real_stdout = (QUESTION / CISCO / "show_ip_route.txt").read_text()

    class Q37Client(RecordedInventory):
        async def request(self, path, payload=None):
            if path.endswith("get_devices_list"):
                assert payload == {"question_id": 37}
                return HTTPReply(status=200, body=dumps({
                    "status": "success", "question_id": 37,
                    "devices": sorted(catalog), "device_count": len(catalog),
                }).encode())
            return await super().request(path, payload)

    client = Q37Client({CISCO: {valid: real_stdout}})
    environment = CTBenchEnvironment(client, 37, catalog)
    store = SQLiteDomainStore(tmp_path / "state.db")
    wires = []

    def respond(context):
        n = len(wires)
        repeat = context.get("repetition_feedback")
        if 4 <= n <= 6:
            assert repeat["kind"] == "REPEATED_TOOL_BATCH" and repeat["consecutive_count"] == n - 1
            assert repeat["tools"] == ["read_cli"] * 3
            assert "Change your action" in repeat["guidance"]
            assert ("HANDOFF" in repeat["guidance"]) == (n == 6)
            if n == 6:
                assert "supporting evidence references and unresolved questions" in repeat["guidance"]
        else:
            assert repeat is None
        if 2 <= n <= 6:
            feedback = feedback_from_wire(context, wires[-1])
            assert len(feedback) == 3
            for row, (_, args) in zip(feedback, batches[n-2], strict=True):
                device = args["device"]
                assert row["outcome"] == "REJECTED" and row["reason_code"] == "COMMAND_FAMILY_DENIED"
                [issue] = row["detail"]
                assert issue["device"] == device and issue["code"] == "COMMAND_FAMILY_DENIED"
                assert issue["reason"] and set(issue["allowed_commands"]) == set(catalog[device])
                assert args["command"] not in issue["allowed_commands"]
        if n <= 5:
            return batches[n-1]
        if n == 6:
            return [("read_cli", {"device": CISCO, "command": valid, "purpose": "Check routes to the destination."})]
        if n == 7:
            [success] = feedback_from_wire(context, wires[-1])
            assert success["outcome"] == "EXECUTED" and success["result"]["status"] == "SUCCEEDED"
            return [("read_cli", {"device": DENIED, "command": "show ip route", "purpose": "Compare routes."})]
        if n == 8:
            [denied] = feedback_from_wire(context, wires[-1])
            assert denied["outcome"] == "REJECTED" and denied["reason_code"] == "POLICY_DENIED"
            assert "allowed_commands" not in dumps(denied)
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, environment=environment, root="diagnosis.scoping",
        host_policy=HostPolicy(readable_devices=READABLE, allowed_operations=frozenset({READ_CLI})),
        capabilities=CapabilityRegistry(()), allow_model_raw_output=True, workbench_enabled=workbench,
        submitted=wires, question=f"Destination 114.114.114.114 is unreachable from {CISCO}.",
    )
    assert client.reads == [(CISCO, valid)] and len(wires) >= 8
    with store.transaction(write=False) as tx:
        assert sum(row["kind"] == "external_started" for row in tx.diagnosis_events(CASE)) == 1
