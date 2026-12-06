"""Scoping cognition through native SDK requests, replay, and SQLite."""

import json
from sqlite3 import OperationalError

import httpx
import pytest
import test_runtime_p01 as runtime_fixture
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.context_projector import DiagnosisContextProjector
from anthill.case.orchestration.dynamic_scoping import InitialScopingLimits
from anthill.case.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.network.environment import LabEnvironment


@pytest.mark.parametrize("first_update", ["mixed", "deferred"])
async def test_scoping_partial_stdout_commit_and_bounded_repair(tmp_path, monkeypatch, first_update):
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
    open_question = "Which routing interface owns the reported endpoint?"

    def proposal(ref, object_type, **identity):
        return {"ref": ref, "object_type": object_type, "identity": identity,
                "basis_refs": [evidence["observation_id"]]}

    def read(command):
        return {"device": "EDGE", "command": command}

    def provider(request):
        nonlocal scoping, long_source
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content={
                "goal": {"symptoms": [{"symptom_id": "s1", "description": "The local route is missing.",
                                       "object_hints": ["EDGE"]}]},
                "scope_prior": {
                    "observation_targets": ["EDGE"],
                    "context_need_proposals": [{
                        "kind": "OBJECT_IDENTITY", "question": open_question,
                        "purpose": "Locate the reported endpoint.",
                        "related_object_hints": ["EDGE"], "related_symptom_indices": [0],
                    }],
                },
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
        schema_bytes = len(json.dumps(tools["submit_discovery_update"], separators=(",", ":")).encode())
        assert 5000 <= schema_bytes <= 9000
        if scoping == 1:
            assert not physical
            pack = payload["context_pack"]
            assert open_question in {need["question"] for need in pack["context_needs"]["open"]}
            with SQLiteDomainStore(tmp_path / "p01.db", read_only=True).transaction(
                write=False
            ) as tx:
                [need] = [need for need in tx.context("case:p01").open_needs
                          if need.question == open_question]
                assert need.status.value == "PENDING"
                assert tx.observations("case:p01") == ()
                revision, budget = tx.budget("case:p01", "VERIFICATION")
                assert revision == 0 and budget.used == {BudgetResource.LLM_CALL: 1}
            return tools_reply("read_cli", read(short_command), ("read_cli", read(long_command)),
                               ("read_cli", read("display interface brief")))
        tool_results = {
            row["tool_call_id"]: json.loads(row["content"]) for row in messages if row["role"] == "tool"
        }
        if scoping == 2:
            assert tool_results["call-2"] == {"status": "SKIPPED", "code": "SKIPPED_BUDGET_EXHAUSTED",
                                               "resource": "NETWORK_READ"}
            short_window, long_window = payload["evidence_working_set"]
            long_source = long_window["observation_id"]
            feedback = tool_results["call-1"]["evidence_access_feedback"]
            assert short_window["text"] == short and long_window["text"] == long[:2313]
            assert feedback["code"] == "MODEL_RAW_BYTES_EXHAUSTED"
            assert feedback["undelivered_ranges"] == [[2313, 3668]]
            evidence.update(short_window)
            return tools_reply(
                "submit_discovery_update",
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
        assert scoping == 3 and payload["phase"] == "CLOSING" and payload["remaining_raw_bytes"] == 0
        assert payload["remaining_evidence_accesses"] == 0
        assert set(tools) == {"submit_discovery_update", "return_result"}
        receipt = tool_results["call-0"]
        assert receipt["status"] == ("PARTIAL" if first_update == "mixed" else "NEEDS_CORRECTION")
        assert receipt["deferred"][0]["missing_keys"] == ["family"]
        assert tool_results["call-1"]["status"] == "REJECTED"
        repair = {"objects": [
            proposal("unclear", "VRRP_INSTANCE", interface="Vlanif32", vrid="11", family="ipv6"),
            {**proposal("device", "DEVICE", device="EDGE"), "basis_refs": [long_source]},
        ], "context_need_updates": [{
            "kind": "PHYSICAL_ADJACENCY", "question": "What is the physical uplink?",
        }]}
        if first_update == "mixed":
            assert receipt["deferred"][1]["blocked_by"] == ["unclear"]
            repair["relations"] = [
                {
                    "source": "unclear",
                    "target": receipt["refs"]["interface"],
                    "relation_type": "VRRP_INSTANCE_ON_INTERFACE",
                    "basis_refs": [
                        evidence["observation_id"]
                    ],
                }
            ]
        return tools_reply("submit_discovery_update", repair, ("return_result", {}))

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=("EDGE",), operations={READ_CLI},
        initial_scoping=InitialScopingLimits(
            max_reads=2, max_turns=3, max_raw_bytes=2530, max_no_progress=1, max_accesses=2,
        ),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert physical == [short_command, long_command]
    [handoff] = events(result, "scoping_result")
    assert handoff["stop_reason"] == "RETURN_RESULT"
    assert handoff["model_calls"] == 3 and handoff["budget_used"]["MODEL_RAW_BYTES"] == 2530
    assert gda_windows and all(window["receipt_id"] != evidence["receipt_id"] for window in gda_windows)
    with store.transaction(write=False) as tx:
        _, runtime_budget = tx.budget(result.case_id, "VERIFICATION")
        assert runtime_budget.used[BudgetResource.NETWORK_READ] == 2
        assert runtime_budget.reservations == {}
        view = tx.network_view(result.case_id)
        instances = {(row.objects[0].identity["vrid"], row.objects[0].identity["family"])
                     for row in view.discoveries if row.kind == "OBJECT"
                     and row.objects[0].object_type == "VRRP_INSTANCE"}
        assert instances == ({("7", "ipv4"), ("11", "ipv6")} if first_update == "mixed" else {("11", "ipv6")})
        assert all(obj.identity["device"] == "EDGE" for row in view.discoveries for obj in row.objects)
        assert view.revision == (2 if first_update == "mixed" else 1)
        [device] = [row for row in view.discoveries if row.objects[0].object_type == "DEVICE"]
        [source] = device.sources
        assert source.ref == long_source and source.stream == "stdout"
        assert source.delivered_ranges == ((0, 2313),)
        assert tx.context(result.case_id).open_needs
        assert not tx.spans(result.case_id)
        assert not tx.findings(result.case_id)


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
        initial_scoping=InitialScopingLimits(max_no_progress=3),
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
        initial_scoping=InitialScopingLimits(max_raw_bytes=6000),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert result.status is CaseStatus.ABSTAINED
    [handoff] = events(result, "scoping_result")
    assert handoff["stop_reason"] == "RETURN_RESULT"
    assert not handoff["scoping_raw_coverage"]


async def test_scoping_retry_consumes_a_closing_turn(tmp_path, monkeypatch):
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
        assert json.loads(messages[-1]["content"])["phase"] == "CLOSING"
        assert scoping <= 2
        if scoping == 1:
            return httpx.Response(503, json={"error": {"message": "temporary fixture failure"}})
        return tools_reply("submit_discovery_update", {})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI},
        initial_scoping=InitialScopingLimits(max_raw_bytes=0, max_no_progress=3),
    )
    assert result.status is CaseStatus.ABSTAINED
    [handoff] = events(result, "scoping_result")
    assert scoping == handoff["model_calls"] == 2
    assert handoff["stop_reason"] == "SCOPING_CLOSING_LIMIT" and handoff["physical_reads"] == 0


