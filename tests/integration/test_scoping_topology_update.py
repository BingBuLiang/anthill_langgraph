"""Scoping cognition through native SDK requests, replay, and SQLite."""

import json
from sqlite3 import OperationalError

import httpx
import pytest
import test_runtime_p01 as runtime_fixture
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.network.environment import LabEnvironment


@pytest.mark.parametrize("first_update", ["mixed", "deferred"])
async def test_topology_atomic_rejection_and_bounded_repair(tmp_path, monkeypatch, first_update):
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
    evidence = {}
    long_source = None
    parsed_graph = None

    def proposal(ref, object_type, **identity):
        return {"ref": ref, "object_type": object_type, "identity": identity,
                "basis_refs": [evidence["observation_id"]]}

    def read(command):
        return {"device": "EDGE", "command": command, "purpose": "Observe current device structure."}

    def provider(request):
        nonlocal scoping, long_source, parsed_graph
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
            gda_windows.extend(payload["evidence_working_set"])
            [gap] = payload["context_pack"]["scoping_result"]["scoping_raw_coverage"]
            assert gap["captured_bytes"] == 3668 and gap["unread_ranges"] == [[2313, 3668]]
            assert any(window["observation_id"] == gap["observation_id"]
                       and window["text"] == long for window in gda_windows)
            return tools_reply("abstain", {"reason": "The upstream dependency remains unresolved."})

        scoping += 1
        schema_bytes = len(json.dumps(tools["submit_topology_update"], separators=(",", ":")).encode())
        assert 0 < schema_bytes <= 5000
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
        tool_results = {
            row["tool_call_id"]: json.loads(row["content"]) for row in messages if row["role"] == "tool"
        }
        if scoping == 2:
            with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
                parsed_graph = tx.topology("case:p01")
                assert len(parsed_graph.nodes) == 5 and len(parsed_graph.edges) == 3
            assert tool_results["call-2"]["feedback"]["code"] == "SCOPING_NETWORK_READ_LIMIT"
            assert tool_results["call-2"]["feedback"]["resource"] == "NETWORK_READ"
            short_window, long_window = payload["evidence_working_set"]
            long_source = long_window["observation_id"]
            feedback = tool_results["call-1"]["evidence_access_feedback"]
            assert short_window["text"] == short and long_window["text"] == long[:2313]
            assert feedback["code"] == "MODEL_RAW_BYTES_EXHAUSTED"
            assert feedback["undelivered_ranges"] == [[2313, 3668]]
            evidence.update(short_window)
            return tools_reply(
                "submit_topology_update",
                {
                    "objects": [
                        proposal("unclear", "VRRP_INSTANCE", interface="Vlanif32", vrid="11"),
                        *(
                            [
                                proposal("interface", "INTERFACE", name="Vlanif31"),
                                proposal(
                                    "identified", "VRRP_INSTANCE", interface="Vlanif31", vrid="7", family="ipv4",
                                ),
                            ]
                            if first_update == "mixed"
                            else []
                        ),
                    ],
                    **(
                        {
                            "relations": [
                                {
                                    "ref": "binding",
                                    "source": "unclear",
                                    "target": "interface",
                                    "relation_type": "VRRP_INSTANCE_ON_INTERFACE",
                                    "basis_refs": [
                                        evidence["observation_id"]
                                    ],
                                }
                            ]
                        }
                        if first_update == "mixed"
                        else {}
                    ),
                },
                ("return_result", {}),
            )
        if scoping == 4:
            return tools_reply("return_result", {"unresolved": ["What is the physical uplink?"]})
        assert scoping == 3 and payload["remaining_resources"]["MODEL_RAW_BYTES"] == 0
        assert payload["remaining_resources"]["EVIDENCE_ACCESS"] == 0
        assert {"submit_topology_update", "return_result"} <= tools.keys()
        receipt = tool_results["call-0"]
        assert receipt["status"].lower() == "rejected"
        assert "family" in str(receipt["feedback"])
        assert tool_results["call-1"]["status"] == "REJECTED"
        with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(write=False) as tx:
            assert tx.topology("case:p01") == parsed_graph
        repair = {"objects": [
            proposal("vr32", "VRRP_INSTANCE", interface="Vlanif32", vrid="11", family="ipv6"),
            {**proposal("device", "DEVICE", device="EDGE"), "basis_refs": [long_source]},
        ]}
        if first_update == "mixed":
            repair["objects"] += [
                proposal("interface", "INTERFACE", name="Vlanif31"),
                proposal("vr31", "VRRP_INSTANCE", interface="Vlanif31", vrid="7", family="ipv4"),
            ]
            repair["relations"] = [{
                "source": "vr31", "target": "interface",
                "relation_type": "VRRP_INSTANCE_ON_INTERFACE", "basis_refs": [evidence["observation_id"]],
            }]
        return tools_reply("submit_topology_update", repair)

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
    assert gda_windows and all(window["receipt_id"] != evidence["receipt_id"] for window in gda_windows)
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
        assert sum(source.origin == "AGENT_PROPOSED" for edge in graph.edges.values()
                   for source in edge.sources) == int(first_update == "mixed")
        [device] = [node for node in graph.nodes.values() if node.object.object_type == "DEVICE"]
        [source] = device.sources
        [receipt_ref] = source.refs
        [window] = [row for row in events(result, "evidence_window_delivered")
                    if row["receipt_id"] == receipt_ref.removeprefix("receipt:")]
        assert window["observation_id"] == long_source and window["stream"] == "stdout"
        assert (window["start_byte"], window["end_byte"]) == (0, 2313)
        assert tx.scoping_results(result.case_id)[0].unresolved == ("What is the physical uplink?",)
        assert not tx.spans(result.case_id)


