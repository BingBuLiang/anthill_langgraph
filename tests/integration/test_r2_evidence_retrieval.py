"""Literal archive search cannot prove absence or charge the same verified no-match scan twice."""

from datetime import UTC, datetime

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.network.reads import ReadRequest
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.host.policy import HostPolicy
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.frr import READ_LLDP_NEIGHBORS

from test_runtime_evaluation import CASE, WAIT, diagnose


async def test_gda_reuses_confirmed_zero_text_matches_without_creating_a_citation(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "literal.db")
    raw = b"One directory entry contains a blue folder.\n"
    observation = "obs:fixture"
    query = ("search_evidence", {"observation_ids": [observation], "query": "purple"})
    feedbacks = []
    turn = 0

    def respond(context):
        nonlocal turn
        turn += 1
        if turn == 1:
            req = ReadRequest(
                request_id="fixture-source", case_id=CASE, device="EXAMPLE",
                operation=READ_LLDP_NEIGHBORS,
            )
            record = ObservationRecord(
                observation_id=observation, request_id=req.request_id, case_id=CASE,
                device=req.device, operation=req.operation, request=req,
                status="SUCCEEDED", raw_archive_status="AVAILABLE", collected_at=datetime.now(UTC),
                raw_output_refs=(RawOutputRef(
                    stream="stdout", digest=store.raw_outputs(CASE).put(raw), captured_bytes=len(raw),
                    capture_complete=True,
                ),),
            )
            with store.transaction() as tx:
                tx.append_observation(record)
        elif turn < 5:
            [event] = context["workbench"]["feedback"]
            assert event["outcome"] == "EXECUTED", event
            page = event["result"]
            assert page["matching"] == "literal" and not page["match_locations"]
            assert page["scanned_range"] == [0, len(raw)]
            assert not page.get("material_ref") and not page.get("next_cursor")
            feedbacks.append(page)
        return [query] if turn <= 3 else [WAIT]

    result, _ = await diagnose(
        store, monkeypatch, respond, allow_model_raw_output=True,
        host_policy=HostPolicy(readable_devices=frozenset({"EXAMPLE"}),
                               allowed_operations=frozenset({READ_LLDP_NEIGHBORS})),
    )
    assert result.status is CaseStatus.STOPPED and result.diagnosis_result is None
    assert len(feedbacks) == 3
    with store.transaction(write=False) as tx:
        _, ledger = tx.budget(CASE, "execution")
        assert ledger.used[BudgetResource.EVIDENCE_ACCESS] == 3
        assert ledger.used[BudgetResource.ARCHIVE_SCAN_BYTES] == len(raw)
        assert ledger.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
        assert not tx.spans(CASE)
        assert not any(e["kind"] == "material_delivered" and e["refs"]
                       for e in tx.diagnosis_events(CASE))
