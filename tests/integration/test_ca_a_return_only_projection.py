"""Closing requests retain applicable Scoping material on the production wire."""

import json
from argparse import Namespace
from dataclasses import replace

import httpx
import openai
import pytest
from gda_fixtures import sdk_feedback
from test_ca_a_structural_discovery import ARCHIVES, QUESTION, ROOT, archived_envelopes
from test_runtime_p01 import events, tools_reply
from native_tool_fixture import scoping_handoff

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.dynamic_scoping import INITIAL_SCOPING_LIMITS
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource
from anthill.ctbench import CTBenchCase
from anthill.ctbench.session import CTBenchEnvironment, capture_commands
from anthill.network.raw_outputs import MAX_WINDOW_BYTES
from scripts.run_ctbench import _diagnose


@pytest.mark.parametrize(
    ("archive_id", "final_turn", "trigger"),
    [
        ("ca-a/run-01", 6, "NO_PROGRESS"), ("ca-a/run-02", 7, "NO_PROGRESS"),
        ("ca-a/run-03", 6, "NO_PROGRESS"), ("20261209-121138-Q37", 8, "MODEL_BUDGET"),
    ],
)
async def test_archived_scoping_closing_request(
    archive_id, final_turn, trigger, tmp_path, monkeypatch,
):
    # Reproduce the archived return-only cut with its recorded progress threshold.
    monkeypatch.setattr("anthill.case.orchestration.dynamic_scoping.MAX_NO_PROGRESS", 2)
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from ctbench_p2_inputs import StaticReplay, sdk_record, user_payload

    directory = ARCHIVES / archive_id
    if not (
        (directory / "state.sqlite3").is_file()
        and (directory / "sdk").is_dir()
        and (QUESTION.parent / "37").is_dir()
    ):
        pytest.skip("Archived Scoping SDK, SQLite and Q37 capture catalog are required")

    historical_final = user_payload(sdk_record(directory, final_turn, "request")["body"])
    assert not historical_final.get("evidence_working_set")
    historical_large = trigger == "MODEL_BUDGET"
    replies = archived_envelopes(directory, select=lambda row: row.initiator == "diagnosis.scoping")
    catalog = capture_commands(QUESTION.parent / "37")
    spellings = {device.upper(): device for device, _ in replies}
    replay = StaticReplay(replies, question_number=37, unavailable_missing=True, devices=tuple(
        spellings.get(device, device) for device in catalog
    ))
    closing = {}
    requests = []
    errors = []

    def provider(request):
        try:
            wire = json.loads(request.content)
            requests.append(wire)
            turn = len(requests)
            payload = user_payload(wire)
            tools = {item["function"]["name"] for item in wire["tools"]}
            if turn < final_turn:
                assert "observe" in tools and "termination" not in payload
                recorded = sdk_record(directory, turn, "response")["body"]
                if historical_large and turn == final_turn - 1:
                    # Keep the archived selector and rebind its capture ID to this Case.
                    [look, _] = recorded["choices"][0]["message"]["tool_calls"]
                    arguments = json.loads(look["function"]["arguments"])
                    historical_pack = user_payload(sdk_record(directory, turn, "request")["body"])
                    [old_id] = arguments["request"]["observation_ids"]
                    old = next(
                        row for row in historical_pack["context_pack"]["observation_summary"]
                        if row["observation_id"] == old_id
                    )
                    [current] = [
                        row["ref"]
                        for row in payload["context_pack"]["materials"]
                        if (row["device"], row["command"]) == (old["device"], old["command"])
                    ]
                    arguments["request"]["observation_ids"] = [current]
                    look["function"]["arguments"] = json.dumps(arguments)
                return httpx.Response(200, json=recorded)

            assert turn == final_turn and tools == {"handoff"}
            assert payload["phase"] == "RETURN_ONLY" and payload["allowed_actions"] == ["handoff"]
            assert payload["termination"]["trigger"] == trigger
            assert payload["remaining_resources_basis"] == "BEFORE_THIS_REQUEST_CHARGE"
            closing.update(payload)
            windows = material_ranges(payload)
            projected = [
                content["evidence_access_feedback"]
                for content in sdk_feedback(wire["messages"]).values()
                if "evidence_access_feedback" in content
            ]
            assert not any(row["status"] == "NOT_DELIVERED_AT_HANDOFF" for row in projected)
            if historical_large:
                [search] = [row for row in projected if row.get("operation") == "search"]
                assert search["status"] == "OK" and search["matches"] == []
                large = [row for row in windows if row["captured_bytes"] == 20589]
                assert 0 < sum(len(row["text"].encode()) for row in large) <= MAX_WINDOW_BYTES
                assert any(row.get("mode") == "GET_NEIGHBORS" and row["edges"] == []
                           for row in projected)
            else:
                assert sum(len(window["text"].encode()) for window in windows) == 1813
                if archive_id.endswith("run-02"):
                    [restored] = [row for row in projected if row.get("operation") == "restore"]
                    assert restored["status"] == "ALREADY_IN_CONTEXT"
                    assert restored["ranges_in_this_request"] and "projected_receipt_refs" not in restored
            return tools_reply("handoff", scoping_handoff(
                ("Current structural observations leave the gateway unknown.",
                 "The endpoint tables identify only local addresses."),
                limitations=[payload["termination"]["reason"]],
            ))
        except Exception as exc:
            errors.append(exc)
            raise

    sdk = openai.AsyncOpenAI
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **kwargs: sdk(
        **kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ))
    path = tmp_path / "scoping.sqlite3"
    result = await _diagnose(
        Namespace(model="deepseek-flash"), CTBenchCase.load(QUESTION), SQLiteDomainStore(path),
        {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "https://fixture.invalid/v1"},
        CTBenchEnvironment(replay, 37, catalog), "case:ca-a-fix-b:", scoping_only=True,
        # This is a historical cutpoint replay of the finite baseline, not a
        # test of the new default. Keep its actual historical resources explicit.
        scoping_limits=replace(INITIAL_SCOPING_LIMITS, max_reads=8, max_accesses=24),
        quotas={BudgetResource.NETWORK_READ: 24, BudgetResource.EVIDENCE_ACCESS: 64},
    )
    if errors:
        raise errors[0]
    (tmp_path / "final-sdk.json").write_text(json.dumps(requests[-1]))
    [stop] = events(result, "scoping_return_only_dispatched")
    [handoff] = events(result, "scoping_result")
    assert handoff["stop_reason"] == "RETURN_RESULT_ASSISTED"
    assert handoff["return_trigger"] == trigger
    assert stop["trigger"] == trigger and stop["reason"] == closing["termination"]["reason"]
    assert stop["remaining_resources"] == closing["remaining_resources"]
    balances = closing["remaining_resources"]
    assert balances["LLM_CALL"] == 8 - handoff["model_calls"] + 1
    assert balances["NETWORK_READ"] == 8 - handoff["physical_reads"]
    assert balances["MODEL_RAW_BYTES"] == 24 * 1024 - handoff["budget_used"]["MODEL_RAW_BYTES"]
    if archive_id in {"ca-a/run-01", "ca-a/run-03"}:
        [skill] = closing["context_pack"]["knowledge_slices"]
        assert skill["skill_id"] == "diagnostic.l3_reachability" and skill["content"]
        [load] = events(result, "skill_loaded")
        [delivery] = events(result, "scoping_knowledge_delivered")
        assert load["status"] == "LOADED" and delivery["invocation"] == stop["invocation"]
        progress = [row for row in events(result, "scoping_turn") if "progress_effect" in row]
        assert [row["progress_effect"] for row in progress[-2:]] == ["INCREMENT", "INCREMENT"]
    [working_set] = [
        row for row in events(result, "evidence_working_set_dispatched")
        if row["invocation"] == stop["invocation"]
    ]
    assert working_set["charged_bytes"] == 0
    deliveries = events(result, "evidence_window_delivered")
    assert all(row["invocation"] != stop["invocation"] for row in deliveries)
    assert {row["receipt_id"] for row in working_set["windows"]} <= {
        row["receipt_id"] for row in deliveries
    }
    with SQLiteDomainStore(path, read_only=True).transaction(write=False) as tx:
        [saved] = tx.scoping_results(result.case_id)
        assert saved.return_trigger == trigger and saved.communication_ref is None
        assert saved.local_payload.handoff_readiness == "PARTIAL"
        assert saved.local_payload.limitations == (stop["reason"],)
        assert saved.local_payload.unresolved_premises[0].premise == (
            "Current structural observations leave the gateway unknown."
        )
        assert saved.observation_refs and saved.topology_refs and saved.outcome == "PARTIAL"
