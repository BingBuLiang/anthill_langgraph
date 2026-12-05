"""Assignment granularity regressions through native SDK, Host, and SQLite."""

import json
from asyncio import CancelledError
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource, CaseStatus

CLI = {"device": "CE", "command": "show interface brief", "purpose": "Inspect local interfaces"}
HYPOTHESIS = {
    "ref": "local:h",
    "mechanism": "Interface state may explain the symptom",
    "rationale": "Check the local path first",
}


def verification_report(payload, window, judgment, rationale, gap=None):
    return tools_reply("submit_verification_update", {
        "conditions": [{"ref": "local:gap", "statement": gap, "role": "DISCRIMINATING"}]
        if gap else [],
        "assessments": [{
            "ref": "local:checked", "subject": "current_goal",
            "judgment": judgment, "rationale": rationale,
            "basis_refs": [{"source": window["observation_id"], "quote": window["text"]}],
        }],
    }, ("report", {"assessment_refs": ["local:checked"]}))


async def test_comparison_device_can_supply_hva_evidence_but_cannot_be_attributed(
    tmp_path, monkeypatch
):
    gda = hva = 0

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(
                content={**SCOPING, "scope_prior": {"observation_targets": ["CE", "ISP"]}}
            )
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            if hva == 1:
                return tools_reply("read_cli", {"request": {**CLI, "device": "ISP"}})
            if hva == 2:
                [source] = payload["context"]["observation_summary"]
                return tools_reply(
                    "inspect_evidence",
                    {
                        "request": {
                            "operation": "read",
                            "observation_ids": [source["observation_id"]],
                            "stream": "stdout",
                            "byte_range": [0, 24],
                        }
                    },
                )
            [window] = payload["evidence_working_set"]
            return verification_report(
                payload, window, "PROVISIONAL", "The comparison interface is visible.",
                "The local mechanism remains untested.",
            )
        gda += 1
        if gda == 1:
            return tools_reply(
                "submit_reasoning_update", {"hypotheses": [HYPOTHESIS | {"fault_targets": ["CE"]}]}
            )
        [ref] = payload["committed_hypothesis_refs"]
        if gda == 2:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Is the comparison interface present?",
                        "related_hypotheses": [ref],
                    },
                    "targets": [{"device": "ISP", "interface": "eth1"}],
                    "cli_reads": [{"device": "ISP", "command": CLI["command"]}],
                },
            )
        if gda == 3:
            assert payload["feedback"]["agent_assessment"]["status"] == "PROVISIONAL"
            assert (
                "The local mechanism remains untested."
                in payload["feedback"]["unresolved_conditions"]
            )
            return tools_reply(
                "submit_reasoning_update",
                {
                    "hypotheses": [
                        HYPOTHESIS
                        | {
                            "ref": ref,
                            "fault_targets": ["ISP"],
                        }
                    ]
                },
            )
        assert payload["admission_feedback"]["code"] == "EXCLUDED_FAULT_TARGET"
        return tools_reply(
            "abstain", {"reason": "The comparison alone does not establish an eligible cause."}
        )

    result, store = await run_case(
        tmp_path,
        monkeypatch,
        provider,
        devices=("CE", "ISP"),
        operations={"READ_CLI"},
        excluded_fault_targets=("ISP",),
    )
    assert result.status is CaseStatus.ABSTAINED, result.rendered_answer
    assert (gda, hva) == (4, 3)
    with store.transaction(write=False) as tx:
        [read] = tx.observations(result.case_id)
    assert read.device == "ISP"
    assert result.context_pack.epistemic_state.hypotheses[0].fault_targets == ("CE",)


