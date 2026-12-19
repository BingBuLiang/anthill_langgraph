"""Real archive search, recovery, transaction and projection boundaries."""

from hashlib import sha256
from json import loads

import pytest

from anthill.host.history import material_delivered
from anthill.host.budget import BudgetResource as Budget
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case

CASE = "case:access"


async def test_unconfirmed_retry_overlap_and_exact_coverage(tmp_path):
    store = SQLiteDomainStore(tmp_path / "retry.db")
    record, call, context, actor, hooks = archive_case(
        store, quotas={Budget.MODEL_RAW_BYTES: 12},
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
            assert not tx.spans(CASE)
            assert (result["start_byte"], result["end_byte"]) == bounds
            assert result["_slice_digest"] == sha256(result["text"].encode()).hexdigest()
            assert result["_archive_digest"] == row.raw_output_refs[0].digest and result["stream"] == "stdout"
            ledger = tx.budget(CASE)[1]
            assert ledger.used[Budget.MODEL_RAW_BYTES] == cost and not ledger.reservations
            assert not material_delivered(tx, CASE, actor)
            assert hooks["resolve"](tx, CASE, actor, pin) is None
        prepared = context()["projection"]
        assert pin in prepared["material_refs"] and "private diagnostics" not in str(prepared)
        parts = {}
        for msg in prepared["native_history"]:
            if msg["role"] != "tool":
                continue
            value = loads(msg["content"])["result"]
            for piece in ([value] if "text" in value else value.get("text_segments", ())):
                start, end = piece["byte_range"]
                assert not parts.keys() & set(range(start, end))
                parts.update(enumerate(piece["text"].encode(), start))
        assert bytes(parts[i] for i in range(*bounds)) == result["text"].encode()
    assert (await call(byte_range=(11, 13)))["reason_code"] == "BUDGET_EXHAUSTED"
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE)[1].used[Budget.ARCHIVE_SCAN_BYTES] == 4 * 16
        assert not tx.spans(CASE)
        assert not material_delivered(tx, CASE, actor)


async def test_exact_native_restore_replays_trace_with_explicit_reread(tmp_path):
    import json
    import os
    import sqlite3
    from pathlib import Path

    from anthill.case.records import CaseRecord
    from anthill.contracts.errors import PermissionDenied
    from anthill.evidence.raw_outputs import RawOutputStore

    path = os.environ.get("ANTHILL_Q1_REPLAY_DIR")
    args = {"lines": [2, 4]}
    data = b"one\ntwo\nthree\nfour\nfive\n"
    if path:
        run = Path(path).resolve()
        wire = json.loads((run / "sdk/0025-request.json").read_text())["body"]
        response = json.loads((run / "sdk/0025-response.json").read_text())["body"]
        call = response["choices"][0]["message"]["tool_calls"][0]["function"]
        assert call["name"] == "restore_evidence"
        legacy = json.loads(call["arguments"])
        [oid] = legacy.pop("observation_ids")
        # Only the immutable Q1 replay uses the old anchor/context selector.
        if "line" in legacy:
            line = legacy.pop("line")
            legacy["lines"] = [max(1, line - legacy.pop("before", 0)), line + legacy.pop("after", 0)]
        args = legacy
        with sqlite3.connect((run / "state.sqlite3").as_uri() + "?immutable=1", uri=True) as db:
            case = CaseRecord.model_validate_json(db.execute("select payload from cases").fetchone()[0])
            source = json.loads(db.execute("select payload from observations where observation_id=?", (oid,)).fetchone()[0])
        [ref] = [r for r in source["raw_output_refs"] if r["stream"] == "stdout"]
        data = RawOutputStore(run / "state.sqlite3.raw_outputs", case.case_id).read_capture(
            ref["digest"], ref["captured_bytes"], account=lambda _: None,
        )
        historical = [
            row["result"]["text"]
            for entry in wire["messages"] if entry["role"] == "tool"
            for row in (json.loads(entry["content"]),)
            if row.get("name") == "restore_evidence" and row.get("result", {}).get("observation_id") == oid
            and "text" in row["result"]
        ][-1]
        assert ("CORE_SW_02" in case.task.readable_devices)
        with pytest.raises(PermissionDenied, match="EXCLUDED_FAULT_TARGET"):
            case.task.require_fault_targets(["CORE_SW_02"])

    store = SQLiteDomainStore(tmp_path / "exact-replay.db")
    record, call, context, actor, hooks = archive_case(store)
    record(data=data)
    first = (await call(**args))["result"]
    assert isinstance(first, dict)
    if path:
        assert first["text"] == historical
    visible = context()
    current = visible["projection"]
    assert "result" not in current["feedback"][0]
    assert current["feedback"][0]["native_tool_call_id"] == current["native_history"][-1]["tool_call_id"]
    assert current["material_refs"] == [first["material_ref"]]
    repeated = (await call(presented=visible, **args))["result"]
    assert isinstance(repeated, dict)
    assert repeated["status"] == "OK" and repeated["text"] == first["text"]
    assert repeated["material_ref"] == first["material_ref"] and repeated["reused"]
    assert visible["readable_devices"] == ["CE"] and visible["excluded_fault_targets"] == []
    visible = context()
    assert visible == context()
    latest = loads(visible["projection"]["native_history"][-1]["content"])
    assert latest["result"]["text"] == first["text"]
    await call("query_topology", presented=visible)
    from anthill.context.checkpoint import checkpoint

    with store.transaction(write=False) as tx:
        state = checkpoint(tx, CASE, actor)
        state["exits"] = [first["material_ref"]]
        visible = context()
        visible["projection"] = hooks["project"](
            tx, CASE, actor, tx.history(CASE, actor), events=[], state=state,
        )
    past = loads(visible["projection"]["native_history"][1]["content"])["result"]
    assert "text" not in past and past["restore"] == {
        "observation": first["observation_id"], "byte_range": [first["start_byte"], first["end_byte"]],
    }
    with store.transaction(write=False) as tx:
        assert tx.history(CASE, actor)[0][1][0]["result"]["text"] == first["text"]
    restored = (await call(presented=visible, **args))["result"]
    assert restored["text"] == first["text"]
    with store.transaction(write=False) as tx:
        assert material_delivered(tx, CASE, actor) == {first["material_ref"]}
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.EVIDENCE_ACCESS] == 4
        assert ledger.used[Budget.ARCHIVE_SCAN_BYTES] == len(data)
        assert ledger.used[Budget.MODEL_RAW_BYTES] == len(first["text"].encode())


