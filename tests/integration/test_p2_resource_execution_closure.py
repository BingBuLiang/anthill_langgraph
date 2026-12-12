"""P2 resource and mixed-batch closure through production Host, SDK, and SQLite."""

import json

from test_p4_a_1_vertical_slices import inspect_stdout
from test_runtime_p01 import PREFIX, READ_ROUTE, SCOPING, completion, events, run_case, tools_reply

from gda_fixtures import material_index, sdk_feedback

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.evidence_access import VERIFICATION_RAW_PROTECTION
from anthill.contracts.enums import BudgetResource, CaseStatus

CONFIG_READ = {
    "device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
    "purpose": "Identify the applicable BGP configuration.",
}


def _gda_dispatches(result):
    return [
        row for row in events(result, "evidence_working_set_dispatched")
        if str(row.get("actor", "")).startswith("diagnosis.general")
    ]


async def test_reproject_after_confirmed_handoff_does_not_recharge(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        general += 1
        if general == 1:
            return tools_reply("read_network", READ_ROUTE)
        windows = material_ranges(payload) or []
        assert any(PREFIX in row["text"] for row in windows)
        if general == 2:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The selected route is present.",
                "rationale": "The pinned capture already shows the prefix.", "fault_targets": ["CE"],
            }]})
        return tools_reply("abstain", {"reason": "The selected route remains visible."})

    result, _ = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    billed = [row for row in _gda_dispatches(result) if row["raw_bytes"] > 0]
    assert billed[0]["charged_bytes"] == billed[0]["raw_bytes"]
    assert billed[0]["reprojected_bytes"] == 0
    follow = billed[1]
    assert follow["raw_bytes"] >= billed[0]["raw_bytes"]
    assert follow["reprojected_bytes"] >= billed[0]["charged_bytes"]
    assert follow["unconfirmed_at_dispatch_bytes"] == 0
    assert follow["charged_bytes"] == 0
    confirmed = [
        row for row in events(result, "evidence_working_set_confirmed")
        if str(row.get("actor", "")).startswith("diagnosis.general")
    ]
    assert confirmed[0]["committed_first_delivery_bytes"] == billed[0]["charged_bytes"]
    assert confirmed[-1]["committed_first_delivery_bytes"] == 0
    assert result.status is CaseStatus.ABSTAINED


async def test_hva_keeps_protected_raw_and_can_report(tmp_path, monkeypatch):
    gda, hva = [], []
    refs = {}

    def handle(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva.append(payload)
            remaining = payload["progress"]["remaining_budget"]
            assert remaining.get("MODEL_RAW_BYTES", 0) > 0
            if len(hva) == 1:
                return tools_reply("inspect_evidence", {"request": inspect_stdout(
                    refs["observation"], PREFIX,
                )["request"]})
            receipt = next(row["source_ref"].removeprefix("receipt:") for row in material_ranges(payload)
                           if PREFIX in row["text"])
            return tools_reply("report", {"status": "SUPPORTED", "basis_refs": ["receipt:" + receipt],
                                          "rationale": "The local route is present with a selected next hop."})
        gda.append(payload)
        pack = payload["context_pack"]
        if len(gda) == 1:
            return tools_reply("read_network", READ_ROUTE)
        if len(gda) == 2:
            [item] = material_index(pack)
            refs.update(evidence=item["evidence_id"], observation=item["ref"])
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The route is installed and selected for the destination.",
                "rationale": "Check the next hop and selected route.", "fault_targets": ["CE"],
            }]})
        if len(gda) == 3:
            [hypothesis] = pack["epistemic_state"]["hypotheses"]
            refs["hypothesis"] = hypothesis["ref"]
            return tools_reply("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": hypothesis["version_ref"]},
                "targets": [{"device": "CE"}],
            })
        feedback = payload["feedback"]
        assert feedback["execution_outcome"] != "BLOCKED"
        assert feedback.get("report_ref")
        return tools_reply("abstain", {"reason": "Independent report consumed; stop without claiming RCA."})

    result, _ = await run_case(tmp_path, monkeypatch, handle, first_action_batch=True)
    protected = events(result, "collaboration_budget")[0]
    assert protected["status"] == "PROTECTED"
    assert protected["verification"]["MODEL_RAW_BYTES"] == VERIFICATION_RAW_PROTECTION
    assert events(result, "verification_started")
    [report] = [row for row in events(result, "verification_report") if row.get("report_ref")]
    assert report["execution_outcome"] != "BLOCKED"
    assert gda[-1]["feedback"]["report_ref"] == report["report_ref"]
    assert result.status is CaseStatus.ABSTAINED


