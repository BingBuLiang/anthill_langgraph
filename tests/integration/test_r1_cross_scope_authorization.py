"""Replay the archived cross-hop failure through the production Host and SDK."""

import json
import os
from argparse import Namespace
from dataclasses import replace
from pathlib import Path

from native_tool_fixture import stored_material
import pytest

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.orchestration.report_admission import committed_report, report_delivery_record_matches
from anthill.case.sqlite_store import SQLiteDomainStore
import test_p3_s5_verification as s5_support
from test_p3_s5_verification import events, recover, working_windows

s5 = s5_support.s5

ROOT = Path(__file__).resolve().parents[2]
MID_HOPS = {
    "CORE_SW_01": "display ip routing-table",
    "CORE_SW_02": "display ip routing-table",
    "BJHQ_CSR1000V_GW_01": "show ip route",
    "AGG_SW_01": "display ip routing-table",
}


@pytest.mark.asyncio
async def test_q37_archive_prefix_delivers_cross_scope_observations_on_request_thirteen(typed_archive_handoff, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from ctbench_p2_inputs import sdk_record, user_payload
    from run_p3_stabilization_replay import replay

    configured = os.environ.get("ANTHILL_R1_Q37_ARCHIVE")
    archive = Path(configured) if configured else ROOT / ".anthill/ctbench/20261209-082017-Q37"
    if not configured and not (archive / "state.sqlite3").is_file():
        pytest.skip("Recorded Q37 SDK, SQLite and raw archive required")
    source = json.loads((archive / f"{archive.name}.json").read_bytes())
    assert source["termination"]["stop_code"] == "MODEL_WIRE_OBSERVATION_UNAUTHORIZED"
    assert not (archive / "sdk/0013-request.json").exists()
    assert source["termination"]["verification_budget_used"]["LLM_CALL"] == 12
    directory = tmp_path / "q37-prefix"
    result = await replay(Namespace(
        archive=archive, run_dir=directory, model=sdk_record(archive, 12, "request")["body"]["model"],
        stop_after=12, disable_query_reuse=False, capture_root=ROOT / "CTBench_question/37",
    ))
    assert result.diagnostic_decision == "abstain"
    assert result.termination["verification_budget_used"].get("SCOPE_PIVOT", 0) == 0
    assert result.termination["verification_budget_used"]["LLM_CALL"] == 13
    wire = user_payload(json.loads((directory / "0013-request.json").read_bytes()))
    observations = wire["context_pack"]["materials"]
    assert MID_HOPS.keys() <= {row["device"] for row in observations}
    windows = {row["device"]: row for row in material_ranges(wire) if row["device"] in MID_HOPS}
    assert windows.keys() == MID_HOPS.keys()
    store = SQLiteDomainStore(directory / "state.sqlite3", read_only=True)
    with store.transaction(write=False) as tx:
        case = tx.get(result.case_id)
        rows = {row.device: row for row in tx.observations(result.case_id) if row.device in MID_HOPS}
        scope = tx.scope(result.case_id)
        assert set(scope.observation_targets) == {"EMPLOYEE_WIFI_CLIENT02", "GOOGLEWEBSERVER01"}
        assert scope.revision == 0
        assert len(case.task.readable_devices) == 47
        assert rows.keys() == MID_HOPS.keys()
        for device, row in rows.items():
            assert row.status == "SUCCEEDED"
            assert row.request.args == {"command": MID_HOPS[device]}
            assert row.raw_archive_status == "AVAILABLE"
            assert stored_material(store, result.case_id)[windows[device]["ref"]] == row.observation_id
    receipts = [
        event["payload"] for event in result.diagnosis_trace
        if event["kind"] == "evidence_window_delivered"
        and event["payload"]["actor"].startswith("diagnosis.general:")
    ]
    assert {stored_material(store, result.case_id)[window["ref"]] for window in windows.values()} <= {
        row["observation_id"] for row in receipts
    }


async def test_unseeded_hop_can_be_verified_and_formally_anchored(s5, tmp_path):
    fixture = s5.synthetic_fixture("atomic")
    endpoint = s5.DEVICE
    router = "TRANSIT_ROUTER"
    denied = "NOT_IN_CASE_INVENTORY"
    command = s5.INITIAL_COMMAND
    fixture = replace(
        fixture,
        case=replace(fixture.case, excluded_fault_devices=(endpoint,)),
        label="Constructed cross-scope attribution fixture",
        replies=fixture.replies | {
            (router, command): json.dumps({
                "status": "success", "device_name": router, "command_executed": command,
                "result": "OSPF peer 192.0.2.2 state Init at the transit router.",
            }).encode(),
        },
        catalog=fixture.catalog | {router: (command,)},
        candidate={"hypotheses": [{
            "mechanism": "The transit router's OSPF peer stays in Init and has no usable adjacency.",
            "rationale": "The transit adjacency may explain the reported outage.",
            "fault_targets": [router],
        }]},
        goal={**fixture.goal, "focus_devices": [router]},
    )

    def hva(turn, payload, tools):
        assert "observe" in tools
        assert payload["goal"]["mechanism_fault_targets"] == [router]
        assert {row["device"] for row in payload["exact_targets"]} == {endpoint, router}
        if turn == 1:
            return [("observe", {
                "device": denied, "command": command, "purpose": "Test the actual Case authority boundary.",
            })]
        if turn == 2:
            return [("observe", {
                "device": router, "command": command, "purpose": "Check the assigned transit adjacency.",
            })]
        assert turn == 3
        [window] = [row for row in working_windows(payload, command) if row["device"] == router]
        assert window["device"] == router
        return [("report", {
            "status": "SUPPORTED", "basis_refs": [window["evidence_ref"]],
            "rationale": "The transit adjacency stays in Init on the assigned route.",
        })]

    def gda(turn, payload, _):
        assert turn == 3
        [hypothesis] = payload["context_pack"]["epistemic_state"]["hypotheses"]
        [window] = [row for row in working_windows(payload, command) if row["device"] == router]
        report_ref = payload["feedback"]["report_ref"]
        return [("respond", {
            "decision": "complete",
            "summary": "The transit router's unusable OSPF adjacency explains the outage.",
            "selected": [{
                "hypothesis": hypothesis["version_ref"], "reports": [report_ref],
                "anchor": {
                    "device": router, "object": "OSPF peer 192.0.2.2", "kind": "NON_CONFIGURATION",
                    "entry": window["text"].strip(), "evidence": window["evidence_ref"],
                    "destination": "192.0.2.2", "fault_reason": "routing process error",
                },
            }],
            "basis": [window["evidence_ref"]],
            "explained_symptoms": ["The peer remains in Init and cannot form the required adjacency."],
        })]

    result, store = await s5.run(
        fixture, tmp_path / "cross-scope-complete", offline_hva=hva, offline_gda=gda,
    )
    assert result.diagnostic_decision == "complete"
    assert result.rendered_answer == f"{router};192.0.2.2;routing process error"
    [verification_read] = events(result, "verification_read")
    assert verification_read["request"]["device"] == router
    [report] = events(result, "verification_report")
    assert report["conclusion"] == "SUPPORTED"
    [rejected] = [row for row in events(result, "verification_action_result")
                  if row["action_kind"] == "READ_CLI" and row["outcome"] == "REJECTED"]
    assert rejected["round"] == 1
    assert "NETWORK_READ" not in rejected["resources"]
    assert not rejected["observation_refs"] and not rejected["evidence_refs"]
    used = result.termination["verification_budget_used"]
    assert used.get("SCOPE_PIVOT", 0) == 0 and used["NETWORK_READ"] == 2
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
        [pointer] = [row["payload"] for row in journal if row["kind"] == "verification_report"]
        [confirmation] = [row["payload"] for row in journal if row["kind"] == "verification_report_delivered"]
        formal = committed_report(tx, result.case_id, pointer)
        assert formal.conclusion == "SUPPORTED" and report_delivery_record_matches(formal, confirmation)
        scope = tx.scope(result.case_id)
        assert scope.observation_targets == {endpoint}
        assert {row.device for row in tx.observations(result.case_id)} == {endpoint, router}
    restored = await recover(s5, fixture, result, store)
    assert restored["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")