@pytest.mark.parametrize("fail_write", [False, "sqlite", "budget"])
async def test_cli_discoveries_survive_stop_and_failed_transaction(tmp_path, monkeypatch, fail_write):
    """Keep independently sourced same-name interfaces and hand them to GDA."""
    scoping_requests = []
    scoping_request_bytes = []
    gda_requests = []
    windows = {}
    delta = {}
    state = {"write_failed": False}
    write = DomainTransaction.append_topology_discoveries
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

    def fail_once(tx, *args, **kwargs):
        write(tx, *args, **kwargs)
        if not state["write_failed"]:
            state["write_failed"] = True
            if fail_write == "budget":
                raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED at objects[0].basis_refs[0]")
            raise OperationalError("injected failure after discovery INSERT")

    if fail_write:
        monkeypatch.setattr(DomainTransaction, "append_topology_discoveries", fail_once)

    def provider(request):
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content=SCOPING | {
                "scope_prior": {"observation_targets": ["CE", "ISP"]},
            })
        payload = json.loads(messages[-1]["content"])
        if not messages[0]["content"].startswith("# Scoping Agent"):
            gda_requests.append(wire)
            pack = payload["context_pack"]
            handoff = pack["scoping_result"]
            assert handoff["outcome"] == "PARTIAL" and handoff["stop_reason"] == "SCOPING_MODEL_TURN_LIMIT"
            assert len(handoff["discovery_refs"]) == 11 and handoff["unresolved_need_refs"]
            assert {row["ref"] for row in pack["network_context"]["discoveries"]} == set(
                handoff["discovery_refs"]
            )
            assert len(payload["evidence_working_set"]) == 2
            assert pack["network_context"]["relevant_relations"] == []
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
        if turn == 4 and not fail_write:
            assert payload["phase"] == "CLOSING"
            return tools_reply("submit_discovery_update", {})
        if turn <= 2:
            return tools_reply("read_cli", {
                "device": "CE" if turn == 1 else "ISP",
                "command": "show interface brief",
                "purpose": "Locate local interface state",
            })
        if turn == 3:
            assert windows.keys() == {"CE", "ISP"}
            assert payload["progress"]["new_observations"] == 1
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
                            "attributes": [
                                {
                                    "name": "address",
                                    "value": addresses[device]["address"],
                                    "modality": "CONFIGURED",
                                    "derivation": "EXTRACTED",
                                },
                                {
                                    "name": "mtu",
                                    "value": addresses[device]["configuredMtu"],
                                    "modality": "CONFIGURED",
                                    "derivation": "EXTRACTED",
                                },
                                {
                                    "name": "mtu",
                                    "value": addresses[device]["operationalMtu"],
                                    "modality": "OPERATIONAL",
                                    "derivation": "EXTRACTED",
                                },
                            ],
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
                    "candidates": [
                        {
                            "ref": "dependency",
                            "object_refs": ["CE", "ISP"],
                            "statement": (
                                "A vendor-specific forwarding dependency may connect the "
                                "segments."
                            ),
                            "basis_refs": [
                                window["observation_id"]
                                for window in windows.values()
                            ],
                        }
                    ],
                    "leads": [
                        {
                            "discovery_refs": ["dependency"],
                            "statement": "Check the dependency with far-end material.",
                        }
                    ],
                    "context_need_updates": [
                        {
                            "ref": "need",
                            "kind": "LOGICAL_RELATION",
                            "question": "Which logical attachment joins the segments?",
                            "purpose": "Localize the observed dependency.",
                            "related_symptom_indices": [0],
                            "object_refs": ["CE", "ISP"],
                        }
                    ],
                }
            )
        else:
            assert fail_write and turn in {4, 5}
            expected = "DISCOVERY_SOURCE_OBJECT_MISMATCH" if turn == 4 else (
                "ARCHIVE_SCAN_BYTES_EXHAUSTED" if fail_write == "budget" else "DISCOVERY_COMMIT_REJECTED"
            )
            issue = payload["admission_feedback"]
            assert issue["code"] == expected
            if expected == "ARCHIVE_SCAN_BYTES_EXHAUSTED":
                assert issue["resource"] == "ARCHIVE_SCAN_BYTES"
                assert issue["field_path"] == "objects[0].basis_refs[0]"
                assert issue["available"] >= 0
            rejected = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
            if turn == 4:
                assert all(row["status"].lower() == "executed" for row in rejected[1:])
            else:
                assert len(rejected) == 1
            assert not payload["context_pack"]["network_context"].get("discoveries")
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
                               ("submit_discovery_update", proposed))
        if fail_write and turn >= 4:
            return tools_reply("submit_discovery_update", proposed)
        return tools_reply("query_topology", {"mode": "GET_RELATIONS"},
                           ("inspect_evidence", {"request": {"operation": "list_observations"}}),
                           ("submit_discovery_update", proposed))

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=("CE", "ISP"), operations={READ_CLI},
        initial_scoping=InitialScopingLimits(
            max_turns=5 if fail_write else 4, max_no_progress=3 if fail_write else 2,
        ),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    [commit] = events(result, "scoping_discovery_committed")
    assert commit["network_revision"] == 1
    assert set(commit["refs"]) == {"CE", "ISP", "dependency", "need"}
    assert len(set(commit["refs"].values())) == 4
    assert commit["refs"]["CE"].startswith("obj:")
    assert commit["refs"]["ISP"].startswith("obj:")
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
        view = tx.network_view(result.case_id)
        assert not view.relations
        assert len(view.discoveries) == 11
        assert {row.objects[0].identity["device"] for row in view.discoveries if row.kind == "ATTRIBUTE"} == {
            "CE", "ISP",
        }
        assert len(tx.observations(result.case_id)) == 2
        assert {
            (row.objects[0].identity["device"], row.content["modality"], row.content["value"])
            for row in view.discoveries if row.kind == "ATTRIBUTE" and row.content["name"] == "mtu"
        } == {
            ("CE", "CONFIGURED", 1500), ("CE", "OPERATIONAL", 1400),
            ("ISP", "CONFIGURED", 1500), ("ISP", "OPERATIONAL", 1450),
        }
        assert tx.context(result.case_id).open_needs
        assert not tx.findings(result.case_id)
        assert tx.budget(result.case_id, "VERIFICATION")[1].used[BudgetResource.NETWORK_READ] == 2
    deliveries = events(result, "evidence_window_delivered")
    child = [row for row in deliveries if row["actor"].startswith("diagnosis.scoping:")]
    gda = [row for row in deliveries if row["actor"].startswith("diagnosis.general:")]
    assert {row["observation_id"] for row in child} == {row["observation_id"] for row in gda}
    assert not {row["receipt_id"] for row in child} & {row["receipt_id"] for row in gda}
    [stopped] = events(result, "diagnosis_stopped")
    assert not {row["observation_id"] for row in child} & {
        node["id"] for node in stopped["explanation_graph"]["nodes"]
    }
    (tmp_path / "scoping-proof.json").write_text(json.dumps({
        "scoping_requests": scoping_requests,
        "scoping_request_bytes": scoping_request_bytes,
        "gda_requests": gda_requests,
        "commits": events(result, "scoping_discovery_committed"),
        "discoveries": [row.model_dump(mode="json") for row in view.discoveries],
        "scoping_result": events(result, "scoping_result"),
        "delivery": deliveries,
        "dispatch": events(result, "evidence_working_set_dispatched"),
        "tool_results": events(result, "scoping_tool_result"),
    }, ensure_ascii=False, indent=2))


