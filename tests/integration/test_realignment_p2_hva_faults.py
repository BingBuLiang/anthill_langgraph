"""P2: HVA archive/receipt faults through real Mock SDK and SQLite."""

import json

import pytest
import test_runtime_p01 as runtime_fixture
from test_realignment_p2_native_history import (
    ABSTAIN,
    SEED,
    SEED_RAW,
    _checked_wire,
    _environment,
    _observe,
    _verify_private_frame,
    calls_of,
    records_on_disk,
    reply_with_prose,
)
from test_runtime_p01 import events, run_case, tools_reply

from anthill.workbench.projection import material_ranges
from anthill.infrastructure.storage.sqlite_store import DomainTransaction
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.infrastructure.agent_backends import model_debug


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["receipt", "first-outcome"])
async def test_hva_fact_survives_real_receipt_or_outcome_failure(tmp_path, monkeypatch, fault):
    monkeypatch.setattr(
        runtime_fixture, "LabEnvironment", lambda **_: _environment({SEED: SEED_RAW}),
    )
    expected = []
    original_append = DomainTransaction.append_diagnosis_event
    original_write = model_debug.os.write
    prose = "Assignment private proposal and CLI choice stay recoverable."
    hva_turns = []
    gda_turns = []

    def fail_receipt(tx, case_id, sequence, event):
        if event["kind"] == "evidence_window_delivered" and event["payload"].get(
            "invocation", "",
        ).startswith("llm:"):
            expected.append(event)
            raise OSError("Controlled independent HVA Receipt write fault.")
        return original_append(tx, case_id, sequence, event)

    def fail_outcome(fd, blob):
        if all(part in blob for part in (b'"kind":"tool_outcome"', b'"role":"diagnosis.verifier"')):
            record = json.loads(blob)
            assert record["binding"]["tool_call_id"] == "call-0"
            expected.append(record)
            raise OSError("Controlled independent HVA outcome write fault.")
        return original_write(fd, blob)

    if fault == "receipt":
        monkeypatch.setattr(DomainTransaction, "append_diagnosis_event", fail_receipt)
    else:
        monkeypatch.setattr(model_debug.os, "write", fail_outcome)

    mechanism = "The seed's behavior could break the test flow."
    def provider(messages, payload):
        role = messages[0]["content"].splitlines()[0]
        if role == "# Hypothesis Verification Agent":
            hva_turns.append(messages)
            if len(hva_turns) == 1:
                actions = (_observe(SEED),) * (1 if fault == "receipt" else 2)
                return reply_with_prose(prose, *actions)
            assert fault == "receipt" and len(hva_turns) == 2
            assert len(material_ranges(payload)) == 1
            return reply_with_prose(prose + " Await Receipt.", _observe(SEED))
        assert role == "# General Diagnosis Agent"
        gda_turns.append(messages)
        if len(gda_turns) == 1:
            return tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": mechanism, "rationale": "The task leaves the seed uncertain.",
                "fault_targets": [SEED],
            }]})
        if len(gda_turns) == 2:
            [hyp] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return tools_reply("verify", {
                "question": mechanism, "rationale": "Independent local verification.",
                "coverage": "full_mechanism", "purpose": "confirm", "focus_devices": [SEED],
                "target_hypotheses": [hyp["version_ref"]],
            })
        assert fault == "first-outcome" and len(gda_turns) == 3
        return tools_reply("respond", ABSTAIN)

    dispatch, errors = _checked_wire(provider, tmp_path)
    result, store = await run_case(
        tmp_path, monkeypatch, dispatch, devices=(SEED,), operations={READ_CLI},
        question="SEED_CLIENT cannot reach the service.",
        quotas={BudgetResource.LLM_CALL: 20, BudgetResource.EVIDENCE_ACCESS: 20},
        first_action_batch=True,
    )
    if errors:
        raise errors[0]
    with store.transaction(write=False) as tx:
        [observed] = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        rows = tx.diagnosis_events(result.case_id)
    [assignment] = events(result, "verification_started")
    actor = assignment["assignment_ref"]
    assert observed.request is not None and observed.request.task_ref == actor
    [action] = events(result, "verification_action_result")
    assert action["assignment_ref"] == actor and action["outcome"] == "EXECUTED"
    assert action["resources"]["LLM_CALL"] == action["resources"]["NETWORK_READ"] == 1
    actor_calls = [
        row for row in events(result, "llm_finished") if row.get("assignment_ref") == actor
    ]
    assert len(actor_calls) == len(hva_turns)
    assert budget.used[BudgetResource.LLM_CALL] == len(gda_turns) + len(hva_turns)
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    assert not any(
        row.get("invocation", "").startswith("llm:")
        for row in events(result, "evidence_window_delivered")
    )
    assert prose not in json.dumps(rows)
    proposals = events(result, "verification_interaction_assistant_received")
    written = [_verify_private_frame(tmp_path / "p01.db", e) for e in proposals]
    [issue] = expected
    assert all(row["binding"]["actor"] == actor for row in written)
    positions = {
        (row["kind"], row["payload"].get("invocation")): i for i, row in enumerate(rows)
    }
    assert all(
        positions["verification_interaction_assistant_received", item["invocation"]]
        < positions["model_response_acknowledged", item["invocation"]]
        for item in proposals
    )
    if fault == "receipt":
        assert len(hva_turns) == 2
        assert len(written) == 2
        assert written[-1]["payload"]["content"] == prose + " Await Receipt."
        assert calls_of(written[-1]["payload"]) == [_observe(SEED)]
        safe_outcomes = [
            r for _, _, r in records_on_disk(tmp_path / "p01.db")
            if r["kind"] == "tool_outcome" and r["binding"]["role"] == "diagnosis.verifier"
        ]
        assert [json.loads(row["payload"]["content"])["status"] for row in safe_outcomes] == [
            "EXECUTED", "SKIPPED",
        ]
        [interruption] = events(result, "verification_interrupted")
        assert interruption["assignment_ref"] == actor and interruption["reason_code"] == "OSError"
        assert issue["payload"]["invocation"] == proposals[-1]["invocation"]
        assert not events(result, "verification_report")
    else:
        assert len(hva_turns) == 1
        assert len(written) == 1
        assert calls_of(written[0]["payload"]) == [_observe(SEED), _observe(SEED)]
        assert json.loads(issue["payload"]["content"])["observation_id"] == observed.observation_id
        assert not events(result, "verification_report")
        [report] = events(result, "verification_interrupted")
        assert report["stop_reason"] == "VERIFICATION_INTERACTION_ARCHIVE_FAILED"
        assert not report.get("report_ref") and report["primitive"] == "STATUS"
        assert report["investigation"]["physical_reads"] == 1
        assert report["investigation"]["resource_usage"]["NETWORK_READ"] == 1
        assert report["investigation"]["resource_usage"]["LLM_CALL"] == 1
        assert report["investigation"]["resource_usage"].get("MODEL_RAW_BYTES", 0) == 0
        [failed, unavailable] = events(result, "verification_interaction_tool_outcome")
        assert failed["record"] == unavailable["record"] == {"status": "UNAVAILABLE"}
        assert [failed["tool_call_id"], unavailable["tool_call_id"]] == ["call-0", "call-1"]
