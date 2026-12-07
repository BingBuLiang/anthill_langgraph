"""Hybrid lifecycle and final wire checks through the real SDK with offline transport."""

import json
import os

import httpx
import pytest
import test_runtime_p01 as runtime
from gda_fixtures import sdk_feedback

from anthill.case.orchestration.dynamic_scoping import ScopingLimits
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource, CaseStatus
from anthill.contracts.scopes import InvestigationTarget

READ_CONFIG = {"device": "CE", "operation": "READ_DEVICE_CONFIG", "args": {"section": "bgp"},
               "purpose": "Examine the configured local policy."}
BODY = runtime.CONFIG + "! description 广州\n"
BASELINE = os.getenv("ANTHILL_P0_D_BASELINE") == "1"


def after_wire(request):
    wire = json.loads(request.content)
    messages = wire["messages"]
    return wire, messages[0]["content"], json.loads(messages[-1]["content"])


def capture_view(payload, capture, stream="stdout"):
    context = payload.get("context_pack", payload.get("context", {}))
    row = next(row for row in context["observation_summary"] if row["observation_id"] == capture)
    return next(item for item in row["raw_output_refs"] if item["stream"] == stream)


async def test_production_window_folds_and_restores_exact_content(tmp_path, monkeypatch):
    refs = {}
    gda, hva, errors = [], [], []

    def inspect(*bounds, ref=None):
        return runtime.tools_reply("inspect_evidence", {"request": (
            {"operation": "inspect", "ref": ref} if ref else
            {"operation": "read", "observation_ids": [refs["capture"]], "byte_range": list(bounds)}
        )})

    def provider(request):
        try:
            return scripted(request)
        except Exception as exc:
            errors.append(exc)
            raise

    def scripted(request):
        wire, system, payload = after_wire(request)
        if "tools" not in wire:
            return runtime.completion(content=runtime.SCOPING)
        if system.startswith("# Hypothesis Verification Agent"):
            hva.append(payload)
            (tmp_path / f"hva-{len(hva)}.json").write_bytes(request.content)
            if not BASELINE:
                assert not payload.get("recent_interactions")
                capture = capture_view(payload, refs["capture"])
                assert capture["seen"] == "UNSEEN"
            return runtime.tools_reply("report", {
                "status": "UNDETERMINED", "rationale": "The independent observation is incomplete.",
            })
        gda.append(payload)
        turn = len(gda)
        (tmp_path / f"gda-{turn:02}.json").write_bytes(request.content)
        ctx = payload["context_pack"]
        windows = payload.get("evidence_working_set", [])
        if not BASELINE:
            assert [item["role"] for item in wire["messages"]] == ["system", "user"]
            assert len(payload.get("recent_interactions", [])) <= 3
        if turn == 1:
            return runtime.tools_reply("read_network", READ_CONFIG)
        if turn == 2:
            refs["capture"] = ctx["observation_summary"][0]["observation_id"]
            if not BASELINE:
                view = capture_view(payload, refs["capture"])
                assert (view["seen"], view["visibility"]) == ("UNSEEN", "FOLDED")
            return inspect(0, 24)
        if turn == 3:
            [window] = windows
            refs["evidence"] = window["evidence_ref"]
            if not BASELINE:
                view = capture_view(payload, refs["capture"])
                assert (view["seen"], view["visibility"]) == ("UNSEEN", "PRESENT")
                assert view["present_ranges"] == [[0, 24]] and view["confirmed_ranges"] == []
            return inspect(12, 48)
        if turn == 4:
            if not BASELINE:
                view = capture_view(payload, refs["capture"])
                assert view["present_ranges"] == [[0, 48]]
                assert view["confirmed_ranges"] == [[0, 24]] and view["seen"] == "PARTIAL"
            return inspect(64, len(BODY.encode()))
        if turn == 5:
            return inspect(48, 64)
        if turn == 6:
            if not BASELINE:
                view = capture_view(payload, refs["capture"])
                assert view["confirmed_ranges"] == [[0, 48], [64, len(BODY.encode())]]
                assert view["seen"] == "PARTIAL"
            return runtime.tools_reply("propose_hypotheses", {"hypotheses": [{
                "mechanism": "An import rule could explain the missing route.",
                "rationale": "Verify the rule independently.", "fault_targets": ["CE"],
            }]})
        if turn == 7:
            return runtime.tools_reply("inspect_evidence", {"request": {"operation": "list_observations"}})
        if turn == 8:
            if not BASELINE:
                view = capture_view(payload, refs["capture"])
                assert (view["seen"], view["visibility"]) == ("FULL", "FOLDED")
                history = payload["recent_interactions"]
                assert [
                    unit["actions"][0]["action"] for unit in history
                ] == ["inspect_evidence", "propose_hypotheses", "inspect_evidence"]
            assert not windows
            return runtime.tools_reply("submit_claims", {"claims": [{
                "ref": "local:rule", "statement": "The configuration has a local BGP process.",
                "basis_refs": [refs["evidence"]],
            }]})
        if turn == 9:
            assert any(row.get("statement") == "The configuration has a local BGP process."
                       for row in ctx["cognition_graph"]["nodes"])
            return inspect(ref=refs["evidence"])
        if turn == 10:
            [window] = windows
            assert window["evidence_ref"] == refs["evidence"]
            if not BASELINE:
                view = capture_view(payload, refs["capture"])
                assert (view["seen"], view["visibility"]) == ("FULL", "PRESENT")
                assert view["present_ranges"] == [[0, 24]]
            [hypothesis] = ctx["epistemic_state"]["hypotheses"]
            return runtime.tools_reply("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": hypothesis["version_ref"]},
                "targets": [{"device": "CE"}], "reference_cues": [refs["capture"]],
            })
        assert payload["feedback"]["status"] == "UNDETERMINED"
        return runtime.tools_reply("abstain", {"reason": "Independent observations remain incomplete."})

    result, store = await runtime.run_case(tmp_path, monkeypatch, provider, config=BODY)
    if errors:
        raise errors[0]
    assert result.status == CaseStatus.ABSTAINED
    assert len(gda) == 11 and len(hva) == 1
    with store.transaction(write=False) as tx:
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1
    assert runtime.events(result, "verification_report")[0]["agent_reported"]


