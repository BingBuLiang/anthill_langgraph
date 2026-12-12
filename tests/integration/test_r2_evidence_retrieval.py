"""Verify literal no-match feedback, archive reuse and progress on the SDK."""

import json

import test_runtime_p01 as runtime_fixture
from test_r1_multihop_integration import COMMAND, SEED, _environment, _observe
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.network import READ_CLI


async def test_gda_reuses_zero_text_matches_without_advancing_progress(tmp_path, monkeypatch):
    raw = "S* 0.0.0.0/0 [1/0] via 192.0.2.1\nS 114.0.0.0/8 [1/0] via 192.0.2.2\n"
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: raw}))
    gda_turn = 0
    observation_id = None
    sdk_requests = []

    def provider(request):
        nonlocal gda_turn, observation_id
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content={**SCOPING, "seed_hints": [SEED]})
        payload = json.loads(wire["messages"][-1]["content"])
        sdk_requests.append(wire)
        if wire["messages"][0]["content"].startswith("# Scoping Agent"):
            if not material_ranges(payload):
                return tools_reply(*_observe(SEED))
            return tools_reply("handoff", {"sufficiency": "PARTIAL", "summary": "Local route table captured."})
        gda_turn += 1
        if gda_turn == 1:
            [look] = [tool["function"] for tool in wire["tools"] if tool["function"]["name"] == "look"]
            assert "literal text" in look["description"] and "defaults" in look["description"]
            [window] = material_ranges(payload)
            assert window["command"] == COMMAND and window["text"] == raw
            observation_id = window["ref"]
        else:
            feedback = payload["context_pack"]["evidence_access_feedback"]
            assert feedback["status"] == ("OK" if gda_turn == 2 else "REUSED_QUERY")
            assert feedback["matching"] == "literal" and feedback["matches"] == []
            assert feedback["scanned_range"] == [0, len(raw)]
            assert "does not exclude semantically applicable" in feedback["meaning"]
            assert not feedback["new_knowledge"]
        if gda_turn <= 3 or payload.get("replanning"):
            return tools_reply("look", {"request": {"operation": "search", "query": "114.114",
                                                    "observation_ids": [observation_id]}})
        assert payload["required_stop"] == "NO_PROGRESS"
        return tools_reply("respond", {"decision": "abstain", "summary": "Forwarding remains unverified."})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, operations={READ_CLI}, devices=(SEED,),
        question=f"Can {SEED} reach 114.114.114.114?",
        scoping_limits=ScopingLimits(max_calls=4, case_reserve=()), first_action_batch=True,
    )
    (tmp_path / "sdk.json").write_text(json.dumps(sdk_requests))
    assert gda_turn == 5 and result.diagnostic_decision == "abstain"
    searches = [row for row in events(result, "evidence_access") if row["operation"] == "search"]
    assert [row["backend_executed"] for row in searches] == [True, False, False, False]
    assert [row["usage"].get("ARCHIVE_SCAN_BYTES", 0) for row in searches] == [len(raw), 0, 0, 0]
    assert all(row["usage"]["EVIDENCE_ACCESS"] == 1 and not row["windows"] for row in searches)
    assert not any(row["operation"] == "search" for row in events(result, "evidence_feedback_revalidated"))
    assert [row["consecutive_no_progress"] for row in events(result, "diagnosis_progress")
            if row["outcome"] == "EVIDENCE_ACCESS"] == [1, 2, 3, 4]
    assert len([row for row in events(result, "evidence_window_delivered")
                if row["actor"].startswith("diagnosis.general:")]) == 1
