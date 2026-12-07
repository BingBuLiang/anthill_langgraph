"""P2 acceptance through the native SDK, Case Host, archive and SQLite."""

import json

import pytest
import test_runtime_p01 as runtime

from gda_fixtures import sdk_feedback
from native_tool_fixture import primitive_call

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.contracts.paths import PathResult
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment

DEVICES = ("CE", "ISP")


def obj(kind, device, **identity):
    return {"object_type": kind, "identity": {"device": device, **identity}}


def path_action():
    return {
        "mode": "FIND_PATH",
        "path_query": {"kind": "TOPOLOGICAL", "start": obj("DEVICE", "CE"),
                      "target": obj("DEVICE", "ISP")},
    }


def mock_network(monkeypatch, captures, *, truncated=()):
    calls = []

    class Replay(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                reply = {"status": "ok"}
            elif path.endswith("get_devices_list"):
                reply = {
                    "status": "success", "question_id": 1,
                    "devices": list(DEVICES), "device_count": len(DEVICES),
                }
            else:
                device, command = payload["device_name"], payload["command"]
                calls.append((device, command))
                reply = {
                    "status": "success", "device_name": device, "command_executed": command,
                    "result": captures[device, command],
                }
                if (device, command) in truncated:
                    return HTTPReply(200, json.dumps(reply).encode(), truncated=True)
            return HTTPReply(200, json.dumps(reply).encode())

    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: CTBenchEnvironment(
        Replay(), 1, {device: tuple(cmd for dev, cmd in captures if dev == device) for device in DEVICES},
    ))
    return calls


def read(device, command):
    return "read_cli", {"device": device, "command": command, "purpose": "Observe current interface structure."}


async def diagnose(tmp_path, monkeypatch, provide, *, max_turns=12, max_reads=6):
    errors, replies = [], []

    def provider(request):
        try:
            wire = json.loads(request.content)
            messages = wire["messages"]
            if "tools" not in wire:
                return runtime.completion(content={
                    "goal": {"symptoms": [{"symptom_id": "s1", "description": "Connectivity degradation",
                                           "object_hints": list(DEVICES)}]},
                    "seed_hints": list(DEVICES),
                })
            payload = json.loads(messages[-1]["content"])
            prior = list(sdk_feedback(messages).values())
            role = "scoping" if messages[0]["content"].startswith("# Scoping Agent") else "diagnosis"
            name, args, *extra = provide(role, payload, prior)
            assert primitive_call(name, args)[0] in {row["function"]["name"] for row in wire["tools"]}
            replies.append({"role": role, "tool": name, "arguments": args, "prior": prior})
            return runtime.tools_reply(name, args, *extra)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, devices=DEVICES, operations={READ_CLI},
        quotas={
            BudgetResource.NETWORK_READ: max_reads + 2, BudgetResource.LLM_CALL: max_turns + 4,
            BudgetResource.EVIDENCE_ACCESS: 40, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20,
        },
        scoping_limits=ScopingLimits(max_reads=max_reads, max_calls=max_turns, case_reserve=()),
        question="Investigate unexpected traffic behavior.",
    )
    if errors:
        raise errors[0]
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    return result, store, replies


