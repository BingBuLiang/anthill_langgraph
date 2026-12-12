"""Scoping cognition through native SDK requests, replay, and SQLite."""

import json

import httpx
from native_tool_fixture import stored_material
import pytest
import test_runtime_p01 as runtime_fixture
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from gda_fixtures import sdk_feedback
from native_tool_fixture import scoping_handoff

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.communication import AgentEndpoint
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.network.environment import LabEnvironment


@pytest.mark.parametrize("first_update", ["mixed", "deferred"])
async def test_assertion_partial_batch_and_bounded_repair(tmp_path, monkeypatch, first_update):
    """Exercise the scoped wire, confirmed receipts, SQLite, and GDA handoff together."""
    short_command, long_command = "display vrrp verbose", "display vlan"
    short = (
        "Vlanif31 | Virtual Router 7\n Virtual IP : 192.0.2.254\n"
        "Vlanif32 | Virtual Router 11\n Virtual IP : 192.0.2.253\n"
        "Vlanif32 | Virtual Router 11\n Virtual IP : 2001:db8::fe\n"
    ).ljust(216, " ") + "\n"
    long = "VLAN membership snapshot\n" + "x" * 3628 + "\nTAIL-MEMBER\n"
    long = long.ljust(3667, " ") + "\n"
    assert len(short) == 217 and len(long) == 3668
    physical = []

    class Replay(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                body = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                body = {"status": "success", "question_id": 1, "devices": ["EDGE"], "device_count": 1}
            else:
                command = payload["command"]
                physical.append(command)
                body = {"status": "success", "device_name": "EDGE", "command_executed": command,
                        "result": {short_command: short, long_command: long}[command]}
            return HTTPReply(200, json.dumps(body).encode())

    catalog = {"EDGE": (short_command, long_command, "display interface brief")}
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: CTBenchEnvironment(Replay(), 1, catalog))
    scoping = 0
    gda_windows = []
    delivered_handoffs = []
    evidence = {}
    long_source = None
    long_receipt = None
    parsed_graph = None

    def item(subject, source, **fields):
        return {"subject": subject, "basis_refs": [source], **fields}

    def read(command):
        return {"device": "EDGE", "command": command, "purpose": "Observe current device structure."}

    def provider(request):
        nonlocal scoping, long_source, long_receipt, parsed_graph
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "The local route is missing.",
                                       "object_hints": ["EDGE"]}]},
                "seed_hints": ["EDGE"],
            })
        payload = json.loads(messages[-1]["content"])
        tools = {row["function"]["name"]: row for row in wire["tools"]}
        if not messages[0]["content"].startswith("# Scoping Agent"):
            gda_windows.extend(material_ranges(payload))
            delivered_handoffs.append(payload["context_pack"]["initial_handoff"])
            [gap] = payload["context_pack"]["scoping_result"]["scoping_raw_coverage"]
            assert gap["captured_bytes"] == 3668 and gap["unread_ranges"] == [[2313, 3668]]
            assert any(window["ref"] == gap["observation_id"]
                       and window["text"] == long for window in gda_windows)
            return tools_reply("abstain", {"reason": "The upstream dependency remains unresolved."})

        scoping += 1
        schema_bytes = len(json.dumps(tools["structure_update"], separators=(",", ":")).encode())
        assert 0 < schema_bytes <= 16 * 1024
        assert set(tools["structure_update"]["function"]["parameters"]["properties"]) == {"assertions"}
        if scoping == 1:
            assert not physical
            pack = payload["context_pack"]
            assert "context_needs" not in pack
            with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(
                write=False
            ) as tx:
                assert tx.observations("case:p01") == ()
                revision, budget = tx.budget("case:p01", "VERIFICATION")
                assert revision == 0 and budget.used == {BudgetResource.LLM_CALL: 1}
            return tools_reply("read_cli", read(short_command), ("read_cli", read(long_command)),
                               ("read_cli", read("display interface brief")))
        tool_results = sdk_feedback(messages)
        if scoping == 2:
            with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
                parsed_graph = tx.topology("case:p01")
                assert len(parsed_graph.nodes) == 5 and len(parsed_graph.edges) == 3
            assert tool_results["call-2"]["feedback"]["code"] == "SCOPING_NETWORK_READ_LIMIT"
            assert tool_results["call-2"]["feedback"]["resource"] == "NETWORK_READ"
            short_window, long_window = sorted(material_ranges(payload), key=lambda r: len(r["text"]))
            long_source = long_window["ref"]
            long_receipt = long_window["source_ref"]
            feedback = tool_results["call-1"]["evidence_access_feedback"]
            assert short_window["text"] == short and long_window["text"] == long[:2313]
            assert feedback["code"] == "MODEL_RAW_BYTES_EXHAUSTED"
            assert feedback["undelivered_ranges"] == [[2313, 3668]]
            evidence.update(short_window)
            candidate = item("EDGE Vlanif32 VRRP group 11", evidence["source_ref"])
            additional = item(
                "EDGE interface Vlanif31",
                evidence["source_ref"], attributes={"virtual_router_report": "Virtual Router 7"},
                reason="The bounded VRRP output reports Virtual Router 7 on Vlanif31.",
            )
            return tools_reply("structure_update", {
                "assertions": [candidate, additional] if first_update == "mixed" else [candidate],
            }, ("handoff", scoping_handoff(statements=[("Candidate", ["ev:fabricated"])])))
        if scoping == 4:
            return tools_reply("handoff", scoping_handoff(("What is the physical uplink?", "The downstream dependency remains unverified.")))
        assert scoping == 3 and payload["remaining_resources"]["MODEL_RAW_BYTES"] == 0
        assert payload["remaining_resources"]["EVIDENCE_ACCESS"] == 0
        assert {"structure_update", "handoff"} <= tools.keys()
        receipt = tool_results["call-0"]
        assert receipt["status"] == ("PARTIAL" if first_update == "mixed" else "REJECTED")
        assert [row["outcome"] for row in receipt["results"]] == (
            ["AMBIGUOUS_SUBJECT", "WRITTEN"] if first_update == "mixed" else ["AMBIGUOUS_SUBJECT"]
        )
        assert tool_results["call-1"]["status"] == "REJECTED"
        with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
            now = tx.topology("case:p01")
            assert now.nodes.keys() == parsed_graph.nodes.keys()
            assert now.edges == parsed_graph.edges
            if first_update == "mixed":
                [changed] = [row for ref, row in now.nodes.items() if row != parsed_graph.nodes[ref]]
                assert changed.object.identity["name"] == "Vlanif31"
                assert changed.attributes["open:virtual_router_report"] == "Virtual Router 7"
            else:
                assert now == parsed_graph
        return tools_reply("structure_update", {"assertions": [item("EDGE", long_receipt)]})

    failures = []

    def checked_provider(request):
        try:
            return provider(request)
        except Exception as exc:
            failures.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, checked_provider, devices=("EDGE",), operations={READ_CLI},
        scoping_limits=ScopingLimits(max_reads=2, max_calls=5, max_raw_bytes=2530, max_accesses=2, case_reserve=()),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    if failures:
        raise failures[0]
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert physical == [short_command, long_command]
    [handoff] = events(result, "scoping_result")
    assert handoff["stop_reason"] == "RETURN_RESULT"
    assert handoff["model_calls"] == 4 and handoff["budget_used"]["MODEL_RAW_BYTES"] == 2530
    assert gda_windows and all(window["source_ref"].removeprefix("receipt:") != evidence["source_ref"].removeprefix("receipt:") for window in gda_windows)
    [delivery] = events(result, "scoping_handoff_delivered")
    assert delivery["communication_ref"] == handoff["communication_ref"]
    with store.transaction(write=False) as tx:
        _, runtime_budget = tx.budget(result.case_id, "VERIFICATION")
        assert runtime_budget.used[BudgetResource.NETWORK_READ] == 2
        assert runtime_budget.reservations == {}
        graph = tx.topology(result.case_id)
        instances = {(node.object.identity["vrid"], node.object.identity["family"])
                     for node in graph.nodes.values() if node.object.object_type == "VRRP_INSTANCE"}
        assert instances == {("7", "ipv4"), ("11", "ipv4"), ("11", "ipv6")}
        assert all(node.object.identity["device"] == "EDGE" for node in graph.nodes.values())
        assert graph.edges.keys() == parsed_graph.edges.keys()
        assert not any(source.origin == "AGENT_PROPOSED" for edge in graph.edges.values()
                       for source in edge.sources)
        changed = events(result, "scoping_structural_assertion_committed")
        assert [row["index"] for row in changed] == ([1, 0] if first_update == "mixed" else [0])
        [device] = [node for node in graph.nodes.values() if node.object.object_type == "DEVICE"]
        [source] = device.sources
        [receipt_ref] = source.refs
        [window] = [row for row in events(result, "evidence_window_delivered")
                    if row["receipt_id"] == receipt_ref.removeprefix("receipt:")]
        assert window["observation_id"] == stored_material(store, result.case_id)[long_source] and window["stream"] == "stdout"
        assert (window["start_byte"], window["end_byte"]) == (0, 2313)
        [committed] = tx.scoping_results(result.case_id)
        [delivered] = delivered_handoffs
        receiver = AgentEndpoint(role="diagnosis.general", execution_ref=delivery["receiver"])
        envelope = tx.communication(result.case_id, committed.communication_ref, receiver=receiver)
        assert envelope.message_id == delivered["message_id"]
        assert envelope.payload.model_dump(mode="json", exclude_none=True) == delivered["payload"]
        assert envelope.payload.unresolved_premises[0].premise == "What is the physical uplink?"
        assert committed.local_payload is None
        assert not tx.spans(result.case_id)