async def test_same_blob_different_observations_and_cases_are_independent(tmp_path):
    store = SQLiteDomainStore(tmp_path / "separate.db")
    pins = set()
    for case_id in (CASE, "case:second"):
        record, call, _, actor, hooks = archive_case(store, case_id)
        for oid in ("O1", "O2"):
            record(oid=oid)
            event = await call(observation=oid)
            pin = event["result"]["material_ref"]
            assert (case_id, pin) not in pins
            pins.add((case_id, pin))
        with store.transaction(write=False) as tx:
            assert tx.budget(case_id)[1].used[Budget.MODEL_RAW_BYTES] == 32
            assert not tx.spans(case_id)
            assert all(hooks["resolve"](tx, case_id, actor, ref) is None for case, ref in pins if case == case_id)


async def test_utf8_boundaries_retry_and_incomplete_coverage(tmp_path):
    store = SQLiteDomainStore(tmp_path / "utf8.db")
    record, call, _, _, _ = archive_case(store)
    record(data="甲乙丙".encode(), truncated=True)
    bad = await call(byte_range=(1, 6))
    result = bad["result"]
    assert result["status"] == "FAILED" and result["reason_code"] == "ARCHIVE_INVALID_UTF8_RANGE"
    [issue] = result["errors"]
    assert issue["field"] == "byte_range" and issue["code"] == result["reason_code"]
    assert issue["guidance"] and "text" not in result and "material_ref" not in result
    with store.transaction(write=False) as tx:
        assert not tx.spans(CASE) and not tx.budget(CASE)[1].reservations
    good = await call(byte_range=(3, 6))
    assert good["result"]["text"] == "乙"
    absent = (await call("search_observations", query="丁"))["result"]
    assert absent["truncated"] and absent["match_locations"] == []
    assert "not a citation or absence" in absent["meaning"]
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE)[1].used[Budget.MODEL_RAW_BYTES] == 3


