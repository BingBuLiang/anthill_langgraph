"""Context v0.2 through the real Host/SDK with an offline HTTP transport."""

import json

from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import CASE, WAIT

from anthill.context.capacity import Measurement, measure_request
from anthill.context.checkpoint import checkpoint
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def test_complete_request_limits_and_estimate():
    body = {
        "model": "deepseek-flash",
        "messages": [{"role": "user", "content": "路径"}],
        "tools": [],
        "max_tokens": 4000,
        "tool_choice": "auto",
    }
    cost = measure_request(body, 32000, 4000, 999, None, planning=True)
    assert cost.size == len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
    assert cost.tokens == (cost.size + 2) // 3
    assert (cost.hard, cost.work) == (26000, 24000)
    for percent in (55, 70, 85):
        at = percent * 240
        assert Measurement(at, 1, 26000, 24000, 1, "test").reached(percent)
        assert not Measurement(at - 1, 1, 26000, 24000, 1, "test").reached(percent)
    assert not Measurement(26000, 1, 26000, 24000, 1, "test").blocked
    body["tools"].append({"description": '引号"和反斜线\\' * 100})
    assert measure_request(body, 32000, 4000, cost.size, None, planning=True).blocked


async def test_complete_batch_checkpoint_and_recall_without_sdk_archive(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "checkpoint.db")
    wires = []
    turns = []

    def count(messages, tools):
        assert tools
        if len(wires) == 2 and "history_index" not in messages[-1]["content"]:
            return 1900
        return 100

    def respond(ctx):
        n = len(wires)
        view = ctx["projection"]
        if n == 1:
            return [query(), ("inspect_evidence", {"ref": "E999"})]
        if n == 2:
            turns.append(view["feedback"][0]["turn"])
            return [query()]
        if n == 3:
            [record] = view["history_index"]
            assert record["turn"] == turns[0]
            assert [a["outcome"] for a in record["actions"]] == ["EXECUTED", "REJECTED"]
            assert [m["role"] for m in wires[-1]["messages"]] == [
                "system",
                "assistant",
                "tool",
                "user",
            ]
            return [("recall_context", {"purpose": "Recheck prior findings.", "ref": turns[0]})]
        if n == 4:
            assert view["history_index"][0]["turn"] == turns[0]
            assert view["feedback"][0]["result"]["ref"] == "T1"
            rows = view["feedback"][0]["result"]["actions"]
            calls = wires[1]["messages"][1]["tool_calls"]
            assert [(r["name"], r["arguments"]) for r in rows] == [
                (c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls
            ]
            assert rows[0]["result"] == json.loads(wires[1]["messages"][2]["content"])["result"]
            assert (
                rows[1]["reason_code"]
                == json.loads(wires[1]["messages"][3]["content"])["reason_code"]
            )
        return [WAIT]

    _, _, reads = await run_captures(
        store,
        monkeypatch,
        respond,
        {"EXAMPLE": {"ip addr": "unused"}},
        submitted=wires,
        provider_options={"provider_input_token_count": count},
    )
    assert not reads and len(wires) >= 4
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert checkpoint(tx, CASE, tx.execution(CASE)[0])["folded"] == turns
        assert len(tx.history(CASE, tx.execution(CASE)[0])[0][1]) == 2
        assert not material_delivered(tx, CASE, tx.execution(CASE)[0])


async def test_partial_window_and_explicit_continuation(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "partial.db")
    wires = []
    text = "路径abc\n" * 500
    calls = []

    def count(messages, tools):
        if len(wires) == 1 and any(
            len(json.loads(m["content"])["result"]["text"].encode()) > 2500
            for m in messages
            if m["role"] == "tool"
        ):
            return 8192
        return 100

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            result = ctx["projection"]["feedback"][0]["result"]
            assert 0 < len(result["text"].encode()) < len(text.encode())
            assert not result["output_complete"] and "end_byte" not in result
            assert result["continuation"]["byte_range"][0] == len(result["text"].encode())
            calls.append(result["text"])
            return [("read_observation", {**result["continuation"], "purpose": "Verify output."})]
        if n == 3:
            result = ctx["projection"]["feedback"][0]["result"]
            assert result["start_byte"] == len(calls[0].encode())
            assert calls[0] + result["text"] == text
        return [WAIT]

    _, _, reads = await run_captures(
        store,
        monkeypatch,
        respond,
        {"EXAMPLE": {"ip addr": text}},
        submitted=wires,
        provider_options={"provider_input_token_count": count},
    )
    assert len(reads) == 1 and len(wires) >= 3


async def test_capacity_retry_with_unchanged_references_and_history_directory(
    tmp_path, monkeypatch
):
    import httpx
    from test_provider_capacity import LIMIT

    store = SQLiteDomainStore(tmp_path / "retry.db")
    wires = []
    references = []

    def respond(ctx):
        n = len(wires)
        view = ctx["projection"]
        if n in (1, 2):
            return [query()]
        if n == 3:
            references.append(view["material_refs"])
            return httpx.Response(400, json={"error": LIMIT})
        if n == 4:
            assert view["material_refs"] == references[0]
            assert view["history_index"]
            assert len(json.dumps(wires[-1])) < len(json.dumps(wires[-2]))
            return [("recall_context", {"purpose": "Recheck prior findings.", "ref": "history"})]
        if n == 5:
            page = view["feedback"][0]["result"]
            assert page["ref"] == "history" and page["remaining"] == 0
            assert [r["ref"] for r in page["history"]] == ["T1", "T2"]
            assert page["history"][1]["actions"][0]["name"] == "query_topology"
        return [WAIT]

    result, _, reads = await run_captures(
        store,
        monkeypatch,
        respond,
        {"EXAMPLE": {"ip addr": "unused"}},
        submitted=wires,
    )
    assert result.termination["reason_code"] == "GLOBAL_QUIESCENCE"
    assert len(wires) >= 5 and not reads


async def test_oversize_evidence_stays_index_only_until_explicitly_restored(tmp_path):
    from anthill.context.checkpoint import prepare
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "prefix.db")
    record, call, context, actor, hooks = archive_case(store)
    data = ("路" * 1000 + "\n").encode()
    case = record(data=data).case_id
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]])
    initial = context()
    assert initial["projection"]["material_refs"] == ["E1"]

    def cost(view):
        size = len(json.dumps(view, ensure_ascii=False).encode())
        return Measurement(size, size, limit, limit, 99999, "test")

    limit = 99999
    limit = cost(initial).size - 800
    with store.transaction() as tx:
        prepared = prepare(tx, case, actor, initial, hooks["project"], cost)
    assert context()["projection"]["material_refs"] == ["E1"]
    from anthill.context.projection import model_input

    view = model_input(prepared)["projection"]
    assert not view.get("evidence_bodies") and not view["material_refs"]
    assert view["evidence_index"][0]["consumption"] == "INDEX_ONLY"
    assert view["evidence_index"][0]["referenceable"] is False
    [missing] = view["undelivered"]
    assert missing == {"ref": "E1", "reason": "CONTEXT_LIMIT", "byte_range": [0, len(data)],
                       "inspect_evidence": {"ref": "E1"}}
    result = await call("inspect_evidence", presented=prepared, **missing["inspect_evidence"])
    assert result["result"]["text"].encode() == data
    with store.transaction(write=False) as tx:
        assert not material_delivered(tx, case, actor)
        assert "segments" not in checkpoint(tx, case, actor)
    complete = context()
    assert "E1" in complete["projection"]["material_refs"]
    await call("query_topology", presented=complete)
    with store.transaction(write=False) as tx:
        assert "E1" in material_delivered(tx, case, actor)


