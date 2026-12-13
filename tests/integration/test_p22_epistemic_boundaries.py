"""Static captures are not actual flow behavior or closed-world route evidence."""
from argparse import Namespace
import json
from pathlib import Path

import httpx
import openai
import pytest

import test_runtime_p01 as runtime
from ctbench_p2_inputs import StaticReplay, user_payload
from gda_fixtures import sdk_feedback

from anthill.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment
from scripts.run_ctbench import _diagnose


@pytest.mark.asyncio
async def test_sparse_rib_and_real_static_nat_do_not_make_flow_findings(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2] / "CTBench_question"
    device = "BJHQ_CSR1000V_GW_01"
    files = {"show running-config": "show_running-config.txt", "show ip route": "show_ip_route.txt"}
    replies = {
        (device, command): json.dumps({
            "status": "success", "device_name": device, "command_executed": command,
            "result": (root / "37" / device / filename).read_bytes().decode(),
        }).encode()
        for command, filename in files.items()
    }
    seeds = ("EMPLOYEE_WIFI_CLIENT02", "GoogleWebServer01")
    replay = StaticReplay(replies, devices=(device, *seeds), question_number=37)
    wire, errors = [], []
    start = {"object_type": "DEVICE", "identity": {"device": device}}

    def explore(kind, **kwargs):
        return "explore", {
            "mode": "FIND_PATH", "path_query": {"kind": kind, "start": start, **kwargs},
        }

    def respond(request):
        try:
            body = json.loads(request.content)
            wire.append(body)
            payload = user_payload(body)
            if len(wire) == 1:
                observe = [
                    ("observe", {"device": device, "command": command,
                                 "purpose": "Read recorded NAT declarations and routing reports."})
                    for command in files
                ]
                return runtime.tools_reply(*observe[0], *observe[1:])
            if len(wire) == 2:
                [source] = [
                    row for row in payload["context_pack"]["materials"]
                    if row["command"] == "show running-config"
                ]
                return runtime.tools_reply("look", {"request": {
                    "operation": "search", "observation_ids": [source["ref"]],
                    "query": "ip nat inside",
                }})
            if len(wire) == 3:
                assert any("ip nat inside" in row["text"] for row in material_ranges(payload))
                queries = [
                    explore("ROUTE_CANDIDATE", routing_context="default", destination="114.114.114.114"),
                    explore("ROUTE_CANDIDATE", routing_context="unknown-domain", destination="114.114.114.114"),
                    explore("DATA_OBSERVED"), explore("DATA_DERIVED"),
                ]
                return runtime.tools_reply(*queries[0], *queries[1:])
            assert len(wire) == 4
            results = [sdk_feedback(body["messages"])[f"call-{i}"]["evidence_access_feedback"]["path_result"]
                       for i in range(4)]
            assert results[0]["completeness"] == "PARTIAL" and results[0]["route_candidates"]
            assert not results[0].get("paths")
            assert results[1]["completeness"] == "UNKNOWN" and not results[1].get("route_candidates")
            assert any("MISSING_KNOWLEDGE" in gap["detail"] for gap in results[1]["gaps"])
            assert all(not row.get("paths") and not row.get("route_candidates")
                       and row["gaps"][0]["reason"] == "CAPABILITY_GAP" for row in results[2:])
            return runtime.tools_reply("handoff", {
                "handoff_readiness": "PARTIAL", "limitations": ["Configuration and positive RIB reports only."],
                "unresolved_premises": [{
                    "premise": "Actual address translation and flow traversal are not established.",
                    "impact_on_diagnosis": "Treat these as configuration and control-plane observations.",
                }],
            })
        except Exception as exc:
            errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False),
    ))
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    result = await _diagnose(
        Namespace(model="deepseek-flash"), CTBenchCase.load(root / "q37_full_question_information.json"),
        store, {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        CTBenchEnvironment(replay, 37, {device: tuple(files), **{name.upper(): ("ip addr",) for name in seeds}}), "case:p22-epistemic:",
        scoping_only=True, scoping_research=True,
    )
    for n, body in enumerate(wire, 1):
        (tmp_path / f"sdk-{n:02}.json").write_text(json.dumps(body, ensure_ascii=False))
    if errors:
        raise errors[0]
    assert len(wire) == 4 and replay.reads == [(device, command) for command in files]
    [handoff] = runtime.events(result, "scoping_result")
    assert handoff["outcome"] == "PARTIAL"
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert any(edge.relation_type == "ROUTE_NEXT_HOP" for edge in graph.edges.values())
        assert not any(edge.relation_type in {"FLOW_TRANSITION", "REFERENCE_BINDING"}
                       for edge in graph.edges.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_bytes", "context_limit", "trusted_tokens"),
    [(2_000_001, 1_000_000, None), (25_000, 30_000, 25_000)],
    ids=["absolute-wire-content-cap", "provider-context-with-output-reserve"],
)
async def test_scoping_sdk_capacity_fails_before_http_or_debit(monkeypatch, content_bytes, context_limit, trusted_tokens):
    from types import SimpleNamespace

    from anthill.diagnosis.agents.exceptions import ModelCallFailed
    from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel

    requests = []

    def refuse(request):
        requests.append(request)
        raise AssertionError("Oversize request crossed the SDK boundary")

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(refuse), trust_env=False),
    ))
    meter = None if trusted_tokens is None else lambda _messages, _tools: trusted_tokens
    backend = OpenAIStructuredModel(
        SimpleNamespace(case_id="case:p22-input-limit", append=lambda *_: None),
        api_key="fixture", base_url="https://fixture.invalid/v1", model="deepseek-flash",
        roles=AgentRoleRegistry.from_package(),
        deepseek_thinking=False, context_limit_tokens=context_limit, provider_input_token_count=meter,
    )
    with pytest.raises(ModelCallFailed, match="LLM_INPUT_LIMIT"):
        await backend.propose_tools(
            "diagnosis.scoping", "Test production transport capacity.",
            [{"role": "user", "content": json.dumps({"material": "x" * content_bytes})}], [],
        )
    assert not requests and not backend.budget.used


