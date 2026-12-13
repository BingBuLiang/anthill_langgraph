"""Actual SDK feedback for independently sourced local route segments."""
from argparse import Namespace
from copy import deepcopy
import json

import httpx
import openai
import pytest

import test_runtime_p01 as runtime
from anthill.host import history_authority
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.contracts.errors import PermissionDenied
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment
from ctbench_p2_inputs import StaticReplay
from gda_fixtures import sdk_feedback
from scripts.run_ctbench import _diagnose
from test_r1_topology_extraction import _VENDOR_CAPTURE
from test_scoping_capability_p2 import ADDRESS, CORE, CORPUS, FW, OSPF, PUBLIC, RIB


def _query(scope):
    return ("explore", {"mode": "FIND_PATH", "path_query": {
        "kind": "ROUTE_CANDIDATE", "routing_context": scope, "destination": ADDRESS,
        "start": {"object_type": "DEVICE", "identity": {"device": CORE.upper()}},
    }})


@pytest.mark.asyncio
async def test_p26_partial_segments_reach_sdk_without_forwarding_or_history_authority_leak(tmp_path, monkeypatch):
    root = CORPUS / "37"
    reads = list(dict.fromkeys((
        (CORE, RIB), (CORE, OSPF), (FW, "display ip interface brief"),
        *((device, command) for device, command, _ in _VENDOR_CAPTURE.values()),
        (PUBLIC, RIB),
    )))
    replies = {
        (d, c): json.dumps({
            "status": "success", "device_name": d, "command_executed": c,
            "result": (root / d / (c.replace(" ", "_") + ".txt")).read_bytes().decode(),
        }).encode() for d, c in reads
    }
    replay = StaticReplay(replies, devices=tuple(p.name for p in sorted(root.iterdir()) if p.is_dir()),
                          question_number=37)
    wire, caught, refs = [], [], []
    authority_negatives = set()
    original = history_authority.bind_initial_history

    def audited(session, messages, **scope):
        # Exercise real Host binding at the boundary, with a negative copy
        # not passed to the SDK. No graph writes or invented production result.
        ok = original(session, messages, **scope)
        for index, message in enumerate(messages):
            if message.get("role") != "tool":
                continue
            obj = json.loads(message["content"])
            path = obj.get("evidence_access_feedback", {}).get("path_result", {})
            if not path.get("related_route_segments"):
                continue
            for denied in ("report", "ingress"):
                copy = deepcopy(obj)
                segment = copy["evidence_access_feedback"]["path_result"]["related_route_segments"][0]
                if denied == "report":
                    segment["candidate"]["report_ref"] = "topology:edge:absent-from-role"
                else:
                    segment["ingress_endpoint"]["identity"]["name"] = "not-the-bound-interface"
                adjusted = list(messages)
                adjusted[index] = {**message, "content": json.dumps(copy)}
                with pytest.raises(PermissionDenied, match="SCOPING_HISTORY_SOURCE_UNAUTHORIZED"):
                    original(session, adjusted, **scope)
                authority_negatives.add(denied)
        return ok

    monkeypatch.setattr(history_authority, "bind_initial_history", audited)
    read_rounds = (len(reads) + 3) // 4

    def respond(request):
        try:
            body = json.loads(request.content)
            wire.append(body)
            n = len(wire)
            if n <= read_rounds:
                actions = [
                    ("observe", {"device": d.upper(), "command": c, "purpose": "Recorded topology proof."})
                    for d, c in reads[(n - 1) * 4:n * 4]
                ]
                return runtime.tools_reply(*actions[0], *actions[1:])
            if n == read_rounds + 1:
                return runtime.tools_reply(*_query("default"), _query("unobserved-vrf"))
            assert n == read_rounds + 2
            feedback = sdk_feedback(body["messages"])
            result = feedback["call-0"]["evidence_access_feedback"]["path_result"]
            assert result["completeness"] == "PARTIAL" and not result.get("paths")
            [origin] = [c for c in result["route_candidates"] if c["report"]["next_hop"] == "10.1.200.5"]
            assert origin["resolution"] == "RESOLVED"
            [middle] = [s for s in result["related_route_segments"]
                        if s["candidate"]["report"].get("next_hop") == "10.1.200.22"]
            [gateway] = [s for s in result["related_route_segments"]
                         if s["candidate"]["report"].get("next_hop") == "100.100.100.254"]
            [end] = [s for s in result["related_route_segments"]
                     if s["candidate"]["report"].get("observer") == PUBLIC.upper()]
            assert middle["after_report_ref"] == origin["report_ref"]
            assert middle["ingress_binding_refs"] == origin["binding_refs"]
            assert middle["ingress_endpoint"]["identity"] == {"device": FW, "name": "Eth-Trunk3"}
            assert gateway["after_report_ref"] == middle["candidate"]["report_ref"]
            assert end["after_report_ref"] == gateway["candidate"]["report_ref"]
            assert end["ingress_endpoint"]["identity"] == {"device": "CHINAUNICOM_SW", "name": "Vlanif100"}
            assert end["candidate"]["report"]["prefix"] == "114.114.114.0/24"
            for segment in (middle, gateway, end):
                assert segment["continuity"] == "LOOKUP_CONTEXT_UNVERIFIED"
                assert segment["candidate"]["observation_refs"]
                refs.extend((segment["after_report_ref"], segment["candidate"]["report_ref"],
                             *segment["ingress_binding_refs"]))
            empty = feedback["call-1"]["evidence_access_feedback"]["path_result"]
            assert empty["completeness"] == "UNKNOWN" and not empty.get("related_route_segments")
            return runtime.tools_reply("handoff", {
                "handoff_readiness": "PARTIAL",
                "unresolved_premises": [{
                    "premise": "No end-to-end lookup or observed traffic.",
                    "impact_on_diagnosis": "Reported routes remain separated by lookup-context gaps.",
                }],
            })
        except Exception as exc:
            caught.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False),
    ))
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    diagnosis = await _diagnose(
        Namespace(model="deepseek-flash"), CTBenchCase.load(CORPUS / "q37_full_question_information.json"),
        store, {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        CTBenchEnvironment.from_captures(replay, 37, root), "case:p26-partial-route:",
        scoping_only=True, scoping_research=True,
    )
    for n, body in enumerate(wire, 1):
        (tmp_path / f"sdk-{n:02}.json").write_text(json.dumps(body, ensure_ascii=False))
    if caught:
        raise caught[0]
    assert replay.reads == reads
    assert len(wire) == read_rounds + 2
    assert authority_negatives == {"report", "ingress"}
    events = runtime.events(diagnosis, "evidence_access")
    assert any(set(refs) <= set(e.get("path_relation_refs", ())) for e in events)
    with store.transaction(write=False) as tx:
        graph = tx.topology(diagnosis.case_id)
        assert all(ref in graph.edges for ref in refs)
        assert not any(edge.relation_type in {"FLOW_TRANSITION", "ACTUAL_FORWARDING"} for edge in graph.edges.values())
