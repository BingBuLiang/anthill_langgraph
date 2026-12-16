"""Verified literal archive locations are not material receipts or new device reads."""

import pytest
from test_p2_material_visibility import MARKER, READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, WAIT, diagnose

from anthill.evidence.search import search_locator_current
from anthill.host.budget import BudgetResource
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore



@pytest.mark.parametrize("query", ("41 records", "not-in-this-capture"))
async def test_verified_search_locations_do_not_disclose_text_or_repeat_read(
    tmp_path, monkeypatch, query,
):
    store = SQLiteDomainStore(tmp_path / "search.db")
    replay = Replay()
    turns = []
    wires = []
    saved = []

    def respond(ctx):
        turns.append(ctx)
        if len(turns) == 1:
            return [READ]
        if len(turns) == 2:
            assert ctx["projection"]["feedback"][0]["result"]["raw_delivery"] == "ARCHIVE_DELIVERY_BUDGET"
            with store.transaction(write=False) as tx:
                [row] = tx.observations(CASE)
                saved.append(row)
            return [("search_observations", {"observations": [row.observation_id], "query": query})]
        if len(turns) == 3:
            [feedback] = ctx["projection"]["feedback"]
            outcome = feedback["result"]
            assert outcome["observation"] == saved[0].observation_id
            assert outcome["status"] == "OK"
            assert not {"observation_id", "match_locations", "blob_digest"} & outcome.keys()
            assert outcome["scanned_range"] == [0, len((MARKER + "\n").encode())]
            assert not outcome["truncated"]
            assert "not a citation or absence" in outcome["meaning"]
            assert "text" not in outcome and "material_ref" not in outcome
            if query in MARKER:
                [hit] = outcome["matches"]
                assert hit["line"] == 1
                assert hit["read"] == {"observation": saved[0].observation_id, "lines": [1, 2]}
            else:
                assert not outcome["matches"]
            return [("search_observations", {
                "observations": [saved[0].observation_id], "query": query,
                "cursor": "0.0." + "a" * 32,
            })]
        if len(turns) == 4:
            [rejected] = ctx["projection"]["feedback"]
            assert rejected["outcome"] == "REJECTED" and rejected["reason_code"] == "ARCHIVE_CURSOR_INVALID"
        assert MARKER not in str(ctx)
        return [WAIT]

    await diagnose(
        store, monkeypatch, respond, environment=replay.environment(), host_policy=READ_POLICY,
        # No first-window allowance: searching must still return positions, never raw text.
         allow_model_raw_output=True,
        quotas={BudgetResource.NETWORK_READ: 1, BudgetResource.MODEL_RAW_BYTES: 0}, submitted=wires,
    )
    assert len(turns) >= 4 and replay.reads == 1
    assert MARKER not in str(wires)
    with store.transaction(write=False) as tx:
        actor = turns[0]["instance_handle"]
        assert not any(ref.startswith("span:") for ref in material_delivered(tx, CASE, actor))
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.ARCHIVE_SCAN_BYTES] == (
            saved[0].raw_output_refs[0].captured_bytes
        )
        assert ledger.used.get(BudgetResource.MODEL_RAW_BYTES, 0) == 0
        assert not tx.spans(CASE) and not ledger.reservations
    # The receipt for a still-visible locator is not permission to recover a stale source.
    with store.transaction() as tx:
        pointer = turns[2]["projection"]["feedback"][0]
        assert "blob_digest" not in pointer["result"]
        page = tx.actions(CASE, pointer["turn"])[pointer["ordinal"]]["result"]
        assert page["matching"] == "literal" and page["observation_id"] == saved[0].observation_id
        if query in MARKER:
            [location] = page["match_locations"]
            start = MARKER.index(query)
            assert location["match_range"] == [start, start + len(query)]
        else:
            assert page["match_locations"] == []
        assert search_locator_current(tx, CASE, page)
        tx.record(CASE, kind="runtime_epochs", config_epoch="other-deployment", state_epoch=None)
        assert not search_locator_current(tx, CASE, page)
