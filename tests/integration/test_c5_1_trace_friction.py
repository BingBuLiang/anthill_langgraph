"""Q1 interaction regressions through the production Host, SDK and SQLite."""

import json

import pytest
import test_runtime_p01 as fixture
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.network import READ_CLI
from anthill.ctbench.client import CTBenchClient, HTTPReply
from anthill.ctbench.session import CTBenchEnvironment

CANDIDATE = {
    "mechanism": "A local configuration rule may block the affected traffic.",
    "rationale": "Selective loss is consistent with a rule matching only that traffic.",
}


def propose(**fields):
    return tools_reply("propose_hypotheses", {"hypotheses": [CANDIDATE | fields]})


def capture_assertions(provider, errors):
    def checked(request):
        try:
            return provider(json.loads(request.content))
        except Exception as exc:
            errors.append(exc)
            raise

    return checked


async def test_q1_combination_fault_target_and_minimal_proposal(tmp_path, monkeypatch):
    errors = []
    stage = 0

    def provider(wire):
        nonlocal stage
        if "tools" not in wire:
            return completion(content=SCOPING)
        stage += 1
        payload = json.loads(wire["messages"][-1]["content"])
        tools = {row["function"]["name"]: row["function"] for row in wire["tools"]}
        if stage == 1:
            proposal = tools["propose_hypotheses"]
            fields = proposal["parameters"]["$defs"]["ProposeHypothesis"]["properties"]
            assert "local:<name>" in fields["ref"]["description"]
            assert "formal hyp:" in fields["ref"]["description"]
            assert "device IDs only" in fields["fault_targets"]["description"]
            assert "Minimal input:" in proposal["description"]
            assert (
                "submit_claims or verify_open in a later response" in payload["call_combinations"]
            )
            return tools_reply(
                "propose_hypotheses",
                {"hypotheses": [CANDIDATE]},
                ("submit_claims", {"claims": [{"ref": "local:c", "statement": "A local claim."}]}),
            )
        if stage == 2:
            [issue] = payload["admission_correction"]["detail"]
            assert issue["error_type"] == "SINGLE_ACTION_REQUIRED"
            assert all(
                term in issue["message"]
                for term in (
                    "propose_hypotheses",
                    "submit_claims",
                    "Host-issued hyp: IDs",
                    "later response",
                )
            )
            return propose(fault_targets=["CE eth1"])
        if stage == 3:
            issue = payload["admission_feedback"]
            assert issue["code"] == "UNKNOWN_FAULT_TARGET"
            assert issue["field_path"] == "hypotheses[0].fault_targets[0]"
            assert issue["value"] == "CE eth1"
            assert issue["allowed_fault_targets"] == ["CE"]
            assert "Omit fault_targets" in issue["next_step"]
            return propose(fault_targets=["ISP"])
        if stage == 4:
            assert payload["admission_feedback"]["code"] == "EXCLUDED_FAULT_TARGET"
            return propose()
        assert stage == 5
        [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
        assert (
            hypothesis["ref"].startswith("hyp:") and hypothesis.get("evidence_assessment") is None
        )
        assert hypothesis.get("fault_targets", []) == []
        return tools_reply("abstain", {"reason": "The candidate has yet to be verified."})

    result, store = await run_case(
        tmp_path,
        monkeypatch,
        capture_assertions(provider, errors),
        first_action_batch=True,
        devices=("CE", "ISP"),
        excluded_fault_targets=("ISP",),
    )
    assert not errors, errors
    assert result.status is CaseStatus.ABSTAINED and stage == 5
    with store.transaction(write=False) as tx:
        assert (
            sum(row["kind"] == "cognition_committed" for row in tx.diagnosis_events(result.case_id))
            == 1
        )


@pytest.mark.parametrize("outcome", ["corrected", "repeated", "paired", "call_budget"])
async def test_q1_replanning_allows_one_optional_ref_correction(tmp_path, monkeypatch, outcome):
    errors = []
    stage = 0
    bad_ref = "hyp:vrrp-dual-master-ip-conflict"

    def provider(wire):
        nonlocal stage
        if "tools" not in wire:
            return completion(content=SCOPING)
        stage += 1
        payload = json.loads(wire["messages"][-1]["content"])
        if stage == 1:
            return tools_reply(
                "read_network",
                {
                    "device": "CE",
                    "operation": "READ_DEVICE_CONFIG",
                    "args": {"section": "bgp"},
                    "purpose": "Collect local configuration.",
                },
            )
        if stage in {2, 3, 4}:
            return tools_reply("inspect_evidence", {"request": {"operation": "list_observations"}})
        if stage == 5:
            assert payload["replanning"]
            assert (
                payload["decision_input"]["investigation_progress"]["consecutive_no_progress"] == 3
            )
            return propose(ref=bad_ref)
        if stage == 6:
            issue = payload["admission_feedback"]
            assert issue["field_path"] == "hypotheses[0].ref"
            assert issue["invalid_refs"] == [bad_ref]
            assert "Omit ref" in issue["next_step"]
            if outcome != "call_budget":
                assert payload["replanning_correction"]
                assert payload["admission_correction"]["remaining_corrections"] == 1
                assert set(payload["available_tools"]) == {"propose_hypotheses", "abstain"}
                if outcome == "paired":
                    return tools_reply(
                        "propose_hypotheses",
                        {"hypotheses": [CANDIDATE]},
                        ("abstain", {"reason": "Closing the replay."}),
                    )
                return propose() if outcome == "corrected" else propose(ref=bad_ref)
        if outcome == "corrected":
            assert payload["committed_hypothesis_refs"]
            assert (
                payload["decision_input"]["investigation_progress"]["consecutive_no_progress"] == 0
            )
        else:
            assert payload["required_stop"] == "NO_PROGRESS"
            assert payload["available_tools"] == ["abstain"]
            assert not payload["admission_correction"]["retryable"]
            if outcome == "paired":
                [issue] = payload["admission_correction"]["detail"]
                assert issue["error_type"] == "SINGLE_ACTION_REQUIRED"
        return tools_reply("abstain", {"reason": "Stop the controlled replay."})

    result, store = await run_case(
        tmp_path,
        monkeypatch,
        capture_assertions(provider, errors),
        first_action_batch=True,
        quotas={BudgetResource.LLM_CALL: 7 if outcome == "call_budget" else 16},
    )
    assert not errors, errors
    assert result.status is CaseStatus.ABSTAINED
    assert stage == (6 if outcome == "call_budget" else 7)
    assert len(events(result, "diagnosis_replanning")) == 1
    with store.transaction(write=False) as tx:
        assert sum(
            row["kind"] == "cognition_committed" for row in tx.diagnosis_events(result.case_id)
        ) == (outcome == "corrected")
        assert (
            tx.budget(result.case_id, "VERIFICATION")[1].used[BudgetResource.LLM_CALL] == stage + 1
        )


async def test_parser_handoff_folds_stdout_and_offers_only_receiver_receipts(tmp_path, monkeypatch):
    command = "display ip interface brief"
    captures = {
        device: (
            "Interface IP Address/Mask Physical Protocol VPN\n"
            f"Vlanif10 192.0.2.{index}/24 up up --\n"
        )
        for index, device in enumerate(("CE", "ISP"), 1)
    }
    errors = []
    refs = {}
    scoping = general = 0

    class Replay(CTBenchClient):
        async def request(self, path, payload=None):
            if path == "/ip/health":
                return HTTPReply(200, b'{"status":"ok"}')
            if path.endswith("get_devices_list"):
                body = {
                    "status": "success",
                    "question_id": 1,
                    "devices": list(captures),
                    "device_count": 2,
                }
            else:
                assert payload["command"] == command
                device = payload["device_name"]
                body = {
                    "status": "success",
                    "device_name": device,
                    "command_executed": command,
                    "result": captures[device],
                }
            return HTTPReply(200, json.dumps(body).encode())

    monkeypatch.setattr(
        fixture,
        "LabEnvironment",
        lambda **_: CTBenchEnvironment(
            Replay(),
            1,
            {device: (command,) for device in captures},
        ),
    )

    def provider(wire):
        nonlocal scoping, general
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        pack = payload["context_pack"]
        windows = payload.get("evidence_working_set", [])
        if messages[0]["content"].startswith("# Scoping Agent"):
            scoping += 1
            if scoping in {2, 3}:
                results = [
                    json.loads(message["content"])
                    for message in messages
                    if message["role"] == "tool"
                ]
                updates = results[0]["committed_parser_updates"]
                assert updates["nodes"]["count"]
                assert set(updates["nodes"]["refs"]) & {
                    node["id"] for node in pack["topology"]["nodes"]
                }
                for window in windows:
                    refs[f"scoping_{window['device']}"] = window["source_ref"]
            if scoping <= 2:
                return tools_reply(
                    "read_cli",
                    {
                        "device": ("CE", "ISP")[scoping - 1],
                        "command": command,
                        "purpose": "Inspect local interfaces.",
                    },
                )
            if scoping == 3:
                return tools_reply("query_topology", {"mode": "LIST_DEVICES"})
            assert scoping == 4 and all(window["device"] != "CE" for window in windows)
            return tools_reply(
                "return_result",
                {
                    "summary": "Parsed local interface observations.",
                    "unresolved": ["Need to establish causal impact."],
                },
            )
        general += 1
        if general == 1:
            [window] = windows
            assert window["device"] == "ISP"
            refs.update(
                receipt=window["source_ref"], obs=window["observation_id"], end=window["end_byte"]
            )
            refs["bare"] = f"ev:{refs['obs']}:raw-cli"
            assert refs["receipt"] != refs["scoping_ISP"]
            return propose(basis_refs=[refs["bare"]])
        if general == 2:
            assert not windows
            issue = payload["admission_feedback"]
            assert issue["code"] == "EVIDENCE_QUOTE_REQUIRED"
            assert issue["usable_receipts"] == [
                {"ref": refs["receipt"], "byte_range": [0, refs["end"]]}
            ]
            [other] = [row for row in pack["observation_summary"] if row["device"] == "CE"]
            return propose(basis_refs=[f"ev:{other['observation_id']}:raw-cli"])
        if general == 3:
            assert not windows
            issue = payload["admission_feedback"]
            assert issue["code"] == "EVIDENCE_NOT_DELIVERED" and "usable_receipts" not in issue
            return propose(basis_refs=[refs["scoping_ISP"]])
        if general == 4:
            assert not windows
            assert payload["admission_feedback"]["code"] == "EVIDENCE_RECEIPT_NOT_DELIVERED"
            return propose(basis_refs=[refs["receipt"]])
        if general == 5:
            assert not windows and payload["committed_hypothesis_refs"]
            return tools_reply(
                "inspect_evidence",
                {
                    "request": {
                        "operation": "read",
                        "observation_ids": [refs["obs"]],
                        "stream": "stdout",
                        "byte_range": [0, refs["end"]],
                    }
                },
            )
        assert general == 6
        assert windows[0]["source_ref"] == refs["receipt"]
        return tools_reply("abstain", {"reason": "Interface state alone leaves a causal gap."})

    result, store = await run_case(
        tmp_path,
        monkeypatch,
        capture_assertions(provider, errors),
        devices=tuple(captures),
        scoping_limits=ScopingLimits(case_reserve=()),
        operations={READ_CLI},
        quotas={BudgetResource.LLM_CALL: 18},
    )
    assert not errors, errors
    assert result.status is CaseStatus.ABSTAINED and (scoping, general) == (4, 6)
    dispatches = events(result, "evidence_working_set_dispatched")
    gda = [row for row in dispatches if row["actor"].startswith("diagnosis.general:")]
    assert [row["raw_bytes"] for row in gda] == [refs["end"], refs["end"]]
    assert [row["reprojected_bytes"] for row in gda] == [0, refs["end"]]
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.MODEL_RAW_BYTES] == sum(
            row["charged_bytes"] for row in dispatches
        )
        assert len(tx.observations(result.case_id)) == 2
