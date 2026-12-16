"""Archive restoration is metered, bounded per Case and never broadcasts raw text."""

import json
from collections import Counter
from datetime import UTC, datetime

import pytest
from test_p30_nested_resource_budget import DEVICE, SCOPE, delegate, reported
from test_runtime_evaluation import (
    CANDIDATE,
    CASE,
    GDA,
    HVA,
    WAIT,
    diagnose,
    feedback_from_wire,
    inconclusive,
)

from anthill.evidence.observations import ObservationRecord, RawOutputRef
from anthill.host.budget import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.reads import ReadRequest

FIRST = "O1"
SECOND = "O2"
BYTES = {
    FIRST: ("indigo private transcript: " + "first source line. " * 22).encode(),
    SECOND: b"copper private transcript: short line.",
}


def publish_archives(store):
    raw = store.raw_outputs(CASE)
    with store.transaction() as tx:
        for identity, content in BYTES.items():
            request = ReadRequest(case_id=CASE, request_id=identity, device=DEVICE,
                                  command="show version")
            now = datetime.now(UTC)
            tx.append_observation(ObservationRecord(
                case_id=CASE, observation_id=identity, request_id=identity, device=DEVICE,
                operation="READ_CLI", status="SUCCEEDED", request=request,
                collected_at=now, payload={"executed_command":request.command,"config_epoch":"cfg","state_epoch":"state"},raw_archive_status="AVAILABLE",
                raw_output_refs=(RawOutputRef(stream="stdout", digest=raw.put(content),
                                              captured_bytes=len(content)),),
            ))


@pytest.mark.parametrize("limited", [True, False])
async def test_nested_archive_uses_one_meter_without_cross_actor_raw_leak(tmp_path, monkeypatch, limited):
    store = SQLiteDomainStore(tmp_path / "archives.db")
    turns = Counter()
    requests = {}
    actors = {}
    submitted = []
    accepted = [SECOND] if limited else [FIRST, SECOND]

    def respond(ctx):
        capability, actor = ctx["capability"], ctx["instance_handle"]
        actors[capability] = actor
        turns[capability] += 1
        n = turns[capability]
        wire = json.dumps(submitted[-1]["messages"])
        if capability in {GDA, HVA}:
            assert all(raw.decode() not in wire for raw in BYTES.values())
        if capability == GDA and n == 1:
            publish_archives(store)
            return [CANDIDATE]
        if capability == GDA and n == 2:
            return [delegate(HVA), WAIT]
        if capability == HVA:
            if n == 1:
                return [delegate(SCOPE, FIRST), delegate(SCOPE, SECOND), WAIT]
            if reported(ctx) and not ctx["outbound"]:
                return [inconclusive(ctx["inbound"][0], "Both archival checks closed."), WAIT]
        if capability == SCOPE:
            if n == 1:
                requests.update({
                    event["message"]["instruction"]: event["message"]["message_id"]
                    for event in ctx["events"]
                    if event.get("message", {}).get("primitive") == "REQUEST"
                })
                assert set(requests) == set(BYTES)
                assert set(ctx["inbound"]) == set(requests.values())
                assert all(raw.decode() not in wire for raw in BYTES.values())
                return [("record_evidence", {"observation_id": oid, "line_ranges": [[1,1]]}) for oid in BYTES]
            first, second = feedback_from_wire(ctx, submitted[-1])
            if limited:
                assert first["outcome"] == "REJECTED" and first["reason_code"] == "BUDGET_EXHAUSTED"
                assert BYTES[FIRST].decode() not in wire
            for oid, feedback in ((FIRST, first), (SECOND, second)):
                if oid not in accepted:
                    continue
                raw = feedback["result"]
                assert raw["observation_id"] == oid and wire.count(BYTES[oid].decode()) == 1
                [body] = [b for b in ctx["projection"]["evidence_bodies"]
                          if b["material_ref"] in raw["evidence_refs"]]
                assert body["text"].encode() == BYTES[oid]
            return [("report", {"request_id": ref, "reason": "Archive check closed."})
                    for ref in requests.values()] + [WAIT]
        return [WAIT]

    raw = sum(len(BYTES[name]) for name in accepted)
    result, wires = await diagnose(
        store, monkeypatch, respond, allow_model_raw_output=True,
        submitted=submitted,
        quotas={Budget.MODEL_RAW_BYTES: raw},
    )
    assert result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert turns[SCOPE] == 2
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.ARCHIVE_SCAN_BYTES] == raw
        assert ledger.used[Budget.MODEL_RAW_BYTES] == raw
        assert ledger.used[Budget.EVIDENCE_ACCESS] == len(accepted)
        assert ledger.used.get(Budget.NETWORK_READ, 0) == 0
        assert not ledger.reservations
        spans = tx.spans(CASE)
        assert {span.observation_id for span in spans} == set(accepted)
        from anthill.host.history import delivery_receipt
        for span in spans:
            assert {a for a in actors.values() if delivery_receipt(tx, CASE,a,span.span_id)} == {actors[SCOPE]}
        closed = {row["request_id"] for row in tx.diagnosis_events(CASE)
                  if row["kind"] == "closed" and row["outcome"] == "REPORTED"}
        assert len(closed) == 3 and set(requests.values()) < closed
    for ctx, wire in zip(wires, submitted, strict=True):
        if ctx["capability"] != SCOPE:
            assert all(raw.decode() not in json.dumps(wire) for raw in BYTES.values())