async def test_scoping_inspection_uses_confirmed_coverage_without_redispatch(tmp_path, monkeypatch):
    scoping = 0
    observation = None
    charged = None

    def provider(request):
        nonlocal scoping, observation, charged
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content=SCOPING)
        if not messages[0]["content"].startswith("# Scoping Agent"):
            return tools_reply("abstain", {"reason": "More path evidence is required."})
        scoping += 1
        if scoping == 1:
            return tools_reply("read_cli", {
                "device": "CE", "command": "show interface brief", "purpose": "Read the interface inventory.",
            })
        [feedback] = [json.loads(row["content"])["evidence_access_feedback"]
                      for row in messages if row["role"] == "tool"]
        if scoping == 2:
            [window] = json.loads(messages[-1]["content"])["evidence_working_set"]
            observation = window["observation_id"]
            charged = len(window["text"].encode())
        else:
            assert feedback["status"] == "ALREADY_IN_CONTEXT"
            assert feedback["receipt_refs"] and not feedback.get("windows")
        if scoping == 4:
            return tools_reply("return_result", {})
        return tools_reply("inspect_evidence", {"request": {
            "operation": "inspect", "ref": observation, "byte_range": [0, charged],
        }})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI},
        scoping_limits=ScopingLimits(case_reserve=()),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    [handoff] = events(result, "scoping_result")
    assert handoff["model_calls"] == 4 and handoff["budget_used"]["MODEL_RAW_BYTES"] == charged * 3, (
        handoff, events(result, "scoping_turn"), events(result, "evidence_access"),
    )