@pytest.mark.parametrize("zone", ["static", "recent", "dynamic", "retry"])
async def test_revocation_before_transport_blocks_final_wire(tmp_path, monkeypatch, zone):
    requests = []
    blocked = []
    text = "STATIC-HANDOFF-FIXTURE"
    store_path = tmp_path / "p01.db"
    refs = {}

    def revoke():
        store = SQLiteDomainStore(store_path)
        with store.transaction() as tx:
            scope = tx.scope("case:p01")
            tx.replace_scope(scope.model_copy(update={
                "revision": scope.revision + 1,
                "targets": (InvestigationTarget(device="CE", interface="eth1"),),
            }), expected_revision=scope.revision)

    async def change_rights_after_sdk_serializes(request):
        wire, system, payload = after_wire(request)
        if "tools" not in wire or not system.startswith("# General Diagnosis Agent"):
            return
        has_target = {
            "static": text in json.dumps(payload.get("context_pack", {}).get("scoping_result")),
            "recent": any(row.get("observation_id")
                          for row in sdk_feedback(wire["messages"]).values()),
            "dynamic": bool(payload.get("evidence_working_set")),
            "retry": False,
        }[zone]
        if len(requests) >= 1 and has_target and not blocked:
            blocked.append(payload)
            revoke()

    def provider(request):
        wire, system, payload = after_wire(request)
        if "tools" not in wire:
            return runtime.completion(content=runtime.SCOPING)
        if system.startswith("# Scoping Agent"):
            return runtime.tools_reply("return_result", {"summary": text})
        assert system.startswith("# General Diagnosis Agent")
        requests.append(payload)
        (tmp_path / f"gda-{len(requests)}.json").write_bytes(request.content)
        if len(requests) == 1:
            return runtime.tools_reply("read_network", READ_CONFIG)
        if len(requests) == 2:
            row = payload["context_pack"]["observation_summary"][0]
            refs["capture"] = row["capture_ref"]
            return runtime.tools_reply("inspect_evidence", {"request": {
                "operation": "read", "observation_ids": [refs["capture"]], "byte_range": [0, 24],
            }})
        if len(requests) == 3:
            return runtime.tools_reply("inspect_evidence", {"request": {"operation": "list_observations"}})
        if zone == "retry" and len(requests) == 4:
            revoke()
            return httpx.Response(503, json={"error": {"message": "controlled retry"}})
        pytest.fail("A request reached MockTransport after authoritative scope revocation")

    result, store = await runtime.run_case(
        tmp_path, monkeypatch, provider, sdk_request_hooks=(change_rights_after_sdk_serializes,),
        scoping_limits=ScopingLimits(max_calls=2, case_reserve=()) if zone == "static" else None,
    )
    assert result.status == CaseStatus.FAILED
    count = {"static": 1, "dynamic": 2, "recent": 1, "retry": 4}
    assert len(requests) == count[zone]
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(result.case_id)
    deliveries = [row for row in journal if row["kind"] == "evidence_window_delivered"
                  and row["payload"]["actor"].startswith("diagnosis.general:")]
    if zone == "retry":
        assert deliveries
        assert not any(":retry:" in row["payload"].get("invocation", "")
                       for row in journal if row["kind"] == "llm_started")
    else:
        assert len(blocked) == 1
        [refusal] = [row["payload"] for row in journal if row["kind"] == "model_wire_blocked"]
        assert refusal["code"] == "DIAGNOSIS_READ_SCOPE_CHANGED"
        assert not deliveries


