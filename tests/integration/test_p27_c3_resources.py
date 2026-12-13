"""C3 research mode keeps a bounded, metered Case without the old HVA ceilings."""

import json

import pytest
import test_runtime_p01 as runtime
from anthill.case.application import VerificationCaseApplication
from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource
from test_r1_multihop_integration import COMMAND, _environment


@pytest.mark.parametrize("open_case", [False, True])
async def test_research_hva_exceeds_old_round_and_lease_limits(tmp_path, monkeypatch, open_case):
    hva_devices = tuple(f"NODE_{n:02}" for n in range(22))
    gda_devices = tuple(f"CORE_{n:02}" for n in range(13)) if open_case else ()
    devices = ("CE", *hva_devices, *gda_devices)
    if open_case:
        monkeypatch.setattr("anthill.case.application.CASE_MODEL_SECONDS", 1)
    monkeypatch.setattr(runtime, "LabEnvironment", lambda **_: _environment({
        device: f"Synthetic distinct configuration snapshot for {device}.\n" for device in devices
    }))

    class ResearchApplication(VerificationCaseApplication):
        def __init__(self, **kwargs):
            super().__init__(verification_research=True, max_rounds=20,
                             case_deadline_enabled=not open_case, **kwargs)

    monkeypatch.setattr(runtime, "VerificationCaseApplication", ResearchApplication)
    hva = []
    gda = []

    def wire(request):
        assert request.url.host == "fixture.invalid"
        w = json.loads(request.content)
        if "tools" not in w:
            return runtime.completion(content=runtime.SCOPING)
        payload = json.loads(w["messages"][-1]["content"])
        if w["messages"][0]["content"].startswith("# Hypothesis Verification Agent"):
            hva.append(payload)
            if len(hva) <= 22:
                assert "observe" in {item["function"]["name"] for item in w["tools"]}
                return runtime.tools_reply("observe", {"device": hva_devices[len(hva) - 1], "command": COMMAND,
                                                      "purpose": "Check this independent location."})
            return runtime.tools_reply("report", {
                "status": "UNDETERMINED", "rationale": "These records do not establish the mechanism.",
            })
        gda.append(payload)
        if len(gda) <= len(gda_devices):
            assert payload["remaining_case_seconds"] is None
            return runtime.tools_reply("observe", {
                "device": gda_devices[len(gda) - 1], "command": COMMAND,
                "purpose": "Inspect a distinct authorized context.",
            })
        if len(gda) == len(gda_devices) + 1:
            return runtime.tools_reply("hypothesize", {"hypotheses": [{
                "mechanism": "The observed service loss may involve the local attachment.",
                "rationale": "Independently assess a premise.", "fault_targets": ["CE"],
            }]})
        if len(gda) == len(gda_devices) + 2:
            [row] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return runtime.tools_reply("verify", {
                "target_hypotheses": [row["version_ref"]],
                "question": "Do the available records support the local attachment mechanism?",
                "rationale": "Separate local causes from alternatives.",
            })
        assert payload["feedback"]["status"] == "UNDETERMINED"
        return runtime.tools_reply("abstain", {"reason": "The premise remains undetermined."})

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, wire, devices=devices, operations={"READ_CLI"}, quotas={
            BudgetResource.LLM_CALL: None if open_case else 32,
            BudgetResource.NETWORK_READ: 38 if open_case else 24,
            BudgetResource.ARCHIVE_SCAN_BYTES: 8 * 1024 * 1024,
            BudgetResource.MODEL_RAW_BYTES: 128 * 1024, BudgetResource.EVIDENCE_ACCESS: 50,
        },
    )
    assert result.status is CaseStatus.ABSTAINED, result.termination
    assert len(hva) == 23 and len(hva) > (32 * 2 // 3) and len(gda) == 3 + len(gda_devices)
    with store.transaction(write=False) as tx:
        _, ledger = tx.budget(result.case_id, "VERIFICATION")
        observations = tx.observations(result.case_id)
    assert {row.device for row in observations} == set(devices[1:])
    assignment, = runtime.events(result, "verification_assignment")
    lease = assignment["budget"]["lease_ref"]
    assert ledger.completed[lease][BudgetResource.LLM_CALL] == 23
    assert ledger.completed[lease][BudgetResource.NETWORK_READ] == 22
    if open_case:
        assert ledger.limits[BudgetResource.LLM_CALL] is None
        assert ledger.used[BudgetResource.LLM_CALL] == len(runtime.events(result, "llm_started"))
        assert ledger.used[BudgetResource.LLM_CALL] > 36
        [started] = runtime.events(result, "diagnosis_started")
        assert started["case_wall_time_limit_seconds"] is None
    else:
        assert ledger.used[BudgetResource.LLM_CALL] <= 32
    assert len(runtime.events(result, "verification_report_delivered")) == 1