@pytest.mark.parametrize(
    "mode", ["archive", "other_device", "retry", "corrupt_archive", "cancel", "scope_changed"]
)
async def test_exact_goal_consumes_authorized_cli_capture(tmp_path, monkeypatch, mode):
    gda = hva = 0
    origin = None
    sdk_windows = []

    def provider(request):
        nonlocal gda, hva, origin
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(
                content=(
                    {**SCOPING, "scope_prior": {"observation_targets": ["CE", "ISP"]}}
                    if mode == "other_device"
                    else SCOPING
                )
            )
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            if hva == 1:
                assert ("read_cli" in {tool["function"]["name"] for tool in wire["tools"]}) == (
                    mode == "other_device"
                )
                return tools_reply(
                    "inspect_evidence",
                    {
                        "request": {
                            "operation": "read",
                            "observation_ids": [origin["observation_id"]],
                            "stream": "stdout",
                            "byte_range": [0, 24],
                        }
                    },
                )
            access = next(
                value["evidence_access_feedback"] for message in messages if message["role"] == "tool"
                if "evidence_access_feedback" in (value := json.loads(message["content"]))
            )
            if mode != "other_device":
                if mode == "corrupt_archive" and sdk_windows:
                    assert access["status"] == "REJECTED" and not access.get("windows")
                    assert "DIGEST" in access["code"]
                    return tools_reply(
                        "report", {"summary": "The archive changed before the retry."}
                    )
                assert access["status"] == "OK", access
                [window] = payload["evidence_working_set"]
                sdk_windows.append(window)
                if mode == "cancel":
                    raise CancelledError
                if mode == "scope_changed":
                    with SQLiteDomainStore(tmp_path / "p01.db").transaction() as tx:
                        scope = tx.scope("case:p01")
                        tx.replace_scope(
                            scope.model_copy(update={"revision": scope.revision + 1}),
                            expected_revision=scope.revision,
                        )
                    return httpx.Response(503, json={"error": {"message": "fixture retry"}})
                if mode == "retry" and len(sdk_windows) == 1:
                    return httpx.Response(503, json={"error": {"message": "fixture retry"}})
                if mode == "corrupt_archive":
                    [blob] = (tmp_path / "p01.db.raw_outputs").glob(
                        f"*/sha256/*/{window['blob_digest']}"
                    )
                    body = blob.read_bytes()
                    blob.write_bytes(bytes([body[0] ^ 1]) + body[1:])
                    return httpx.Response(503, json={"error": {"message": "fixture retry"}})
                return verification_report(
                    payload, window, "SUPPORTED", "The local archive shows the interface.",
                )
            assert access["status"] == "REJECTED" and not access.get("windows")
            return tools_reply("report", {"summary": "The target has no authorized observation."})

        gda += 1
        if gda == 1:
            return tools_reply("read_cli", {"request": CLI})
        if gda == 2:
            [origin] = payload["context_pack"]["evidence_summary"]
            return tools_reply(
                "inspect_evidence",
                {
                    "request": {
                        "operation": "read",
                        "observation_ids": [origin["observation_id"]],
                        "stream": "stdout",
                        "byte_range": [0, 24],
                    }
                },
            )
        if gda == 3:
            return tools_reply("submit_reasoning_update", {"hypotheses": [HYPOTHESIS]})
        if gda == 4:
            [ref] = payload["committed_hypothesis_refs"]
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": (
                            "Does the local interface exist in the captured interface state?"
                        ),
                        "related_hypotheses": [ref],
                    },
                    "targets": [
                        {"device": "ISP" if mode == "other_device" else "CE", "interface": "eth1"}
                    ],
                    "cli_reads": [{"device": "ISP", "command": CLI["command"]}]
                    if mode == "other_device"
                    else [],
                },
            )
        return tools_reply("abstain", {"reason": "No complete causal conclusion."})

    if mode == "cancel":
        with pytest.raises(CancelledError):
            await run_case(tmp_path, monkeypatch, provider, devices=("CE", "ISP"))
        store = SQLiteDomainStore(tmp_path / "p01.db", read_only=True)
        with store.transaction(write=False) as tx:
            persisted = tx.diagnosis_events("case:p01")
            assert len(tx.observations("case:p01")) == 1
            _, budget = tx.budget("case:p01", "VERIFICATION")
        assert not budget.reservations
        assert budget.used[BudgetResource.LLM_CALL] == gda + hva + 1
        assert len(sdk_windows) == 1
        assert not [
            row
            for row in persisted
            if row["kind"] == "evidence_window_delivered"
            and row["payload"]["actor"].startswith("assignment:")
        ]
        [dispatch] = [
            row["payload"]
            for row in persisted
            if row["kind"] == "evidence_working_set_dispatched"
            and row["payload"]["actor"].startswith("assignment:")
        ]
        assert dispatch["charged_bytes"] == 24
        assert any(row["kind"] == "verification_interrupted" for row in persisted)
        return
    result, store = await run_case(tmp_path, monkeypatch, provider, devices=("CE", "ISP"))
    if mode == "scope_changed":
        assert hva == 2 and len(sdk_windows) == 1
        assert not [
            row
            for row in events(result, "evidence_window_delivered")
            if row["actor"].startswith("assignment:")
        ]
        assert any(
            row["code"] == "DIAGNOSIS_READ_SCOPE_CHANGED"
            for row in events(result, "verification_model_failure")
        )
        with store.transaction(write=False) as tx:
            assert len(tx.observations(result.case_id)) == 1
            _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert not budget.reservations
        return
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-8:]
    if mode == "corrupt_archive":
        assert len(sdk_windows) == 1 and hva == 3
        assert not [
            row
            for row in events(result, "evidence_window_delivered")
            if row["actor"].startswith("assignment:")
        ]
        [report] = events(result, "verification_report")
        assert not report["accepted_assessments"]
    elif mode != "other_device":
        assert hva == (3 if mode == "retry" else 2)
        window = sdk_windows[-1]
        assert all(item == window for item in sdk_windows)
        assert (window["start_byte"], window["end_byte"]) == (0, 24)
        assert sha256(window["text"].encode()).hexdigest() == window["slice_digest"]
        reports = events(result, "verification_report")
        assert reports[-1]["accepted_assessments"]
        deliveries = [
            row
            for row in events(result, "evidence_window_delivered")
            if row["actor"].startswith("assignment:")
        ]
        [delivery] = deliveries
        assert delivery["receipt_id"] == window["receipt_id"]
        assert delivery["invocation"] != "diagnosis:2"
        gda_deliveries = [
            row for row in events(result, "evidence_window_delivered")
            if row["actor"].startswith("diagnosis.general:")
        ]
        assert gda_deliveries
        assert all(row["observation_id"] == delivery["observation_id"] for row in gda_deliveries)
        assert delivery["receipt_id"] not in {row["receipt_id"] for row in gda_deliveries}
        assert gda_deliveries[0]["new_coverage_bytes"] == 24
        if len(gda_deliveries) > 1:
            with store.transaction(write=False) as tx:
                [source] = tx.observations(result.case_id)
            assert sum(row["new_coverage_bytes"] for row in gda_deliveries) == (
                source.raw_output_refs[0].captured_bytes
            )
        with store.transaction(write=False) as tx:
            assert len(tx.observations(result.case_id)) == 1
            _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.LLM_CALL] == gda + hva + 1
    else:
        assert hva == 2 and not sdk_windows
        assert not events(result, "verification_read_admitted")
        assert not [
            row
            for row in events(result, "evidence_window_delivered")
            if row["actor"].startswith("assignment:")
        ]