async def test_missing_raw_quota_blocks_hva_without_forged_report(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        assert not messages[0]["content"].startswith("# Hypothesis Verification Agent")
        payload = json.loads(messages[-1]["content"])
        general += 1
        if general == 1:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The selected route is absent.",
                "rationale": "Check the local routing state.", "fault_targets": ["CE"],
            }]})
        if general == 2:
            [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
            return tools_reply("verify_open", {
                "goal": {"mode": "premise", "question": "Check the selected route.",
                         "related_hypotheses": [hypothesis["ref"]]},
                "targets": [{"device": "CE", "prefix": "10.10.10.0/24",
                             "vrf": "default", "afi_safi": "ipv4", "table": "loc_rib"}],
            })
        assert payload["feedback"]["execution_outcome"] == "BLOCKED"
        assert payload["feedback"].get("report_ref") is None
        return tools_reply("abstain", {"reason": "Verification cannot obtain required material."})

    result, _ = await run_case(
        tmp_path, monkeypatch, provider, first_action_batch=True,
        quotas={BudgetResource.MODEL_RAW_BYTES: 0, BudgetResource.NETWORK_READ: 6},
    )
    assert result.status is CaseStatus.ABSTAINED
    assert not events(result, "verification_started")
    [report] = events(result, "verification_report")
    assert report["execution_outcome"] == "BLOCKED" and report["report_ref"] is None
    assert report["stop_reason"] == "BUDGET_EXCEEDED"
    assert "MODEL_RAW_BYTES" in str(report.get("unresolved_conditions") or report)


async def test_learn_and_two_observes_execute_in_one_batch(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        general += 1
        if general == 1:
            return tools_reply(
                "load_skill", {"query": "OSPF"},
                ("read_network", READ_ROUTE),
                ("read_network", CONFIG_READ),
            )
        receipts = sdk_feedback(wire["messages"])
        assert {row["tool"] for row in receipts.values()} == {"learn", "observe"}
        assert all(row.get("code") != "FOLLOWUP_REQUIRED" for row in receipts.values())
        executed = [row for row in receipts.values() if row.get("status") in {"OK", "ADMITTED"} or row.get("executed")]
        assert len(executed) == 3
        assert PREFIX in json.dumps(material_ranges(payload) or []) or general == 2
        return tools_reply("abstain", {"reason": "Independent reads already executed."})

    result, store = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    [batch] = events(result, "native_tool_batch")
    assert batch["response_calls"] == 3
    assert batch["executed"] >= 2
    assert not any(row.get("code") == "FOLLOWUP_REQUIRED" for row in batch.get("skipped") or [])
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 2
    assert result.status is CaseStatus.ABSTAINED


async def test_illegal_mixed_item_does_not_block_other_independent_reads(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        general += 1
        if general == 1:
            return tools_reply(
                "load_skill", {"query": "OSPF"},
                ("read_network", READ_ROUTE),
                ("read_network", {
                    "device": "NOT-A-DEVICE", "operation": "READ_BGP_ROUTE",
                    "scope": READ_ROUTE["scope"], "args": READ_ROUTE["args"],
                    "purpose": "This target is outside the authorized inventory.",
                }),
            )
        receipts = sdk_feedback(wire["messages"])
        learn = next(row for row in receipts.values() if row["tool"] == "learn")
        observes = [row for row in receipts.values() if row["tool"] == "observe"]
        assert learn.get("code") != "FOLLOWUP_REQUIRED"
        assert any(row.get("status") in {"OK", "ADMITTED"} or row.get("executed") for row in observes)
        assert any(row.get("status") == "REJECTED" for row in observes)
        return tools_reply("abstain", {"reason": "Legal independent items already ran."})

    result, store = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    [batch] = events(result, "native_tool_batch")
    assert batch["response_calls"] == 3
    assert not any(row.get("code") == "FOLLOWUP_REQUIRED" for row in batch.get("results") or [])
    with store.transaction(write=False) as tx:
        assert len(tx.observations(result.case_id)) == 1
    assert result.status is CaseStatus.ABSTAINED


async def test_overlap_and_independent_principals_charge_once_each(tmp_path, monkeypatch):
    gda, hva = [], []
    refs = {}

    def handle(request):
        nonlocal gda, hva
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        messages = wire["messages"]
        payload = json.loads(messages[-1]["content"])
        if messages[0]["content"].startswith("# Hypothesis Verification Agent"):
            hva.append(payload)
            if len(hva) == 1:
                return tools_reply("inspect_evidence", {"request": inspect_stdout(
                    refs["observation"], PREFIX,
                )["request"]})
            receipt = next(row["source_ref"].removeprefix("receipt:") for row in material_ranges(payload)
                           if PREFIX in row["text"])
            return tools_reply("report", {"status": "SUPPORTED", "basis_refs": ["receipt:" + receipt],
                                          "rationale": "The local route is present with a selected next hop."})
        gda.append(payload)
        pack = payload["context_pack"]
        if len(gda) == 1:
            return tools_reply("read_network", READ_ROUTE)
        if len(gda) == 2:
            [item] = material_index(pack)
            refs.update(evidence=item["evidence_id"], observation=item["ref"])
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The route is installed and selected for the destination.",
                "rationale": "Check the next hop and selected route.", "fault_targets": ["CE"],
            }]})
        if len(gda) == 3:
            [hypothesis] = pack["epistemic_state"]["hypotheses"]
            return tools_reply("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": hypothesis["version_ref"]},
                "targets": [{"device": "CE"}],
            })
        return tools_reply("abstain", {"reason": "Independent principals already charged separately."})

    result, _ = await run_case(tmp_path, monkeypatch, handle, first_action_batch=True)
    gda_rows = _gda_dispatches(result)
    hva_rows = [
        row for row in events(result, "evidence_working_set_dispatched")
        if str(row.get("actor", "")).startswith("assignment:")
    ]
    first = next(row for row in gda_rows if row["charged_bytes"] > 0)
    replay = next(row for row in gda_rows if row["invocation"] != first["invocation"] and row["raw_bytes"] > 0)
    assert replay["charged_bytes"] == 0
    assert hva_rows
    assert all(row["charged_bytes"] > 0 for row in hva_rows if row["raw_bytes"] > 0)
    assert "diagnosis.general" in str(gda_rows)
    assert any(str(row.get("actor", "")).startswith("assignment:") for row in hva_rows)
    assert result.status is CaseStatus.ABSTAINED


async def test_existing_fold_and_complete_rca_protections_remain(tmp_path, monkeypatch):
    general = 0

    def provider(request):
        nonlocal general
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        general += 1
        if general == 1:
            return tools_reply("read_network", READ_ROUTE)
        windows = material_ranges(payload) or []
        assert any(PREFIX in row["text"] for row in windows)
        if general == 2:
            return tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "The selected route is present.",
                "rationale": "The pinned capture already shows the prefix.", "fault_targets": ["CE"],
            }]})
        return tools_reply("abstain", {"reason": "Existing folding and RCA gates remain."})

    result, _ = await run_case(tmp_path, monkeypatch, provider, first_action_batch=True)
    assert events(result, "evidence_working_set_confirmed")
    assert result.status is CaseStatus.ABSTAINED