async def test_search_overlap_cursor_and_actual_read_budget(tmp_path):
    store = SQLiteDomainStore(tmp_path / "pages.db")
    record, call, _, actor, _ = archive_case(store)
    record(data=b"a" * 17)
    result = (await call("search_observations", query="aaa"))["result"]
    cursor = result["next_cursor"]
    assert cursor and "text" not in result and "material_ref" not in result
    record(oid="O2", data=b"a" * 17)
    for args in ({"query": "aa"}, {"query": "aaa", "observations": ["O2"]}):
        rejected = await call("search_observations", cursor=cursor, **args)
        assert rejected["outcome"] == "REJECTED" and rejected["reason_code"] == "ARCHIVE_CURSOR_INVALID"
    extra = await call("search_observations", query="aaa", cursor=cursor, byte_range=[0, 12])
    assert extra["outcome"] == "REJECTED" and extra["reason_code"] == "INVALID_ACTION"
    page = (await call("search_observations", query="aaa", cursor=cursor))["result"]
    assert page["next_cursor"] is None
    assert [m["match_range"] for m in result["match_locations"] + page["match_locations"]] == [
        [i, i + 3] for i in range(15)
    ]
    with store.transaction() as tx:
        assert tx.budget(CASE)[1].used[Budget.ARCHIVE_SCAN_BYTES] == 34
        assert not material_delivered(tx, CASE, actor)
        tx.record(CASE, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    stale = await call("search_observations", query="aaa", cursor=cursor)
    assert stale["outcome"] == "REJECTED" and stale["reason_code"] == "ARCHIVE_SOURCE_STALE"
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE)[1].used[Budget.ARCHIVE_SCAN_BYTES] == 34
        assert not tx.spans(CASE) and not material_delivered(tx, CASE, actor)


async def test_many_windows_are_durable_but_do_not_grant_delivery(tmp_path):
    store = SQLiteDomainStore(tmp_path / "capacity.db")
    record, call, _, actor, _ = archive_case(store)
    record(data=b"a" * 12)
    for i in range(12):
        assert (await call(byte_range=[i, i + 1]))["result"]["material_ref"] == f"window:O1:{i}:{i+1}"
    with store.transaction(write=False) as tx:
        assert not tx.observation_spans(CASE, "O1")
        assert len(tx.history(CASE, actor)) == 12
        assert not material_delivered(tx, CASE, actor)
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.MODEL_RAW_BYTES] == 12 and not ledger.reservations


async def test_first_window_is_stable_across_confirmed_pages(tmp_path):
    store = SQLiteDomainStore(tmp_path / "continuation.db")
    record, call, context, _, _ = archive_case(store)
    record(data=b"A" * 32768 + b"remaining")
    first = (await call())["result"]
    assert (first["start_byte"], first["end_byte"]) == (0, 32768)
    assert (await call())["result"]["material_ref"] == first["material_ref"]
    assert first["continuation"] == {"observation": "O1", "byte_range": [32768, 32777]}
    partial = (await call(presented=context()))["result"]
    assert partial["text"] == first["text"] and partial["_redelivered"]
    assert partial["continuation"] == first["continuation"]
    second = (await call(presented=context(), **first["continuation"]))["result"]
    assert second["start_byte"] == first["end_byte"]
    assert second["text"] == "remaining"
    assert second["material_ref"] != first["material_ref"]
    done = (await call(presented=context()))["result"]
    assert done["status"] == "OK" and done["_redelivered"] and done["reused"]
    for key in ("text", "material_ref", "byte_range", "continuation"):
        assert done[key] == first[key]
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 1
        used = tx.budget(CASE)[1].used
        assert used[Budget.ARCHIVE_SCAN_BYTES] == 2 * 32777
        assert used[Budget.MODEL_RAW_BYTES] == 32777


