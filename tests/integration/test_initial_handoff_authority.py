"""Production Initial Scoping terminal and source-admission controls (no egress)."""

import json
import sqlite3

import httpx
from native_tool_fixture import stored_material
import pytest
import test_runtime_p01 as runtime
from ctbench_p2_inputs import user_payload

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource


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
                window = next(row for row in material_ranges(payload) if row.get("evidence_ref"))
                source = window["ref"] if mode == "LOCATOR" else window["evidence_ref"]
            if mode == "REVOKED":
                runtime_store = SQLiteDomainStore(tmp_path / "p01.db")
                with runtime_store.transaction() as tx:
                    tx.mark_evidence_invalid(
                        "case:p01", f"ev:{stored_material(runtime_store, 'case:p01')[window['ref']]}:raw-cli", "Synthetic source revocation.",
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
            sources = submitted["network_context"][0]["source_refs"]
            sources[0] = stored_material(store, result.case_id)[sources[0]]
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
            source = next(row["evidence_ref"] for row in material_ranges(payload) if row.get("evidence_ref"))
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


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["NO_PROGRESS", "BAD_LOCATOR", "NO_SCOPING_BUDGET"])
async def test_gda_separates_execution_fallback_from_accepted_handoff(tmp_path, monkeypatch, mode):
    scoping, gda, errors = [], [], []

    def provider(request):
        try:
            body = json.loads(request.content)
            payload = user_payload(body)
            system = body["messages"][0]["content"]
            if system.startswith("# General Diagnosis Agent"):
                gda.append(payload["context_pack"])
                return runtime.tools_reply("respond", {
                    "decision": "abstain", "summary": "No verified end-to-end forwarding result.",
                })
            assert system.startswith("# Scoping Agent")
            scoping.append(payload)
            tools = {row["function"]["name"] for row in body["tools"]}
            if tools != {"handoff"}:
                if mode == "NO_PROGRESS":
                    # No new material: previously this could stop without a terminal request.
                    return runtime.tools_reply("learn", {"query": "purple jaguar cello"})
                assert mode == "BAD_LOCATOR" and len(scoping) == 1
                return runtime.tools_reply("observe", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                    "purpose": "Observe the configured routing functions.",
                })
            assert payload["phase"] == "RETURN_ONLY"
            assert payload["allowed_actions"] == ["handoff"]
            assert "without sources" in payload["final_instruction"]
            if mode == "NO_PROGRESS":
                assert payload["termination"]["trigger"] == "NO_PROGRESS"
                return runtime.tools_reply("handoff", {
                    "handoff_readiness": "PARTIAL",
                    "unresolved_premises": [{
                        "premise": "Next-hop ownership was not established.",
                        "impact_on_diagnosis": "Do not assume an end-to-end path.",
                    }],
                    "limitations": ["No new observations were acquired."],
                })
            assert mode == "BAD_LOCATOR"
            assert payload["termination"]["trigger"] == "MODEL_BUDGET"
            [window] = material_ranges(payload)
            return runtime.tools_reply("handoff", {
                "handoff_readiness": "PARTIAL",
                "network_context": [{
                    "statement": "Rejected proposal must not appear in GDA input.",
                    "epistemic_status": "OBSERVED", "source_refs": [window["ref"]],
                }],
            })
        except Exception as exc:
            errors.append(exc)
            raise

    limits = ScopingLimits(max_calls=2 if mode == "BAD_LOCATOR" else 8, case_reserve=(
        ((BudgetResource.LLM_CALL, 16),) if mode == "NO_SCOPING_BUDGET" else ()
    ))
    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, question="CE cannot reach 192.0.2.1.",
        scoping_limits=limits,
    )
    if errors:
        raise errors[0]
    [workbench] = gda
    with store.transaction(write=False) as tx:
        [execution] = tx.scoping_results(result.case_id)
        assert execution.local_payload is None
    [journal] = runtime.events(result, "scoping_result")
    if mode == "NO_PROGRESS":
        assert len(scoping) == 4
        assert journal["handoff_mode"] == "HOST_ASSISTED_RETURN"
        assert execution.return_trigger == "NO_PROGRESS"
        assert workbench["initial_handoff"]["message_id"] == execution.communication_ref
        assert workbench["initial_handoff"]["payload"]["handoff_readiness"] == "PARTIAL"
        assert workbench["initial_handoff"]["payload"]["unresolved_premises"]
        assert "initial_handoff_status" not in workbench
        assert len(runtime.events(result, "scoping_handoff_delivered")) == 1
    else:
        assert len(scoping) == (2 if mode == "BAD_LOCATOR" else 0)
        assert journal["handoff_mode"] == "HOST_FORCED_STOP"
        assert execution.communication_ref is None
        assert workbench["initial_handoff_status"] == "NO_ACCEPTED_HANDOFF"
        assert "remain unknown" in workbench["initial_handoff_guidance"]
        assert "initial_handoff" not in workbench
        assert workbench["scoping_result"]["stop_reason"] == "SCOPING_MODEL_BUDGET"
        assert not runtime.events(result, "scoping_handoff_delivered")
        if mode == "BAD_LOCATOR":
            assert workbench["materials"]
            assert "Rejected proposal" not in json.dumps(workbench)
            assert any(
                row.get("code") == "SCOPING_HANDOFF_SOURCE_KIND_UNSUPPORTED"
                for row in runtime.events(result, "scoping_tool_result")
            )
        else:
            assert not workbench.get("materials")



