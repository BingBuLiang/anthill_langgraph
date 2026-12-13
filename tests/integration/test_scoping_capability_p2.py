"""Initial Scoping research uses the real writer, budget and SDK wire."""
import json
import sqlite3
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest
import test_runtime_p01 as runtime
from native_tool_fixture import stored_material, canonical_values
from ctbench_p2_inputs import StaticReplay, user_payload
from gda_fixtures import sdk_feedback

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case import application
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment, capture_commands
from scripts.run_ctbench import _configure_scoping, _diagnose, _initial_scoping_limits

CORPUS = Path(__file__).resolve().parents[2] / "CTBench_question"
CORE, FW, OTHER, CSR, PUBLIC = (
    "Core_SW_01", "FW_02", "FW_01", "BJHQ_CSR1000V_GW_01", "ChinaUnicom_SW"
)
ADDRESS = "114.114.114.114"
RIB = "display ip routing-table"
OSPF = "display ospf peer"
ADDRESS_TABLE = "display ip interface brief"
CONFIG = "display current-configuration"
REPLAY_SEQUENCE = (
    (CORE, "display lldp neighbor brief", "display_lldp_neighbor_brief.txt"),
    (CORE, RIB, "display_ip_routing-table.txt"),
    (CORE, OSPF, "display_ospf_peer.txt"),
    (FW, ADDRESS_TABLE, "display_ip_interface_brief.txt"),
    (FW, OSPF, "display_ospf_peer.txt"),
    (FW, RIB, "display_ip_routing-table.txt"),
    (CSR, "show ip interface brief", "show_ip_interface_brief.txt"),
    (CSR, "show ip ospf neighbor", "show_ip_ospf_neighbor.txt"),
    (CSR, "show ip route", "show_ip_route.txt"),
    (CSR, "show lldp neighbors", "show_lldp_neighbors.txt"),
    (PUBLIC, RIB, "display_ip_routing-table.txt"),
    (FW, CONFIG, "display_current-configuration.txt"),
    (CSR, "show running-config", "show_running-config.txt"),
    (OTHER, CONFIG, "display_current-configuration.txt"),
)


def query(device):
    return ("explore", {"mode": "FIND_PATH", "path_query": {
        "kind": "ROUTE_CANDIDATE", "routing_context": "default", "destination": ADDRESS,
        "start": {"object_type": "DEVICE", "identity": {"device": device.upper()}},
    }})


@pytest.mark.asyncio
@pytest.mark.parametrize(("research", "consume", "wide"), [
    (True, False, False), (False, True, False), (True, True, True), (False, True, True),
], ids=["uncapped-scoping-only", "production-gda-consumer", "uncapped-local-gda-consumer",
        "finite-wide-gda-consumer"])
