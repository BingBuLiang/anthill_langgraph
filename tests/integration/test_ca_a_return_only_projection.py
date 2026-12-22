"""Restore a legal capture on Scoping's wire without forcing closure or leaking it on HANDOFF."""

from collections import Counter
from datetime import UTC, datetime

from anthill.host.budget import BudgetResource
from anthill.case.records import CaseStatus
from anthill.network.reads import ReadRequest
from anthill.evidence.observations import ObservationRecord, RawOutputRef
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


from test_runtime_evaluation import CASE, GDA, WAIT, diagnose

SCOPING = "diagnosis.scoping"
EPOCHS = {"config_epoch": "fixture:config", "state_epoch": "fixture:state"}
RAW = b"Folder A is closed. This capture does not establish the incident cause.\n"
OBS = "O1"


def store_capture(store):
    request = ReadRequest(request_id="fixture-source", case_id=CASE, device="EXAMPLE",
                          command="show version")
    record = ObservationRecord(
        observation_id=OBS, request_id=request.request_id, case_id=CASE, device=request.device,
        operation="READ_CLI", request=request, collected_at=datetime.now(UTC),
        status="SUCCEEDED", raw_archive_status="AVAILABLE", payload={"executed_command":request.command, **EPOCHS},
        raw_output_refs=(RawOutputRef(
            stream="stdout", digest=store.raw_outputs(CASE).put(RAW),
            captured_bytes=len(RAW), capture_complete=True,
        ),),
    )
    with store.transaction() as tx:
        tx.append_observation(record)


from types import SimpleNamespace
from test_runtime_evaluation import OfflineEnvironment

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
        projection = context["projection"]
        if role == SCOPING:
            if n == 1:
                store_capture(store)
                refs["producer"] = context["instance_handle"]
                return [("record_evidence", {"observation_id": OBS, "line_ranges": [[1, 1]]})]
            if n == 2:
                [action] = projection["feedback"]
                refs["span"] = action["result"]["evidence_refs"][0]
                assert projection["evidence_bodies"][0]["text"] == RAW.decode()
                return [("query_topology", {"purpose": "Check links."})]
            if "handoff" in context:
                return [("handoff", {"receiver": GDA, "references": []})]
            assert n == 3
            assert refs["span"] in str(projection["evidence_index"])
            return [("inform", {
                "receiver": GDA,
                "references": [refs["span"]],
            }), WAIT]

        assert role == GDA
        assert RAW.decode().strip() not in str(projection)

        if n == 1:
            event = context["events"][0]
            assert event["message"]["primitive"] == "INFORM"
            assert event["message"]["references"] == [refs["span"]]
            assert event["message"]["sender"] == refs["producer"]
        return [WAIT]

    menus = []
    submitted = []
    result, _ = await diagnose(
        store, monkeypatch, respond, root=SCOPING, environment=CapturesEnvironment(),
        allow_model_raw_output=True, menus=menus,submitted=submitted,
        host_policy=HostPolicy(readable_devices=frozenset({"EXAMPLE"}),
                               allowed_operations=frozenset({"READ_CLI"})),
    )
    assert result.status is CaseStatus.STOPPED and result.diagnosis_result is None
    assert all({"read_observation", "query_topology", "handoff"} <= menu for menu in menus[:3])
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 1
        from anthill.host.history import delivery_receipt
        assert delivery_receipt(tx, CASE, refs["producer"],refs["span"])
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.MODEL_RAW_BYTES] == len(RAW)
        assert ledger.used[BudgetResource.EVIDENCE_ACCESS] >= 2