async def test_scoping_retry_consumes_the_last_model_call(tmp_path, monkeypatch):
    scoping = 0

    def provider(request):
        nonlocal scoping
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content=SCOPING)
        if not messages[0]["content"].startswith("# Scoping Agent"):
            return tools_reply("abstain", {"reason": "No additional evidence is available."})
        scoping += 1
        payload = json.loads(messages[-1]["content"])
        resources = payload["remaining_resources"]
        assert resources["LLM_CALL"] == 3 - scoping
        if scoping == 2:
            assert {row["function"]["name"] for row in wire["tools"]} == {"handoff"}
            assert "Call handoff once" in payload["final_instruction"]
            assert payload["termination"]["trigger"] == "MODEL_BUDGET"
        assert scoping <= 2
        if scoping == 1:
            assert "final_instruction" not in payload
            return httpx.Response(503, json={"error": {"message": "temporary fixture failure"}})
        return tools_reply("handoff", scoping_handoff())

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI},
        scoping_limits=ScopingLimits(max_calls=2, max_raw_bytes=0, case_reserve=()),
    )
    assert result.status is CaseStatus.ABSTAINED
    [handoff] = events(result, "scoping_result")
    assert scoping == handoff["model_calls"] == 2
    assert handoff["stop_reason"] == "RETURN_RESULT_ASSISTED" and handoff["physical_reads"] == 0
    assert handoff["return_trigger"] == "MODEL_BUDGET"
    assert handoff["handoff_mode"] == "HOST_ASSISTED_RETURN"
    assert handoff["communication_ref"]