async def test_p2_t01_path_and_neighbor_use_same_persisted_edge(tmp_path, monkeypatch):
    command = "display interface brief"
    calls = mock_network(monkeypatch, {
        (device, command): f"Synthetic port map: {device} eth0 directly cabled to {peer} eth0."
        for device, peer in (("CE", "ISP"), ("ISP", "CE"))
    })
    windows = {}
    refs = {}
    material = {}
    seen = {"scoping": 0, "diagnosis": 0}

    def provide(role, payload, prior):
        step = seen[role]
        seen[role] += 1
        for window in payload.get("evidence_working_set", ()):
            if role == "scoping" and "Synthetic port map" in window["text"]:
                windows[window["device"]] = window
        if role == "diagnosis":
            pack = payload["context_pack"]
            assert refs["link"] in pack["scoping_result"]["topology_refs"]
            assert {row["id"] for row in pack["topology"]["edges"]} == {refs["link"]}
            assert not pack.get("epistemic_state", {}).get("hypotheses")
            if step == 0:
                return "inspect_evidence", {"request": {
                    "operation": "read", "stream": "stdout", "line": 1,
                    "observation_ids": [windows["CE"]["observation_id"]],
                }}
            feedback = pack["evidence_access_feedback"]
            assert feedback["status"] in {"OK", "ALREADY_IN_CONTEXT"}
            assert feedback["observation_id"] == windows["CE"]["observation_id"]
            return "abstain", {"reason": "Forwarding still requires independent verification."}

        if step < 2:
            return read(DEVICES[step], command)
        if step == 2:
            assert set(windows) == set(DEVICES)
            with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
                before = tx.topology("case:p01")
                assert not before.edges and not before.nodes
            return "submit_topology_update", {
                "objects": [{**obj("INTERFACE", device, name="eth0"), "ref": device,
                             "basis_refs": [windows[device]["observation_id"]]} for device in DEVICES],
                "relations": [{
                    "ref": "link", "source": "CE", "target": "ISP", "relation_type": "PHYSICAL_LINK",
                    "basis_refs": [f"receipt:{windows[device]['receipt_id']}" for device in DEVICES],
                }],
            }
        if step == 3:
            assert prior[-1]["status"] == "COMMITTED"
            refs.update(prior[-1]["refs"])
            return (
                "query_topology", {"mode": "GET_RELATIONS", "relation_type": "PHYSICAL_LINK"},
                ("query_topology", {"mode": "GET_NEIGHBORS", "device": "ISP"}),
                ("query_topology", path_action()),
            )
        if step == 4:
            feedback = prior[0]["evidence_access_feedback"]
            [edge] = feedback["edges"]
            assert edge["id"] == refs["link"]
            [source] = edge["sources"]
            assert source["origin"] == "AGENT_PROPOSED"
            material.update(source)
            assert {row["id"] for row in prior[1]["evidence_access_feedback"]["edges"]} == {refs["link"]}
        outcome = PathResult.model_validate(prior[-1]["evidence_access_feedback"]["path_result"])
        assert outcome.completeness == "COMPLETE" and outcome.operational_status == "UNVERIFIED"
        [hop] = outcome.paths[0].hops
        assert hop.edge_refs == (refs["link"],)
        assert set(hop.material_refs) == set(material["material_refs"])
        assert not hop.corroborated
        assert "RELATION_GAP" not in {gap.reason for gap in outcome.gaps}
        return "return_result", {"summary": "The material identifies the structural link."}

    result, store, wire = await diagnose(tmp_path, monkeypatch, provide)
    assert calls == [(device, command) for device in DEVICES]
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert set(graph.edges) == {refs["link"]} and len(graph.nodes) == 2
    deliveries = runtime.events(result, "evidence_window_delivered")
    assert set(material["material_refs"]) <= {
        f"receipt:{row['receipt_id']}" for row in deliveries if row["actor"].startswith("diagnosis.scoping:")
    }
    assert any(row["actor"].startswith("diagnosis.general:") for row in deliveries)
    assert not runtime.events(result, "verification_assessment_committed")
    (tmp_path / "p2-t01-proof.json").write_text(json.dumps({
        "calls": calls, "wire": wire, "topology": graph.model_dump(mode="json"),
        "delivery": deliveries,
    }, indent=2))


async def test_p2_t05_unconfirmed_selector_is_handed_off_without_an_edge(tmp_path, monkeypatch):
    command = "display interface brief"
    calls = mock_network(monkeypatch, {
        ("CE", command): "eth0 description: possibly an ISP-facing cable. No neighbor identity confirmed.",
    })
    rounds = 0
    summary = "Verify the description against an actual neighboring device."

    def provide(role, payload, prior):
        nonlocal rounds
        if role == "diagnosis":
            pack = payload["context_pack"]
            assert not pack.get("leads") and pack["scoping_result"]["summary"] == summary
            return "abstain", {"reason": "The remote endpoint is unknown."}
        rounds += 1
        if rounds == 1:
            return read("CE", command)
        if rounds == 2:
            return "query_topology", path_action()
        found = PathResult.model_validate(prior[-1]["evidence_access_feedback"]["path_result"])
        assert found.completeness == "UNKNOWN" and not found.paths
        assert any(gap.reason == "RELATION_GAP" for gap in found.gaps)
        return "return_result", {"summary": summary, "unresolved": ["Remote endpoint"]}

    result, store, _ = await diagnose(tmp_path, monkeypatch, provide)
    assert calls == [("CE", command)]
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert not graph.nodes and not graph.edges


