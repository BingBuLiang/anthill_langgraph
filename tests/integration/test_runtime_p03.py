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
    "accepted", "issued", "physical", "observation", "claim",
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
    receipt = None
    claim = None
    limits = {"last_call": 8, "report_only": 5}

    def provider(request):
        nonlocal gda, hva, material, receipt, claim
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
                assert payload["available_tools"] == ["report"]
                return tools_reply("report", {"status": None, "rationale": "No investigation call remains."})
            if hva == 1:
                return tools_reply("read_network", {
                    "device": "CE", "operation": "READ_DEVICE_CONFIG",
                    "args": {"section": "bgp"}, "purpose": "Review the BGP import policy",
                })
            if hva == 2:
                [record] = [row for row in payload["context"]["evidence_catalog"]
                            if row["content_kind"] == "RAW_CAPTURE"]
                material = record["evidence_id"]
                return tools_reply("inspect_evidence", {"request": {"operation": "inspect", "ref": material}})
            if hva == 3:
                assert "deny 5" in payload["evidence_working_set"][0]["text"]
                receipt = "receipt:" + payload["evidence_working_set"][0]["receipt_id"]
                if window == "last_call":
                    assert {tool["function"]["name"] for tool in wire["tools"]} == {"report"}
                    assert payload["closing_reason"] == "BUDGET_EXCEEDED"
                    return tools_reply("report", {
                        "status": "PROVISIONAL", "basis_refs": [receipt],
                        "rationale": "The import policy has a deny entry.",
                        "unresolved": ["Its effect on traffic remains open."], "incomplete": True,
                    })
                return tools_reply("submit_claims", {"claims": [{
                    "ref": "local:result",
                    "statement": "The relevant import policy has a deny entry.",
                    "status": "PROVISIONAL", "basis_refs": [receipt],
                    "rationale": "The policy entry is present; traffic contribution remains open.",
                }]})
            if window == "claim":
                return httpx.Response(401, json={"error": {"message": "injected report generation failure"}})
            [node] = [row for row in payload["context"]["cognition_graph"]["nodes"]
                      if row["kind"] == "claim"]
            claim = node["ref"]
            return tools_reply("report", {
                "status": "PROVISIONAL", "basis_refs": [claim],
                "rationale": "The policy entry is present; traffic contribution remains open.",
            })

        gda += 1
        if gda == 1:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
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
                assert payload["feedback"]["status"] == "PROVISIONAL"
                return tools_reply("invalid_tool", {})
            return httpx.Response(401, json={"error": {"message": "injected after report delivery"}})
        return tools_reply("abstain", {"reason": "The underlying contribution requires more evidence."})

    result, store = await run_case(
        tmp_path, monkeypatch, provider,
        quotas={BudgetResource.LLM_CALL: limits.get(window, 16)},
        verification_protection={BudgetResource.LLM_CALL: 1} if window == "report_only" else None,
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
        assert events(result, "cognition_committed") and "report" not in task
        assert task["resource_usage"]["NETWORK_READ"] == 1
        assert task["resource_usage"]["LLM_CALL"] == 4
    else:
        assert task["state"] == "REPORTED", recovered["hypothesis_state"]
        if window == "report_only":
            assert task["report"]["execution_outcome"] == "PARTIAL"
            assert task["report"].get("conclusion") is None
            assert task.get("started") and hva == 1
            assert task["resource_usage"] == {"LLM_CALL": 1}
            assert "accepted_assessments" not in task["report"]
        else:
            if window == "claim":
                assert task["report"]["stop_reason"] == "MODEL_AUTHENTICATION_FAILED"
                assert not task["report"]["report_ref"]
                assert events(result, "cognition_committed")
            else:
                assert task["report"]["conclusion"] == "PROVISIONAL"
                assert task["report"]["material"][0]["ref"] == receipt
                assert task["report"]["basis_refs"] == [claim or receipt]
            if window in {"report", "claim"}:
                assert not task.get("delivery_invocations")
            elif window == "delivered":
                assert task["delivery_invocations"] and not task.get("parent_resumed")
            else:
                assert task["delivery_invocations"] and task["parent_resumed"]
            assert len(events(result, "verification_started")) == 1
            assert len(events(result, "verification_report")) == 1
        assert recovered["budgets"]["VERIFICATION"]["used"]["LLM_CALL"] <= limits.get(window, 16)
