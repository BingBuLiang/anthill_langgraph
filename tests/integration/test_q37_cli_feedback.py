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
from test_runtime_evaluation import CASE, GDA, WAIT, diagnose, feedback_from_wire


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


@pytest.mark.parametrize("root", ["diagnosis.scoping", GDA])
@pytest.mark.parametrize("workbench", [False, True])
async def test_q37_catalog_and_batch_feedback_on_actual_native_wire(
    tmp_path, monkeypatch, workbench, root,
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
        if root != GDA and context["capability"] == GDA:
            return [WAIT]
        repeat = context.get("repetition_feedback")
        if 3 <= n <= 6:
            assert repeat["kind"] == "REPEATED_TOOL_BATCH"
            assert [a["count"] for a in repeat["actions"]] == [n - 1] * 3
            assert all(a["tool"] == "read_cli" and a["reason_code"] == "COMMAND_FAMILY_DENIED"
                       for a in repeat["actions"])
            assert "HANDOFF" not in dumps(repeat)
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
                choices = issue["allowed_commands"]
                assert issue["reason"] and set(choices) <= set(catalog[device])
                result = row["result"]
                assert result["status"] == "REJECTED" and result["code"] == "COMMAND_NOT_SUPPORTED"
                if len(catalog[device]) <= 3:
                    assert set(choices) == set(catalog[device])
                else:
                    assert len(choices) <= 4 and "list_commands" in result["guidance"]
                assert args["command"] not in choices
        if root != GDA and n == 4:
            assert context["handoff"]["reason_code"] == "SCOPING_STALLED"
            return [("handoff", {"receiver": GDA, "content": "Commands denied. Routes unknown."})]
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
        store, monkeypatch, respond, environment=environment, root=root,
        host_policy=HostPolicy(readable_devices=READABLE, allowed_operations=frozenset({READ_CLI})),
        capabilities=CapabilityRegistry(()), allow_model_raw_output=True, workbench_enabled=workbench,
        submitted=wires, question=f"Destination 114.114.114.114 is unreachable from {CISCO}.",
    )
    if root == GDA:
        assert client.reads == [(CISCO, valid)] and len(wires) >= 8
    else:
        assert not client.reads and len(wires) == 6
    with store.transaction(write=False) as tx:
        assert sum(row["kind"] == "external_started" for row in tx.diagnosis_events(CASE)) == len(client.reads)
        assert tx.handoff_count(CASE) == int(root != GDA)


@pytest.mark.parametrize("workbench", [False, True])
async def test_command_error_is_archived_and_reused_without_claiming_policy_output(
    tmp_path, monkeypatch, workbench,
):
    from test_ca_a_structural_discovery import read, run_captures

    command = "display security-policy"
    capture = f"<EXAMPLE> {command}\n                   ^\nError:Incomplete command found at '^' position."
    store = SQLiteDomainStore(tmp_path / "cli.db")
    wires = []

    def respond(ctx):
        menu = {item["function"]["name"]: item["function"] for item in wires[-1]["tools"]}
        assert "read_cli" in menu and not {"read_network", "read_network_state"} & menu.keys()
        fields = menu["read_cli"]["parameters"]["properties"]
        assert "refresh_reason" not in fields and "hypothesis_refs" in fields
        for name in ("query_topology", "read_observation", "search_observations", "recall_context"):
            assert "operation" not in menu[name]["parameters"]["properties"]
        assert "purpose" not in menu["load_skill"]["parameters"]["properties"]
        if len(wires) == 1:
            return [read(command)]
        if len(wires) in (2, 3):
            feedback = feedback_from_wire(ctx, wires[-1])
            if len(wires) == 2:
                [item] = feedback
            else:
                item, refresh = feedback
                assert refresh["outcome"] == "REJECTED"
            value = item["result"]
            assert value["status"] == "SUCCEEDED"
            assert value["cli_status"] == "COMMAND_ERROR"
            if workbench:
                [obs] = ctx["workbench"]["observation_summary"]
                assert obs["status"] == "SUCCEEDED" and obs["cli_status"] == "COMMAND_ERROR"
            assert value["raw_delivery"] == ("ATTACHED" if len(wires) == 2 else "ALREADY_VISIBLE")
            assert sum(m.get("content", "").count("Incomplete command") for m in wires[-1]["messages"]
                       if m.get("content")) == 1
            if len(wires) == 2:
                name, args = read(command)
                return [(name, {**args, "purpose": "Revisit the capture."}),
                        (name, {**args, "refresh_reason": "Request another snapshot."})]
        return [WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {command: capture}}, submitted=wires,
        allow_model_raw_output=True, workbench_enabled=workbench,
    )
    assert reads == [("EXAMPLE", command)] and len(wires) >= 3
    with store.transaction(write=False) as tx:
        [obs] = tx.observations(CASE)
        assert obs.payload["http_status"] == 200 and obs.payload["cli_status"] == "COMMAND_ERROR"
        [raw] = obs.raw_output_refs
        assert raw.captured_bytes == len(capture.encode()) and raw.capture_complete


@pytest.mark.parametrize(("text", "expected"), [
    ("", "EMPTY_OUTPUT"),
    ("<EXAMPLE> display version\n", "EMPTY_OUTPUT"),
    ("% Invalid input detected at '^' marker.", "COMMAND_ERROR"),
    ("description Error:Incomplete command", "OUTPUT_PRESENT"),
    ("!\nbanner login\nError:Incomplete command\nend", "OUTPUT_PRESENT"),
])
def test_cli_response_envelope(text, expected):
    from anthill.network.errors import cli_output_status

    assert cli_output_status("display version", text) == expected