async def test_scoping_reads_uncovered_tail_of_overlapping_request(tmp_path, monkeypatch):
    raw = "interface eth0\n" + "x" * 4800 + "\nremaining membership\n"
    original_replay = runtime_fixture._fake_docker
    scoping = 0
    prefix_width = 0

    def replay(*args, **kwargs):
        path = original_replay(*args, **kwargs)
        path.write_text(path.read_text().replace(
            "        sys.stdout.write(CE_IF)\n", f"        sys.stdout.write({raw!r})\n",
        ))
        return path

    monkeypatch.setattr(runtime_fixture, "_fake_docker", replay)

    def provider(request):
        nonlocal scoping, prefix_width
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content=SCOPING)
        if not messages[0]["content"].startswith("# Scoping Agent"):
            return tools_reply("abstain", {"reason": "Further localization is needed."})
        scoping += 1
        if scoping == 1:
            return tools_reply("read_cli", {
                "device": "CE", "command": "show interface brief", "purpose": "Read membership.",
            })
        [feedback] = [json.loads(row["content"])["evidence_access_feedback"]
                      for row in messages if row["role"] == "tool"]
        windows = json.loads(messages[-1]["content"])["evidence_working_set"]
        window = windows[-1]
        if scoping == 2:
            prefix_width = window["end_byte"]
            assert prefix_width == 4096 and window["text"] == raw[:prefix_width]
            return tools_reply("inspect_evidence", {"request": {
                "operation": "inspect", "ref": window["observation_id"], "byte_range": [prefix_width, len(raw)],
            }})
        assert scoping == 3
        assert window["start_byte"] == prefix_width and window["text"] == raw[prefix_width:]
        return tools_reply("return_result", {})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI},
        scoping_limits=ScopingLimits(max_raw_bytes=6000, case_reserve=()),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert result.status is CaseStatus.ABSTAINED
    [handoff] = events(result, "scoping_result")
    assert handoff["stop_reason"] == "RETURN_RESULT"
    assert not handoff["scoping_raw_coverage"]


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
            assert {row["function"]["name"] for row in wire["tools"]} == {"return_result"}
            assert "Call return_result once" in payload["final_instruction"]
        assert scoping <= 2
        if scoping == 1:
            assert "final_instruction" not in payload
            return httpx.Response(503, json={"error": {"message": "temporary fixture failure"}})
        return tools_reply("return_result", {})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI},
        scoping_limits=ScopingLimits(max_calls=2, max_raw_bytes=0, case_reserve=()),
    )
    assert result.status is CaseStatus.ABSTAINED
    [handoff] = events(result, "scoping_result")
    assert scoping == handoff["model_calls"] == 2
    assert handoff["stop_reason"] == "RETURN_RESULT_ASSISTED" and handoff["physical_reads"] == 0
    assert handoff["handoff_mode"] == "HOST_ASSISTED_RETURN"