@pytest.mark.parametrize("invalid", ["future-source", "unbound-object", "unsupported-absence"])
async def test_normalized_discovery_replay_revision_and_neutral_basis(tmp_path, monkeypatch, invalid):
    """A versioned discovery can inform a hypothesis without supporting a causal claim."""
    scoping = general = 0
    requests = []
    first_delta = {}
    refs = {}

    def provider(request):
        nonlocal scoping, general
        wire = json.loads(request.content)
        messages = wire["messages"]
        if "tools" not in wire:
            return completion(content=SCOPING)
        requests.append(wire)
        payload = json.loads(messages[-1]["content"])
        pack = payload["context_pack"]
        if messages[0]["content"].startswith("# Scoping Agent"):
            scoping += 1
            if scoping == 1:
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_BGP_PEER_STATUS",
                    "scope": {"vrf": "default", "afi_safi": "ipv4"}, "purpose": "Observe peer state",
                })
            if scoping == 2:
                peer_list = next(row for row in pack["evidence_summary"] if row["fact"].get("peers"))
                refs["evidence"] = peer_list["evidence_id"]
                first_delta.update(
                    {
                        "objects": [
                            {
                                "ref": "peer",
                                "basis_refs": [refs["evidence"]],
                                "object_type": "BGP_PEER",
                                "identity": {
                                    "device": "CE",
                                    "vrf": "default",
                                    "afi_safi": "ipv4",
                                    "peer": "192.0.2.6",
                                },
                            }
                        ],
                        "candidates": [
                            {
                                "ref": "candidate",
                                "statement": "The local list identifies 192.0.2.6.",
                                "object_refs": ["peer"],
                                "basis_refs": [refs["evidence"]],
                            },
                            {
                                "ref": "absence",
                                "statement": (
                                    "The inventory lists no second peer in this VRF and family."
                                ),
                                "polarity": "SCOPED_ABSENCE",
                                "coverage_domain": peer_list["coverage"]["domain"],
                                "object_refs": ["peer"],
                                "basis_refs": [refs["evidence"]],
                            },
                            {
                                "statement": "The list does not say which peer supplied the route.",
                                "polarity": "NOT_OBSERVED",
                                "object_refs": ["peer"],
                                "basis_refs": [refs["evidence"]],
                            },
                            {
                                "statement": "The reported session is not down.",
                                "polarity": "EXPLICIT_NEGATION",
                                "object_refs": ["peer"],
                                "basis_refs": [refs["evidence"]],
                            },
                        ],
                        "leads": [
                            {
                                "ref": "peer-lead",
                                "statement": "Investigate the peer's route dependencies.",
                                "object_refs": ["peer"],
                                "basis_refs": [refs["evidence"]],
                            }
                        ],
                        "context_need_updates": [
                            {
                                "ref": "need",
                                "kind": "LOGICAL_RELATION",
                                "question": "Which peer supplies this route?",
                                "purpose": "Find the upstream dependency.",
                                "object_refs": ["peer"],
                                "related_symptom_indices": [0],
                            },
                            {
                                "ref": "inventory-need",
                                "kind": "PROTOCOL_CONTEXT",
                                "question": "Which peer is reported?",
                                "purpose": "Identify the adjacent session.",
                                "object_refs": ["peer"],
                                "related_symptom_indices": [0],
                            },
                            {
                                "need_ref": "inventory-need",
                                "discovery_refs": ["candidate"],
                                "answer": "The observed peer is 192.0.2.6.",
                                "completeness": "ANSWERED",
                            },
                        ],
                    }
                )
                return tools_reply("submit_discovery_update", first_delta)
            replies = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
            if scoping == 3:
                refs.update(replies[-1]["refs"])
                assert refs["inventory-need"] in {
                    row["need_id"] for row in pack["context_needs"]["open"]
                }
                [answer] = [row for row in pack["network_context"]["discoveries"]
                            if row["kind"] == "NEED_ANSWER"]
                assert answer["content"]["completeness"] == "PARTIAL"
                assert {"SCOPED_ABSENCE", "NOT_OBSERVED", "EXPLICIT_NEGATION"} <= {
                    row["content"].get("polarity") for row in pack["network_context"]["discoveries"]
                    if row["kind"] == "CANDIDATE"
                }
                return tools_reply("submit_discovery_update", first_delta)
            if scoping == 4:
                assert replies[-1]["status"] == "NO_CHANGE"
                candidate = {
                    "statement": "No backup path appears in the current material.",
                    "object_refs": [refs["peer"]],
                    "basis_refs": [refs["evidence"]],
                }
                if invalid == "future-source":
                    candidate["basis_refs"] = ["obs:not-yet-collected"]
                elif invalid == "unbound-object":
                    candidate["object_refs"] = ["missing"]
                else:
                    candidate["polarity"] = "SCOPED_ABSENCE"
                    candidate["coverage_domain"] = "routing-path-inventory"
                return tools_reply("submit_discovery_update", {"candidates": [candidate]},
                                   ("query_topology", {"mode": "LIST_DEVICES"}))
            if scoping == 5:
                assert payload["admission_feedback"]["code"] == {
                    "future-source": "DISCOVERY_SOURCE_UNAVAILABLE",
                    "unbound-object": "DISCOVERY_OBJECT_REF_UNAVAILABLE",
                    "unsupported-absence": "DISCOVERY_ABSENCE_REQUIRES_SEMANTIC_COVERAGE",
                }[invalid]
                assert replies[-1]["status"].lower() == "executed"
                return tools_reply("submit_discovery_update", {
                    "candidates": [{
                        "ref": "replacement",
                        "statement": "Peer adjacency is known; source of the route is open.",
                        "object_refs": [refs["peer"]], "basis_refs": [refs["evidence"]],
                        "revises": refs["candidate"],
                        "revision_reason": "A neighbor listing does not establish route provenance.",
                    }, {
                        "statement": "Withdraw the inventory absence assertion.",
                        "object_refs": [refs["peer"]], "basis_refs": [refs["evidence"]],
                        "revises": refs["absence"],
                        "revision_reason": "The assignment only needs the observed peer.",
                        "withdraw": True,
                    }],
                    "context_need_updates": [{
                        "need_ref": refs["need"], "discovery_refs": ["replacement"],
                        "answer": "The peer is known. The selected route source remains unknown.",
                        "completeness": "PARTIAL",
                    }],
                })
            refs.update(replies[-1]["refs"])
            visible = {row["ref"] for row in pack["network_context"]["discoveries"]}
            assert refs["candidate"] not in visible and refs["absence"] not in visible
            assert refs["inventory-need"] in {
                row["need_id"] for row in pack["context_needs"]["open"]
            }
            return tools_reply("return_result", {"unresolved": ["Route source"]})

        general += 1
        if general == 1:
            assert pack["network_context"]["relevant_relations"]
            assert any(
                row["ref"] == refs["replacement"] for row in pack["network_context"]["discoveries"]
            )
            return tools_reply("submit_reasoning_update", {"hypotheses": [{
                "ref": "local:upstream", "mechanism": "The peer session may be down.",
                "rationale": "Check whether the session is available to carry routes.",
                "basis_refs": [refs["replacement"]],
            }]})
        [hypothesis] = pack["epistemic_state"]["hypotheses"]
        assert hypothesis["basis_refs"] == [refs["replacement"]]
        if general == 2:
            return tools_reply(
                "submit_reasoning_update",
                {
                    "hypotheses": [
                        {
                            "ref": hypothesis["ref"],
                            "evidence_assessment": "SUPPORTED",
                            "supports": [
                                {
                                    "meaning": "A discovery was recorded.",
                                    "basis_ids": [refs["replacement"]],
                                }
                            ],
                        }
                    ]
                },
            )
        if general == 3:
            assert "NO_DIRECTIONAL_BASIS" in json.dumps(payload["admission_feedback"])
            return tools_reply("submit_reasoning_update", {"hypotheses": [{
                "ref": hypothesis["ref"], "evidence_assessment": "REFUTED",
                "conflicts": [{"meaning": "The current neighbor listing reports Established.",
                               "basis_ids": [refs["evidence"]]}],
            }]})
        assert hypothesis["evidence_assessment"] == "REFUTED"
        if general == 4:
            return tools_reply("query_topology", {
                "mode": "GET_RELATION_DETAIL", "relation_ref": refs["peer-lead"],
            })
        [lead] = pack["evidence_access_feedback"]["discoveries"]
        assert lead["ref"] == refs["peer-lead"] and lead["current"] is True
        return tools_reply("abstain", {"reason": "Route provenance requires independent evidence."})

    failures = []

    def traced_provider(request):
        try:
            return provider(request)
        except Exception as exc:
            failures.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, traced_provider, initial_scoping=InitialScopingLimits(max_no_progress=3),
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
    assert (scoping, general) == (6, 5)
    commits = events(result, "scoping_discovery_committed")
    assert len(commits) == 2 and commits[1]["network_revision"] == commits[0]["network_revision"] + 1
    [handoff] = events(result, "scoping_result")
    assert refs["need"] in handoff["unresolved_need_refs"]
    assert handoff["physical_reads"] == 1
    with store.transaction(write=False) as tx:
        view = tx.network_view(result.case_id)
        assert len(view.discoveries) == 10
        successor = next(row for row in view.discoveries if row.ref == refs["replacement"])
        assert successor.revises == refs["candidate"]
        assert any(row.ref == successor.revises for row in view.discoveries)
        assert any(row.withdrawn and row.revises == refs["absence"] for row in view.discoveries)
        [observation] = tx.observations(result.case_id)
    epochs = ContextEpochs(
        config_epoch=observation.payload["config_epoch"],
        state_epoch=observation.payload["state_epoch"],
    )
    restarted = VerificationCaseApplication(
        environment=LabEnvironment(lab_name="offline", docker_endpoint="unused",
                                   docker_cli="/unavailable-device-transport"),
        domain_store=SQLiteDomainStore(store.path), allow_model_raw_output=True,
    )
    current = await restarted.recover_diagnosis(result.case_id, current_epochs=epochs)
    stale = await restarted.recover_diagnosis(
        result.case_id, current_epochs=epochs.model_copy(update={"state_epoch": "new-epoch"}),
    )
    assert current["current_epistemic"]["epistemic_state"]["hypotheses"][0]["basis_refs"] == [
        successor.ref,
    ]
    assert stale["current_epistemic"]["epistemic_state"]["hypotheses"][0]["basis_refs"] == []
    (tmp_path / "normalized-proof.json").write_text(json.dumps({
        "requests": requests, "commits": commits, "handoff": handoff,
        "discoveries": [row.model_dump(mode="json") for row in view.discoveries],
    }, ensure_ascii=False, indent=2))