def test_span_storage_preserves_limits_per_window_and_case(tmp_path):
    from anthill.contracts.errors import ContractViolation
    from anthill.evidence.pool import register_span
    from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES

    store = SQLiteDomainStore(tmp_path / "anchors.db")
    record, *_ = archive_case(store)
    data = b"x" * (MAX_WINDOW_BYTES * 9)
    raw, = record(data=data).raw_output_refs
    with store.transaction() as tx:
        for start in range(0, len(data), MAX_WINDOW_BYTES):
            span = register_span(tx, CASE, "O1", raw, start, data[start:start + MAX_WINDOW_BYTES])
        assert tx.retain_span(CASE, span) == (span, False)
        with pytest.raises(ContractViolation, match="SPAN_CONTENT_CONFLICT"):
            tx.retain_span(CASE, span.model_copy(update={"slice_digest": "f" * 64}))
        with pytest.raises(ContractViolation, match="EVIDENCE_SPAN_INVALID"):
            tx.retain_span("foreign", span)
        large = register_span(tx, CASE, "O1", raw, 0, data[:MAX_WINDOW_BYTES + 1])
        assert large.end_byte == MAX_WINDOW_BYTES + 1
        with pytest.raises(ContractViolation, match="EVIDENCE_SPAN_INVALID"):
            register_span(tx, CASE, "O1", raw, len(data), b"x")
    with store.transaction(write=False) as tx:
        assert len(tx.observation_spans(CASE, "O1")) == 10


async def test_empty_first_search_page_preserves_later_hit(tmp_path):
    store = SQLiteDomainStore(tmp_path / "later.db")
    record, call, context, _, _ = archive_case(store)
    row = record(data=b"x" * 109405 + b"VRRP", truncated=True)
    await call("search_observations", query="VRRP")
    first = loads(context()["projection"]["native_history"][-1]["content"])["result"]
    assert first["matches"] == [] and first["next_cursor"]
    assert "Search incomplete" in first["meaning"] and "Capture truncated" in first["meaning"]
    await call("search_observations", query="VRRP", cursor=first["next_cursor"])
    last = loads(context()["projection"]["native_history"][-1]["content"])["result"]
    assert last["matches"] and last["next_cursor"] is None
    assert "Capture truncated" in last["meaning"]
    with store.transaction(write=False) as tx:
        assert tx.observation(CASE, "O1") == row and not tx.spans(CASE)


async def test_truncated_line_continuation_ignores_visible_suffix(tmp_path):
    store = SQLiteDomainStore(tmp_path / "tail.db")
    record, call, context, _, _ = archive_case(store)
    record(data=b"x" * 32768 + b"tail\nother\n")

    async def read(**args):
        event = await call(presented=context(), **args)
        assert event is not None and event["outcome"] == "EXECUTED"
        result = event["result"]
        assert isinstance(result, dict)
        return result

    first = await read(lines=[1, 1])
    assert first["window_truncated"] and first["continuation"]["byte_range"] == [32768, 32773]
    await read(byte_range=[32768, 32770])
    second = await read(lines=[1, 1])
    assert second["text"] == first["text"] and second["_redelivered"]
    assert second["continuation"] == first["continuation"]
    await read(**second["continuation"])
    third = await read(lines=[1, 1])
    assert third["text"] == first["text"] and third["window_truncated"]
    assert third["continuation"] == first["continuation"]
    assert (await read())["text"] == first["text"]
    assert (await read(lines=[2, 2]))["text"] == "other\n"


async def test_reread_keeps_a_visible_middle_window(tmp_path):
    store = SQLiteDomainStore(tmp_path / "middle.db")
    record, call, context, _, _ = archive_case(store)
    record(data=b"x" * 65536 + b"tail\n")
    event = await call(lines=[1, 1])
    assert event and isinstance(first := event["result"], dict)
    await call(presented=context(), byte_range=[32768, 65536])
    event = await call(presented=context(), lines=[1, 1])
    assert event and isinstance(again := event["result"], dict)
    assert again["text"] == first["text"]
    assert again["continuation"] == first["continuation"]
    assert again["continuation"]["byte_range"] == [32768, 65536]


@pytest.mark.parametrize(("data", "args", "start", "stop"), [
    (b"x" * 20000, {}, 0, 20000),
    (b"a" * 32767 + "猫🐜".encode() * 2400, {}, 0, 49567),
    (b"prefix\n" + "🐜中".encode() * 11000, {"lines": [2, 2]}, 7, 77007),
    (b"a\n" * 250, {"lines": [10, 240]}, 18, 480),
    (b"x" * 32768, {}, 0, 32768),
    (b"x" * 32768 + b"\noutside", {"lines": [1, 1]}, 0, 32769),
])
async def test_explicit_continuations_reconstruct_exact_bytes(tmp_path, data, args, start, stop):
    store = SQLiteDomainStore(tmp_path / "pages.db")
    record, call, _, actor, _ = archive_case(store)
    record(data=data)
    parts = bytearray()
    while True:
        page = (await call(**args))["result"]
        a, b = page["byte_range"]
        assert a == start + len(parts) and 0 < b - a <= 32768
        assert page["text"].encode() == data[a:b]
        parts.extend(data[a:b])
        with store.transaction(write=False) as tx:
            scanned = tx.budget(CASE)[1].used[Budget.ARCHIVE_SCAN_BYTES]
            assert not material_delivered(tx, CASE, actor)
        cached = (await call(**args))["result"]
        assert cached["reused"] and not cached["_redelivered"]
        assert cached["text"] == page["text"]
        assert cached.get("continuation") == page.get("continuation")
        with store.transaction(write=False) as tx:
            assert tx.budget(CASE)[1].used[Budget.ARCHIVE_SCAN_BYTES] == scanned
        if "continuation" not in page:
            break
        args = page["continuation"]
        assert "lines" in args or "byte_range" in args
    assert parts == data[start:stop]