@pytest.mark.asyncio
@pytest.mark.parametrize("scoping_only", [True, False], ids=["local", "gda-wire"])
async def test_initial_handoff_preserves_independent_entries(tmp_path, monkeypatch, scoping_only):
    frames, errors = [], []

    def provider(request):
        try:
            body = json.loads(request.content)
            payload = user_payload(body)
            if body["messages"][0]["content"].startswith("# General Diagnosis Agent"):
                frames.append(payload["context_pack"])
                return runtime.tools_reply("respond", {
                    "decision": "abstain", "summary": "The handoff is not proof of actual forwarding.",
                })
            if not material_ranges(payload):
                return runtime.tools_reply("observe", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
                    "purpose": "Observe the local routing configuration.",
                })
            [window] = material_ranges(payload)
            source = window["evidence_ref"]
            return runtime.tools_reply("handoff", {
                "handoff_readiness": "SUFFICIENT",
                "network_context": [
                    {"statement": "Local routing configuration was inspected.",
                     "epistemic_status": "OBSERVED", "source_refs": [source]},
                    # A valid first reference is not a license to drop the second.
                    {"statement": "PRIVATE_REJECTED_LOCATOR_TEXT", "epistemic_status": "OBSERVED",
                     "source_refs": [source, window["ref"]]},
                    {"statement": "PRIVATE_REJECTED_MALFORMED_TEXT", "epistemic_status": "CONFIRMED",
                     "source_refs": [source]},
                    {"statement": "PRIVATE_REJECTED_UNKNOWN_TEXT", "epistemic_status": "OBSERVED",
                     "source_refs": ["E9999999"]},
                ],
                "unresolved_premises": [{
                    "premise": "Actual forwarding was not established.",
                    "impact_on_diagnosis": "No forwarding guarantee follows from this configuration.",
                }],
                "limitations": ["Only one configuration was examined."],
            })
        except Exception as exc:
            errors.append(exc)
            raise

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, scoping_only=scoping_only,
        question="CE cannot reach the specified service.",
        scoping_limits=ScopingLimits(max_calls=2, max_reads=1, case_reserve=()),
    )
    if errors:
        raise errors[0]
    [admission] = [row for row in runtime.events(result, "scoping_tool_result")
                   if row["status"] == "PARTIAL_ADMISSION"]
    assert admission["accepted_indices"] == {
        "network_context": [0], "unresolved_premises": [0], "limitations": [0],
    }
    assert [entry["field_path"] for entry in admission["handoff_issues"]] == [
        "network_context[1].source_refs[1]", "network_context[2].epistemic_status",
        "network_context[3].source_refs[0]",
    ]
    assert "PRIVATE_REJECTED" not in json.dumps(admission)
    with store.transaction(write=False) as tx:
        [row] = tx.scoping_results(result.case_id)
        assert row.handoff_admission_partial is True
    if scoping_only:
        assert row.communication_ref is None and row.local_payload is not None
        cognitive = row.local_payload.model_dump(mode="json")
        assert not frames and not runtime.events(result, "scoping_handoff_delivered")
    else:
        assert row.communication_ref and row.local_payload is None
        [frame] = frames
        assert frame["initial_handoff_status"] == "PARTIAL_ADMISSION"
        assert frame["initial_handoff"]["message_id"] == row.communication_ref
        assert "PRIVATE_REJECTED" not in json.dumps(frame)
        cognitive = frame["initial_handoff"]["payload"]
        [confirmation] = runtime.events(result, "scoping_handoff_delivered")
        assert confirmation["communication_ref"] == row.communication_ref
    assert cognitive["handoff_readiness"] == "SUFFICIENT"
    assert [x["statement"] for x in cognitive["network_context"]] == [
        "Local routing configuration was inspected.",
    ]
    assert cognitive["unresolved_premises"][0]["premise"] == "Actual forwarding was not established."
    with sqlite3.connect(store.path) as db:
        assert db.execute("select count(*) from communication_envelopes").fetchone() == (
            0 if scoping_only else 1,
        )
