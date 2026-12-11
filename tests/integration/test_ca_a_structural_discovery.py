"""Scoping query semantics on the production CTBench SDK and persistence chain."""

import json
from argparse import Namespace
from os import environ
from pathlib import Path
from sqlite3 import connect

import httpx
import openai
import pytest
import test_runtime_p01 as runtime
from gda_fixtures import sdk_feedback
from test_p3_s5_verification import s5 as s5
from test_p3_s5_verification import sdk_role, working_windows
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
ARCHIVES = Path(environ.get("ANTHILL_READONLY_CT_ARCHIVES", ROOT / ".anthill/ctbench"))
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
                assert "scoped next-hop reports are separate" in lookup["interpretation"]
                assert "not a proven local address or a forwarding decision" in lookup["interpretation"]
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
                "handoff_readiness": "PARTIAL",
                "unresolved_premises": [{
                    "premise": "The source-side gateway owner and forwarding path remain unknown.",
                    "impact_on_diagnosis": "Endpoint observations do not establish a transit path.",
                }],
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
    assert handoff["topology_refs"] and handoff["evidence_refs"]
    with store.transaction(write=False) as tx:
        [scoping] = tx.scoping_results(result.case_id)
        assert scoping.communication_ref is None
        assert scoping.local_payload.unresolved_premises
    assert handoff["physical_reads"] == len(replay.reads) == (6 if run == "run-01" else 5)
    assert set(replay.reads) - set(replies) == (set(extra) if run == "run-01" else set())
    assert not runtime.events(result, "scope_pivot")
    assert result.diagnostic_decision is None
    with store.transaction(write=False) as tx:
        topology = tx.topology(result.case_id)
    assert all(edge.relation_type == 'ROUTE_NEXT_HOP' for edge in topology.edges.values())
    if run == "run-01":
        [loopback] = [
            row for row in topology.nodes.values()
            if row.object.identity == {"device": AGG, "name": "InLoop0"}
        ]
        assert topology.route_observations(loopback.id)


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
        "kind": "STRUCTURAL", "start": {"object_type": "DEVICE", "identity": {"device": SEED}},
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
            "handoff_readiness": "PARTIAL",
            "network_context": [{
                "statement": "Identified the local interface address.",
                "epistemic_status": "OBSERVED",
                "source_refs": [payload["evidence_working_set"][0]["evidence_ref"]],
            }],
            "unresolved_premises": [{
                "premise": "No path to the second device has been established.",
                "impact_on_diagnosis": "Do not infer connectivity from the local address.",
            }],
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


async def test_gda_replay_catalog_counts_devices_outside_workbench_page(tmp_path, monkeypatch):
    # The command directory and inventory are separately bounded views of
    # the same authorized Case. None of these transit devices has been read.
    devices = (SEED, *(f"TRANSIT_{index:02d}" for index in range(47)))
    env = _environment({device: "Available in replay.\n" for device in devices})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: env)
    seen = []

    def provider(messages, payload):
        if messages[0]["content"].startswith("# Scoping Agent"):
            return runtime.tools_reply("handoff", {
                "handoff_readiness": "PARTIAL",
                "unresolved_premises": [{
                    "premise": "The next hop is not yet established.",
                    "impact_on_diagnosis": "The transit path remains unknown.",
                }],
            })
        context = payload["context_pack"]
        directory = context["authorized_investigation"]["static_replay"]
        visible = directory["commands_by_device"]
        assert set(visible) <= set(devices)
        assert len(visible) == 12
        assert directory["omitted_devices"] == len(devices) - len(visible)
        assert directory["omitted_commands_by_device"] == {}
        seen.append(directory)
        return runtime.tools_reply("respond", {
            "decision": "abstain", "summary": "No transit observation was collected.",
        })

    mock, errors = _checked_wire(provider, tmp_path)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, mock, operations={READ_CLI}, devices=devices,
        scoping_limits=ScopingLimits(max_reads=2, max_calls=4, case_reserve=()),
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    assert len(seen) == 1
    assert result.diagnostic_decision == "abstain"
    with store.transaction(write=False) as tx:
        assert tx.observations(result.case_id) == ()


