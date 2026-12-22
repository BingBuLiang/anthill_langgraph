"""Only search lines delivered on the wire count as raw material."""

import json

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_context_second_pass import fit, results
from test_p2_material_visibility import MARKER, READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, WAIT, diagnose
from test_runtime_p2a import ABSTAIN, finish

from anthill.evidence.search import search_locator_current
from anthill.host.budget import BudgetResource
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case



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
            return [("search_observations", {"purpose": "Locate matches.", "observations": [row.observation_id], "query": query})]
        if len(turns) == 3:
            [feedback] = ctx["projection"]["feedback"]
            outcome = feedback["result"]
            assert outcome["observation"] == saved[0].observation_id
            assert outcome["status"] == "OK"
            assert not {"observation_id", "match_locations", "blob_digest"} & outcome.keys()
            assert "scanned_range" not in outcome
            assert not outcome["truncated"]
            assert "text" not in outcome and "material_ref" not in outcome
            if query in MARKER:
                assert "budget" in outcome["meaning"]
                assert "not a citation or absence" in outcome["meaning"]
                [hit] = outcome["matches"]
                assert hit["line"] == 1 and "text" not in hit
                assert hit["raw_delivery"] == "ARCHIVE_DELIVERY_BUDGET"
                assert hit["read"] == {"observation": saved[0].observation_id, "lines": [1, 2]}
            else:
                assert not outcome["matches"] and outcome["search_complete"]
                assert outcome["meaning"] == (
                    "Search complete. No matching text was found in the entire archived output. "
                    "This does not establish the absence of the underlying network event."
                )
            return [("search_observations", {"purpose": "Locate matches.",
                "observations": [saved[0].observation_id], "query": query,
                "page": 0,
            })]
        if len(turns) == 4:
            [rejected] = ctx["projection"]["feedback"]
            assert rejected["outcome"] == "REJECTED" and rejected["reason_code"] == "INVALID_ACTION"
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
        assert page["scanned_range"] == [0, len((MARKER + "\n").encode())]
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


async def test_search_line_delivery_under_context_pressure(tmp_path):
    store = SQLiteDomainStore(tmp_path / "search-limit.db")
    record, call, context, actor, hooks = archive_case(store)
    record(data=b"header\nmatch " + b"x" * 40000 + b"\nfooter")
    await call("search_observations", query="match")
    initial = context()
    [hit] = results(initial)[0]["result"]["matches"]
    assert hit["text"] == "match " + "x" * 40000 + "\n"
    limited = fit(store, actor, initial, hooks["project"], len(json.dumps(initial)) - 20000)
    [hidden] = results(limited)[0]["result"]["matches"]
    assert "text" not in hidden and hidden["raw_delivery"] == "CONTEXT_LIMIT"
    assert hidden["read"] == hit["read"]
    assert not limited["projection"]["source_revision"]["presentation"]["resident"]
    await call("query_topology", presented=limited)
    with store.transaction(write=False) as tx:
        assert not material_delivered(tx, "case:access", actor)
    [retry] = results(context())[0]["result"]["matches"]
    assert retry == hit


async def test_search_receipts_require_exact_visible_line_and_source(tmp_path):
    store = SQLiteDomainStore(tmp_path / "search-receipts.db")
    record, call, context, actor, _ = archive_case(store)
    record(data=b"hit\nhit\n")
    record("O2", b"hit\n")
    await call("search_observations", observations=["O1", "O2"], query="hit")
    view = context()
    message = view["projection"]["native_history"][-1]
    action = json.loads(message["content"])
    first, second, other = action["result"]["matches"]
    assert [hit["read"]["observation"] for hit in (first, second, other)] == ["O1", "O1", "O2"]
    first.pop("text")
    other["text"] = "bad\n"
    message["content"] = json.dumps(action)
    await call("query_topology", presented=view)
    with store.transaction(write=False) as tx:
        assert material_delivered(tx, "case:access", actor) == {"window:O1:4:8"}


async def test_search_wire_reuses_cli_prefix_and_records_tail(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "wire.db")
    wires = []
    prefix = "HRP first\n".ljust(8191, "x") + "\n"
    tail = "  HRP second HRP\r\n"
    capture = prefix + tail + "not delivered"
    limit = len((prefix + tail).encode())

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        [action] = ctx["projection"]["feedback"]
        result = action["result"]
        if n == 2:
            assert result["text"] == prefix
            return [("search_observations", {"purpose": "Locate matches.", "observations": ["O1"], "query": "HRP"})]
        if n == 3:
            first, last = result["matches"]
            assert first["line"] == 1 and "text" not in first
            assert first["read"] == {"observation": "O1", "lines": [1, 2]}
            assert last["line"] == 3 and last["text"] == tail
            assert str(wires[-1]).count("HRP first") == 1
            assert "not delivered" not in str(wires[-1])
            for field in ("_search_windows", "scanned_range", "match_range", "line_byte_range"):
                assert field not in str(wires[-1])
            assert result["matches"][1]["read"] == {"observation": "O1", "lines": [2, 4]}
            return [("record_evidence", {"observation_id": "O1", "line_ranges": [[3, 3]]})]
        if n == 4:
            assert result["evidence_refs"] == ["E1"]
            return [ABSTAIN]
        return [finish([action])]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": capture}},
        quotas={BudgetResource.NETWORK_READ: 1, BudgetResource.MODEL_RAW_BYTES: limit},
        submitted=wires,
    )
    assert reads == [("EXAMPLE", "ip addr")]
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE)[1].used[BudgetResource.MODEL_RAW_BYTES] == limit
