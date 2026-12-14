"""Negative cases through the registered Host tools and actual archive store."""

import json
import sqlite3

import pytest
from archive_fixture import archive_case
from pydantic import ValidationError

from anthill.contracts.errors import PermissionDenied
from anthill.evidence.proposals import ReadObservation, SearchObservations
from anthill.host.decision_sources import material_delivered
from anthill.host.executor import validate_runtime_input
from anthill.host.resources import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

CASE = "case:access"


def replace_observation(store, observation):
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE observations SET payload = ? WHERE case_id = ? AND observation_id = ?",
                   (observation.model_dump_json(), observation.case_id, observation.observation_id))


@pytest.mark.parametrize("name", ["read_observation", "search_observations"])
@pytest.mark.parametrize("why", ["forbidden", "missing", "foreign", "uncommitted", "denied_device",
                                 "scope", "epoch", "invalidated", "stderr", "quota", "scan"])
async def test_access_rejection_precedes_capture_read(tmp_path, name, why):
    store = SQLiteDomainStore(tmp_path / "scope.db")
    quotas = {"quota": {Budget.EVIDENCE_ACCESS: 0}, "scan": {Budget.ARCHIVE_SCAN_BYTES: 0}}
    record, call, _, actor, _ = archive_case(store, allow=why != "forbidden", quotas=quotas.get(why))
    if why == "foreign":
        record, *_ = archive_case(store, "case:other")
    if why != "missing":
        record(stderr=b"private diagnostic", device="OTHER" if why == "denied_device" else "CE",
               epoch="wrong" if why == "epoch" else "cfg", committed=why != "uncommitted",
               command="show running-config" if why == "scope" else "show running-config bgp")
    if why == "invalidated":
        with store.transaction() as tx:
            tx.mark_evidence_invalid(CASE, "ev:obs:1:raw-cli", "withdrawn")
    event = await call(name, **({"stream": "stderr"} if why == "stderr" else {}),
                       **({"query": "beta"} if name == "search_observations" else {}))
    assert event["outcome"] == "REJECTED", event
    if why in quotas:
        expected = "BUDGET_EXHAUSTED"
    elif why == "stderr":
        expected = "INVALID_ACTION"
    elif why == "forbidden":
        expected = "ARCHIVE_TEXT_DISABLED"
    elif why in {"epoch", "invalidated"}:
        expected = "ARCHIVE_SOURCE_STALE"
    elif why == "denied_device" and name == "search_observations":
        expected = "POLICY_DENIED"
    else:
        expected = "ARCHIVE_SOURCE_UNAVAILABLE"
    assert event["reason_code"] == expected
    assert "result" not in event and "private diagnostic" not in str(event)
    with store.transaction(write=False) as tx:
        assert not tx.spans(CASE) and not material_delivered(tx, CASE, actor)
        ledger = tx.budget(CASE)[1]
        assert not ledger.used and not ledger.reservations
        assert "alpha beta" not in json.dumps(tx.diagnosis_events(CASE))


@pytest.mark.parametrize("name", ["read_observation", "search_observations"])
@pytest.mark.parametrize("change", ["epoch", "invalidate", "replace", "command"])
async def test_detached_result_must_still_match_at_commit(tmp_path, name, change):
    store = SQLiteDomainStore(tmp_path / "detached.db")
    record, call, _, actor, _ = archive_case(store)
    row = record()

    def change_source():
        if change == "invalidate":
            with store.transaction() as tx:
                tx.mark_evidence_invalid(CASE, "ev:obs:1:raw-cli", "withdrawn")
        elif change == "replace":
            [blob] = tmp_path.rglob(row.raw_output_refs[0].digest)
            blob.write_bytes(b"x" * blob.stat().st_size)
        else:
            field = "state_epoch" if change == "epoch" else "command"
            replace_observation(store, row.model_copy(update={"payload": {**row.payload, field: "changed"}}))

    args = {"query": "not-found"} if name == "search_observations" else {}
    event = await call(name, pause=change_source, **args)
    assert event["result"]["status"] == "ARCHIVE_SOURCE_STALE", event
    assert "alpha beta" not in str(event) and "match_locations" not in event["result"]
    assert "matches" not in event["result"]
    with store.transaction(write=False) as tx:
        assert not tx.spans(CASE) and not material_delivered(tx, CASE, actor)
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.ARCHIVE_SCAN_BYTES] == row.raw_output_refs[0].captured_bytes
        assert ledger.used.get(Budget.MODEL_RAW_BYTES, 0) == 0 and not ledger.reservations


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("name", ["read_observation", "search_observations"])
async def test_wire_rechecks_revoked_observation_authority(tmp_path, enabled, name):
    store = SQLiteDomainStore(tmp_path / "wire.db")
    record, call, context, actor, hooks = archive_case(store, enabled=enabled)
    record()
    await call(name, **({"query": "beta"} if name == "search_observations" else {}))
    prepared = context()
    assert prepared["workbench"]["feedback"][0]["name"] == name

    def validate():
        validate_runtime_input(store, CASE, prepared, hooks["resolve"], hooks["authorize"],
                               project=hooks["project"])

    validate()
    with store.transaction() as tx:
        tx.mark_evidence_invalid(CASE, "ev:obs:1:raw-cli", "withdrawn")
    with pytest.raises(PermissionDenied):
        validate()
    current = context()
    assert "alpha beta" not in str(current) and "match_locations" not in str(current)
    assert '"matches"' not in str(current["workbench"]["native_history"])
    with store.transaction(write=False) as tx:
        assert not material_delivered(tx, CASE, actor)