async def test_current_topology_is_neutral_and_preserves_adopted_material(tmp_path, monkeypatch):
    scoping = general = 0
    refs = {}

    def provider(request):
        nonlocal scoping, general
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(messages[-1]["content"])
        pack = payload["context_pack"]
        replies = list(sdk_feedback(messages).values())
        if messages[0]["content"].startswith("# Scoping Agent"):
            scoping += 1
            if scoping == 1:
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_BGP_PEER_STATUS",
                    "scope": {"vrf": "default", "afi_safi": "ipv4"}, "purpose": "Observe peer state",
                })
            if scoping in {2, 3}:
                peer_list = next(row for row in pack["evidence_summary"] if row["fact"].get("peers"))
                refs["evidence"] = peer_list["evidence_id"]
                [parser_edge] = pack["topology"]["edges"]
                assert parser_edge["source_origins"] == ["OBSERVATION_DERIVED"]
                refs["parser_edge"] = parser_edge["id"]
                [peer] = [node for node in pack["topology"]["nodes"]
                          if node["object"]["object_type"] == "BGP_PEER"]
                refs["peer"] = peer["id"]
                [device] = [node for node in pack["topology"]["nodes"]
                            if node["object"]["object_type"] == "DEVICE"]
                relation = {
                    "subject": peer["id"], "target": device["id"],
                    "relation": "bgp_peer_on_device", "basis_refs": [refs["evidence"]],
                }
                if scoping == 2:
                    return tools_reply("structure_update", {"assertions": [relation, {
                        "subject": device["id"],
                        "attributes": {"reported_peer_count": 1}, "basis_refs": [refs["evidence"]],
                        "reason": "The delivered BGP peer summary lists exactly one local peer.",
                    }]})
                assert [row["outcome"] for row in replies[-1]["results"]] == [
                    "ALREADY_EXISTS", "WRITTEN",
                ]
                return tools_reply("structure_update", {"assertions": [relation]})
            if scoping == 4:
                assert [row["outcome"] for row in replies[-1]["results"]] == ["ALREADY_EXISTS"]
                assert refs["parser_edge"] in replies[-1]["results"][0]["refs"]
                return tools_reply("handoff", scoping_handoff(("Upstream route", "The downstream dependency remains unverified.")))
            pytest.fail("unexpected Scoping turn")

        general += 1
        if general == 1:
            assert any(node["id"] == refs["peer"] for node in pack["topology"]["nodes"])
            assert not {"leads", "context_needs"} & pack.keys()
            [premise] = pack["initial_handoff"]["payload"]["unresolved_premises"]
            assert premise["premise"] == "Upstream route"
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "ref": "local:upstream", "mechanism": "The peer session may be unavailable.",
                "rationale": "Check whether the session is available to carry routes.",
                "basis_refs": [refs["peer"]],
            }]})
        [hypothesis] = pack["epistemic_state"]["hypotheses"]
        [ground] = pack["cognition_graph"]["relations"]
        assert ground["source"]["ref"] == refs["peer"] and ground["relation"] == "GROUNDS"
        if general == 2:
            return tools_reply("submit_claims", {"relations": [{
                "target_ref": hypothesis["ref"], "relation": "SUPPORTS", "source_ref": refs["peer"],
                "reason": "A peer was recorded.",
            }]})
        if general == 3:
            issue = payload["admission_feedback"]
            assert issue["code"] == "STRUCTURE_NO_DIRECTIONAL_BASIS"
            assert "GROUNDS" in issue["next_step"] and "Evidence" in issue["next_step"]
            return tools_reply("query_topology", {"mode": "GET_NODE", "node_ref": refs["peer"]})
        assert pack["evidence_access_feedback"]["node"]["id"] == refs["peer"]
        return tools_reply("abstain", {"reason": "Independent route evidence is required."})

    failures = []

    def traced_provider(request):
        try:
            return provider(request)
        except Exception as exc:
            failures.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, traced_provider, scoping_limits=ScopingLimits(case_reserve=()),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
        extra_operations=("READ_BGP_PEER_STATUS",), bgp_summary={
            "vrfName": "default", "totalPeers": 1, "displayedPeers": 1, "as": 65000,
            "routerId": "192.0.2.5",
            "peers": {"192.0.2.6": {"remoteAs": 65001, "state": "Established"}},
        },
    )
    if failures:
        raise failures[0]
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert (scoping, general) == (4, 4)
    assert len(events(result, "scoping_structural_assertion_committed")) == 1
    [accepted] = events(result, "cognition_committed")
    [ground] = accepted["relations"]
    assert ground["source"]["ref"] == refs["peer"] and ground["relation"] == "GROUNDS"
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert set(graph.edges) == {refs["parser_edge"]}
        assert {source.origin for source in graph.edges[refs["parser_edge"]].sources} == {
            "OBSERVATION_DERIVED",
        }
        [observation] = tx.observations(result.case_id)
    epochs = ContextEpochs(
        config_epoch=observation.payload["config_epoch"], state_epoch=observation.payload["state_epoch"],
    )
    restarted = VerificationCaseApplication(
        environment=LabEnvironment(lab_name="offline", docker_endpoint="unused",
                                   docker_cli="/unavailable-device-transport"),
        domain_store=SQLiteDomainStore(store.path), allow_model_raw_output=True,
    )

    async def recovered_basis(accepted_epochs):
        recovered = await restarted.recover_diagnosis(result.case_id, current_epochs=accepted_epochs)
        return [row["source"]["ref"] for row in recovered["current_epistemic"]["cognition_graph"]["relations"]]

    assert await recovered_basis(epochs) == [refs["peer"]]
    assert await recovered_basis(epochs.model_copy(update={"state_epoch": "new-epoch"})) == []
    changed = graph.model_copy(deep=True)
    peer = changed.nodes[refs["peer"]]
    # Simulate a later, valid graph revision while preserving the peer identity.
    # The fixture's normalized peer summary directly reports this session state.
    changed.nodes[peer.id] = peer.model_copy(update={
        "attributes": {**peer.attributes, "open:reported_session_state": "Established"},
        "attribute_sources": {**peer.attribute_sources, "open:reported_session_state": peer.sources},
    })
    with store.transaction() as tx:
        tx.replace_topology(graph, changed)
    assert await recovered_basis(epochs) == []


