"""Restore a legal capture on Scoping's wire without forcing closure or leaking it on HANDOFF."""

from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.frr import READ_LLDP_NEIGHBORS

from test_runtime_evaluation import CASE, GDA, WAIT, OfflineEnvironment, diagnose

SCOPING = "diagnosis.scoping"
EPOCHS = {"config_epoch": "fixture:config", "state_epoch": "fixture:state"}
RAW = b"Folder A is closed. This capture does not establish the incident cause.\n"
OBS = "obs:fixture"


def store_capture(store):
    request = ReadRequest(request_id="fixture-source", case_id=CASE, device="EXAMPLE",
                          operation=READ_LLDP_NEIGHBORS)
    record = ObservationRecord(
        observation_id=OBS, request_id=request.request_id, case_id=CASE, device=request.device,
        operation=request.operation, request=request, collected_at=datetime.now(UTC),
        status="SUCCEEDED", raw_archive_status="AVAILABLE", payload=EPOCHS,
        normalization_status="NOT_ATTEMPTED",
        raw_output_refs=(RawOutputRef(
            stream="stdout", digest=store.raw_outputs(CASE).put(RAW),
            captured_bytes=len(RAW), capture_complete=True,
        ),),
    )
    with store.transaction() as tx:
        tx.append_observation(record)
        for row in ObservationInterpreter(CapabilityRegistry(())).interpret(request, record):
            tx.append_evidence(row)


class CapturesEnvironment(OfflineEnvironment):
    snapshot = SimpleNamespace(**EPOCHS)


async def test_scoping_restore_remains_private_after_followup_and_handoff(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "residency.db")
    turns = Counter()
    refs = {}

    def respond(context):
        role = context["capability"]
        turns[role] += 1
        n = turns[role]
        workbench = context["workbench"]
        if role == SCOPING:
            if n == 1:
                store_capture(store)
                refs["producer"] = context["instance_handle"]
                return [("restore_evidence", {"observation_ids": [OBS]})]
            if n == 2:
                [action] = workbench["feedback"]
                refs["span"] = action["result"]["material_ref"]
                assert any(window["text"] == RAW.decode()
                           for window in workbench["evidence_working_set"])
                return [("query_topology", {"mode": "LIST_DEVICES"})]
            assert n == 3
            assert any(window["text"] == RAW.decode() and window["evidence_ref"] == refs["span"]
                       for window in workbench["evidence_working_set"])
            return [("handoff", {
                "receiver": GDA, "content": "One local capture is available.",
                "references": [refs["span"]],
            }), WAIT]

        assert role == GDA
        assert RAW.decode().strip() not in str(workbench)
        assert not workbench.get("evidence_working_set")
        if n == 1:
            [event] = context["events"]
            assert event["message"]["primitive"] == "HANDOFF"
            assert event["message"]["references"] == [refs["span"]]
            assert event["message"]["sender"] == refs["producer"]
        return [WAIT]

    menus = []
    result, _ = await diagnose(
        store, monkeypatch, respond, root=SCOPING, environment=CapturesEnvironment(),
        allow_model_raw_output=True, menus=menus,
        host_policy=HostPolicy(readable_devices=frozenset({"EXAMPLE"}),
                               allowed_operations=frozenset({READ_LLDP_NEIGHBORS})),
    )
    assert result.status is CaseStatus.STOPPED and result.diagnosis_result is None
    assert all({"restore_evidence", "query_topology", "handoff"} <= menu for menu in menus[:3])
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1
        assert tx.span(CASE, refs["span"]).retained_by == refs["producer"]
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.used[BudgetResource.MODEL_RAW_BYTES] == len(RAW)
        assert ledger.used[BudgetResource.EVIDENCE_ACCESS] >= 2
