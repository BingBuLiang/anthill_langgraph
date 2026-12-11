"""T16: actual nested Scoping archive bounds isolate child executions."""

import json
from collections import defaultdict

import pytest

import test_runtime_p01 as runtime_fixture
from anthill.case.application import VerificationCaseApplication
from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.communication import AgentEndpoint
from anthill.contracts.enums import BudgetResource
from anthill.contracts.network import READ_CLI
from anthill.infrastructure.agent_backends import model_debug
from test_p3_s5_verification import working_windows
from test_r1_multihop_integration import COMMAND, SEED, TRANSIT, _environment, _observe
from test_realignment_p2_native_history import ABSTAIN, SEED_RAW, _user_field, native_units
from test_runtime_p01 import completion, events, run_case, tools_reply


@pytest.mark.parametrize("first_child_capacity", [None, 64, 800],
                         ids=["control", "before-read", "after-read"])
async def test_nested_child_archive_limit_is_local_and_fails_closed(
    tmp_path, monkeypatch, first_child_capacity,
):
    low_first_child_archive = first_child_capacity is not None
    read_before_failure = first_child_capacity == 800
    first_marker = "First synthetic child attachment; limits are unchanged."
    second_marker = "Second child observed the synthetic transit attachment."
    device = TRANSIT[0]
    monkeypatch.setattr(runtime_fixture, "LabEnvironment", lambda **_: _environment({
        SEED: SEED_RAW, device: "Synthetic authorized transit interface is up.\n",
    }))

    class ResearchApp(VerificationCaseApplication):
        def __init__(self, **kwargs):
            super().__init__(verification_research=True, **kwargs)

    monkeypatch.setattr(runtime_fixture, "VerificationCaseApplication", ResearchApp)

    # Adjust only the first child's private byte availability. The production
    # archive append, framing, raw storage, rejection, and both model callbacks
    # still run. The parent and sibling use their actual archive capacity.
    children = []
    archive_factory = runtime_fixture.OpenAIStructuredModel.grouped_interaction_archive

    def create_archive(self, role, actor):
        archive = archive_factory(self, role, actor)
        if role == "diagnosis.scoping":
            assert archive is not None and actor not in [name for name, _ in children]
            children.append((actor, archive))
            if len(children) == 1 and low_first_child_archive:
                append = archive.append
                def bounded_append(*args, **kwargs):
                    # This check is synchronous: no parent/sibling dispatch or
                    # other append can run in this interval.
                    with monkeypatch.context() as capacity:
                        capacity.setattr(model_debug, "MAX_RUN_BYTES", first_child_capacity)
                        return append(*args, **kwargs)
                monkeypatch.setattr(archive, "append", bounded_append)
        return archive

    monkeypatch.setattr(runtime_fixture.OpenAIStructuredModel, "grouped_interaction_archive", create_archive)
    wires = defaultdict(list)
    child_wire = defaultdict(list)
    failures = []

    def provider(req):
        try:
            wire = json.loads(req.content)
            if "tools" not in wire:
                return completion(content={"goal": {"symptoms": [{"symptom_id": "s1",
                    "description": "The endpoint cannot reach the service.", "object_hints": [SEED]}]},
                    "seed_hints": [SEED]})
            messages = wire["messages"]
            payload = json.loads(messages[-1]["content"])
            header = messages[0]["content"].splitlines()[0]
            if header == "# Scoping Agent":
                if _user_field(messages, payload, "mode") == "INITIAL_SCOPE":
                    wires["initial"].append(wire)
                    return tools_reply("handoff", {"handoff_readiness": "PARTIAL"})
                question = payload["scoping_request"]["question"]
                child_wire[question].append(wire)
                index = len(child_wire[question])
                first = question == "Check the first attachment."
                marker = first_marker if first else second_marker
                if index == 1:
                    assert first_marker not in json.dumps(wire)
                    assert second_marker not in json.dumps(wire)
                    assert not list(native_units(messages))
                    return tools_reply(*_observe(SEED if first else device))
                own = [row for row in working_windows(payload, COMMAND)
                       if row["device"] == (SEED if first else device)]
                assert len(own) == 1
                return tools_reply("report", {
                    "answer_status": "PARTIAL", "limitations": [marker],
                    "network_context": [{"statement": marker, "epistemic_status": "OBSERVED",
                                         "source_refs": [own[0]["evidence_ref"]]}],
                })
            role = "hva" if header.startswith("# Hypothesis Verification Agent") else "gda"
            wires[role].append(wire)
            index = len(wires[role])
            if role == "hva":
                if index <= 2:
                    return tools_reply("request_discovery", {
                        "question": f"Check the {'first' if index == 1 else 'second'} attachment.",
                        "purpose": "Identify the local attachment without inferring packet delivery.",
                        "focus_devices": [SEED if index == 1 else device],
                    })
                return tools_reply("report", {"status": "UNDETERMINED",
                    "rationale": "The observed attachment cannot establish the full mechanism."})
            if index == 1:
                return tools_reply("hypothesize", {"hypotheses": [{
                    "mechanism": "The transit attachment may block the service.",
                    "rationale": "Check the local attachments.", "fault_targets": [device],
                }]})
            if index == 2:
                [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
                return tools_reply("verify", {"question": "Does the local attachment block the service?",
                    "rationale": "Independently check the local attachment.", "coverage": "full_mechanism",
                    "purpose": "confirm", "target_hypotheses": [hypothesis["version_ref"]],
                    "focus_devices": [device]})
            return tools_reply("respond", ABSTAIN)
        except Exception as exc:
            failures.append(exc)
            raise

    result, store = await run_case(
        tmp_path, monkeypatch, provider, devices=(SEED, device), operations={READ_CLI},
        scoping_limits=ScopingLimits(max_reads=2, max_calls=4, case_reserve=()),
        quotas={BudgetResource.LLM_CALL: 36, BudgetResource.EVIDENCE_ACCESS: 30,
                BudgetResource.ARCHIVE_SCAN_BYTES: 8 * 1024 * 1024}, first_action_batch=True,
    )
    if failures:
        raise failures[0]
    assert result.diagnostic_decision == "abstain"
    assert len(children) == 2
    assert [len(rows) for rows in child_wire.values()] == [1 if low_first_child_archive else 2, 2]
    assert len(wires["hva"]) == 3 and len(wires["gda"]) == 3
    with store.transaction(write=False) as tx:
        rows = tx.diagnosis_events(result.case_id)
        first, second = [row for row in tx.scoping_results(result.case_id) if row.parent_assignment_ref]
        (_, ledger) = tx.budget(result.case_id, "VERIFICATION")
        assert first.request_ref != second.request_ref and first.delegation_id != second.delegation_id
        assert first.parent_assignment_ref == second.parent_assignment_ref
        [first_actor, second_actor] = [
            AgentEndpoint(role="diagnosis.scoping", execution_ref=actor) for actor, _ in children
        ]
        first_request = tx.communication(result.case_id, first.request_ref, receiver=first_actor)
        second_request = tx.communication(result.case_id, second.request_ref, receiver=second_actor)
        assert first_request and second_request and first_request.sender == second_request.sender
        assert tx.communication(result.case_id, first.request_ref, receiver=second_actor) is None
        assert tx.communication(result.case_id, second.request_ref, receiver=first_actor) is None
        second_report = tx.communication(result.case_id, second.communication_ref, receiver=second_request.sender)
        assert second_report and second_report.sender == second_actor
        assert second_report.correlation_ref == second.request_ref
        [second_checkpoint] = [row for row in rows if row["kind"] == "scoping_result"
                               and row["payload"].get("communication_ref") == second.communication_ref]
        assert second.request_ref in second_checkpoint["communication_sources"]["communications"]
        assert second_marker in second_report.model_dump_json()
        assert tx.communication(result.case_id, second.communication_ref, receiver=first_actor) is None
        assert {row["payload"]["communication_ref"] for row in rows
                if row["kind"] == "scoping_report_delivered"} == (
                    {second.communication_ref} if low_first_child_archive
                    else {first.communication_ref, second.communication_ref})
        if low_first_child_archive:
            assert first.stop_reason == "SCOPING_INTERACTION_RECORD_FAILED"
            assert first.communication_ref is None and first.local_payload is None
            assert bool(first.evidence_refs) is read_before_failure
            assert bool(first.observation_refs) is read_before_failure
            assert first.physical_reads == int(read_before_failure)
            for observation_ref in first.observation_refs:
                deliveries = [row for row in events(result, "evidence_window_delivered")
                              if row["observation_id"] == observation_ref]
                assert deliveries and all(row["actor"] != first_actor.execution_ref for row in deliveries)
                assert any(row["actor"] == first.parent_assignment_ref for row in deliveries)
        else:
            first_report = tx.communication(result.case_id, first.communication_ref, receiver=first_request.sender)
            assert first_report and first_report.sender == first_actor
            assert first_report.correlation_ref == first.request_ref
            assert first_marker in first_report.model_dump_json()
            assert first.physical_reads == 1

    actual_feedback = [tool for _, batch in native_units(wires["hva"][1]["messages"]) for tool in batch]
    second_feedback = [tool for _, batch in native_units(wires["hva"][2]["messages"])
                       for tool in batch if tool.get("communication_ref") == second.communication_ref]
    [next_report] = [item["discovery_report"] for item in second_feedback if "discovery_report" in item]
    assert next_report["message_id"] == second.communication_ref
    assert next_report["correlation_ref"] == second.request_ref
    if low_first_child_archive:
        [feedback] = [row for row in actual_feedback if row.get("request_ref") == first.request_ref]
        assert feedback["scoping_stop_reason"] == "SCOPING_INTERACTION_RECORD_FAILED"
        assert feedback.get("communication_ref") is None and "discovery_report" not in feedback
        failed_kind = "tool_outcome" if read_before_failure else "assistant_received"
        [archive_denial] = [row for row in events(result, f"scoping_interaction_{failed_kind}")
                           if row["delegation_id"] == first.delegation_id]
        assert archive_denial["record"]["status"] == "RUN_LIMIT"
        if read_before_failure:
            [prior] = [row for row in events(result, "scoping_interaction_assistant_received")
                       if row["delegation_id"] == first.delegation_id]
            frame = model_debug.read_grouped_interaction_frame(
                tmp_path / "p01.db.model_debug", result.case_id, first_actor.execution_ref,
                role="diagnosis.scoping", record_ref=prior["record"],
            )
            assert prior["record"]["record_bytes"] <= first_child_capacity
            assert frame["payload"]["tool_calls"][0]["function"]["name"] == "observe"
            with pytest.raises(ValueError):
                model_debug.read_grouped_interaction_frame(
                    tmp_path / "p01.db.model_debug", result.case_id, second_actor.execution_ref,
                    role="diagnosis.scoping", record_ref=prior["record"],
                )
    assert second.physical_reads == 1 and second.evidence_refs
    assert ledger.used[BudgetResource.NETWORK_READ] == (2 if read_before_failure or not low_first_child_archive else 1)
    assert all(first_marker not in json.dumps(wire) and second_marker not in json.dumps(wire)
               for wire in wires["gda"])
    assert len(events(result, "verification_report_delivered")) == 1
    (tmp_path / "nested-archive-wires.json").write_text(json.dumps(dict(wires) | dict(child_wire), indent=2))