async def test_authorized_hypothesis_reference_survives_production_folding(tmp_path, monkeypatch):
    turns, hva, errors = [], [], []
    refs = {}

    def provider(request):
        try:
            return scripted(request)
        except Exception as exc:
            errors.append(exc)
            raise

    def scripted(request):
        wire, system, payload = after_wire(request)
        if "tools" not in wire:
            return runtime.completion(content=runtime.SCOPING)
        if system.startswith("# Hypothesis Verification Agent"):
            hva.append(payload)
            assert payload["goal"]["proposition"] == "The earlier theory predicts a missing rule."
            return runtime.tools_reply("report", {
                "status": "UNDETERMINED", "rationale": "The rule needs additional context.",
            })
        turns.append(payload)
        step = len(turns)
        pack = payload["context_pack"]
        hypotheses = pack.get("epistemic_state", {}).get("hypotheses", [])
        if step == 1:
            return runtime.tools_reply("read_network", READ_CONFIG)
        if step == 2:
            ref = pack["observation_summary"][0]["capture_ref"]
            return runtime.tools_reply("inspect_evidence", {"request": {
                "operation": "read", "observation_ids": [ref], "byte_range": [0, 24],
            }})
        if step == 3:
            [window] = payload["evidence_working_set"]
            refs["evidence"] = window["evidence_ref"]
            return runtime.tools_reply("propose_hypotheses", {"hypotheses": [
                {"mechanism": "The earlier theory predicts a missing rule.",
                 "rationale": "Review the configuration.", "fault_targets": ["CE"]},
                {"mechanism": "A different rule could affect route selection.",
                 "rationale": "Check the competing interpretation.", "fault_targets": ["CE"]},
            ]})
        if step == 4:
            row = next(row for row in hypotheses if row["mechanism"].startswith("The earlier"))
            refs["stable"] = row["ref"]
            return runtime.tools_reply("revise_hypothesis", {
                "ref": row["version_ref"], "status": "REFUTED",
                "rationale": "The archived local statements provide conflicting evidence.",
                "basis_refs": [refs["evidence"]],
            })
        row = next(row for row in hypotheses if row["ref"] == refs["stable"])
        if step == 5:
            refs["version"] = row["version_ref"]
            assert row["evidence_assessment"] == "REFUTED"
            return runtime.tools_reply("inspect_evidence", {"request": {"operation": "list_observations"}})
        assert row["visibility"] == "FOLDED" and "mechanism" not in row
        if step == 6:
            assert not payload.get("evidence_working_set")
            return runtime.tools_reply("submit_claims", {"relations": [{
                "relation": "REFUTES", "source_ref": refs["evidence"], "target_ref": refs["version"],
                "reason": "The unchanged archived observation bears on the earlier theory.",
            }]})
        if step == 7:
            return runtime.tools_reply("verify_open", {
                "goal": {"mode": "full_mechanism", "hypothesis": refs["version"]},
                "targets": [{"device": "CE"}],
            })
        return runtime.tools_reply("abstain", {"reason": "The independent result remains unresolved."})

    result, _ = await runtime.run_case(tmp_path, monkeypatch, provider)
    if errors:
        raise errors[0]
    assert result.status == CaseStatus.ABSTAINED and len(hva) == 1
    [assignment] = runtime.events(result, "verification_assignment")
    assert assignment["goal"]["hypothesis_bindings"] == [{"ref": refs["stable"], "version": 2}]
    assert assignment["goal"]["mechanism_version"] == 1
