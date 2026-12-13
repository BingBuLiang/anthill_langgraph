"""Real archive search, recovery, transaction and projection boundaries."""

from hashlib import sha256
from itertools import permutations

import pytest
from archive_fixture import archive_case

from anthill.evidence.observation_records import RawOutputRef
from anthill.evidence.receipts import Receipt, retained_span_id
from anthill.host.decision_sources import material_delivered
from anthill.host.resources import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.workbench.working_set import select_working_set

CASE = "case:access"


@pytest.mark.parametrize("enabled", [True, False])
async def test_unconfirmed_retry_overlap_and_exact_coverage(tmp_path, enabled):
    store = SQLiteDomainStore(tmp_path / "retry.db")
    record, call, context, actor, hooks = archive_case(
        store, enabled=enabled, quotas={Budget.MODEL_RAW_BYTES: 12},
    )
    row = record(stderr=b"private diagnostics")
    pins = {}
    for bounds, cost in [((2, 7), 5), ((2, 7), 5), ((9, 12), 8), ((0, 10), 12), ((1, 11), 12)]:
        event = await call(byte_range=bounds)
        assert event["outcome"] == "EXECUTED", event
        result = event["result"]
        assert result["text"].encode() == b"alpha beta gamma"[slice(*bounds)]
        pin = result["material_ref"]
        if bounds in pins:
            assert result["reused"] and pin == pins[bounds]
        pins[bounds] = pin
        with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
            span = tx.span(CASE, pin)
            assert (span.start_byte, span.end_byte) == bounds
            assert span.slice_digest == sha256(result["text"].encode()).hexdigest()
            assert span.blob_digest == row.raw_output_refs[0].digest and span.stream == "stdout"
            ledger = tx.budget(CASE, "execution")[1]
            assert ledger.used[Budget.MODEL_RAW_BYTES] == cost and not ledger.reservations
            assert not material_delivered(tx, CASE, actor)
            assert hooks["resolve"](tx, CASE, actor, pin) is None
        prepared = context()["workbench"]
        assert pin in prepared["material_refs"] and "private diagnostics" not in str(prepared)
        if enabled:
            assert [w["text"] for w in prepared["evidence_working_set"]] == [result["text"]]
    assert (await call(byte_range=(11, 13)))["reason_code"] == "BUDGET_EXHAUSTED"
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE, "execution")[1].used[Budget.ARCHIVE_SCAN_BYTES] == 4 * 16
        assert len(tx.spans(CASE)) == 4
        assert not material_delivered(tx, CASE, actor)


async def test_same_blob_different_observations_and_cases_are_independent(tmp_path):
    store = SQLiteDomainStore(tmp_path / "separate.db")
    pins = set()
    for case_id in (CASE, "case:second"):
        record, call, _, actor, hooks = archive_case(store, case_id)
        for oid in ("obs:one", "obs:two"):
            record(oid=oid)
            event = await call(observation_ids=[oid])
            pin = event["result"]["material_ref"]
            assert pin not in pins
            pins.add(pin)
        with store.transaction(write=False) as tx:
            assert tx.budget(case_id, "execution")[1].used[Budget.MODEL_RAW_BYTES] == 32
            assert len(tx.spans(case_id)) == 2
            assert all(hooks["resolve"](tx, case_id, actor, ref) is None for ref in pins)


async def test_utf8_boundaries_retry_and_incomplete_coverage(tmp_path):
    store = SQLiteDomainStore(tmp_path / "utf8.db")
    record, call, _, _, _ = archive_case(store)
    record(data="甲乙丙".encode(), truncated=True)
    bad = await call(byte_range=(1, 6))
    assert bad["result"] == {"status": "FAILED", "reason_code": "ARCHIVE_INVALID_UTF8_RANGE"}
    with store.transaction(write=False) as tx:
        assert not tx.spans(CASE) and not tx.budget(CASE, "execution")[1].reservations
    good = await call(byte_range=(3, 6))
    assert good["result"]["text"] == "乙"
    absent = (await call("search_evidence", query="丁"))["result"]
    assert absent["truncated"] and absent["match_locations"] == []
    assert "not a citation or absence" in absent["meaning"]
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE, "execution")[1].used[Budget.MODEL_RAW_BYTES] == 3


