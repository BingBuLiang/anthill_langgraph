"""Assignment lifecycle tests using SQLite, the Case application and the real SDK."""

import json

import httpx
import pytest
from test_runtime_p01 import PREFIX, SCOPING, completion, events, run_case, tools_reply

from anthill.case.diagnosis_trace import DiagnosisTrace, recover_diagnosis_trace
from anthill.case.orchestration.verification_runner import VerificationRunner
from anthill.contracts.enums import BudgetResource, CaseStatus

pytestmark = pytest.mark.usefixtures("named_reasoning_refs")

@pytest.mark.parametrize("window", [
    "accepted", "issued", "physical", "observation", "assessment",
    "report", "delivered", "settlement", "replay", "last_call", "report_only",
])
async def test_verification_interruption_windows(tmp_path, monkeypatch, window):
    original_append = DiagnosisTrace.append
    trigger = {
        "accepted": "verification_assignment",
        "issued": "verification_started",
        "physical": "verification_read",
        "observation": "evidence_access",
        "report": "verification_report_available",
        "settlement": "verification_report",
    }.get(window)
    faulted = False

    def append(self, kind, payload, **kwargs):
        nonlocal faulted
        if not faulted and kind == trigger:
            faulted = True
            if window == "settlement":
                commit = kwargs["commit"]

                def fail_after_budget_write(tx):
                    commit(tx)
                    raise OSError("injected after settlement write")

                kwargs["commit"] = fail_after_budget_write
            else:
                raise OSError(f"injected before {kind}")
        return original_append(self, kind, payload, **kwargs)

    monkeypatch.setattr(DiagnosisTrace, "append", append)
    if window == "replay":
        execute = VerificationRunner.execute_verification

        async def twice(self, action):
            first = await execute(self, action)
            assert await execute(self, action) == first
            return first

        monkeypatch.setattr(VerificationRunner, "execute_verification", twice)

    gda = hva = 0
    material = None
    limits = {"last_call": 8, "report_only": 5}

    def provider(request):
        nonlocal gda, hva, material
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        if wire["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            hva += 1
            if window == "last_call" and payload.get("closing_reason"):
                (tmp_path / "closing-wire.json").write_text(json.dumps({
                    "request": wire, "request_bytes": len(request.content),
                }, indent=2))
            if window == "report_only":
                assert payload["available_tools"] == ["report", "submit_verification_update"]
                return tools_reply("report", {"summary": "No investigation call remains."})
            if hva == 1:
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG",
                    "args": {"section": "bgp"}, "purpose": "Review the BGP import policy",
                })
            if hva == 2:
                [record] = [row for row in payload["context"]["evidence_summary"]
                            if row["fact"].get("kind") == "raw_cli"]
                material = record["evidence_id"]
                return tools_reply("inspect_evidence", {"request": {"operation": "inspect", "ref": material}})
            if hva == 3:
                assert "deny 5" in payload["evidence_working_set"][0]["text"]
                evaluation = {
                    "ref": "local:result",
                    "subject": "current_goal",
                    "judgment": "PROVISIONAL",
                    "basis_refs": [{"source": material, "quote": "deny 5"}],
                    "rationale": "The import policy has a deny entry. Traffic contribution remains open.",
                }
                if window == "last_call":
                    assert {tool["function"]["name"] for tool in wire["tools"]} == {
                        "report", "submit_verification_update",
                    }
                    assert payload["closing_reason"] == "BUDGET_EXCEEDED"
                    return tools_reply("submit_verification_update", {"assessments": [evaluation]},
                                       ("report", {"assessment_refs": ["local:result"]}))
                return tools_reply("submit_verification_update", {"assessments": [evaluation]})
            if window == "assessment":
                return httpx.Response(401, json={"error": {"message": "injected report generation failure"}})
            return tools_reply("report", {
                "summary": "The local proposition has been evaluated.",
                "assessment_refs": [row["assessment_id"] for row in payload["progress"]["admitted_assessments"]],
            })

        gda += 1
        if gda == 1:
            return tools_reply("submit_reasoning_update", {"hypotheses": [{
                "ref": "local:H", "mechanism": "Import policy affects prefix propagation",
                "rationale": "The local route is missing", "fault_targets": ["CE"],
            }]})
        if gda == 2:
            return tools_reply(
                "verify_open",
                {
                    "goal": {
                        "mode": "premise",
                        "question": "Does the import policy deny the prefix?",
                        "related_hypotheses": ["H"],
                    },
                    "targets": [
                        {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "prefix": PREFIX}
                    ],
                },
            )
        if window == "delivered":
            if gda == 3:
                assert payload["feedback"]["accepted_assessments"]
                return tools_reply("invalid_tool", {})
            return httpx.Response(401, json={"error": {"message": "injected after report delivery"}})
        return tools_reply("abstain", {"reason": "The underlying contribution requires more evidence."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        quotas={BudgetResource.LLM_CALL: limits.get(window, 16)},
    )
    recovered = recover_diagnosis_trace(store, result.case_id)
    [task] = recovered["verification_tasks"]
    if trigger:
        assert faulted and result.status == CaseStatus.FAILED
    if window == "accepted":
        assert task["state"] == "ACCEPTED"
        assert "assignment_ref" not in task
        assert not recovered["budgets"]["VERIFICATION"]["pending_leases"]
    elif window == "issued":
        assert task["state"] == "INTERRUPTED"
        assert task["budget_settlement"] == "SETTLED" and task["resource_usage"] == {}
        assert not task.get("started")
    elif window == "physical":
        [read] = task["uncommitted_reads"]
        assert read["state"] == "RETURNED_UNCOMMITTED" and read["physical_reads"] == 1
        assert not recovered["observations"]
        assert task["resource_usage"]["NETWORK_READ"] == 1
    elif window == "observation":
        assert len(recovered["observations"]) == 1
        assert not task.get("uncommitted_reads")
        assert not events(result, "evidence_window_delivered")
    elif window == "settlement":
        assert task["state"] == "INTERRUPTED"
        assert task["assessment_refs"] and "report" not in task
        assert task["resource_usage"]["NETWORK_READ"] == 1
        assert task["resource_usage"]["LLM_CALL"] == 4
    else:
        assert task["state"] == "REPORTED", recovered["hypothesis_state"]
        if window == "report_only":
            assert task["report"]["stop_reason"] == "BUDGET_EXCEEDED"
            assert task.get("started") and hva == 1
            assert task["resource_usage"] == {"LLM_CALL": 1}
            assert task["report"]["accepted_assessments"] == []
        else:
            [assessment] = task["report"]["accepted_assessments"]
            assert assessment["proposal"]["assessment"] == "PROVISIONAL"
            if window == "assessment":
                assert task["report"]["stop_reason"] == "MODEL_AUTHENTICATION_FAILED"
            if window == "report":
                assert not task.get("delivery_invocations")
            elif window == "delivered":
                assert task["delivery_invocations"] and not task.get("parent_resumed")
            else:
                assert task["delivery_invocations"] and task["parent_resumed"]
            assert len(events(result, "verification_started")) == 1
            assert len(events(result, "verification_report")) == 1
        assert recovered["budgets"]["VERIFICATION"]["used"]["LLM_CALL"] <= limits.get(window, 16)