@pytest.mark.parametrize("role", ["scoping", "gda"])
async def test_explore_returns_authorized_replay_commands_before_topology_exists(
    role, tmp_path, monkeypatch,
):
    from test_r1_multihop_integration import COMMAND

    devices = (SEED, *(f"TRANSIT_{index:02d}" for index in range(47)))
    target = devices[-1]
    outside = "OUTSIDE_ASSIGNMENT"
    env = _environment({device: "Mock capture.\n" for device in (*devices, outside)})
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: env)
    seen = []
    handoff = {
        "handoff_readiness": "PARTIAL",
        "unresolved_premises": [{
            "premise": "The next hop is not yet established.",
            "impact_on_diagnosis": "The transit path remains unknown.",
        }],
    }

    def provider(messages, payload):
        scoping = messages[0]["content"].startswith("# Scoping Agent")
        if role == "gda" and scoping:
            return runtime.tools_reply("handoff", handoff)
        context = payload["context_pack"]
        if len(seen) == 0:
            replay_catalog = context["authorized_investigation"]["static_replay"]
            assert target not in replay_catalog["commands_by_device"]
            assert all(row["object"]["identity"].get("device") != target
                       for row in context.get("topology", {}).get("nodes", ()))
        seen.append(payload)
        if len(seen) == 1:
            return runtime.tools_reply("explore", {"mode": "LIST_COMMANDS", "device": target})
        feedback = sdk_feedback(messages)["call-0"]
        if len(seen) == 2:
            directory = (
                feedback.get("evidence_access_feedback") or context["evidence_access_feedback"]
            )
            assert directory["status"] == "OK"
            assert directory["coverage"] == "AUTHORIZED_STATIC_REPLAY_CATALOG"
            assert directory["device"] == target and directory["commands"] == [COMMAND]
            assert directory["new_knowledge"] is False and not directory.get("next_cursor")
            return runtime.tools_reply("explore", {"mode": "LIST_COMMANDS", "device": outside})
        assert "TOPOLOGY_DEVICE_OUTSIDE_SCOPE" in json.dumps([feedback, context])
        assert "AUTHORIZED_STATIC_REPLAY_CATALOG" not in json.dumps(feedback)
        if scoping:
            return runtime.tools_reply("handoff", handoff)
        return runtime.tools_reply("respond", {
            "decision": "abstain", "summary": "No transit observation was collected.",
        })

    mock, errors = _checked_wire(provider, tmp_path)
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, mock, operations={READ_CLI}, devices=devices,
        scoping_limits=ScopingLimits(max_reads=2, max_calls=5, case_reserve=()),
        first_action_batch=True, scoping_only=role == "scoping",
    )
    if errors:
        raise errors[0]
    assert len(seen) == 3
    [summary] = runtime.events(result, "scoping_result")
    assert summary["physical_reads"] == 0
    with store.transaction(write=False) as tx:
        assert not tx.observations(result.case_id)