async def test_multiple_oversize_spans_preserve_each_restore_target(tmp_path):
    from anthill.context.checkpoint import prepare
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "large-batch.db")
    record, call, context, actor, hooks = archive_case(store)
    case = record(data=b"a" * 3999 + b"\n" + b"b" * 4000).case_id
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1], [2, 2]])

    def cost(candidate):
        view = candidate["projection"]
        assert all("partial_for" not in row for row in view.get("evidence_bodies", ()))
        tokens = 2000 if view.get("evidence_bodies") else 100
        return Measurement(tokens, len(json.dumps(candidate)), 1000, 1000, 99999, "test")

    initial = context()
    with store.transaction() as tx:
        reduced = prepare(tx, case, actor, initial, hooks["project"], cost)
    assert set(context()["projection"]["material_refs"]) == {"E1", "E2"}
    view = reduced["projection"]
    assert not view["material_refs"] and not view.get("evidence_bodies")
    assert [(r["inspect_evidence"]["ref"], r["byte_range"]) for r in view["undelivered"]] == [
        ("E1", [0, 4000]), ("E2", [4000, 8000]),
    ]


async def test_no_gain_cache_and_durable_eviction(tmp_path):
    from anthill.context.checkpoint import prepare
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "retained.db")
    record, call, context, actor, hooks = archive_case(store)
    data = b"original-value" * 150 + b"\n"
    case = record(data=data).case_id
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]])
    await call("query_topology", presented=context())
    initial = context()
    counts = []

    def no_gain(view):
        counts.append(view)
        return Measurement(900, 1000, 1100, 1000, 99999, "test")

    with store.transaction() as tx:
        assert prepare(tx, case, actor, initial, hooks["project"], no_gain) == initial
        assert len(counts) > 1
        counts.clear()
        assert prepare(tx, case, actor, initial, hooks["project"], no_gain) == initial
        assert len(counts) == 1

    def hard_limit(view):
        size = len(json.dumps(view))
        tokens = 1200 if "original-value" in str(view) else 500
        return Measurement(tokens, size, 1100, 1000, 99999, "test")

    with store.transaction() as tx:
        compact = prepare(tx, case, actor, initial, hooks["project"], hard_limit)
    from anthill.context.projection import model_input
    [entry] = model_input(compact)["projection"]["evidence_index"]
    assert entry["consumption"] == "PREVIOUSLY_DELIVERED" and entry["referenceable"]
    assert "original-value" not in str(compact)
    assert "original-value" in str(context())
    await call("query_topology", presented=compact)
    assert "original-value" not in str(context())
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert "exits" not in checkpoint(tx, case, actor)
        assert "E1" in material_delivered(tx, case, actor)
    await call("inspect_evidence", ref="E1", presented=context())
    assert "original-value" in str(context())