async def test_scoping_research_wire_passes_historical_calls_reads_and_raw_quota(
    tmp_path, monkeypatch, research, consume, wide,
):
    question = CTBenchCase.load(CORPUS / "q37_full_question_information.json")
    catalog = capture_commands(CORPUS / "37")
    replies = {(device, command): json.dumps({
        "status": "success", "device_name": device, "command_executed": command,
        "result": (CORPUS / "37" / device / fname).read_bytes().decode(),
    }).encode() for device, command, fname in REPLAY_SEQUENCE}
    names = {device.upper(): device for device, _ in replies}
    replay = StaticReplay(replies, question_number=37,
                          devices=tuple(names.get(d, d) for d in catalog))
    requests, errors = [], []
    handoff_payload = {}
    gda_wire_receipts: set[str] = set()
    resources = ("LLM_CALL", "NETWORK_READ", "MODEL_RAW_BYTES", "ARCHIVE_SCAN_BYTES", "EVIDENCE_ACCESS")

    def provider(request):
        try:
            body = json.loads(request.content)
            requests.append(body)
            n = len(requests)
            payload = user_payload(body)
            assert request.url.host == "api.deepseek.com"
            assert body["model"] == "deepseek-flash"
            assert body["temperature"] == 0 and body["max_tokens"] == 6000
            assert body["thinking"] == {"type": "disabled"}
            if n == 4 + len(REPLAY_SEQUENCE) and consume:
                assert body["messages"][0]["content"].startswith("# General Diagnosis Agent")
                assert "current_delivery_for_assigned_question" not in payload["context_pack"]
                context = payload["context_pack"]
                assert context["scoping_result"]["outcome"] == "PARTIAL"
                assert context["initial_handoff"]["payload"] == handoff_payload
                assert len(context["scoping_result"]["topology_refs"]) > 2
                assert context["scoping_result"]["observation_refs"]
                projected = context["topology"]["edges"]
                assert any(edge["relation_type"] == "ROUTE_NEXT_HOP" for edge in projected)
                assert any(edge["relation_type"] == "NEIGHBOR_REPORTED"
                           and edge["id"] in context["scoping_result"]["topology_refs"] for edge in projected)
                assert context["question"] == question.question
                csr = [row for row in material_ranges(payload) if row.get("device", "").upper() == CSR]
                assert csr and all(row["source_ref"].removeprefix("receipt:") and row["ref"] for row in csr)
                gda_wire_receipts.update(row["source_ref"].removeprefix("receipt:") for row in csr)
                if wide:
                    # Canonical positives remain scoped to each observing table.
                    # A binding never overwrites its source report or proves a packet path.
                    handed = set(context["scoping_result"]["topology_refs"])
                    assert len(handed) > 16 and len(projected) > 12
                    for observer, via, status in ((CORE.upper(), "10.1.200.5", "RESOLVED"),
                                                  (FW, "10.1.200.22", "RESOLVED"),
                                                  (CSR, "100.100.100.254", "UNRESOLVED")):
                        [edge] = [row for row in projected if row["relation_type"] == "ROUTE_NEXT_HOP"
                                  and row.get("source") == observer
                                  and row.get("destination_prefix") == "0.0.0.0/0" and row.get("next_hop") == via]
                        assert edge["routing_context"] == "default" and edge["basis"] == "REPORTED"
                        assert edge["resolution"] == status and edge["id"] in handed
                        assert edge["source_captures"] and edge["version_ref"].startswith(edge["id"] + "@")
                        if status == "RESOLVED":
                            assert edge["binding_refs"] and set(edge["binding_refs"]) <= handed
                            if "target_node_ref" in edge:
                                [target] = [node["object"] for node in context["topology"]["nodes"]
                                            if node["id"] == edge["target_node_ref"]]
                            else:
                                target = edge["target_object"]
                            assert target["identity"]["device"] == (FW if observer == CORE.upper() else CSR)
                        else:
                            assert not edge.get("binding_refs")
                if research:
                    assert payload["remaining_llm_calls"] == 2
                    balance = payload["remaining_after_planned_dispatch"]
                    assert balance["LLM_CALL"] == 1
                    assert all(balance[key] is None for key in resources if key != "LLM_CALL")
                    assert b"Infinity" not in request.content
                    assert "respond" in {tool["function"]["name"] for tool in body["tools"]}
                return runtime.tools_reply("respond", {
                    "decision": "abstain", "summary": "Read-only scoped route candidates are not actual forwarding.",
                })
            task = json.loads(body["messages"][1]["content"])
            assert task["original_user_task"] == question.question
            if n == 1:
                system = body["messages"][0]["content"]
                assert "Interpret new material together with what you already know." in system
                assert "resolve or materially narrow an important unknown" in system
                assert "Distinguish what configuration declares" in system
                [observe] = [item["function"]["parameters"] for item in body["tools"]
                             if item["function"]["name"] == "observe"]
                for variant in observe.get("oneOf", [observe]):
                    assert "purpose" in variant["required"]
                    assert "what you intend to learn or clarify" in variant["properties"]["purpose"]["description"]
            source_card = payload["context_pack"].get("current_delivery_for_assigned_question")
            resident_refs = {row["evidence_ref"] for row in material_ranges(payload) if row.get("evidence_ref")}
            if n <= 2:
                assert source_card is None
            elif n == 3:
                assert source_card and resident_refs
            if source_card is not None:
                cited = [ref for group in source_card["delivered"] for ref in group["source_refs"]]
                assert 0 < len(cited) <= 6 and set(cited) <= resident_refs
                assert all(not ({"text", "receipt_id", "complete"} & group.keys())
                           for group in source_card["delivered"])
            assert set(item["function"]["name"] for item in body["tools"]) == {
                "observe", "explore", "structure_update", "look", "learn", "handoff"
            }
            if research:
                assert all(payload["remaining_resources"][r] is None for r in resources)
            assert b"Infinity" not in request.content
            if n == 1:
                return runtime.tools_reply("explore", {"mode": "LIST_COMMANDS", "device": CORE})
            if n == 2:
                assert sdk_feedback(body["messages"])["call-0"]["evidence_access_feedback"]["device"] == CORE.upper()
            if n == 2 + len(REPLAY_SEQUENCE):
                return runtime.tools_reply(*query(CORE), query(FW), query(CSR), query(PUBLIC))
            if n == 3 + len(REPLAY_SEQUENCE):
                feedback = sdk_feedback(body["messages"])
                for i, hop in enumerate(("10.1.200.5", "10.1.200.22", "100.100.100.254")):
                    result = feedback[f"call-{i}"]["evidence_access_feedback"]["path_result"]
                    assert result["completeness"] == "PARTIAL" and not result.get("paths")
                    [entry] = [entry for entry in result["route_candidates"] if entry["report"]["prefix"] == "0.0.0.0/0"]
                    assert entry["report"]["next_hop"] == hop
                    if i == 0:
                        assert entry["resolution"] == "RESOLVED"
                result = feedback["call-3"]["evidence_access_feedback"]["path_result"]
                assert not result.get("paths")
                assert any(candidate["report"]["prefix"] == "114.114.114.0/24"
                           for candidate in result["route_candidates"])
                sources = [row["evidence_ref"] for row in material_ranges(payload)
                           if row.get("evidence_ref") and row.get("device", "").upper() == CSR]
                assert sources
                handoff_payload.update({
                    "handoff_readiness": "PARTIAL",
                    "network_context": [{
                        "statement": "Observed local routes and edge configuration.",
                        "epistemic_status": "OBSERVED", "source_refs": sources[:1],
                    }],
                    "functional_dependencies": [],
                    "unresolved_premises": [{
                        "premise": "Actual traversal and translation are not established.",
                        "impact_on_diagnosis": "Do not infer an observed data-plane path.",
                        "source_refs": [],
                    }],
                    "limitations": [],
                })
                return runtime.tools_reply("handoff", handoff_payload)
            device, command, _ = REPLAY_SEQUENCE[n - 2]
            return runtime.tools_reply("observe", {
                "device": device.upper(), "command": command, "purpose": "Collect relevant structural evidence."
            })
        except Exception as exc:
            errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    store = SQLiteDomainStore(tmp_path / "p2.sqlite3")
    bounded_stage = None
    if research and consume:
        # Only this fixture replaces Scoping-only exit with one local consumer.
        # Production entry points still reject uncapped GDA/HVA execution.
        run = application.run_diagnosis

        async def allow_local_consumer(**kwargs):
            assert kwargs["scoping_only"] and kwargs["budget"].limits[BudgetResource.LLM_CALL] is None
            return await run(**{**kwargs, "scoping_only": False})

        monkeypatch.setattr(application, "run_diagnosis", allow_local_consumer)
        def local_role_call_limit(role: str) -> int | None:
            if role != "diagnosis.general":
                return None
            sent = sum(row["messages"][0]["content"].startswith("# General Diagnosis Agent")
                       for row in requests)
            return max(0, 2 - sent)

        bounded_stage = SimpleNamespace(role_call_limit=local_role_call_limit)

    args = Namespace(model="deepseek-flash", scoping_only=research, probe=None)
    _configure_scoping(args, {
        "scoping_research": "True", "scoping_research_max_requests": "24",
        "scoping_wide_topology": str(wide),
    })
    result = await _diagnose(
        args, question, store,
        {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://api.deepseek.com/v1",
         "ANTHILL_MODEL_CONTEXT_TOKENS": "1000000", "ANTHILL_DEEPSEEK_THINKING": "false"},
        CTBenchEnvironment(replay, 37, catalog), "case:p2-q37:",
        scoping_only=research, scoping_research=research, stage_transport=bounded_stage,
        scoping_limits=_initial_scoping_limits(args),
    )
    for n, wire in enumerate(requests, start=1):
        (tmp_path / f"sdk-{n:02}.json").write_text(json.dumps(wire, ensure_ascii=False))
    if errors:
        raise errors[0]
    assert len(requests) == len(REPLAY_SEQUENCE) + (4 if consume else 3)
    assert replay.reads == [(device, command) for device, command, _ in REPLAY_SEQUENCE]
    index = stored_material(store, result.case_id)
    [handoff] = runtime.events(result, "scoping_result")
    assert handoff["outcome"] == "PARTIAL" and handoff["physical_reads"] == len(replay.reads)
    assert handoff["handoff_mode"] == "AUTONOMOUS_RETURN"
    [started] = runtime.events(result, "scoping_started")
    if consume:
        assert started["reserved_receiver"]["role"] == "diagnosis.general"
    else:
        assert "reserved_receiver" not in started
        assert not any(row["role"] == "diagnosis.general" for row in runtime.events(result, "llm_started"))
    assert handoff["budget_used"]["MODEL_RAW_BYTES"] > 24 * 1024
    assert any(row.get("round") == 2 and row.get("progress_effect") == "RESET"
               and "DELIVERED_COMMAND_CATALOG" in row.get("progress_basis", ())
               for row in runtime.events(result, "scoping_turn"))
    if consume:
        assert result.diagnostic_decision == "abstain"
        assert [row["role"] for row in runtime.events(result, "llm_started")].count("diagnosis.general") == 1
        delivered = runtime.events(result, "evidence_window_delivered")
        general = {row["receipt_id"] for row in delivered if row["actor"].startswith("diagnosis.general:")}
        scoping = {row["receipt_id"] for row in delivered if row["actor"].startswith("diagnosis.scoping:")}
        assert gda_wire_receipts and {index[r].removeprefix("receipt:") for r in gda_wire_receipts} <= general
        assert {row["actor"] for row in delivered if row["receipt_id"] in general} == {
            started["reserved_receiver"]["execution_ref"],
        }
        assert scoping and not general & scoping
        if research:
            [space] = runtime.events(result, "diagnosis_action_space_dispatched")
            assert all(space["actual_remaining"][key] is None for key in resources)
    with sqlite3.connect(store.path) as db:
        assert db.execute("select count(*) from communication_envelopes").fetchone() == (int(consume),)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        from anthill.contracts.communication import AgentEndpoint
        from anthill.contracts.scoping import ScopingResult
        from pydantic import ValidationError

        [persisted] = tx.scoping_results(result.case_id)
        serialized = persisted.model_dump(mode="json")
        assert not ({"summary", "unresolved", "limitations", "agent_sufficiency"} & serialized.keys())
        if consume:
            assert persisted.local_payload is None
            assert (len(persisted.topology_refs) > 16) is wide
            envelope = tx.communication(
                result.case_id, persisted.communication_ref,
                receiver=AgentEndpoint.model_validate(started["reserved_receiver"]),
            )
            assert envelope.payload.model_dump(mode="json") == canonical_values(index, handoff_payload)
            assert len(runtime.events(result, "scoping_handoff_delivered")) == 1
        else:
            assert persisted.communication_ref is None
            assert persisted.local_payload.model_dump(mode="json") == canonical_values(index, handoff_payload)
            assert not runtime.events(result, "scoping_handoff_delivered")
            with pytest.raises(ValidationError, match="mutually exclusive"):
                ScopingResult.model_validate(serialized | {"communication_ref": "communication:invalid"})
        assert len(tx.observations(result.case_id)) == len(replay.reads)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        # Fresh raw delivery is metered per principal. A Case cap is opt-in.
        assert all(budget.limits[BudgetResource(r)] is None for r in
                   ("NETWORK_READ", "EVIDENCE_ACCESS", "MODEL_RAW_BYTES"))
        assert all((budget.limits[BudgetResource(r)] is None) == research for r in
                   ("LLM_CALL", "ARCHIVE_SCAN_BYTES"))
        assert budget.used[BudgetResource.NETWORK_READ] == len(replay.reads)
        assert budget.used[BudgetResource.LLM_CALL] == len(requests)
        assert budget.used[BudgetResource.MODEL_RAW_BYTES] > 24 * 1024