@pytest.mark.parametrize("fault", ["retry-503", "cancel"])
async def test_discovery_transport_boundaries(tmp_path, monkeypatch, fault):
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
            return tools_reply("submit_discovery_update", update)
        return tools_reply("submit_discovery_update", update, ("return_result", {
            "unresolved": ["Which downstream path uses the interface?"],
        }))

    options = {
        "initial_scoping": InitialScopingLimits(max_turns=4), "operations": {READ_CLI},
        "quotas": {BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    }
    if fault == "cancel":
        with pytest.raises(CancelledError):
            await run_case(tmp_path, monkeypatch, provider, **options)
        store = SQLiteDomainStore(tmp_path / "p01.db")
        with store.transaction(write=False) as tx:
            assert len(tx.network_view("case:p01").discoveries) == 1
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
            "scoping_interrupted", "scoping_discovery_committed", "scoping_result",
            "evidence_window_delivered", "evidence_working_set_dispatched", "llm_finished",
        }],
    }, ensure_ascii=False, indent=2))


@pytest.mark.parametrize(("defect", "error_path"), [
    ("old_alias", "objects[0].ref"),
    ("duplicate", "objects[1].ref"),
    ("undeclared", "relations[0].source"),
    ("undelivered-observation", "objects[0].basis_refs[0]"),
    ("bare-raw-evidence", "objects[0].basis_refs[0]"),
    ("old-exact-quote", "objects[0].basis_refs"),
    ("object-as-record", "leads[0].discovery_refs[0]"),
    ("missing-lead-basis", "leads[0].basis_refs"),
    ("expired-local-alias", "leads[0].object_refs"),
    ("wrong-relation-endpoint", "relations[0]"),
    ("open-world-absence", "candidates[0]"),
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
                content={**SCOPING, "scope_prior": {"observation_targets": ["CE", "ISP"]}}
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
            elif defect in {"object-as-record", "missing-lead-basis", "expired-local-alias"}:
                lead = {"statement": "Check the local attachment."}
                update = {"objects": [dict(item, ref="o1")], "leads": [lead]}
                if defect == "object-as-record":
                    lead["discovery_refs"] = ["o1"]
                elif defect == "missing-lead-basis":
                    lead["object_refs"] = ["o1"]
                else:
                    update.pop("objects")
                    lead.update(object_refs=["o1"], basis_refs=item["basis_refs"])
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
            return tools_reply("submit_discovery_update", update,
                               (name, {**command, "device": "ISP"}))
        results = {
            row["tool_call_id"]: json.loads(row["content"])
            for row in messages
            if row["role"] == "tool"
        }
        return tools_reply("return_result", {"summary": "Return authorized observations."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=("CE", "ISP"), operations={READ_CLI},
        initial_scoping=InitialScopingLimits(max_turns=4, max_reads=3),
        quotas={BudgetResource.EVIDENCE_ACCESS: 32, BudgetResource.ARCHIVE_SCAN_BYTES: 20 << 20},
    )
    assert result.status is CaseStatus.ABSTAINED and scoping == 3
    with store.transaction(write=False) as tx:
        assert not tx.network_view(result.case_id).discoveries
        assert not tx.spans(result.case_id)
        observations = tx.observations(result.case_id)
        assert {row.device for row in observations} == (
            {"CE"} if invalid_envelope else {"CE", "ISP"}
        )
        assert all(row.raw_output_refs for row in observations)
    if not invalid_envelope:
        rejected = results["call-0"]
        if defect == "old-exact-quote":
            assert rejected["code"] == "INVALID_TOOL_ARGUMENTS"
            assert rejected["detail"][0]["field_path"] == error_path
        else:
            assert rejected["feedback"]["field_path"] == error_path
        assert results["call-1"]["status"] == "executed"
        if defect in {"undelivered-observation", "bare-raw-evidence"}:
            assert results["call-0"]["feedback"]["code"] == "DISCOVERY_SOURCE_UNAVAILABLE"
        if defect == "object-as-record":
            assert rejected["feedback"]["invalid_refs"] == ["o1"]
            assert "put it in object_refs and supply basis_refs" in rejected["feedback"]["next_step"]
        if defect == "missing-lead-basis":
            assert "Supply basis_refs" in rejected["feedback"]["reason"]
        if defect == "expired-local-alias":
            assert "object alias declared in this update" in rejected["feedback"]["reason"]
        if defect == "wrong-relation-endpoint":
            assert "INTERFACE <-> INTERFACE" in rejected["feedback"]["reason"]
            assert "Received DEVICE, INTERFACE" in rejected["feedback"]["reason"]
        if defect == "open-world-absence":
            assert rejected["feedback"]["code"] == "DISCOVERY_ABSENCE_REQUIRES_SEMANTIC_COVERAGE"