async def test_p2_t06_and_t07_current_attributes_and_conflicting_links(tmp_path, monkeypatch):
    old, new, other = "display interface brief", "display interface eth0", "display interface eth1"
    calls = mock_network(monkeypatch, {
        ("CE", old): "eth0 is UP. Description: uplink. Cable connects to ISP eth0.",
        ("CE", new): "eth0 is DOWN. Competing port annotations describe a cable to ISP eth0 or ISP eth1.",
        ("ISP", other): "eth0 and eth1 are interfaces. Current patching is ambiguous.",
    })
    step, raw, ids = 0, {}, {}

    def submit_node(status, command, **attrs):
        return {
            "objects": [{"ref": "ce", **obj("INTERFACE", "CE", name="eth0"),
                         "basis_refs": [raw[command]],
                         "attributes": {"oper_status": status, **attrs}}],
        }

    def provide(role, payload, prior):
        nonlocal step
        if role == "diagnosis":
            return "abstain", {"reason": "The competing connections require additional observation."}
        for window in payload.get("evidence_working_set", ()):
            if window["text"].startswith("eth0 is UP"):
                raw[old] = window["observation_id"]
            elif window["text"].startswith("eth0 is DOWN"):
                raw[new] = window["observation_id"]
            elif "patching is ambiguous" in window["text"]:
                raw[other] = window["observation_id"]
        step += 1
        if step == 1:
            return read("CE", old)
        if step == 2:
            return read("ISP", other)
        if step == 3:
            delta = submit_node("UP", old, description="uplink")
            delta["objects"] += [
                {"ref": f"isp{port}", **obj("INTERFACE", "ISP", name=f"eth{port}"),
                 "basis_refs": [raw[other]]} for port in (0, 1)
            ]
            delta["relations"] = [{
                "ref": "initial", "source": "ce", "target": "isp0", "relation_type": "PHYSICAL_LINK",
                "basis_refs": [raw[old]],
            }]
            return "submit_topology_update", delta
        if step == 4:
            assert prior[-1]["status"] == "COMMITTED"
            ids.update(prior[-1]["refs"])
            return read("CE", new)
        if step == 5:
            return "submit_topology_update", {"objects": [{
                "node_ref": ids["ce"], "attributes": {"oper_status": "DOWN"},
                "attribute_basis": {"oper_status": [raw[new]]},
            }]}
        if step == 6:
            return ("submit_topology_update", submit_node("UP", old),
                    ("query_topology", {"mode": "GET_NODE", "node_ref": ids["ce"]}))
        if step == 7:
            node = prior[-1]["evidence_access_feedback"]["node"]
            assert node["attributes"] == {"oper_status": "DOWN", "description": "uplink"}
            assert node["attribute_sources"]["oper_status"] != node["attribute_sources"]["description"]
            return "submit_topology_update", submit_node("UP", new) | {"relations": [{
                "ref": "other", "source": "ce", "target": ids["isp1"], "relation_type": "PHYSICAL_LINK",
                "basis_refs": [raw[new]],
            }]}
        if step == 8:
            assert set(prior[-1]["topology_refs"])
            return "query_topology", path_action()
        path = PathResult.model_validate(prior[-1]["evidence_access_feedback"]["path_result"])
        assert not any(candidate.reaches_target for candidate in path.paths)
        assert any(gap.reason == "CONFLICT_GAP" for gap in path.gaps)
        return "return_result", {"unresolved": ["Current interface status and physical endpoint"]}

    result, store, _ = await diagnose(tmp_path, monkeypatch, provide)
    assert calls == [("CE", old), ("ISP", other), ("CE", new)]
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        node = graph.nodes[ids["ce"]]
        assert node.attributes == {"description": "uplink"}
        assert ids["initial"] in graph.edges and len(graph.edges) == 2