async def test_trimmed_first_page_never_satisfies_invalid_explicit_range(tmp_path):
    store = SQLiteDomainStore(tmp_path / "boundary.db")
    record, call, context, _, _ = archive_case(store)
    data = b"a" * 32767 + "界".encode() + b"tail"
    record(data=data)
    await call(byte_range=[0, 12])
    first = (await call(presented=context()))["result"]
    assert first["byte_range"] == [0, 32767] and not first["_redelivered"]
    assert first["continuation"]["byte_range"] == [32767, len(data)]
    invalid = (await call(byte_range=[0, 32768]))["result"]
    assert invalid["reason_code"] == "ARCHIVE_INVALID_UTF8_RANGE"
    again = (await call(presented=context()))["result"]
    assert again["reused"] and again["_redelivered"] and again["text"] == first["text"]


async def test_line_selection_across_byte_limit(tmp_path):
    store = SQLiteDomainStore(tmp_path / "mixed-limits.db")
    record, call, _, _, _ = archive_case(store)
    block = b"x" * 40000 + b"\n" + b"y\n" * 100 + b"last\n"
    record(data=block + b"outside\n")
    first = (await call(lines=[1, 102]))["result"]
    assert f"offset {len(block)} (exclusive)" in first["guidance"]
    assert first["continuation"] == {"observation": "O1", "byte_range": [32768, len(block)]}
    second = (await call(**first["continuation"]))["result"]
    assert (first["text"] + second["text"]).encode() == block
    assert "continuation" not in second and second["next_byte"] == len(block)


@pytest.mark.parametrize(("lines", "size"), [(221, 4005), (1000, 30000)])
async def test_full_line_selection_and_wire_delivery(tmp_path, lines, size):
    store = SQLiteDomainStore(tmp_path / "many.db")
    record, call, context, _, _ = archive_case(store)
    data = b"a\n" * (lines - 1) + b"z" * (size - 2 * (lines - 1))
    record(data=data)
    first = (await call(lines=[1, lines]))["result"]
    assert first["lines_read"] == [1, lines] and first["text"].encode() == data
    assert "continuation" not in first and first["next_byte"] is None
    view = context()
    delivered = loads(view["projection"]["native_history"][-1]["content"])
    assert delivered["result"]["text"] == first["text"]
    again = (await call(presented=view, lines=[1, lines]))["result"]
    assert again["reused"] and again["_redelivered"] and again["text"] == first["text"]
    assert (await call())["result"]["text"] == first["text"]
    with store.transaction(write=False) as tx:
        used = tx.budget(CASE)[1].used
        assert used[Budget.ARCHIVE_SCAN_BYTES] == used[Budget.MODEL_RAW_BYTES] == size


async def test_byte_range_limit_is_local_to_observation_reads(tmp_path):
    store = SQLiteDomainStore(tmp_path / "bounds.db")
    record, call, _, _, _ = archive_case(store)
    data = b"x" * 40000
    record(data=data)
    exact = (await call(byte_range=[123, 32891]))["result"]
    assert exact["text"].encode() == data[123:32891]
    assert exact["byte_range"] == [123, 32891]
    assert "Requested bytes complete" in exact["guidance"]
    for bounds in ([0, 32769], [39999, 40001]):
        invalid = (await call(byte_range=bounds))["result"]
        assert invalid["status"] == "ARCHIVE_RANGE_INVALID"
        assert invalid["max_window_bytes"] == 32768 and "text" not in invalid