@pytest.mark.parametrize("mode", ["read", "outside_command", "blocked"])
async def test_exact_cli_capability_and_no_path_disposition(tmp_path, monkeypatch, mode):
    gda = hva = 0
    proof = {}
    forbidden = {**CLI, "command": "show ip route"}

    def provider(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        names = {tool["function"]["name"] for tool in wire["tools"]}
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            assert mode != "blocked"
            hva += 1
            if hva == 1:
                assert "read_cli" in names and "read_network" not in names
                assert payload["executable_read_targets"]["READ_CLI"] == [
                    {
                        "device": "CE",
                        "scope": {},
                        "args": {"command": "show interface brief"},
                        "binding": "EXACT_CLI_CAPTURE",
                    }
                ]
                if mode == "outside_command":
                    return tools_reply("read_cli", {"request": forbidden})
                [goal_node] = [
                    row
                    for row in payload["context"]["reasoning_graph"]["nodes"]
                    if row["kind"] == "goal_assessment"
                ]
                proof["goal_ref"] = goal_node["id"]
                return tools_reply(
                    "inspect_evidence",
                    {
                        "request": {
                            "operation": "get_reasoning_graph",
                            "refs": [proof["goal_ref"]],
                        }
                    },
                )
            if mode == "outside_command":
                return tools_reply("report", {"summary": "Requested command is outside the grant."})
            if hva == 2:
                graph = next(
                    value["evidence_access_feedback"]["reasoning_graph"]
                    for message in messages if message["role"] == "tool"
                    if "evidence_access_feedback" in (value := json.loads(message["content"]))
                )
                assert any(row["id"] == proof["goal_ref"] for row in graph["nodes"])
                return tools_reply("read_cli", {"request": CLI})
            if hva == 3:
                [row] = payload["context"]["observation_summary"]
                return tools_reply(
                    "inspect_evidence",
                    {
                        "request": {
                            "operation": "read",
                            "observation_ids": [row["observation_id"]],
                            "stream": "stdout",
                            "byte_range": [0, 24],
                        }
                    },
                )
            [window] = payload["evidence_working_set"]
            proof.update(window)
            return verification_report(
                payload, window, "REFUTED", "The captured state rules out the stated condition.",
            )

        gda += 1
        if gda == 1:
            assert "read_cli" in names
            return tools_reply("submit_reasoning_update", {"hypotheses": [HYPOTHESIS]})
        if gda == 2:
            assert "read_cli" not in names and "verify_open" in names
            availability = payload["decision_input"]["action_availability"]
            assert (
                availability["network_read_unavailable_reason"] == "GDA_READS_AWAIT_FIRST_HANDOFF"
            )
            assert availability["read_gate_guidance"]["hypothesis_refs"]
            [ref] = payload["committed_hypothesis_refs"]
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Does the interface state satisfy the local condition?",
                        "related_hypotheses": [ref],
                    },
                    "targets": [{"device": "CE", "interface": "eth1"}],
                    "cli_reads": []
                    if mode == "blocked"
                    else [
                        {"device": CLI["device"], "command": CLI["command"]},
                    ],
                },
            )
        feedback = payload["feedback"]
        if mode == "blocked":
            assert feedback["stop_reason"] == "NO_AUTHORIZED_VERIFICATION_PATH"
            assert "read_cli" not in names
        else:
            assert "read_cli" in names
        return tools_reply("abstain", {"reason": "Formal RCA requirements remain open."})

    result, store = await run_case(tmp_path, monkeypatch, provider, operations={"READ_CLI"})
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-10:]
    assert gda == 3
    assert len(events(result, "verification_requested")) == 1
    assert len(events(result, "verification_assignment")) == int(mode != "blocked")
    with store.transaction(write=False) as tx:
        observations = tx.observations(result.case_id)
        _, budget = tx.budget(result.case_id, "VERIFICATION")
    assert not budget.reservations
    if mode == "read":
        [observation] = observations
        assert observation.request.args == {"command": CLI["command"]}
        assert not observation.request.scope.model_dump(exclude_none=True)
        [report] = events(result, "verification_report")
        assert report["agent_assessment"]["status"] == "REFUTED"
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert proof["start_byte"] == 0 and proof["end_byte"] == 24 and proof["slice_digest"]
    else:
        assert not observations
        if mode == "blocked":
            assert hva == 0
        else:
            assert len(events(result, "verification_read_rejected")) == 1


