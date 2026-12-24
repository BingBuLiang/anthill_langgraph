"""Negative cases through the registered Host tools and actual archive store."""

import json
import sqlite3

import pytest
from tests.archive_fixture import archive_case
from pydantic import ValidationError

from anthill.context.projection import model_input
from anthill.contracts.errors import PermissionDenied
from anthill.evidence.tools import ReadObservation, SearchObservations
from anthill.host.history import material_delivered
from anthill.host.executor import validate_runtime_input
from anthill.host.budget import BudgetResource as Budget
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
               command="show running-config" if why == "scope" else "show running-config bgpd")
    if why == "invalidated":
        with store.transaction() as tx:
            tx.record(CASE, kind="runtime_epochs", config_epoch="new", state_epoch="state")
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
                tx.record(CASE, kind="runtime_epochs", config_epoch="new", state_epoch="state")
        elif change == "replace":
            [blob] = tmp_path.rglob(row.raw_output_refs[0].digest)
            blob.write_bytes(b"x" * blob.stat().st_size)
        else:
            field = "state_epoch" if change == "epoch" else "executed_command"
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


@pytest.mark.parametrize("name", ["read_observation", "search_observations"])
async def test_wire_rechecks_revoked_observation_authority(tmp_path, name):
    store = SQLiteDomainStore(tmp_path / "wire.db")
    record, call, context, actor, hooks = archive_case(store)
    record()
    await call(name, **({"query": "beta"} if name == "search_observations" else {}))
    prepared = model_input(context())
    assert prepared["projection"]["feedback"][0]["name"] == name

    def validate():
        validate_runtime_input(store, CASE, prepared, hooks["resolve"], hooks["authorize"],
                               project=hooks["project"])

    validate()
    with store.transaction() as tx:
        tx.record(CASE, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    with pytest.raises(PermissionDenied):
        validate()
    current = context()
    assert "alpha beta" not in str(current) and "match_locations" not in str(current)
    assert '"matches"' not in str(current["projection"]["native_history"])
    with store.transaction(write=False) as tx:
        assert not material_delivered(tx, CASE, actor)


@pytest.mark.parametrize("field", ["case_id", "digest", "path", "actor", "blob_digest", "receipt_id",
                                   "material_ref", "slice_digest", "retained_by", "capture_complete"])
@pytest.mark.parametrize("model", [ReadObservation, SearchObservations])
def test_evidence_action_schema_has_no_agent_authority_fields(field, model):
    request = {"observation": "O1", "purpose": "Verify output.", "byte_range": [0, 1]}
    if model is SearchObservations:
        request = {"observations": ["O1"], "query": "hit", "purpose": "Verify output."}
    model.model_validate(request)
    with pytest.raises(ValidationError, match="extra_forbidden"):
        model.model_validate({**request, field: "fake"})


async def test_archived_blob_tampering_is_not_consumable(tmp_path):
    store = SQLiteDomainStore(tmp_path / "tamper.db")
    record, call, _, actor, _ = archive_case(store)
    row = record()
    first = (await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]]))["result"]
    [blob] = tmp_path.rglob(row.raw_output_refs[0].digest)
    blob.write_bytes(b"ALPHA beta gamma")
    event = await call()
    assert event["outcome"] == "FAILED" and "result" not in event
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert tx.span(CASE, first["evidence_refs"][0]).slice_digest == row.raw_output_refs[0].digest
        assert not material_delivered(tx, CASE, actor)
        assert tx.budget(CASE)[1].used[Budget.MODEL_RAW_BYTES] == row.raw_output_refs[0].captured_bytes


@pytest.mark.parametrize("change", ["scope", "epoch", "digest"])
async def test_shared_span_revalidated_before_first_inspection(tmp_path, change):
    store = SQLiteDomainStore(tmp_path / "shared.db")
    record, call, _, actor, _ = archive_case(store)
    row = record()
    created = await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]])
    assert created["result"]["evidence_refs"][0] == "E1"
    if change == "scope":
        replace_observation(store, row.model_copy(update={"device": "OTHER"}))
    elif change == "epoch":
        with store.transaction() as tx:
            tx.record(CASE, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    else:
        [blob] = tmp_path.rglob(row.raw_output_refs[0].digest)
        blob.write_bytes(b"ALPHA beta gamma")
    result = await call("inspect_evidence", ref="E1")
    assert result["outcome"] in {"FAILED", "REJECTED"} and "result" not in result
    with store.transaction(write=False) as tx:
        assert not material_delivered(tx, CASE, actor)
