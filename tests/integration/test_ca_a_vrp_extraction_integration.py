"""Read real archived CORE and AGG captures through CTBench, SDK and SQLite."""

import json
from argparse import Namespace

import httpx
import openai
from native_tool_fixture import stored_material
import pytest
from gda_fixtures import sdk_feedback
from test_ca_a_structural_discovery import ARCHIVES, QUESTION, ROOT, archived_envelopes
from native_tool_fixture import scoping_handoff
from test_runtime_p01 import events, tools_reply

from anthill.workbench.projection import material_ranges
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import capture_commands
from anthill.network.cli_topology import source_locator
from anthill.network.raw_outputs import MAX_WINDOW_BYTES
from anthill.network.vrp_topology import PLATFORM
from scripts.run_ctbench import _diagnose, _replay_environment

CORE = "CORE_SW_01"
AGG = ("AGG_SW_01", "AGG_SW_02")
IP_TABLE = "display ip interface brief"
VRRP = "display vrrp verbose"
FIND_ADDRESS = ("explore", {"mode": "FIND_ADDRESS", "address": "10.1.110.253"})


def observe(device, command):
    return "observe", {"device": device, "command": command, "purpose": "Check local structure."}


async def test_q37_attested_vrp_and_wide_tables_with_exact_sources(
    tmp_path, monkeypatch,
):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from ctbench_p2_inputs import StaticReplay, user_payload

    directory = ARCHIVES / "20261209-121138-Q37"
    if not (directory / "state.sqlite3").is_file():
        pytest.skip("Archived Q37 CORE and AGG captures are required")
    replies = archived_envelopes(directory, select=lambda row: (
        row.device in {CORE, *AGG} and row.request.args.get("command") in {IP_TABLE, VRRP}
    ))
    capture_root = QUESTION.parent / "37"
    catalog = capture_commands(capture_root)
    spellings = {device.upper(): device for device, _ in replies}
    replay = StaticReplay(replies, question_number=37, devices=tuple(
        spellings.get(device, device) for device in catalog
    ))
    case = CTBenchCase.load(QUESTION)
    monkeypatch.setattr("scripts.run_ctbench.CTBenchClient", lambda *args, **kwargs: replay)
    environment = _replay_environment(
        Namespace(server="http://127.0.0.1:8030", timeout=10, input=QUESTION), case,
    )
    requests = []
    errors = []
    tail_ref = None

    def provider(request):
        nonlocal tail_ref
        try:
            wire = json.loads(request.content)
            requests.append(wire)
            prompt = wire["messages"][0]["content"]
            assert prompt.startswith("# Scoping Agent")
            assert {"observe", "explore", "handoff"} <= {tool["function"]["name"] for tool in wire["tools"]}
            payload = user_payload(wire)
            pack = payload["context_pack"]
            assert pack["device_platforms"][CORE] == PLATFORM
            assert all(pack["device_platforms"][device] == "ctbench-display" for device in AGG)
            turn = len(requests)
            if turn == 1:
                return tools_reply(*FIND_ADDRESS)
            if turn == 2:
                empty = sdk_feedback(wire["messages"])["call-0"]["evidence_access_feedback"]
                assert empty["nodes"] == [] and not empty["new_knowledge"]
                assert "currently accessible topology" in empty["interpretation"]
                return tools_reply(*observe(CORE, IP_TABLE), observe(CORE, VRRP), *(
                    observe(device, IP_TABLE) for device in AGG
                ))
            windows = material_ranges(payload)
            if turn == 3:
                for device in AGG:
                    [preview] = [
                        row for row in windows
                        if row["device"] == device and row["command"] == IP_TABLE
                    ]
                    assert preview["captured_bytes"] == 20589
                    assert preview["end_byte"] - preview["start_byte"] == MAX_WINDOW_BYTES
                    assert preview["start_byte"] == 0 and "Description" in preview["text"]
                [capture] = [row["ref"] for row in windows if row["device"] == AGG[0]]
                raw = json.loads(replies[spellings[AGG[0]], IP_TABLE])["result"].encode()
                tail = raw.splitlines(keepends=True)[-1]
                tail_ref = (capture, len(raw) - len(tail), len(raw), tail)
                return tools_reply(*FIND_ADDRESS, ("look", {"request": {
                                       "operation": "restore", "observation_ids": [capture],
                                       "stream": "stdout", "byte_range": list(tail_ref[1:3]),
                                   }}))
            if turn == 4:
                evidence = sdk_feedback(wire["messages"])["call-0"]["evidence_access_feedback"]
                [match] = evidence["nodes"]
                assert match["object"]["identity"] == {"device": CORE, "name": "Vlanif110"}
                [source] = match["attribute_sources"]["reported_ip_prefix"]
                with store.transaction(write=False) as tx:
                    [case_id] = tx.case_ids()
                assert source_locator(stored_material(store, case_id)[source["refs"][0]])
                [tail] = [
                    row for row in windows if row["ref"] == tail_ref[0]
                    and row["start_byte"] == tail_ref[1]
                ]
                assert tail["text"].encode() == tail_ref[3]
                assert tail["source_ref"].startswith("E")
                return tools_reply(*observe(AGG[0], VRRP))
            assert turn == 5
            assert any(row["device"] == AGG[0] and row["command"] == VRRP for row in windows)
            return tools_reply("handoff", scoping_handoff((
                "Gateway ownership and actual forwarding remain open.",
                "Interface addresses and local port state are not forwarding observations.",
            )))
        except Exception as exc:
            errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    store = SQLiteDomainStore(tmp_path / "scoping.sqlite3")
    result = await _diagnose(
        Namespace(model="deepseek-flash"), case, store,
        {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        environment, "case:ca-a-fix-d:", scoping_only=True,
    )
    if errors:
        raise errors[0]
    for turn, wire in enumerate(requests, start=1):
        (tmp_path / f"sdk-{turn:02d}.json").write_text(json.dumps(wire))
    with store.transaction(write=False) as tx:
        topology = tx.topology(result.case_id)
        observations = tx.observations(result.case_id)
        evidence = tx.evidence(result.case_id)
    assert len(observations) == len(evidence) == 5
    assert {row.fact["kind"] for row in evidence} == {"raw_cli"}
    assert {row.relation_type for row in topology.edges.values()} == {"VRRP_INSTANCE_ON_INTERFACE"}
    for device in AGG:
        [obs] = [
            row for row in observations if row.device == device
            and row.request.args["command"] == IP_TABLE
        ]
        [raw] = [ref for ref in obs.raw_output_refs if ref.stream == "stdout"]
        assert raw.captured_bytes == 20589 and raw.capture_complete
        data = store.raw_outputs(result.case_id).read_capture(
            raw.digest, raw.captured_bytes, account=lambda _: None,
        )
        assert data == json.loads(replies[spellings[device], IP_TABLE])["result"].encode()
        interfaces = {
            row.object.identity["name"]: row for row in topology.nodes.values()
            if row.object.object_type == "INTERFACE" and row.object.identity.get("device") == device
        }
        assert len(interfaces) == 252
        target = interfaces["MGE0/0/0"]
        assert target.attributes == {"physical_state": "up", "protocol_state": "up"}
        [(capture, digest, start, end)] = [
            source_locator(ref) for source in target.attribute_sources["physical_state"]
            for ref in source.refs
        ]
        assert (capture, digest) == (obs.observation_id, raw.digest)
        assert data[start:end].startswith(b"MGE0/0/0")
    delivered = events(result, "evidence_window_delivered")
    tail_receipts = [row for row in delivered if row["observation_id"] == stored_material(store, result.case_id)[tail_ref[0]]]
    assert {(row["start_byte"], row["end_byte"]) for row in tail_receipts} == {
        (0, MAX_WINDOW_BYTES), tail_ref[1:3],
    }
    assert len(replay.reads) == 5
    first, recheck = [
        event for event in events(result, "evidence_access")
        if event["operation"] == "query_topology"
    ]
    assert first["parameters_sha256"] == recheck["parameters_sha256"]
    assert recheck["backend_executed"] and recheck["status"] == "OK"
    [handoff] = events(result, "scoping_result")
    assert handoff["outcome"] == "PARTIAL" and handoff["model_calls"] == 5
    with store.transaction(write=False) as tx:
        [saved] = tx.scoping_results(result.case_id)
        assert saved.communication_ref is None
        assert saved.local_payload.unresolved_premises[0].premise == (
            "Gateway ownership and actual forwarding remain open."
        )