@pytest.mark.parametrize("fail_write", [False, "sqlite", "budget"])
async def test_cli_topology_survives_stop_and_failed_transaction(tmp_path, monkeypatch, fail_write):
    """Keep independently sourced same-name interfaces and hand them to GDA."""
    scoping_requests = []
    scoping_request_bytes = []
    gda_requests = []
    windows = {}
    delta = {}
    state = {"write_failed": False}
    write = DomainTransaction.replace_topology
    current_epistemic = DiagnosisContextProjector.current_epistemic
    original_replay = runtime_fixture._fake_docker

    def replay(*args, **kwargs):
        path = original_replay(*args, **kwargs)
        path.write_text(path.read_text().replace(
            "        sys.stdout.write(CE_IF)\n",
            "        lan = {'address': '192.0.2.20/24' if args[1] == 'f' * 64 else '192.0.2.10/24',\n"
            "               'configuredMtu': 1500, 'operationalMtu': 1450 if args[1] == 'f' * 64 else 1400}\n"
            "        sys.stdout.write(json.dumps({'interfaces': {'eth0': lan}}))\n",
        ))
        return path

    monkeypatch.setattr(runtime_fixture, "_fake_docker", replay)

    def deny_scoping_causal_projection(projector):
        assert (gda_requests or state.get("scoping_finished")
                or any(row["kind"] == "scoping_result" for row in projector.session.trace.events)), (
            "Scoping projected causal state"
        )
        return current_epistemic(projector)

    monkeypatch.setattr(DiagnosisContextProjector, "current_epistemic", deny_scoping_causal_projection)

    def fail_once(tx, before, after):
        write(tx, before, after)
        if after.edges and not state["write_failed"]:
            state["write_failed"] = True
            if fail_write == "budget":
                raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED at objects[0].basis_refs[0]")
            raise OperationalError("injected failure after topology write")

    if fail_write:
        monkeypatch.setattr(DomainTransaction, "replace_topology", fail_once)

    def provider(request):
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content=SCOPING | {
                "seed_hints": ["CE", "ISP"],
            })
        payload = json.loads(messages[-1]["content"])
        if not messages[0]["content"].startswith("# Scoping Agent"):
            gda_requests.append(wire)
            pack = payload["context_pack"]
            handoff = pack["scoping_result"]
            assert handoff["outcome"] == "PARTIAL" and handoff["stop_reason"] == "RETURN_RESULT"
            assert len(handoff["topology_refs"]) == 3 and handoff["unresolved"]
            assert {row["id"] for row in (*pack["topology"]["nodes"], *pack["topology"]["edges"])} == set(
                handoff["topology_refs"]
            )
            assert len(payload["evidence_working_set"]) == 1
            assert not {"leads", "context_needs"} & pack.keys()
            return tools_reply("abstain", {"reason": "The far-end dependency remains unverified."})

        scoping_requests.append(wire)
        scoping_request_bytes.append(len(request.content))
        tools = {row["function"]["name"]: row["function"]["parameters"] for row in wire["tools"]}
        assert not {"get_reasoning_graph", "verify_open", "conclude"} & tools.keys()
        assert "get_reasoning_graph" not in json.dumps(tools)
        assert "hypothesis_refs" not in json.dumps(tools)
        assert "epistemic_state" not in payload["context_pack"]
        for window in payload.get("evidence_working_set", []):
            windows[window["device"]] = window
        turn = len(scoping_requests)
        graph_turn = 5 if fail_write else 3
        if turn == graph_turn + 1:
            return tools_reply("return_result", {
                "summary": "Check the vendor-specific forwarding dependency.",
                "unresolved": ["Which logical attachment joins the segments?"],
            })
        if turn <= 2:
            return tools_reply("read_cli", {
                "device": "CE" if turn == 1 else "ISP",
                "command": "show interface brief",
                "purpose": "Locate local interface state",
            })
        if turn == 3:
            assert windows.keys() == {"CE", "ISP"}
            addresses = {
                device: json.loads(window["text"])["interfaces"]["eth0"]
                for device, window in windows.items()
            }
            assert addresses["CE"]["address"] != addresses["ISP"]["address"]
            delta.update(
                {
                    "objects": [
                        {
                            "ref": f"{device}",
                            "object_type": "INTERFACE",
                            "identity": {"device": device, "name": "eth0"},
                            "basis_refs": [
                                window["observation_id"]
                            ],
                            "attributes": {
                                "address": addresses[device]["address"],
                                "configured_mtu": addresses[device]["configuredMtu"],
                                "operational_mtu": addresses[device]["operationalMtu"],
                            },
                        }
                        for device, window in windows.items()
                    ],
                    "relations": [
                        {
                            "source": "CE",
                            "target": "ISP",
                            "relation_type": "PHYSICAL_LINK",
                            "basis_refs": [
                                window["observation_id"]
                                for window in windows.values()
                            ],
                        }
                    ],
                }
            )
        else:
            assert fail_write and turn in {4, 5}
            expected = "TOPOLOGY_SOURCE_SCOPE_MISMATCH" if turn == 4 else (
                "ARCHIVE_SCAN_BYTES_EXHAUSTED" if fail_write == "budget" else "TOPOLOGY_COMMIT_REJECTED"
            )
            rejected = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
            issue = rejected[0]["feedback"]
            assert issue["code"] == expected
            if expected == "TOPOLOGY_SOURCE_SCOPE_MISMATCH":
                assert "Cite this device for local attributes" in issue["reason"]
                next_actions = issue["next_actions"]
                assert all(field in next_actions for field in ("summary", "unresolved", "limitations"))
                assert "record_lead" not in next_actions and "record_unknown" not in next_actions
            if expected == "ARCHIVE_SCAN_BYTES_EXHAUSTED":
                assert issue["resource"] == "ARCHIVE_SCAN_BYTES"
                assert issue["field_path"] == "objects[0].basis_refs[0]"
                assert issue["available"] >= 0
            if turn == 4:
                assert all(row["status"].lower() == "executed" for row in rejected[1:])
            else:
                assert len(rejected) == 1
            assert not payload["context_pack"]["topology"].get("nodes")
        # Place cognition last on the wire. The Host commits it before either lookup.
        state["scoping_finished"] = not fail_write or turn == 5
        proposed = delta
        if fail_write and turn == 3:
            proposed = delta | {
                "objects": [
                    delta["objects"][0]
                    | {
                        "basis_refs": [
                            windows["ISP"]["observation_id"]
                        ]
                    },
                    delta["objects"][1],
                ]
            }
        if fail_write and turn == 3:
            return tools_reply("query_topology", {"mode": "GET_RELATIONS"},
                               ("submit_topology_update", proposed))
        if fail_write and turn >= 4:
            return tools_reply("submit_topology_update", proposed)
        return tools_reply("query_topology", {"mode": "GET_RELATIONS"},
                           ("inspect_evidence", {"request": {"operation": "list_observations"}}),
                           ("submit_topology_update", proposed))

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=("CE", "ISP"), operations={READ_CLI},
        scoping_limits=ScopingLimits(max_calls=8 if fail_write else 6, case_reserve=()),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    if fail_write == "sqlite":
        assert result.status is CaseStatus.FAILED, result.rendered_answer
        [handoff] = events(result, "scoping_result")
        assert handoff["stop_reason"] == "TOPOLOGY_COMMIT_REJECTED"
        assert handoff["physical_reads"] == 2 and not gda_requests
        with store.transaction(write=False) as tx:
            assert not tx.topology(result.case_id).nodes and not tx.topology(result.case_id).edges
            assert len(tx.observations(result.case_id)) == 2
        return
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    [commit] = events(result, "scoping_topology_committed")
    assert set(commit["refs"]) == {"CE", "ISP"}
    assert len(set(commit["refs"].values())) == 2
    assert commit["refs"]["CE"].startswith("topology:node:")
    assert commit["refs"]["ISP"].startswith("topology:node:")
    final_invocation = events(result, "scoping_result")[0]["delegation_id"] + (
        ":5" if fail_write else ":3"
    )
    paired = [row for row in events(result, "scoping_tool_result") if row["invocation"] == final_invocation]
    assert [(row["tool_call_id"], row["status"]) for row in paired] == (
        [("call-0", "COMMITTED")]
        if fail_write
        else [
            ("call-2", "COMMITTED"),
            ("call-0", "EXECUTED"),
            ("call-1", "EXECUTED"),
        ]
    )
    assert events(result, "topology_delivered")
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert len(graph.nodes) == 2 and len(graph.edges) == 1
        assert len(tx.observations(result.case_id)) == 2
        assert {
            (node.object.identity["device"], node.attributes["configured_mtu"], node.attributes["operational_mtu"])
            for node in graph.nodes.values()
        } == {("CE", 1500, 1400), ("ISP", 1500, 1450)}
        assert all(
            base[0].refs[0].startswith("receipt:") for node in graph.nodes.values()
            for base in node.attribute_sources.values()
        )
        assert tx.budget(result.case_id, "VERIFICATION")[1].used[BudgetResource.NETWORK_READ] == 2
    deliveries = events(result, "evidence_window_delivered")
    child = [row for row in deliveries if row["actor"].startswith("diagnosis.scoping:")]
    gda = [row for row in deliveries if row["actor"].startswith("diagnosis.general:")]
    [preview] = gda
    assert preview["observation_id"] in {row["observation_id"] for row in child}
    assert not {row["receipt_id"] for row in child} & {row["receipt_id"] for row in gda}
    [stopped] = events(result, "diagnosis_stopped")
    assert not {row["observation_id"] for row in child} & {
        node["ref"] for node in stopped["cognition_graph"]["nodes"]
    }
    (tmp_path / "scoping-proof.json").write_text(json.dumps({
        "scoping_requests": scoping_requests,
        "scoping_request_bytes": scoping_request_bytes,
        "gda_requests": gda_requests,
        "commits": events(result, "scoping_topology_committed"),
        "topology": graph.model_dump(mode="json"),
        "scoping_result": events(result, "scoping_result"),
        "delivery": deliveries,
        "dispatch": events(result, "evidence_working_set_dispatched"),
        "tool_results": events(result, "scoping_tool_result"),
    }, ensure_ascii=False, indent=2))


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
        replies = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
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
                if scoping == 2:
                    assert parser_edge["sources"][0]["origin"] == "OBSERVATION_DERIVED"
                    refs["parser_edge"] = parser_edge["id"]
                [device] = [item for item in pack["topology"]["nodes"]
                            if item["object"]["object_type"] == "DEVICE"]
                if scoping == 3:
                    refs.update(replies[-1]["refs"])
                return tools_reply("submit_topology_update", {
                    "objects": [{
                        "ref": "peer", "basis_refs": [refs["evidence"]], "object_type": "BGP_PEER",
                        "identity": {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.6"},
                        "attributes": {"oper_status": "Established"},
                    }],
                    "relations": [{
                        "ref": "binding", "source": "peer", "target": device["id"],
                        "relation_type": "BGP_PEER_ON_DEVICE", "basis_refs": [refs["evidence"]],
                    }],
                })
            if scoping == 4:
                assert not replies[-1]["topology_refs"] and replies[-1]["refs"]["peer"] == refs["peer"]
                assert refs["binding"] == refs["parser_edge"]
                return tools_reply("return_result", {"unresolved": ["Upstream route"]})
            pytest.fail("unexpected Scoping turn")

        general += 1
        if general == 1:
            assert any(node["id"] == refs["peer"] for node in pack["topology"]["nodes"])
            assert not {"leads", "context_needs"} & pack.keys()
            assert pack["scoping_result"]["unresolved"] == ["Upstream route"]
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
    assert len(events(result, "scoping_topology_committed")) == 1
    [accepted] = events(result, "cognition_committed")
    [ground] = accepted["relations"]
    assert ground["source"]["ref"] == refs["peer"] and ground["relation"] == "GROUNDS"
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert set(graph.edges) == {refs["parser_edge"]}
        assert {source.origin for source in graph.edges[refs["parser_edge"]].sources} == {
            "OBSERVATION_DERIVED", "AGENT_PROPOSED",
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
    changed.nodes[peer.id] = peer.model_copy(update={"attributes": {"oper_status": "Idle"}})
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
        [tool] = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
        [window] = json.loads(messages[-1]["content"])["evidence_working_set"]
        if fault == "retry-503" and scoping == 2:
            retry_window = window
            return httpx.Response(503, json={"error": {"message": "temporary test failure"}})
        if fault == "retry-503":
            assert window == retry_window
        update = {"objects": [{
            "object_type": "INTERFACE", "identity": {"device": "CE", "name": "eth0"},
            "basis_refs": [window["observation_id"]],
        }]}
        if fault == "cancel":
            return tools_reply("submit_topology_update", update)
        return tools_reply("submit_topology_update", update, ("return_result", {
            "unresolved": ["Which downstream path uses the interface?"],
        }))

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
        result, _ = await run_case(tmp_path, monkeypatch, provider, **options)
        assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
        [handoff] = events(result, "scoping_result")
        assert handoff["model_calls"] == 3 and handoff["physical_reads"] == 1
        width = len(retry_window["text"].encode())
        assert handoff["budget_used"]["MODEL_RAW_BYTES"] == 2 * width
        windows = events(result, "evidence_window_delivered")
        [confirmation] = [row for row in windows if row["actor"].startswith("diagnosis.scoping:")]
        assert confirmation["receipt_id"] == retry_window["receipt_id"]
        trace = result.diagnosis_trace
    assert scoping == 3
    (tmp_path / "transport-proof.json").write_text(json.dumps({
        "fault": fault, "requests": captured,
        "trace": [row for row in trace if row["kind"] in {
            "scoping_interrupted", "scoping_topology_committed", "scoping_result",
            "evidence_window_delivered", "evidence_working_set_dispatched", "llm_finished",
        }],
    }, ensure_ascii=False, indent=2))


@pytest.mark.parametrize(("defect", "error_path"), [
    ("old_alias", "objects[0].ref"),
    ("duplicate", "objects[1].ref"),
    ("undeclared", "relations[0].source"),
    ("undelivered-observation", "objects[0].basis_refs[0]"),
    ("bare-raw-evidence", "objects[0].basis_refs[0]"),
    ("old-exact-quote", "objects[0].basis_refs[0]"),
    ("obsolete-lead-field", "<extra>"),
    ("obsolete-need-create", "<extra>"),
    ("expired-local-alias", "relations[0].source"),
    ("wrong-relation-endpoint", "relations[0]"),
    ("open-world-absence", "<extra>"),
    ("bad_envelope", None),
])
async def test_invalid_alias_and_independent_cli_on_native_wire(
    tmp_path, monkeypatch, defect, error_path
):
    invalid_envelope = defect == "bad_envelope"
    scoping = 0
    results = {}

    def provider(request):
        nonlocal scoping, results
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(
                content={**SCOPING, "seed_hints": ["CE", "ISP"]}
            )
        messages = wire["messages"]
        if not messages[0]["content"].startswith("# Scoping Agent"):
            return tools_reply("abstain", {"reason": "The upstream path remains open."})
        scoping += 1
        menu = {tool["function"]["name"]: tool["function"]["parameters"] for tool in wire["tools"]}
        if "query_topology" in menu:
            assert "include_historical" not in menu["query_topology"]["properties"]
        command = {
            "device": "CE",
            "command": "show interface brief",
            "purpose": "Inspect local attachments.",
        }
        if scoping == 1:
            return tools_reply("read_cli", command)
        if scoping == 2:
            payload = json.loads(messages[-1]["content"])
            [window] = payload["evidence_working_set"]
            item = {
                "ref": "local:old",
                "object_type": "DEVICE", "identity": {"device": "CE"},
                "basis_refs": [window["observation_id"]],
            }
            update = {"objects": [item]}
            if defect == "undelivered-observation":
                item.update(ref="o1", basis_refs=["obs:never-delivered"])
            if defect == "bare-raw-evidence":
                item.update(ref="o1", basis_refs=[f"ev:{window['observation_id']}:raw-cli"])
            if defect == "old-exact-quote":
                item.update(ref="o1", basis_refs=[{"source": window["observation_id"], "quote": window["text"]}])
            if defect == "duplicate":
                update["objects"] = [dict(item, ref="o1"), dict(item, ref="o1")]
            elif defect == "undeclared":
                update = {"objects": [dict(item, ref="o1")], "relations": [{
                    "source": "missing", "target": "o1", "relation_type": "PHYSICAL_LINK",
                    "basis_refs": item["basis_refs"],
                }]}
            elif defect == "obsolete-lead-field":
                update["leads"] = [{"statement": "Check the local attachment.", "object_refs": ["o1"]}]
            elif defect == "obsolete-need-create":
                update["context_need_updates"] = [{"kind": "PHYSICAL_ADJACENCY", "question": "Where is the uplink?"}]
            elif defect == "expired-local-alias":
                update = {"objects": [dict(item, ref="current")], "relations": [{
                    "source": "o1", "target": "current", "relation_type": "PHYSICAL_LINK",
                    "basis_refs": item["basis_refs"],
                }]}
            elif defect == "wrong-relation-endpoint":
                update = {
                    "objects": [dict(item, ref="o1"), dict(
                        item, ref="i1", object_type="INTERFACE", identity={"device": "CE", "name": "eth0"},
                    )],
                    "relations": [{
                        "source": "o1", "target": "i1", "relation_type": "PHYSICAL_LINK",
                        "basis_refs": item["basis_refs"],
                    }],
                }
            elif defect == "open-world-absence":
                update = {"objects": [dict(item, ref="o1")], "candidates": [{
                    "object_refs": ["o1"], "basis_refs": item["basis_refs"],
                    "statement": "There are no other attachments in the scope.",
                    "polarity": "SCOPED_ABSENCE", "coverage_domain": "attachments:CE",
                }]}
            name = "unknown_read" if invalid_envelope else "read_cli"
            return tools_reply("submit_topology_update", update, (name, {**command, "device": "ISP"}))
        results = {
            row["tool_call_id"]: json.loads(row["content"])
            for row in messages
            if row["role"] == "tool"
        }
        return tools_reply("return_result", {"summary": "Return authorized observations."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=("CE", "ISP"), operations={READ_CLI},
        scoping_limits=ScopingLimits(max_calls=4, max_reads=3, case_reserve=()),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert result.status is CaseStatus.ABSTAINED and scoping == 3
    with store.transaction(write=False) as tx:
        assert not tx.topology(result.case_id).nodes and not tx.topology(result.case_id).edges
        assert not tx.spans(result.case_id)
        observations = tx.observations(result.case_id)
        assert {row.device for row in observations} == (
            {"CE"} if invalid_envelope else {"CE", "ISP"}
        )
        assert all(row.raw_output_refs for row in observations)
    if not invalid_envelope:
        rejected = results["call-0"]
        if defect in {"old-exact-quote", "obsolete-lead-field", "obsolete-need-create", "open-world-absence"}:
            assert rejected["code"] == "INVALID_TOOL_ARGUMENTS"
            assert rejected["detail"][0]["field_path"] == error_path
        else:
            assert rejected["feedback"]["field_path"] == error_path
        assert results["call-1"]["status"] == "executed"
        if defect in {"undelivered-observation", "bare-raw-evidence"}:
            assert rejected["feedback"]["code"] == "TOPOLOGY_SOURCE_UNAVAILABLE"
        if defect == "wrong-relation-endpoint":
            assert "INTERFACE <-> INTERFACE" in rejected["feedback"]["reason"]
        assert not events(result, "scoping_topology_committed")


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
    from anthill.contracts.relations import RelationOrigin, TopologySource

    append = DiagnosisTrace.append
    injected = []

    def change_before_commit(self, kind, payload, **kwargs):
        if kind == "scoping_topology_committed" and not injected:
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
                    tx.mark_evidence_invalid(self.case_id, evidence_ref, "The fixture source was withdrawn.")
                injected.append(tx.topology(self.case_id))
        return append(self, kind, payload, **kwargs)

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
            return tools_reply("submit_topology_update", {
                "basis_refs": [evidence_ref],
                "objects": [{
                    "object_type": "DEVICE", "identity": {"device": "CE"},
                    "attributes": {"fixture_update": True},
                }],
            })
        return tools_reply("return_result", {"unresolved": ["The source or active structure changed."]})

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
    assert error in json.dumps(result.diagnosis_trace)
    assert not events(result, "scoping_topology_committed")
    with store.transaction(write=False) as tx:
        assert tx.topology(result.case_id) == injected[0]
        assert len(tx.observations(result.case_id)) == 1