async def test_search_overlap_cursor_and_actual_read_budget(tmp_path):
    store = SQLiteDomainStore(tmp_path / "pages.db")
    record, call, _, actor, _ = archive_case(store)
    record(data=b"a" * 17)
    result = (await call("search_evidence", query="aaa"))["result"]
    cursor = result["next_cursor"]
    assert cursor and "text" not in result and "material_ref" not in result
    for args in ({"query": "aa"}, {"query": "aaa", "byte_range": [0, 12]}):
        assert (await call("search_evidence", cursor=cursor, **args))["reason_code"] == "POLICY_DENIED"
    page = (await call("search_evidence", query="aaa", cursor=cursor))["result"]
    assert page["next_cursor"] is None
    assert [m["match_range"] for m in result["match_locations"] + page["match_locations"]] == [
        [i, i + 3] for i in range(15)
    ]
    with store.transaction() as tx:
        assert tx.budget(CASE, "execution")[1].used[Budget.ARCHIVE_SCAN_BYTES] == 34
        assert not material_delivered(tx, CASE, actor)
        tx.mark_evidence_invalid(CASE, "ev:obs:1:raw-cli", "withdrawn")
    assert (await call("search_evidence", query="aaa", cursor=cursor))["reason_code"] == "POLICY_DENIED"


async def test_span_retention_limit_never_grants_a_new_pin(tmp_path):
    store = SQLiteDomainStore(tmp_path / "capacity.db")
    record, call, _, actor, _ = archive_case(store)
    record(data=b"a" * 12)
    for i in range(8):
        assert (await call(byte_range=[i, i + 1]))["result"]["material_ref"].startswith("span:")
    full = (await call(byte_range=[8, 9]))["result"]
    assert full["retention"] == "SPAN_RETENTION_LIMIT" and "material_ref" not in full
    with store.transaction(write=False) as tx:
        assert len(tx.spans(CASE)) == 8 and not material_delivered(tx, CASE, actor)


def window(oid, data, start, end, turn=1):
    digest = sha256(data).hexdigest()
    raw = RawOutputRef(stream="stdout", digest=digest, captured_bytes=len(data), capture_complete=True)
    receipt = Receipt(CASE, oid, "stdout", start, end, digest, sha256(data[start:end]).hexdigest(),
                      raw, "MATCH", ("cfg", "state"), 1)
    return receipt, {**receipt.audit(oid), "text": data[start:end].decode(),
                     "evidence_ref": retained_span_id(receipt)}, turn


@pytest.mark.parametrize("length", [2048, 2049, 2832, 4096, 13396, 32769])
def test_working_set_exact_duplicates_and_union_coverage(length):
    data = b"x" * length
    rows = [window("obs:1", data, 0, 100), window("obs:1", data, 50, length)]
    selected = select_working_set(rows + rows, fits=lambda _: True)
    assert [(w["start_byte"], w["end_byte"]) for w in selected] == [(0, 100), (100, length)]
    assert "".join(w["text"] for w in selected).encode() == data
    assert selected[0]["evidence_ref"] == rows[0][1]["evidence_ref"] and "evidence_ref" not in selected[1]


def test_scp_capacity_choice_and_wire_order_are_stable_under_permutation():
    items = [window("obs:" + name, b"same", 0, 4) for name in "cba"]
    for order in permutations(items):
        chosen = select_working_set(order, fits=lambda rows: len(rows) <= 2)
        assert [w["observation_id"] for w in chosen] == ["obs:a", "obs:b"]


def test_scp_capacity_preserves_utf8_recency_and_disjoint_ranges():
    newest = window("obs:new", "甲乙丙".encode(), 0, 9, turn=3)
    old = window("obs:old", b"abc", 0, 3)
    selected = select_working_set([old, newest], fits=lambda rows: sum(len(w["text"].encode()) for w in rows) <= 7)
    assert [(w["text"], w["end_byte"]) for w in selected] == [("甲乙", 6), ("a", 1)]
    assert all("evidence_ref" not in w for w in selected)
    assert select_working_set([old], fits=lambda _: False) == []
    assert select_working_set([old], fits=lambda _: True)[0]["text"] == "abc"