@pytest.mark.parametrize("fault", ["retry-503", "cancel"])
async def test_topology_transport_boundaries(tmp_path, monkeypatch, fault):
    from asyncio import CancelledError

    scoping = 0
    retry_window = None
    captured = []

    def provider(request):
        nonlocal scoping, retry_window
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content=SCOPING)
        if not messages[0]["content"].startswith("# Scoping Agent"):
            return tools_reply("abstain", {"reason": "The downstream path remains open."})
        captured.append(wire)
        scoping += 1
        if scoping == 1:
            return tools_reply("read_cli", {
                "device": "CE", "command": "show interface brief", "purpose": "Observe local attachment",
            })
        if scoping == 3 and fault == "cancel":
            raise CancelledError
        [tool] = list(sdk_feedback(messages).values())
        [window] = material_ranges(json.loads(messages[-1]["content"]))
        if fault == "retry-503" and scoping == 2:
            retry_window = window
            return httpx.Response(503, json={"error": {"message": "temporary test failure"}})
        if fault == "retry-503":
            assert window == retry_window
        update = {"assertions": [{
            "subject": "CE", "basis_refs": [window["source_ref"]],
        }]}
        if fault == "cancel":
            return tools_reply("structure_update", update)
        return tools_reply("structure_update", update, ("handoff", scoping_handoff(
            ("Which downstream path uses the interface?", "The topology remains partial."),
        )))

    options = {
        "scoping_limits": ScopingLimits(max_calls=4, case_reserve=()), "operations": {READ_CLI},
        "quotas": {BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    }
    if fault == "cancel":
        with pytest.raises(CancelledError):
            await run_case(tmp_path, monkeypatch, provider, **options)
        store = SQLiteDomainStore(tmp_path / "p01.db")
        with store.transaction(write=False) as tx:
            assert len(tx.topology("case:p01").nodes) == 1
            assert len(tx.observations("case:p01")) == 1
            trace = tx.diagnosis_events("case:p01")
        assert any(row["kind"] == "scoping_interrupted" for row in trace)
        assert not any(row["kind"] == "scoping_result" for row in trace)
    else:
        result, store = await run_case(tmp_path, monkeypatch, provider, **options)
        assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
        [handoff] = events(result, "scoping_result")
        assert handoff["model_calls"] == 3 and handoff["physical_reads"] == 1
        width = len(retry_window["text"].encode())
        assert handoff["budget_used"]["MODEL_RAW_BYTES"] == width
        windows = events(result, "evidence_window_delivered")
        [confirmation] = [row for row in windows if row["actor"].startswith("diagnosis.scoping:")]
        assert "receipt:" + confirmation["receipt_id"] == stored_material(store, result.case_id)[retry_window["source_ref"]]
        trace = result.diagnosis_trace
    assert scoping == 3
    (tmp_path / "transport-proof.json").write_text(json.dumps({
        "fault": fault, "requests": captured,
        "trace": [row for row in trace if row["kind"] in {
            "scoping_interrupted", "scoping_structural_assertion_committed", "scoping_result",
            "evidence_window_delivered", "evidence_working_set_dispatched", "llm_finished",
        }],
    }, ensure_ascii=False, indent=2))


@pytest.mark.parametrize(("defect", "outcome"), [
    ("old_graph_envelope", None),
    ("legacy_alias", "INVALID_ARGUMENTS"),
    ("duplicate_basis", "INVALID_ARGUMENTS"),
    ("undelivered-observation", "SOURCE_NOT_AUTHORIZED"),
    ("bare-raw-evidence", "SOURCE_NOT_AUTHORIZED"),
    ("old-exact-quote", "INVALID_ARGUMENTS"),
    ("obsolete-lead-field", None),
    ("obsolete-need-create", None),
    ("unknown-endpoint", "AMBIGUOUS_SUBJECT"),
    ("wrong-relation-endpoint", "INVALID_RELATION"),
    ("open-world-absence", None),
    ("bad_tool_name", "NO_DISPATCH"),
])
async def test_invalid_assertion_and_independent_cli_on_native_wire(tmp_path, monkeypatch, defect, outcome):
    scoping = 0
    results = {}
    provider_errors = []

    def provider(request):
        nonlocal scoping, results
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content={**SCOPING, "seed_hints": ["CE", "ISP"]})
        messages = wire["messages"]
        if not messages[0]["content"].startswith("# Scoping Agent"):
            return tools_reply("abstain", {"reason": "The upstream path remains open."})
        scoping += 1
        menu = {tool["function"]["name"]: tool["function"]["parameters"] for tool in wire["tools"]}
        assert "context_need_updates" not in menu["structure_update"]["properties"]
        if "explore" in menu:
            assert "include_historical" not in menu["explore"]["properties"]
        command = {"device": "CE", "command": "show interface brief", "purpose": "Inspect local attachments."}
        if scoping == 1:
            return tools_reply("read_cli", command)
        if scoping == 2:
            payload = json.loads(messages[-1]["content"])
            [window] = material_ranges(payload)
            item = {"subject": "CE", "basis_refs": [window["source_ref"]]}
            update = {"assertions": [item]}
            if defect == "old_graph_envelope":
                update = {"objects": [{"ref": "o1", "object_type": "DEVICE",
                                       "identity": {"device": "CE"}, "basis_refs": item["basis_refs"]}]}
            elif defect == "legacy_alias":
                item["ref"] = "local:o1"
            elif defect == "duplicate_basis":
                item["basis_refs"] *= 2
            elif defect == "undelivered-observation":
                item["basis_refs"] = ["obs:never-delivered"]
            elif defect == "bare-raw-evidence":
                index = stored_material(SQLiteDomainStore(tmp_path / "p01.db", read_only=True))
                item["basis_refs"] = [f"ev:{index[window['ref']]}:raw-cli"]
            elif defect == "old-exact-quote":
                item["basis_refs"] = [{"source": window["ref"], "quote": window["text"]}]
            elif defect == "obsolete-lead-field":
                update["leads"] = [{"statement": "Check the local attachment."}]
            elif defect == "obsolete-need-create":
                update["context_need_updates"] = [{"kind": "PHYSICAL_ADJACENCY", "question": "What is the uplink?"}]
            elif defect in {"wrong-relation-endpoint", "unknown-endpoint"}:
                item.update(
                    relation="physical_link",
                    target="unknown" if defect == "unknown-endpoint" else "CE interface eth0",
                )
            elif defect == "open-world-absence":
                update["candidates"] = [{"statement": "There are no other attachments."}]
            else:
                # An unexposed tool is a protocol-level error, unlike a bad assertion.
                item["alias"] = "old"
            name = "unknown_read" if outcome == "NO_DISPATCH" else "read_cli"
            return tools_reply("structure_update", update, (name, {**command, "device": "ISP"}))
        results = sdk_feedback(messages)
        return tools_reply("handoff", scoping_handoff())

    def checked_provider(request):
        try:
            return provider(request)
        except Exception as exc:
            provider_errors.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, checked_provider, devices=("CE", "ISP"), operations={READ_CLI},
        scoping_limits=ScopingLimits(max_calls=4, max_reads=3, case_reserve=()),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    if provider_errors:
        raise provider_errors[0]
    assert result.status is CaseStatus.ABSTAINED and scoping == 3
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert not graph.nodes and not graph.edges
        assert not tx.spans(result.case_id)
        observations = tx.observations(result.case_id)
        assert {row.device for row in observations} == (
            {"CE"} if outcome == "NO_DISPATCH" else {"CE", "ISP"}
        )
        assert all(row.raw_output_refs for row in observations)
    assert not events(result, "scoping_structural_assertion_committed")
    if outcome != "NO_DISPATCH":
        assert results["call-1"]["status"] == "executed"
        rejected = results["call-0"]
        assert rejected["status"] == "REJECTED"
        if outcome is None:
            assert rejected["code"] == "INVALID_TOOL_ARGUMENTS"
            assert "results" not in rejected
        else:
            assert [row["outcome"] for row in rejected["results"]] == [outcome]


