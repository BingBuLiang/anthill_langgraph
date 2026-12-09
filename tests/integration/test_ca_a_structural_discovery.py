"""Scoping query semantics on the production CTBench SDK and persistence chain."""

import json
from argparse import Namespace
from pathlib import Path
from sqlite3 import connect

import httpx
import openai
import pytest
import test_runtime_p01 as runtime
from gda_fixtures import sdk_feedback
from test_r1_multihop_integration import SEED, TRANSIT, _checked_wire, _environment, _observe

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.network import READ_CLI
from anthill.contracts.observations import ObservationRecord
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment, capture_commands
from anthill.network.raw_outputs import RawOutputStore
from scripts.run_ctbench import _diagnose

ROOT = Path(__file__).resolve().parents[2]
ARCHIVES = ROOT / ".anthill/ctbench"
QUESTION = ROOT / "CTBench_question/q37_full_question_information.json"
CLIENT = "EMPLOYEE_WIFI_CLIENT02"
SERVER = "GOOGLEWEBSERVER01"
AGG = "AGG_SW_01"
ROUTES = "display ip routing-table"
FIND_GATEWAY = ("explore", {"mode": "FIND_ADDRESS", "address": "10.1.110.254"})


def archived_envelopes(directory, *, select):
    case_id = json.loads((directory / f"{directory.name}.json").read_bytes())["case_id"]
    original = directory / "state.sqlite3"
    with connect(original.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (13,)
        observations = [ObservationRecord.model_validate_json(payload) for (payload,) in db.execute(
            "SELECT payload FROM observations WHERE case_id = ? ORDER BY rowid", (case_id,),
        )]
    archive = RawOutputStore(directory / "state.sqlite3.raw_outputs", case_id)
    replies = {}
    for row in observations:
        if not select(row):
            continue
        capture = row.payload["http_body_capture"]
        assert row.status.value == "SUCCEEDED" and capture["capture_complete"]
        body = archive.read_capture(
            capture["digest"], capture["captured_bytes"], account=lambda _: None,
        )
        envelope = json.loads(body)
        stdout = next(ref for ref in row.raw_output_refs if ref.stream == "stdout")
        assert stdout.capture_complete and not stdout.truncated
        assert envelope["result"].encode() == archive.read_capture(
            stdout.digest, stdout.captured_bytes, account=lambda _: None,
        )
        replies[envelope["device_name"], row.request.args["command"]] = body
    return replies


@pytest.mark.parametrize(("run", "prefix"), [("run-01", 3), ("run-02", 4), ("run-03", 4)])
async def test_ca_a_archived_negative_prefix_reaches_production_wire(
    run, prefix, tmp_path, monkeypatch,
):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from ctbench_p2_inputs import StaticReplay, sdk_record, user_payload

    directory = ARCHIVES / "ca-a" / run
    historical = ARCHIVES / "20261209-121138-Q37"
    if not (
        (directory / "state.sqlite3").is_file()
        and (directory / "sdk").is_dir()
        and (historical / "state.sqlite3").is_file()
        and (QUESTION.parent / "37").is_dir()
    ):
        pytest.skip("CA-A SDK, SQLite and Q37 capture archives are required")
    opening = user_payload(sdk_record(directory, 1, "request")["body"])
    seeds = opening["context_pack"]["authorized_investigation"]["seeds"]
    catalog = capture_commands(QUESTION.parent / "37")
    replies = archived_envelopes(directory, select=lambda row: row.initiator == "diagnosis.scoping")
    assert len(replies) == 5
    extra = archived_envelopes(historical, select=lambda row: (
        row.initiator == "diagnosis.scoping" and row.device == AGG
        and row.request.args["command"] == ROUTES
    ))
    assert len(extra) == 1 and AGG not in seeds
    api_names = {device.upper(): device for device, _ in (replies | extra)}
    replay = StaticReplay(replies | extra, question_number=37, devices=tuple(
        api_names.get(device, device) for device in catalog
    ))
    requests = []
    errors = []

    def provider(request):
        try:
            wire = json.loads(request.content)
            messages = wire["messages"]
            assert messages[0]["content"].startswith("# Scoping Agent")
            functions = {row["function"]["name"]: row["function"] for row in wire["tools"]}
            pack = user_payload(wire)["context_pack"]
            operations = pack["authorized_investigation"]["network_read_operations_by_device"]
            assert set(operations) == set(catalog)
            assert len(catalog) == 47
            requests.append(wire)
            turn = len(requests)
            if turn <= prefix:
                assert "not the full authorized network" in functions["explore"]["description"]
                return httpx.Response(200, json=sdk_record(directory, turn, "response")["body"])
            projected = [
                row["evidence_access_feedback"] for row in sdk_feedback(messages).values()
                if "evidence_access_feedback" in row
            ]
            if turn == prefix + 1:
                lookup = next(row for row in projected if row.get("mode") == "FIND_ADDRESS")
                assert lookup["nodes"] == [] and not lookup.get("new_knowledge", False)
                assert "currently accessible topology" in lookup["interpretation"]
                assert "routing context" in lookup["interpretation"]
                listing = next(row for row in projected if row.get("mode") == "LIST_DEVICES")
                devices = {row["object"]["identity"]["device"] for row in listing["devices"]}
                assert devices == {CLIENT, SERVER}
                assert "authorized device inventory" in listing["interpretation"]
                if run == "run-01":
                    return runtime.tools_reply("observe", {
                        "device": AGG, "command": ROUTES,
                        "purpose": "Check routing context on a candidate device.",
                    })
            elif turn == prefix + 2:
                assert run == "run-01"
                assert any(item["device"] == AGG and item["command"] == ROUTES
                           for item in user_payload(wire)["evidence_working_set"])
            return runtime.tools_reply("handoff", {
                "sufficiency": "PARTIAL",
                "summary": "Archived observations establish the local endpoint interfaces.",
                "unresolved": ["The source-side gateway owner and forwarding path remain unknown."],
            })
        except Exception as exc:
            errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    store = SQLiteDomainStore(tmp_path / "scoping.sqlite3")
    result = await _diagnose(
        Namespace(model="deepseek-flash"), CTBenchCase.load(QUESTION), store,
        {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        CTBenchEnvironment(replay, 37, catalog), "case:ca-a-fix-a:", scoping_only=True,
    )
    if errors:
        raise errors[0]
    for index, wire in enumerate(requests, start=1):
        (tmp_path / f"sdk-{index:02d}.json").write_text(json.dumps(wire))
    [handoff] = runtime.events(result, "scoping_result")
    assert handoff["outcome"] == "PARTIAL"
    assert handoff["handoff_mode"] == "AUTONOMOUS_RETURN"
    assert handoff["unresolved"] and handoff["topology_refs"] and handoff["evidence_refs"]
    assert handoff["physical_reads"] == len(replay.reads) == (6 if run == "run-01" else 5)
    assert set(replay.reads) - set(replies) == (set(extra) if run == "run-01" else set())
    assert not runtime.events(result, "scope_pivot")
    assert result.diagnostic_decision is None
    with store.transaction(write=False) as tx:
        topology = tx.topology(result.case_id)
    assert not topology.edges
    if run == "run-01":
        [loopback] = [
            row for row in topology.nodes.values()
            if row.object.identity == {"device": AGG, "name": "InLoop0"}
        ]
        assert loopback.attributes["route_hints:default"]


async def test_scoping_refines_an_address_from_delivered_material_after_empty_query(
    tmp_path, monkeypatch,
):
    address = "192.0.2.1"
    peer = TRANSIT[0]
    env = _environment({
        SEED: f"Interface eth0 has local address {address}/24.\n", peer: "Unused.\n",
    })
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: env)
    find = ("explore", {"mode": "FIND_ADDRESS", "address": address, "routing_context": "blue"})
    relations = ("explore", {"mode": "GET_RELATIONS", "device": SEED})
    path = ("explore", {"mode": "FIND_PATH", "path_query": {
        "kind": "TOPOLOGICAL", "start": {"object_type": "DEVICE", "identity": {"device": SEED}},
        "target": {"object_type": "DEVICE", "identity": {"device": peer}},
    }})
    turn = 0

    def provider(messages, payload):
        nonlocal turn
        turn += 1
        feedback = sdk_feedback(messages)
        if turn == 1:
            return runtime.tools_reply(*_observe(SEED))
        if turn == 2:
            return runtime.tools_reply(*find, relations, path)
        if turn == 3:
            lookup, edges, route = (
                feedback[f"call-{index}"]["evidence_access_feedback"] for index in range(3)
            )
            assert lookup["nodes"] == [] and lookup["gap"] == "NO_MATCH_IN_VISIBLE_KNOWLEDGE"
            assert "Actual connectivity remains unverified" in edges["interpretation"]
            assert not edges["edges"]
            assert "Actual forwarding remains unverified" in route["interpretation"]
            assert route["path_result"]["completeness"] == "UNKNOWN"
            return runtime.tools_reply(*find)
        if turn == 4:
            cached = feedback["call-0"]["evidence_access_feedback"]
            assert cached["status"] == "REUSED_QUERY" and not cached.get("new_knowledge", False)
            assert "currently accessible topology" in cached["interpretation"]
            [window] = payload["evidence_working_set"]
            return runtime.tools_reply("structure_update", {"assertions": [{
                "kind": "object", "subject": {"device": SEED, "type": "interface", "name": "eth0"},
                "basis_refs": [window["source_ref"]],
                "attributes": {"reported_local_address": f"{address}/24"},
                "reason": "The cited observation explicitly states the local interface and address.",
            }]})
        if turn == 5:
            assert feedback["call-0"]["results"][0]["outcome"] == "WRITTEN"
            return runtime.tools_reply(*find)
        current = feedback["call-0"]["evidence_access_feedback"]
        assert current["status"] == "OK"
        # An open association does not become a verified address in the
        # caller's queried VRF, but the newly written graph invalidates reuse.
        assert current["nodes"] == [] and current["gap"] == "NO_MATCH_IN_VISIBLE_KNOWLEDGE"
        [match] = [node for node in payload["context_pack"]["topology"]["nodes"]
                   if node["object"]["identity"].get("name") == "eth0"]
        assert match["object"]["identity"] == {"device": SEED, "name": "eth0"}
        assert match["attributes"]["open:reported_local_address"] == f"{address}/24"
        return runtime.tools_reply("handoff", {
            "sufficiency": "PARTIAL", "summary": "Identified the local interface address.",
            "unresolved": ["No path to the second device has been established."],
        })

    mock, errors = _checked_wire(provider, tmp_path)
    result, _ = await runtime.run_case(
        tmp_path, monkeypatch, mock, operations={READ_CLI}, devices=(SEED, peer),
        scoping_limits=ScopingLimits(max_reads=3, max_calls=8, case_reserve=()),
        first_action_batch=True, scoping_only=True,
    )
    if errors:
        raise errors[0]
    [handoff] = runtime.events(result, "scoping_result")
    assert handoff["physical_reads"] == 1 and handoff["handoff_mode"] == "AUTONOMOUS_RETURN"
    queries = [
        row for row in runtime.events(result, "evidence_access")
        if row["operation"] == "query_topology"
    ]
    first, reused, current = (queries[n] for n in (0, 3, 4))
    assert first["parameters_sha256"] == reused["parameters_sha256"]
    assert reused["parameters_sha256"] == current["parameters_sha256"]
    assert [row["backend_executed"] for row in (first, reused, current)] == [True, False, True]
    progress = {
        row["round"]: row for row in runtime.events(result, "scoping_turn")
        if "progress_effect" in row
    }
    assert progress[3]["progress_effect"] == "INCREMENT"
    assert "COMMITTED_TOPOLOGY" in progress[4]["progress_basis"]