@pytest.mark.parametrize("target_kind", ["wire", "CE"])
async def test_p2_t12_explicit_current_removal_cascades_without_inventing_absence(
    tmp_path, monkeypatch, target_kind,
):
    connected = "display interface brief"
    unrelated = "display interface eth0"
    truncated = "display interface mtu"
    removed = "display interface description"
    calls = mock_network(monkeypatch, {
        ("CE", connected): "Patch record: CE eth0 physically connected to ISP eth0.",
        ("ISP", connected): "Patch record: ISP eth0 physically connected to CE eth0.",
        ("CE", unrelated): "Interface table did not include a remote endpoint in this sample.",
        ("CE", truncated): "Possibly removed, without the complete capture.",
        ("CE", removed): "New patch record: CE eth0 connector was physically disconnected and the port was removed.",
    }, truncated={("CE", truncated)})
    step, sources, refs = 0, {}, {}
    def action(target, source):
        return {"removals": [{
            "ref": target, "basis_refs": [source],
            "reason": "Current patch record explicitly reports the port removed.",
        }]}

    def provide(role, payload, prior):
        nonlocal step
        if role == "diagnosis":
            return "abstain", {"reason": "The former port has been removed from the current map."}
        for window in payload.get("evidence_working_set", ()):
            text = window["text"]
            if text.startswith("Patch record"):
                sources[window["device"]] = window["observation_id"]
            elif text.startswith("New patch record"):
                sources["removed"] = window["observation_id"]
        step += 1
        if step <= 2:
            return read(DEVICES[step - 1], connected)
        if step == 3:
            return "submit_topology_update", {
                "objects": [{**obj("INTERFACE", device, name="eth0"), "ref": device,
                             "basis_refs": [sources[device]]} for device in DEVICES],
                "relations": [{
                    "ref": "wire", "source": "CE", "target": "ISP", "relation_type": "PHYSICAL_LINK",
                    "basis_refs": [sources["CE"]],
                }],
            }
        if step == 4:
            refs.update(prior[-1]["refs"])
            return read("CE", unrelated)
        if step == 5:
            return (
                "submit_topology_update", action(refs["wire"], sources["CE"]),
                ("query_topology", path_action()),
                read("CE", removed),
            )
        if step == 6:
            assert prior[0]["feedback"]["code"] == "TOPOLOGY_REMOVAL_REQUIRES_CURRENT_MATERIAL"
            path = PathResult.model_validate(prior[1]["evidence_access_feedback"]["path_result"])
            assert path.paths[0].hops[0].edge_refs == (refs["wire"],)
            return read("CE", truncated)
        if step == 7:
            with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
                [incomplete] = [row for row in tx.observations("case:p01") if row.truncated]
            return "submit_topology_update", action(refs["wire"], incomplete.observation_id)
        if step == 8:
            assert prior[-1]["feedback"]["code"] == "TOPOLOGY_SOURCE_UNAVAILABLE"
            return "submit_topology_update", action(refs[target_kind], sources["removed"])
        if step == 9:
            assert set(prior[-1]["removed_refs"]) == {refs["wire"], refs[target_kind]}
            return "query_topology", path_action()
        path = PathResult.model_validate(prior[-1]["evidence_access_feedback"]["path_result"])
        assert path.completeness == "UNKNOWN" and not path.paths
        return "return_result", {"unresolved": ["Other connections"]}

    result, store, _ = await diagnose(tmp_path, monkeypatch, provide, max_turns=14)
    assert calls == [
        ("CE", connected), ("ISP", connected), ("CE", unrelated), ("CE", removed), ("CE", truncated),
    ]
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert not graph.edges
        assert set(graph.nodes) == {refs["ISP"]} | ({refs["CE"]} if target_kind == "wire" else set())
    [removal] = runtime.events(result, "scoping_topology_committed")[-1]["removals"]
    assert removal["ref"] == refs[target_kind] and removal["material_refs"][0].startswith("receipt:")