@pytest.mark.parametrize(("changed", "error"), [
    ("topology", "TOPOLOGY_CONTEXT_CHANGED"),
    ("scope", "DIAGNOSIS_READ_SCOPE_CHANGED"),
    ("evidence", "DIAGNOSIS_READ_EVIDENCE_CHANGED"),
])
async def test_scoping_commit_rejects_stale_authority_and_writes_no_partial_delta(
    tmp_path, monkeypatch, changed, error,
):
    from anthill.case.diagnosis_trace import DiagnosisTrace
    from anthill.contracts.claims import ObjectRef
    from anthill.contracts.errors import ContractViolation
    from anthill.contracts.relations import RelationOrigin, TopologySource

    append = DiagnosisTrace.append
    injected = []
    actual_cas_errors = []

    def change_before_commit(self, kind, payload, **kwargs):
        if kind == "scoping_structural_assertion_committed" and not injected:
            with self.store.transaction() as tx:
                previous = tx.topology(self.case_id)
                if changed == "topology":
                    graph = previous.model_copy(deep=True)
                    graph.put_node(
                        ObjectRef(object_type="INTERFACE", identity={"device": "CE", "name": "eth9"}),
                        TopologySource(origin=RelationOrigin.USER_REPORTED, refs=("report:fixture",)),
                    )
                    tx.replace_topology(previous, graph)
                elif changed == "scope":
                    scope = tx.scope(self.case_id)
                    tx.replace_scope(scope.model_copy(update={"revision": scope.revision + 1}), scope.revision)
                else:
                    tx.mark_evidence_invalid(self.case_id, stored_material(self.store, self.case_id)[evidence_ref], "The fixture source was withdrawn.")
                injected.append(tx.topology(self.case_id))
        try:
            return append(self, kind, payload, **kwargs)
        except ContractViolation as exc:
            if kind == "scoping_structural_assertion_committed":
                actual_cas_errors.append(str(exc).partition(":")[0])
            raise

    monkeypatch.setattr(DiagnosisTrace, "append", change_before_commit)
    evidence_ref = None
    calls = 0

    def provider(request):
        nonlocal calls, evidence_ref
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        calls += 1
        if calls == 1:
            return tools_reply("read_network", {
                "device": "CE", "operation": "READ_BGP_PEER_STATUS",
                "scope": {"vrf": "default", "afi_safi": "ipv4"}, "purpose": "Observe local peer state.",
            })
        if calls == 2:
            pack = json.loads(wire["messages"][-1]["content"])["context_pack"]
            evidence_ref = next(
                row["evidence_id"] for row in pack["evidence_summary"] if row["fact"].get("peers")
            )
            # Both items pass outer binding; a global CAS failure must prevent
            # the second one from being evaluated, not turn it into a retry.
            # CE itself is already known. Exercise an actual write before racing it.
            item = {
                "subject": "CE", "basis_refs": [evidence_ref],
                "attributes": {"reported_peer_count": 1},
                "reason": "The BGP summary reports one peer.",
            }
            return tools_reply("structure_update", {"assertions": [item, item]})
        return tools_reply("handoff", scoping_handoff(("The source or active structure changed.", "The downstream dependency remains unverified.")))

    result, store = await run_case(
        tmp_path, monkeypatch, provider, scoping_only=True,
        scoping_limits=ScopingLimits(max_calls=4, case_reserve=()),
        bgp_summary={
            "vrfName": "default", "totalPeers": 1, "displayedPeers": 1, "as": 65000,
            "routerId": "192.0.2.5", "peers": {"192.0.2.6": {"remoteAs": 65001, "state": "Established"}},
        },
        extra_operations=("READ_BGP_PEER_STATUS",),
    )
    assert len(injected) == 1
    assert actual_cas_errors == [error]
    assert calls == 2
    # The assertion batches stop immediately; the overall Case cannot publish a
    # handoff against stale authority. Both facts are visible without private text.
    stopped = events(result, "scoping_tool_result")[-1]
    assert (stopped["status"], stopped["code"], stopped["unexecuted_from"]) == (
        "STOPPED", "SCOPING_ASSERTION_CONTEXT_FAILED", 1,
    )
    assert result.context_pack.scoping_result is None
    [failure] = events(result, "diagnosis_stopped")
    assert failure["reason"] == error and failure["terminal_response"] == "not_attempted"
    assert not events(result, "scoping_structural_assertion_committed")
    private = [
        json.loads((tmp_path / "p01.db.model_debug" / row["record"]["ref"]).read_bytes())[
            "payload"
        ]["result"]
        for row in events(result, "scoping_interaction_structure_item_outcome")
    ]
    assert [(row["index"], row["outcome"]) for row in private] == [
        (0, "SYSTEM_FAILURE"), (1, "NOT_EXECUTED"),
    ]
    assert "The fixture source was withdrawn." not in json.dumps(stopped)
    with store.transaction(write=False) as tx:
        assert tx.topology(result.case_id) == injected[0]
        assert len(tx.observations(result.case_id)) == 1