@pytest.mark.parametrize("ref_kind", ["canonical", "internal", "unknown"])
async def test_terminal_abstain_requires_current_question_ref(tmp_path, monkeypatch, ref_kind):
    questions = []

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if not payload["final_turn"]:
            return tools_reply(
                "submit_reasoning_update",
                {
                    "hypotheses": [HYPOTHESIS],
                    "questions": [
                        {
                            "ref": "local:q",
                            "question": "Is the interface up?",
                            "hypothesis_refs": ["local:h"],
                        }
                    ],
                },
            )
        [question] = payload["context_pack"]["epistemic_state"]["critical_unknowns"]
        assert "question_id" not in question
        questions.append(question)
        internal = f"question:{uuid5(NAMESPACE_URL, 'case:p01/' + question['ref']).hex}"
        questions.append(internal)
        assert internal != question["ref"]
        ref = {"canonical": question["ref"], "internal": internal, "unknown": "question:unknown"}[
            ref_kind
        ]
        return tools_reply(
            "abstain", {"reason": "The question remains open.", "blocking_unknown_refs": [ref]}
        )

    result, _ = await run_case(tmp_path, monkeypatch, provider, quotas={BudgetResource.LLM_CALL: 3})
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-5:]
    question, internal = questions
    [committed] = result.context_pack.epistemic_state.critical_unknowns
    assert (committed.ref, committed.question_id) == (question["ref"], internal)
    [stop] = events(result, "diagnosis_stopped")
    if ref_kind == "canonical":
        assert stop["terminal_action"] == "ABSTAIN"
    else:
        assert stop["terminal_action"] is None
        assert stop["stop_code"] == "LLM_CALL_BUDGET_EXHAUSTED"
        assert stop["interaction_error"] == "UNKNOWN_BLOCKING_PRECONDITION"
        correction = events(result, "diagnosis_correction")[-1]
        assert not correction["retryable"]
        assert question["ref"] in json.dumps(correction)