@pytest.mark.parametrize("field", ["case_id", "digest", "path", "actor", "blob_digest", "receipt_id",
                                   "material_ref", "slice_digest", "retained_by", "capture_complete"])
@pytest.mark.parametrize("model", [ReadObservation, SearchObservations])
def test_evidence_action_schema_has_no_agent_authority_fields(field, model):
    request = {"observation": "obs:1", "byte_range": [0, 1]}
    if model is SearchObservations:
        request = {"observations": ["obs:1"], "query": "hit"}
    model.model_validate(request)
    with pytest.raises(ValidationError, match="extra_forbidden"):
        model.model_validate({**request, field: "fake"})


async def test_archived_blob_tampering_is_not_consumable(tmp_path):
    store = SQLiteDomainStore(tmp_path / "tamper.db")
    record, call, _, actor, _ = archive_case(store)
    row = record()
    first = (await call())["result"]
    [blob] = tmp_path.rglob(row.raw_output_refs[0].digest)
    blob.write_bytes(b"ALPHA beta gamma")
    event = await call()
    assert event["outcome"] == "FAILED" and "result" not in event
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert tx.span(CASE, first["material_ref"]).slice_digest == row.raw_output_refs[0].digest
        assert not material_delivered(tx, CASE, actor)
        assert tx.budget(CASE)[1].used[Budget.MODEL_RAW_BYTES] == len(first["text"])


def test_delivered_fact_and_answer_qualifications_do_not_replace_receiver_receipts():
    from anthill.evidence.receipts import delivered_answer_refs, delivered_fact_refs, delivered_lookup_ref

    fact = {"evidence_id": "ev:normalized", "fact": {"kind": "test"}}
    summary = {"evidence_id": "ev:raw", "observation_id": "obs:1", "active": True, "epoch_match": "MATCH"}
    wire = {"observation_summary": [summary], "evidence_summary": [fact, {"evidence_id": "ev:index"}]}
    assert delivered_fact_refs(wire) == {"ev:normalized"}
    assert not delivered_answer_refs(wire, lambda ref: ())
    assert delivered_answer_refs(wire, lambda ref: ("receipt:1",) if ref == "obs:1" else ()) == {"ev:raw"}
    feedback = {"normalized_evidence": fact, "active": True, "epoch_match": "MATCH"}
    assert delivered_lookup_ref(feedback) == "ev:normalized"
    for change in ({"active": False}, {"epoch_match": "MISMATCH"}, {"epoch_match": "HISTORICAL"}):
        assert delivered_lookup_ref({**feedback, **change}) is None


def test_foreign_receipt_projection_uses_live_authority_without_reissuing_receipts():
    from functools import partial

    from anthill.evidence.receipts import project_foreign_receipts

    events, allowed = [], {}
    project = partial(project_foreign_receipts, events=events, actor="receiver",
                      sources=lambda: dict(allowed).get)
    source = {"claim": ["receipt:other", "receipt:self"]}
    for ref, actor in (("other", "producer"), ("self", "receiver")):
        events.append({"kind": "evidence_window_delivered", "payload": {
            "actor": actor, "receipt_id": ref, "evidence_ref": "span:exact",
        }})
    allowed["receipt:other"] = "obs:original"
    assert project(source)["claim"] == ["span:exact", "receipt:self"]
    allowed.clear()
    assert project(source)["claim"] == ["source not available to this assignment", "receipt:self"]
    assert len(events) == 2 and source["claim"][0] == "receipt:other"