async def test_history_directory_has_stable_pages(tmp_path):
    from tests.archive_fixture import archive_case

    _, call, context, _, _ = archive_case(SQLiteDomainStore(tmp_path / "pages.db"))
    for _ in range(10):
        await call("query_topology")
    await call("recall_context", ref="history")

    def latest():
        return json.loads(context()["projection"]["native_history"][-1]["content"])["result"]

    first = latest()
    assert first["remaining"] == 2
    await call("recall_context", ref="history", cursor=first["next_cursor"])
    last = latest()
    assert last["remaining"] == 0 and len(last["history"]) == 2
    turns = first["history"] + last["history"]
    assert [r["ref"] for r in turns] == [f"T{i}" for i in range(1, 11)]
    assert all(r["actions"][0]["name"] == "query_topology" for r in turns)


def test_unmeasured_profile_and_non_improving_hard_limit():
    import pytest
    from anthill.host.exceptions import ModelCallFailed

    with pytest.raises(ModelCallFailed, match="INPUT_COUNT_UNAVAILABLE"):
        measure_request({"model": "unknown"}, 32000, 4000, 999, None, planning=True)
    oversized = Measurement(900, 1100, 1100, 1000, 1000, "test")
    assert not Measurement(800, 1100, 1100, 1000, 1000, "test").improves(oversized)
    assert Measurement(900, 1000, 1100, 1000, 1000, "test").improves(oversized)


