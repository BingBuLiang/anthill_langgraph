"""Production Initial Scoping terminal and source-admission controls (no egress)."""

import json
import sqlite3

import httpx
import pytest
import test_runtime_p01 as runtime
from ctbench_p2_inputs import user_payload

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["SUFFICIENT", "MISSING", "LOCATOR", "FORCED", "REVOKED"])
async def test_initial_local_cognition_terminal_controls(tmp_path, monkeypatch, mode):
    requests, mock_errors = [], []
    submitted = None

    def provider(request):
        nonlocal submitted
        body = json.loads(request.content)
        requests.append(body)
        try:
            assert request.url.host == "fixture.invalid"
            assert body["messages"][0]["content"].startswith("#")
            if len(requests) == 1:
                return runtime.tools_reply("observe", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                    "purpose": "Observe configured routing functions.",
                })
            payload = user_payload(body)
            if mode == "FORCED":
                return runtime.tools_reply("handoff", {"handoff_readiness": "SUFFICIENT"})
            if mode == "MISSING":
                source = "ev:nonexistent-case-local-fact"
            else:
                window = next(row for row in payload["evidence_working_set"] if row.get("evidence_ref"))
                source = window["observation_id"] if mode == "LOCATOR" else window["evidence_ref"]
            if mode == "REVOKED":
                runtime_store = SQLiteDomainStore(tmp_path / "p01.db")
                with runtime_store.transaction() as tx:
                    tx.mark_evidence_invalid(
                        "case:p01", f"ev:{window['observation_id']}:raw-cli", "Synthetic source revocation.",
                    )
            submitted = {
                "handoff_readiness": "SUFFICIENT",
                "network_context": [{
                    "statement": "The available configuration describes local routing.",
                    "epistemic_status": "OBSERVED", "source_refs": [source],
                }],
                "functional_dependencies": [],
                "unresolved_premises": [{
                    "premise": "Current forwarding was not observed.",
                    "impact_on_diagnosis": "Do not assume actual forwarding.",
                    "source_refs": [],
                }],
                "limitations": ["One configuration capture only."],
            }
            return runtime.tools_reply("handoff", submitted)
        except Exception as exc:
            mock_errors.append(exc)
            raise

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, scoping_only=True,
        question="CE cannot reach 192.0.2.1.",
        scoping_limits=ScopingLimits(max_calls=2, max_reads=1, case_reserve=()),
    )
    if mock_errors:
        raise mock_errors[0]
    assert len(requests) == 2
    [started] = runtime.events(result, "scoping_started")
    assert "reserved_receiver" not in started
    assert all(row["role"] == "diagnosis.scoping" for row in runtime.events(result, "llm_started"))
    assert not runtime.events(result, "scoping_handoff_delivered")
    with sqlite3.connect(store.path) as db:
        assert db.execute("select count(*) from communication_envelopes").fetchone() == (0,)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        [row] = tx.scoping_results(result.case_id)
        assert row.communication_ref is None
        if mode == "SUFFICIENT":
            assert row.local_payload.model_dump(mode="json") == submitted
            assert row.stop_reason in {"RETURN_RESULT", "RETURN_RESULT_ASSISTED"}
        else:
            assert row.local_payload is None
            assert row.stop_reason not in {"RETURN_RESULT", "RETURN_RESULT_ASSISTED"}
        if mode in {"MISSING", "LOCATOR"}:
            [rejection] = [row for row in runtime.events(result, "scoping_tool_result")
                           if row["status"] == "REJECTED" and "invocation" in row and row["invocation"].endswith(":2")]
            assert ("SOURCE_KIND_UNSUPPORTED" if mode == "LOCATOR" else "EVIDENCE") in rejection["code"]

@pytest.mark.asyncio
async def test_same_handoff_after_mock_transport_refusal(tmp_path, monkeypatch):
    gda_frames, errors = [], []
    scoping_calls = 0

    def provider(request):
        nonlocal scoping_calls
        try:
            assert request.url.host == "fixture.invalid"
            body = json.loads(request.content)
            payload = user_payload(body)
            if body["messages"][0]["content"].startswith("# General Diagnosis Agent"):
                envelope = payload["context_pack"]["initial_handoff"]
                with SQLiteDomainStore(tmp_path / "p01.db").transaction(write=False) as tx:
                    prior = tx.diagnosis_events("case:p01")
                    assert not any(row["kind"] == "scoping_handoff_delivered" for row in prior)
                gda_frames.append(envelope)
                if len(gda_frames) == 1:
                    return httpx.Response(503, json={"error": {"code": "fixture_unavailable"}})
                return runtime.tools_reply("respond", {
                    "decision": "abstain", "summary": "The scope alone does not establish a fault.",
                })
            scoping_calls += 1
            if scoping_calls == 1:
                return runtime.tools_reply("observe", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG",
                    "args": {"section": "bgp"}, "purpose": "Observe local routing configuration.",
                })
            source = next(row["evidence_ref"] for row in payload["evidence_working_set"] if row.get("evidence_ref"))
            return runtime.tools_reply("handoff", {
                "handoff_readiness": "PARTIAL",
                "network_context": [{
                    "statement": "Only local routing configuration was inspected.",
                    "epistemic_status": "OBSERVED", "source_refs": [source],
                }],
            })
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, question="CE cannot reach 192.0.2.1.",
        scoping_limits=ScopingLimits(max_calls=2, max_reads=1, case_reserve=()),
    )
    if errors:
        raise errors[0]
    assert scoping_calls == 2
    assert len(gda_frames) == 2 and gda_frames[0] == gda_frames[1]
    [confirmation] = runtime.events(result, "scoping_handoff_delivered")
    assert confirmation["communication_ref"] == gda_frames[0]["message_id"]
    assert result.diagnostic_decision == "abstain"
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
    with sqlite3.connect(store.path) as db:
        assert db.execute("select count(*) from communication_envelopes").fetchone() == (1,)