@pytest.mark.asyncio
async def test_cross_vendor_candidates_reach_production_mock_wire_and_sqlite(tmp_path, monkeypatch):
    """Exercise both D resolutions through real Case admission, not a prebuilt graph."""
    from test_r1_topology_extraction import _VENDOR_CAPTURE

    root = Path(__file__).resolve().parents[2] / "CTBench_question"
    captures = root / "37"
    links = (
        ("FW_02", "10.1.200.22", "BJHQ_CSR1000V_GW_01", "Port-channel2"),
        ("BJHQ_CSR1000V_GW_01", "100.100.100.254", "CHINAUNICOM_SW", "Vlanif100"),
    )
    reads, replies = [], {}
    for device, command, _ in _VENDOR_CAPTURE.values():
        raw = (captures / device / (command.replace(" ", "_") + ".txt")).read_bytes().decode()
        reads.append((device, command))
        replies[device, command] = json.dumps({
            "status": "success", "device_name": device, "command_executed": command, "result": raw,
        }).encode()
    replay = StaticReplay(replies, devices=tuple(p.name for p in sorted(captures.iterdir()) if p.is_dir()),
                          question_number=37)
    wire, errors, resolved = [], [], []

    def respond(request):
        try:
            body = json.loads(request.content)
            wire.append(body)
            if len(wire) <= 3:
                actions = [
                    ("observe", {"device": dev.upper(), "command": cmd,
                                 "purpose": "Establish independent observed endpoint and route sources."})
                    for dev, cmd in reads[(len(wire) - 1) * 4:len(wire) * 4]
                ]
                return runtime.tools_reply(*actions[0], *actions[1:])
            if len(wire) == 4:
                queries = [("explore", {"mode": "FIND_PATH", "path_query": {
                    "kind": "ROUTE_CANDIDATE", "routing_context": "default", "destination": "114.114.114.114",
                    "start": {"object_type": "DEVICE", "identity": {"device": start}},
                }}) for start, *_ in links]
                return runtime.tools_reply(*queries[0], *queries[1:])
            assert len(wire) == 5
            feedback = sdk_feedback(body["messages"])
            for i, (_, address, owner, interface) in enumerate(links):
                result = feedback[f"call-{i}"]["evidence_access_feedback"]["path_result"]
                assert result["completeness"] == "PARTIAL" and not result.get("paths")
                [entry] = [item for item in result["route_candidates"] if item["report"]["next_hop"] == address]
                assert entry["resolution"] == "RESOLVED"
                assert entry["resolved_endpoint"]["identity"] == {"device": owner, "name": interface}
                assert entry["binding_refs"] and entry["observation_refs"]
                resolved.append((entry["report_ref"], entry["binding_refs"][0]))
            return runtime.tools_reply("handoff", {
                "handoff_readiness": "PARTIAL",
                "unresolved_premises": [{
                    "premise": "No actual packet forwarding or end-to-end routing view is established.",
                    "impact_on_diagnosis": "Local resolved next hops do not establish end-to-end forwarding.",
                }],
            })
        except Exception as exc:
            errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False),
    ))
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    result = await _diagnose(
        Namespace(model="deepseek-flash"), CTBenchCase.load(root / "q37_full_question_information.json"),
        store, {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        CTBenchEnvironment.from_captures(replay, 37, captures), "case:p22-vendor-wire:",
        scoping_only=True, scoping_research=True,
    )
    for n, body in enumerate(wire, 1):
        (tmp_path / f"sdk-{n:02}.json").write_text(json.dumps(body, ensure_ascii=False))
    if errors:
        raise errors[0]
    assert len(wire) == 5 and replay.reads == reads
    with store.transaction(write=False) as tx:
        graph = tx.topology(result.case_id)
        assert len(tx.observations(result.case_id)) == len(reads)
        for report_ref, binding_ref in resolved:
            assert graph.edges[binding_ref].resolves == report_ref
            assert graph.edges[report_ref].relation_type == "ROUTE_NEXT_HOP"
        csr = graph.edges[resolved[1][0]]
        assert csr.target.out_interface is None
    [handoff] = runtime.events(result, "scoping_result")
    assert handoff["handoff_mode"] == "AUTONOMOUS_RETURN"