async def test_large_rejected_arguments_round_trip_without_reexecution(tmp_path):
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "fragment.db")
    _, call, context, actor, _ = archive_case(store)
    args = {"purpose": "Check links.", "not_a_parameter": "好多行\n" * 1300}
    action = await call("query_topology", **args)
    assert action["outcome"] == "REJECTED"
    turn = action["turn"]
    pages = []
    cursor = {}
    for _ in range(10):
        await call("recall_context", ref=turn, **cursor)
        message = context()["projection"]["native_history"][-1]
        page = json.loads(message["content"])["result"]
        pages.extend(page["actions"])
        if "next_cursor" not in page:
            break
        cursor = {"cursor": page["next_cursor"]}
    assert len(pages) > 2 and not page["remaining"]
    restored = json.loads("".join(part["json_fragment"] for part in pages if part.get("item") == 0))
    assert restored["arguments"] == args
    assert restored["reason_code"] == action["reason_code"]
    with store.transaction(write=False) as tx:
        actions = tx.actor_events("case:access", actor, kinds=("action",))
        assert sum(row["name"] == "query_topology" for _, row in actions) == 1


async def test_blocked_candidate_never_replaces_boundary(tmp_path):
    import pytest
    from anthill.context.checkpoint import prepare
    from anthill.host.exceptions import ModelCallFailed
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "blocked.db")
    record, call, context, actor, hooks = archive_case(store)
    case = record(data=b"secret-material" * 100).case_id
    await call(byte_range=[0, 1500])
    initial = context()

    def impossible(view):
        size = len(json.dumps(view))
        return Measurement(size, size, 1, 1, 1, "test")

    with store.transaction() as tx:
        with pytest.raises(ModelCallFailed, match="CONTEXT_BLOCKED"):
            prepare(tx, case, actor, initial, hooks["project"], impossible)
        assert not list(tx.actor_events(case, actor, kinds=("context_checkpoint",)))
        [(_, blocked)] = tx.actor_events(case, actor, kinds=("context_blocked",))
        assert blocked["pending_materials"] == ["window:O1:0:1500"]
        assert not material_delivered(tx, case, actor)
    assert context() == initial


async def test_fold_keeps_selected_span_and_explicit_reread_keeps_old_prefix(tmp_path):
    from anthill.context.checkpoint import prepare
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "acquisition.db")
    record, call, context, actor, hooks = archive_case(store)
    data = b"selected\n" + b"x" * 3991
    case = record(data=data).case_id
    read = await call(byte_range=[0, 4000])

    def cost(view):
        size = len(json.dumps(view))
        return Measurement(size, size, limit, limit, 999999, "test")

    initial = context()
    limit = len(json.dumps(initial)) - 1000
    with store.transaction() as tx:
        short = prepare(tx, case, actor, initial, hooks["project"], cost)
    prefix = json.loads(short["projection"]["native_history"][1]["content"])["result"]
    end = prefix["end_byte"]
    assert 9 < end < 4000 and prefix["text"].encode() == data[:end]
    assert prefix["remaining_ranges"] == [[end, 4000]]
    await call(byte_range=[0, 4000], presented=short)
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]], presented=context())
    initial = context()
    first, second, _ = [json.loads(m["content"])["result"]
                        for m in initial["projection"]["native_history"] if m["role"] == "tool"]
    assert second["text"].encode() == data
    assert first["restore"] == {"observation": "O1", "byte_range": [0, 4000]}
    assert "text" not in first

    def pressure(view):
        tokens = 850 - 150 * len(view["projection"].get("history_index", []))
        return Measurement(tokens, 10000, 1100, 1000, 999999, "test")

    with store.transaction() as tx:
        folded = prepare(tx, case, actor, initial, hooks["project"], pressure)
    assert folded == context()
    view = folded["projection"]
    assert view["history_index"][0]["turn"] == read["turn"]
    assert view["resident_material"][0]["text"].encode() == data
    assert not view.get("evidence_bodies") and "E1" in view["material_refs"]
    [span] = view["evidence_index"]
    assert span["version_ref"] == "E1" and span["byte_range"] == [0, 9]
    assert view["resident_material"][0]["text"].encode()[:9] == data[:9]
    await call("query_topology", presented=folded)
    with store.transaction(write=False) as tx:
        assert "E1" in material_delivered(tx, case, actor)