@pytest.mark.parametrize("normalized", [False, True])
async def test_configuration_path_query_keeps_policy_and_source_on_wire(tmp_path, monkeypatch, normalized):
    from anthill.network.adapters.containerlab import ContainerlabReadGateway
    from anthill.network.capabilities import ConfigSnapshotResponse
    from anthill.network.frr import config_body_digest

    if normalized:
        capture_record = ContainerlabReadGateway._capture_record

        def fixture_config(self, request, capture, payload, started):
            row = capture_record(self, request, capture, payload, started)
            if request.operation != "READ_DEVICE_CONFIG":
                return row
            raw_lines = tuple(capture.stdout.decode().splitlines())
            snapshot = ConfigSnapshotResponse(
                section="bgp", view="bgpd", daemon="bgpd", command=payload["command"],
                raw_lines=raw_lines, banner_offset=0, source_config_digest=config_body_digest(raw_lines),
                completeness="COMPLETE", config_epoch=row.payload["config_epoch"],
                state_epoch=row.payload["state_epoch"], diagnostics=(),
            )
            return row.model_copy(update={
                "normalization_status": "READY",
                "payload": row.payload | snapshot.model_dump(mode="json"),
            })

        monkeypatch.setattr(ContainerlabReadGateway, "_capture_record", fixture_config)

    rounds = 0
    state = {}
    query = {
        "kind": "CONFIGURATION_DEPENDENCY",
        "start": obj("BGP_PEER", "CE", peer="192.0.2.6", vrf="default", afi_safi="ipv4"),
        "target_prefix_list": "P",
        "policy_stage": "bgp_import",
        "max_paths": 1,
        "max_hops": 2,
    }

    def provider(request):
        nonlocal rounds
        wire = json.loads(request.content)
        if "tools" not in wire:
            return runtime.completion(content=runtime.SCOPING)
        assert wire["messages"][0]["content"].startswith("# Scoping Agent")
        rounds += 1
        if rounds == 1:
            return runtime.tools_reply("read_network", {
                "device": "CE", "operation": "READ_DEVICE_CONFIG",
                "args": {"section": "bgp"}, "purpose": "Read configured policy dependencies.",
            })
        if rounds == 2:
            return runtime.tools_reply(
                "query_topology", {"mode": "FIND_PATH", "path_query": query},
                ("query_topology", {"mode": "FIND_PATH", "path_query": query | {"policy_stage": "bgp_export"}}),
                ("query_topology", {"mode": "FIND_PATH", "path_query": query | {"start": obj(
                    "BGP_PEER", "OUTSIDE", peer="192.0.2.6", vrf="default", afi_safi="ipv4",
                )}}),
            )
        replies = list(sdk_feedback(wire["messages"]).values())
        inbound, outbound, denied = replies
        found = PathResult.model_validate(inbound["evidence_access_feedback"]["path_result"])
        assert found.operational_status == "UNVERIFIED" and found.query.policy_stage == "bgp_import"
        if normalized:
            [chain] = found.paths
            assert chain.reaches_target
            assert any(hop.prefix_list == "P" and hop.evidence_refs for hop in chain.hops)
        else:
            assert not found.paths and found.completeness == "UNKNOWN"
        missing = PathResult.model_validate(outbound["evidence_access_feedback"]["path_result"])
        assert missing.completeness == "UNKNOWN" and not missing.paths
        assert "TOPOLOGY_PATH_OUTSIDE_SCOPE" in json.dumps(denied)
        state["found"] = found
        return runtime.tools_reply("return_result", {
            "summary": "The configured inbound binding references P.",
            "unresolved": ["Operational acceptance of the prefix"],
        })

    errors = []

    def checked_provider(request):
        try:
            return provider(request)
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, checked_provider, scoping_only=True, config=runtime.CONFIG + "end\n",
        scoping_limits=ScopingLimits(max_calls=5, case_reserve=()),
    )
    if errors:
        raise errors[0]
    assert rounds == 3 and bool(state["found"].paths) == normalized
    with store.transaction(write=False) as tx:
        [handoff] = tx.scoping_results(result.case_id)
        assert handoff.unresolved == ("Operational acceptance of the prefix",)
        assert {"path_query", "path_goal", "path_result"}.isdisjoint(handoff.model_dump())
        assert {"path_query", "path_goal"}.isdisjoint(handoff.goal.model_dump())
        assert bool(tx.topology(result.case_id).edges) == normalized