async def test_q37_lldp_and_rib_reach_gda_as_typed_candidates(tmp_path, monkeypatch):
    from ctbench_p2_inputs import StaticReplay, user_payload

    capture_root = QUESTION.parent / "37"
    catalog = capture_commands(capture_root)
    core, firewall = "Core_SW_01", "FW_02"
    lldp, addresses = "display lldp neighbor brief", "display ip interface brief"
    rib, interfaces = "display ip routing-table", "display interface brief"
    ospf = "display ospf peer"
    captures = {
        (device, command): (capture_root / device / filename).read_bytes().decode()
        for device, command, filename in (
            (core, lldp, "display_lldp_neighbor_brief.txt"),
            (core, rib, "display_ip_routing-table.txt"),
            (core, ospf, "display_ospf_peer.txt"),
            (firewall, addresses, "display_ip_interface_brief.txt"),
            (firewall, interfaces, "display_interface_brief.txt"),
            (firewall, ospf, "display_ospf_peer.txt"),
        )
    }
    names = {device.upper(): device for device, _ in captures}
    replay = StaticReplay({
        (device, command): json.dumps({
            "status": "success", "device_name": device, "command_executed": command, "result": raw,
        }).encode()
        for (device, command), raw in captures.items()
    }, question_number=37, devices=tuple(names.get(device, device) for device in catalog))
    wire = []
    errors = []
    seen = {}
    route_query = {"mode": "FIND_PATH", "path_query": {
        "kind": "ROUTE_CANDIDATE", "routing_context": "default", "destination": "114.114.114.114",
        "start": {"object_type": "DEVICE", "identity": {"device": core.upper()}},
    }}

    def peer_view(edges):
        [edge] = [row for row in edges if (
            row.get("reported_target") or row["target_object"]
        ).get("reported_device") == firewall]
        assert edge["relation_type"] == "NEIGHBOR_REPORTED" and edge["basis"] == "REPORTED"
        return edge

    def check_route(row, *, resolved=False):
        assert row["completeness"] == "PARTIAL" and not row.get("paths")
        [route] = [entry for entry in row["route_candidates"] if entry["report"]["prefix"] == "0.0.0.0/0"]
        assert route["report"]["next_hop"] == "10.1.200.5"
        assert route["resolution"] == ("RESOLVED" if resolved else "UNRESOLVED")
        if resolved:
            assert route["resolved_endpoint"]["identity"] == {"device": firewall, "name": "Eth-Trunk3"}
            assert route["binding_refs"]
        return route["report_ref"]

    def provider(request):
        try:
            body = json.loads(request.content)
            wire.append(body)
            payload = user_payload(body)
            turn = len(wire)
            topology = payload["context_pack"].get("topology", {})
            if turn == 1:
                return runtime.tools_reply("observe", {
                    "device": core.upper(), "command": lldp, "purpose": "Look for CORE neighbor reports.",
                }, ("observe", {
                    "device": core.upper(), "command": rib, "purpose": "Check the reported route candidates.",
                }), ("observe", {
                    "device": core.upper(), "command": ospf, "purpose": "Observe CORE's scoped OSPF peers.",
                }))
            if turn == 2:
                assert any("GE1/0/9" in row["text"] and firewall in row["text"]
                           for row in payload.get("evidence_working_set", ()))
                return runtime.tools_reply(
                    "explore", {"mode": "GET_NEIGHBORS", "device": core.upper()},
                    ("explore", {"mode": "LIST_COMMANDS", "device": firewall}),
                    ("explore", route_query),
                )
            if turn == 3:
                feedback = sdk_feedback(body["messages"])
                directory = feedback["call-1"]["evidence_access_feedback"]
                peer = peer_view(feedback["call-0"]["evidence_access_feedback"]["edges"])
                seen["peer"] = peer["id"]
                assert peer["resolution"] == "UNRESOLVED"
                assert peer["target_object"]["kind"] == "REPORTED_ENDPOINT"
                assert "object_type" not in peer["target_object"]
                assert peer["target_object"]["local_interface"] == "GE1/0/9"
                assert not any(node["object"]["identity"].get("device") == firewall
                               for node in topology["nodes"])
                seen["route"] = check_route(feedback["call-2"]["evidence_access_feedback"]["path_result"])
                assert directory["device"] == firewall
                assert {addresses, interfaces, ospf} <= set(directory["commands"])
                return runtime.tools_reply("observe", {
                    "device": firewall, "command": addresses, "purpose": "Check the reported interface IPs.",
                }, ("observe", {
                    "device": firewall, "command": interfaces, "purpose": "Verify the reported peer interface.",
                }), ("observe", {
                    "device": firewall, "command": ospf, "purpose": "Check the independently reported reverse peer.",
                }))
            if turn == 4:
                assert any("Eth-Trunk3" in row["text"] and "10.1.200.5/30" in row["text"]
                           for row in payload.get("evidence_working_set", ()))
                return runtime.tools_reply(
                    "explore", {"mode": "GET_NEIGHBORS", "device": core.upper()},
                    ("explore", route_query),
                )
            if turn == 5:
                peer = peer_view(
                    sdk_feedback(body["messages"])["call-0"]["evidence_access_feedback"]["edges"],
                )
                assert peer["id"] == seen["peer"] and peer["resolution"] == "RESOLVED"
                assert peer["target_object"]["identity"]["device"] == firewall
                assert peer["binding_refs"]
                assert peer["reported_target"]["kind"] == "REPORTED_ENDPOINT"
                candidate = sdk_feedback(body["messages"])["call-1"]["evidence_access_feedback"]["path_result"]
                assert check_route(candidate, resolved=True) == seen["route"]
                return runtime.tools_reply("handoff", {
                    "handoff_readiness": "PARTIAL",
                    "network_context": [{
                        "statement": "CORE reports a firewall neighbor; FW_02 reports the .5 address.",
                        "epistemic_status": "OBSERVED",
                        "source_refs": [
                            next(row["evidence_ref"] for row in payload["evidence_working_set"]
                                 if row["command"] == command)
                            for command in (lldp, addresses)
                        ],
                    }],
                    "unresolved_premises": [{
                        "premise": "Actual packet forwarding and policy behavior remain unobserved.",
                        "impact_on_diagnosis": "Do not treat RIB relationships as proof of forwarding.",
                    }],
                })
            assert body["messages"][0]["content"].startswith("# General Diagnosis Agent")
            if turn == 6:
                report = peer_view(topology["edges"])
                assert report["id"] == seen["peer"] and report["resolution"] == "RESOLVED"
                pack = payload["context_pack"]
                assert report["id"] in pack["scoping_result"]["topology_refs"]
                assert pack["initial_handoff"]["payload"]["network_context"][0]["source_refs"]
                assert {"summary", "unresolved", "local_payload"}.isdisjoint(
                    {key for key, value in pack["scoping_result"].items() if value is not None}
                )
                return runtime.tools_reply("explore", route_query)
            assert turn == 7
            candidate = payload["context_pack"]["evidence_access_feedback"]["path_result"]
            assert check_route(candidate, resolved=True) == seen["route"]
            return runtime.tools_reply("respond", {
                "decision": "abstain", "summary": "Scoped RIB evidence does not prove actual forwarding.",
            })
        except Exception as exc:
            errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    store = SQLiteDomainStore(tmp_path / "q37-catalog.sqlite3")
    result = await _diagnose(
        Namespace(model="deepseek-flash"), CTBenchCase.load(QUESTION), store,
        {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        CTBenchEnvironment(replay, 37, catalog), "case:p1-q37-catalog:",
    )
    for turn, request in enumerate(wire, start=1):
        (tmp_path / f"sdk-{turn:02d}.json").write_text(json.dumps(request))
    if errors:
        raise errors[0]
    assert replay.reads == [
        (core, lldp), (core, rib), (core, ospf), (firewall, addresses), (firewall, interfaces),
        (firewall, ospf),
    ]
    [handoff] = runtime.events(result, "scoping_result")
    assert handoff["outcome"] == "PARTIAL" and handoff["physical_reads"] == 6
    assert result.diagnostic_decision == "abstain"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 6
        [scoping] = tx.scoping_results(result.case_id)
        gda_pack = user_payload(wire[5])["context_pack"]
        assert scoping.local_payload is None
        assert scoping.communication_ref == gda_pack["initial_handoff"]["message_id"]
        [confirm] = [row["payload"] for row in tx.diagnosis_events(result.case_id)
                     if row["kind"] == "scoping_handoff_delivered"]
        assert confirm["communication_ref"] == scoping.communication_ref
        graph = tx.topology(result.case_id)
        report = graph.edges[seen["peer"]]
        assert report.id in handoff["topology_refs"] and report.source in handoff["topology_refs"]
        assert report.target.reported_interface == "GigabitEthernet1/0/1"
        assert any(binding.resolves == report.id for binding in graph.edges.values())
        assert graph.edges[seen["route"]].target.next_hop == "10.1.200.5"
        assert any(binding.resolves == seen["route"] for binding in graph.edges.values())
        assert not any(edge.relation_type == "PHYSICAL_LINK" for edge in graph.edges.values())


async def test_hva_replay_command_discovery_respects_authority_not_focus(s5, tmp_path):
    from dataclasses import replace

    fixture = s5.synthetic_fixture("atomic")
    other = "OTHER_ROUTER"
    outside = "UNAUTHORIZED_ROUTER"
    fixture = replace(
        fixture, catalog=fixture.catalog | {other: (s5.INITIAL_COMMAND,)},
        replies=fixture.replies | {
            (other, s5.INITIAL_COMMAND): json.dumps({
                "status": "success", "device_name": other, "command_executed": s5.INITIAL_COMMAND,
                "result": "Replay capture inside the parent's delegable authority, outside focus.",
            }).encode(),
        },
    )
    phases = []

    def hva(turn, payload, tools):
        phases.append(turn)
        if turn == 1:
            assert "explore" in tools
            assert payload["goal"]["investigation_focus"] == [{"device": s5.DEVICE}]
            return [("explore", {"mode": "LIST_COMMANDS", "device": s5.DEVICE})]
        wire, _ = list(sdk_role(tmp_path / "catalog-hva", "# Hypothesis Verification Agent"))[-1]
        feedback = payload.get("evidence_access_feedback") or next(
            row["evidence_access_feedback"] for row in reversed(list(sdk_feedback(wire["messages"]).values()))
            if "evidence_access_feedback" in row
        )
        if turn == 2:
            assert feedback["device"] == s5.DEVICE
            assert feedback["commands"] == [s5.INITIAL_COMMAND]
            return [("explore", {"mode": "LIST_COMMANDS", "device": other})]
        if turn == 3:
            assert feedback["device"] == other and feedback["commands"] == [s5.INITIAL_COMMAND]
            return [("explore", {"mode": "LIST_COMMANDS", "device": outside})]
        assert turn == 4 and feedback["code"] == "TOPOLOGY_DEVICE_OUTSIDE_SCOPE"
        assert "commands" not in feedback
        [window] = working_windows(payload, s5.INITIAL_COMMAND)
        return [("report", {
            "status": "SUPPORTED", "basis_refs": [window["evidence_ref"]],
            "rationale": "The named peer is recorded in Init by the original observation.",
        })]

    result, store = await s5.run(fixture, tmp_path / "catalog-hva", offline_hva=hva)
    assert phases == [1, 2, 3, 4]
    assert not runtime.events(result, "verification_read")
    from anthill.case.orchestration.report_admission import committed_report, report_delivery_record_matches
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(result.case_id)
        [pointer] = [row["payload"] for row in events if row["kind"] == "verification_report"]
        report = committed_report(tx, result.case_id, pointer)
        assert report.conclusion == "SUPPORTED"
        [delivery] = [row["payload"] for row in events if row["kind"] == "verification_report_delivered"]
        assert report_delivery_record_matches(report, delivery)
