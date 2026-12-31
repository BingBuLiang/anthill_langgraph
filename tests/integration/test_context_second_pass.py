"""Context v0.2 invariants through committed actions, projections and offline SDK requests."""

import json

import httpx
import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_evidence_lifecycle import SCOPING, select
from test_provider_capacity import LIMIT
from test_runtime_evaluation import CASE, GDA, WAIT

from anthill.context.capacity import Measurement
from anthill.context.checkpoint import checkpoint, prepare
from anthill.context.observation import visible_observations
from anthill.context.projection import model_input
from anthill.host.budget import BudgetResource as Budget
from anthill.host.exceptions import ModelCallFailed
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case


def results(context):
    return [
        json.loads(msg["content"])
        for msg in context["projection"]["native_history"]
        if msg["role"] == "tool"
    ]


def fit(store, actor, context, project, limit, **options):
    def cost(view):
        size = len(json.dumps(view, ensure_ascii=False).encode())
        return Measurement(size, size, limit, limit, 999999, "test")

    with store.transaction() as tx:
        return prepare(tx, "case:access", actor, context, project, cost, **options)


def test_only_confirmed_normal_observations_omit_status():
    locator = {"observation_id": "O1", "device": "A", "command": "ip addr"}
    normal = {"status": "SUCCEEDED", "raw_archive_status": "AVAILABLE",
              "truncated": False, "cli_status": "OUTPUT_PRESENT"}
    for changes in ({}, {"status": "FAILED"}, {"status": "TIMED_OUT"},
                    {"cli_status": "COMMAND_ERROR"}, {"raw_archive_status": "UNAVAILABLE"},
                    {"truncated": True}, {"cli_status": None}, {"raw_archive_status": None}):
        state = {k: v for k, v in (normal | changes).items() if v is not None}
        item = dict(locator, **state, operation="READ_CLI", collected_at="internal")
        assert visible_observations([item], []) == [locator | state if changes else locator]


def test_delivered_version_survives_hidden_index_source():
    locator = {"observation_id": "O1", "device": "A", "command": "ip addr"}
    version = {"observed_at": "2026-12-20T16:21:21Z"}
    rows = [dict(locator, version_ref="E1", version=version, referenceable=True),
            dict(locator, version_ref="E2", version_in="E1", coverage="PARTIAL", referenceable=True)]
    manifest = {"evidence_states": ["INDEX_ONLY", "PREVIOUSLY_DELIVERED"]}
    projection = {"evidence_index": rows, "source_revision": {"presentation": manifest}}
    view = model_input({"events": [], "projection": projection})["projection"]
    first, second = view["evidence_index"]
    assert first == dict(locator, version_ref="E1", consumption="INDEX_ONLY", referenceable=False)
    assert second == dict(locator, version_ref="E2", version=version, coverage="PARTIAL",
                          consumption="PREVIOUSLY_DELIVERED", referenceable=True)
    assert rows[0]["version"] == version and rows[1]["version_in"] == "E1"


def test_observation_ranges_do_not_mix_streams():
    rows = [{"observation_id": "O1"}, {"observation_id": "O2", "source_in": "O1"}]
    resident = [
        ["O1", "stdout", 0, 4, "window:O1:0:4"],
        ["O1", "stderr", 4, 9, "E2"],
        ["O2", "stderr", 0, 4, "E3"],
    ]
    assert visible_observations(rows, resident) == [
        {"observation_id": "O1", "visible_ranges": [[0, 4]]}, rows[1],
    ]


async def test_visible_ranges_follow_live_stdout_per_observation(tmp_path):
    store = SQLiteDomainStore(tmp_path / "ranges.db")
    record, call, context, *_ = archive_case(store)
    raw = b"first\nsecond\nthird\n"
    case = record(data=raw, stderr=raw).case_id
    record("O2", data=raw)

    def ranges():
        original = context()
        rows = model_input(original)["projection"]["observation_summary"]
        assert all("visible_ranges" not in r for r in original["projection"]["observation_summary"])
        return {r["observation_id"]: r.get("visible_ranges") for group in rows.values() for r in group}

    assert ranges() == {"O1": None, "O2": None}
    await call(byte_range=[13, len(raw)])
    await call(byte_range=[2, 7])
    await call(byte_range=[5, 9])
    await call(observation="O2", byte_range=[0, 2])
    assert ranges() == {"O1": [[2, 9], [13, len(raw)]], "O2": [[0, 2]]}
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 2]])
    current = context()
    assert results(current)[2]["result"]["text"].encode() == raw[5:9]
    assert [b["byte_range"] for b in current["projection"]["evidence_bodies"]] == [
        [2, 5], [0, 2], [9, 13],
    ]
    assert "E1" in current["projection"]["material_refs"]
    assert ranges() == {"O1": [[0, len(raw)]], "O2": [[0, 2]]}
    with store.transaction() as tx:
        tx.record(case, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    assert ranges() == {"O1": None, "O2": None}


async def test_retry_reserves_only_its_own_delivery(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "retry.db")
    raw = "sample" + "x" * 1994
    gda = []

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            if not ctx["projection"]["feedback"]:
                return [read("ip addr")]
            if ctx["projection"]["feedback"][0]["name"] == "read_cli":
                return [select([1, 1])]
            return [("handoff", {"receiver": GDA, "references": ["E1"]})]
        gda.append(ctx["projection"])
        if len(gda) == 1:
            return httpx.Response(400, json={"error": LIMIT})
        return [WAIT]

    result, _, _ = await run_captures(
        store,
        monkeypatch,
        respond,
        {"EXAMPLE": {"ip addr": raw}},
        root=SCOPING,
        quotas={Budget.MODEL_RAW_BYTES: 5100, Budget.NETWORK_READ: 1},
    )
    assert len(gda) >= 2, result.termination
    assert gda[0]["evidence_bodies"][0]["text"] == raw
    assert not gda[1].get("evidence_bodies")
    assert gda[1]["evidence_index"][0]["consumption"] == "INDEX_ONLY"
    assert gda[1]["evidence_index"][0]["referenceable"] is False
    assert gda[0]["observation_summary"]["EXAMPLE"][0]["visible_ranges"] == [[0, len(raw)]]
    assert "visible_ranges" not in gda[1]["observation_summary"]["EXAMPLE"][0]
    with store.transaction(write=False) as tx:
        requests = [
            e["payload"]
            for e in tx.diagnosis_events(CASE)
            if e["kind"] == "provider_request" and e["payload"]["actor"] == tx.execution(CASE)[0]
        ]
        full, retry = [event["presentation"] for event in requests[:2]]
        assert full["resident"] == [["O1", "stdout", 0, 2000, "E1"]]
        assert retry["resident"] == []
        assert retry["outstanding"] == [
            {"ref": "E1", "reason": "CONTEXT_LIMIT", "byte_range": [0, 2000],
             "inspect_evidence": {"ref": "E1"}}
        ]
        assert full["input_digest"] != retry["input_digest"]
        receipts = [event for _, event in tx.actor_events(CASE, tx.execution(CASE)[0], kinds=("material_delivered",))]
        assert not any(event.get("raw_spans") for event in receipts)
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.MODEL_RAW_BYTES] == 2000
        assert (
            sum(row.get(Budget.MODEL_RAW_BYTES, 0) for row in ledger.reservations.values()) == 2000
        )


async def test_search_and_nested_recall_preserve_coverage(tmp_path):
    store = SQLiteDomainStore(tmp_path / "search.db")
    record, call, context, *_ = archive_case(store)
    record(truncated=True)
    first = await call("search_observations", query="beta")
    recalled = await call("recall_context", ref=first["turn"])
    await call("recall_context", ref=recalled["turn"])
    search, page, nested = [item["result"] for item in results(context())]
    assert "scanned_range" not in search and "match_range" not in search["matches"][0]
    assert search["truncated"] and search["matches"][0]["line"] == 1
    assert "scanned_range" not in page["actions"][-1]["result"]
    assert page["actions"][-1]["result"]["matches"] == [
        {"line": 1, "read": {"observation": "O1", "lines": [1, 2]}}
    ]
    assert first["result"]["match_locations"][0]["match_range"] == [6, 10]
    assert page["actions"][-1]["result"]["matching"] == "literal"
    assert nested["actions"][-1]["result"] == page


async def test_epoch_change_refreshes_old_and_new_cards(tmp_path):
    store = SQLiteDomainStore(tmp_path / "epochs.db")
    record, call, context, *_ = archive_case(store)
    case = record().case_id
    await call(byte_range=[0, 7])
    await call("recall_context", ref="O1")
    with store.transaction() as tx:
        tx.record(case, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    await call("recall_context", ref="O1")
    for row in results(context())[1:]:
        assert row["result"]["observations"][0]["epoch_match"] == "HISTORICAL_OR_UNKNOWN"


async def test_receipt_survives_empty_selection_and_recall(tmp_path):
    store = SQLiteDomainStore(tmp_path / "scp.db")
    record, call, context, actor, hooks = archive_case(store)
    record(data=b"ABCDEF" * 400)
    action = await call(byte_range=[0, 2400])
    initial = context()
    prefix = fit(store, actor, initial, hooks["project"], len(json.dumps(initial)) - 900)
    stop = len(results(prefix)[0]["result"]["text"])
    assert 0 < stop < 2400
    assert prefix["projection"]["material_refs"] == [f"window:O1:0:{stop}"]
    assert results(prefix)[0]["result"]["remaining_ranges"] == [[stop, 2400]]
    await call("record_evidence", observation_id="O1", line_ranges=[], presented=prefix)
    await call("recall_context", ref=action["turn"], presented=context())
    rows = results(context())
    assert rows[1]["result"]["status"] == "UNCHANGED"
    assert rows[0]["result"]["byte_range"] == [0, 2400]
    assert rows[0]["result"]["text"] == "ABCDEF" * 400
    recalled = rows[-1]["result"]["actions"][-1]["result"]
    assert recalled["byte_range"] == [0, 2400]
    assert "remaining_ranges" not in recalled
    with store.transaction(write=False) as tx:
        delivered = [r["raw_spans"] for _, r in tx.actor_events("case:access", actor,
                                                                  kinds=("material_delivered",))]
        assert delivered == [[f"window:O1:0:{stop}"], ["window:O1:0:2400"]]


async def test_large_evidence_continues_with_bounded_range(tmp_path):
    store = SQLiteDomainStore(tmp_path / "large.db")
    record, call, context, actor, hooks = archive_case(store)
    record(data=b"abcd" * 6000)
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]])
    initial = context()
    reduced = fit(store, actor, initial, hooks["project"], len(json.dumps(initial)) - 17000)
    [missing] = reduced["projection"]["undelivered"]
    assert missing["byte_range"] == [0, 24000]
    assert not reduced["projection"].get("evidence_bodies")
    await call("inspect_evidence", presented=reduced, **missing["inspect_evidence"])
    inspected = context()
    limited = fit(store, actor, inspected, hooks["project"], len(json.dumps(inspected)) - 17000)
    result = results(limited)[-1]["result"]
    assert "text" not in result and result["inspect_evidence"] == {"ref": "E1"}
    assert result["remaining_ranges"] == [[0, 24000]]
    assert "E1" not in limited["projection"]["material_refs"]
    more = await call(presented=limited, observation="O1", byte_range=[0, 8192])
    assert more["result"]["text"] == "abcd" * 2048


async def test_smaller_projection_cannot_drop_protected_knowledge(tmp_path):
    store = SQLiteDomainStore(tmp_path / "guard.db")
    record, call, context, actor, hooks = archive_case(store)
    record()
    await call("query_topology")
    await call("query_topology")
    initial = context()

    def corrupt(*args, **kwargs):
        result = hooks["project"](*args, **kwargs)
        result.pop("topology")
        return result

    with pytest.raises(ModelCallFailed, match="CONTEXT_BLOCKED"):
        fit(store, actor, initial, corrupt, len(json.dumps(initial)) - 20)
    assert context() == initial


@pytest.mark.parametrize("quota", [600, 1200])
async def test_budget_admits_only_complete_evidence(tmp_path, quota):
    from anthill.evidence.pool import register_span

    store = SQLiteDomainStore(tmp_path / "budget.db")
    record, _, _, actor, hooks = archive_case(store, quotas={Budget.MODEL_RAW_BYTES: quota})
    data = b"a" * 1200
    row = record(data=data)
    with store.transaction() as tx:
        pin = register_span(tx, row.case_id, "O1", row.raw_output_refs[0], 0, data).span_id
        state = checkpoint(tx, row.case_id, actor)
        view = hooks["project"](
            tx,
            row.case_id,
            actor,
            [],
            events=[{"sequence": 1, "message": {"primitive": "REQUEST", "message_id": "Q1", "references": [pin]}}],
            state=state,
        )
        if quota < len(data):
            assert not view["material_refs"] and not view.get("evidence_bodies")
            assert not view["source_revision"].get("delivery_cost")
            [missing] = view["undelivered"]
            assert missing["reason"] == "BUDGET_BLOCKED" and missing["byte_range"] == [0, 1200]
        else:
            assert view["material_refs"] == [pin]
            assert view["evidence_bodies"][0]["text"].encode() == data
            assert view["source_revision"]["delivery_cost"][Budget.MODEL_RAW_BYTES] == len(data)


async def test_fold_keeps_resident_original_and_later_evicts_only_body(tmp_path):
    from anthill.host.history import material_delivered

    store = SQLiteDomainStore(tmp_path / "independent.db")
    record, call, context, actor, hooks = archive_case(store)
    row = record(data=b"original " * 500)
    await call(byte_range=[0, 4500])
    await call("query_topology")
    initial = context()
    folded = fit(store, actor, initial, hooks["project"], len(json.dumps(initial)) + 100)
    view = folded["projection"]
    assert view["history_index"][0]["actions"][0]["name"] == "read_observation"
    assert view["resident_material"][0]["text"] == "original " * 500
    assert model_input(folded)["projection"]["observation_summary"]["CE"][0]["visible_ranges"] == [
        [0, 4500]
    ]
    assert json.dumps(view).count("original " * 500) == 1
    assert view["material_refs"] == initial["projection"]["material_refs"]
    await call("query_topology", presented=folded)
    with store.transaction(write=False) as tx:
        assert "window:O1:0:4500" in material_delivered(tx, row.case_id, actor)
    smaller = fit(store, actor, context(), hooks["project"], len(json.dumps(context())) - 3000)
    view = smaller["projection"]
    [body] = view["resident_material"]
    result = view["history_index"][0]["actions"][0]["result"]
    a, b = result["byte_range"]
    assert a == 0 and 0 < b < 4500 and body["text"] == ("original " * 500)[:b]
    assert body["material_ref"] == result["material_ref"] == f"window:O1:0:{b}"
    assert model_input(smaller)["projection"]["observation_summary"]["CE"][0]["visible_ranges"] == [[a, b]]
    assert result["partial_for"] == "window:O1:0:4500"
    assert result["continuation"] == {"observation": "O1", "byte_range": [b, 4500]}
    assert "original " * 500 in str(context())


async def test_rejection_stops_at_first_gain_below_target(tmp_path):
    store = SQLiteDomainStore(tmp_path / "stop.db")
    _, call, context, actor, hooks = archive_case(store)
    for _ in range(6):
        await call("query_topology")
    view = fit(store, actor, context(), hooks["project"], 100000, rejected=True)
    assert len(view["projection"]["history_index"]) == 1


async def test_reject_changed_bytes_at_valid_coordinates(tmp_path):
    store = SQLiteDomainStore(tmp_path / "guard_bytes.db")
    record, call, context, actor, hooks = archive_case(store)
    record(data=b"a" * 4000)
    await call(byte_range=[0, 4000])
    initial = context()

    def corrupt(*args, **kwargs):
        view = hooks["project"](*args, **kwargs)
        tool = view["native_history"][-1]
        event = json.loads(tool["content"])
        result = event["result"]
        result["text"] = "b" * len(result["text"])
        tool["content"] = json.dumps(event)
        return view

    with pytest.raises(ModelCallFailed, match="CONTEXT_BLOCKED"):
        fit(store, actor, initial, corrupt, len(json.dumps(initial)) - 1000)
    assert context() == initial


async def test_invalid_checkpoint_falls_back_and_replays_later_actions(tmp_path):
    store = SQLiteDomainStore(tmp_path / "invalid.db")
    record, call, context, actor, hooks = archive_case(store)
    case = record().case_id
    await call("query_topology")
    await call("query_topology")
    reduced = fit(store, actor, context(), hooks["project"], 100000, rejected=True)
    await call("query_topology")
    expected = context()
    with store.transaction() as tx:
        _, row = list(tx.actor_events(case, actor, kinds=("context_checkpoint",)))[-1]
        row["source_boundary"]["units"].clear()
        tx.record(case, **row)
    assert expected["projection"]["history_index"] == reduced["projection"]["history_index"]
    assert context() == expected


async def test_light_cleanup_preserves_each_observation(tmp_path):
    store = SQLiteDomainStore(tmp_path / "cleanup.db")
    record, _, context, actor, hooks = archive_case(store)
    for i in range(1, 5):
        record(f"O{i}")
    initial = context()
    reduced = fit(store, actor, initial, hooks["project"], int(len(json.dumps(initial)) * 1.3))
    rows = reduced["projection"]["observation_summary"]
    assert rows[0] == initial["projection"]["observation_summary"][0]
    for i, row in enumerate(rows[1:], 1):
        assert row["source_in"] == "O1"
        assert row["observation_id"] == f"O{i + 1}"
        assert (
            row["collected_at"] == initial["projection"]["observation_summary"][i]["collected_at"]
        )
    assert reduced == context()


async def test_historical_body_recall_and_eviction_do_not_grant_current_evidence(tmp_path):
    store = SQLiteDomainStore(tmp_path / "old.db")
    record, call, context, actor, hooks = archive_case(store)
    row = record(data=b"old config" * 400)
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]])
    await call("query_topology", presented=context())
    with store.transaction() as tx:
        tx.record(row.case_id, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    previous = await call("inspect_evidence", ref="E1")
    assert previous["result"]["status"] == "HISTORICAL_ONLY"
    assert results(context())[-1]["result"]["current_citation"] is False
    assert "E1" not in context()["projection"]["material_refs"]
    await call("recall_context", ref=previous["turn"])
    view = context()
    result = results(view)[-1]["result"]["actions"][-1]["result"]
    assert result["inspect_evidence"] == {"ref": "E1"}
    assert result["current_citation"] is False
    assert "old config" in str(view)
    small = fit(store, actor, view, hooks["project"], len(json.dumps(view)) - 3000)
    assert "old config" not in str(small)
    assert "old config" in str(context()) and "E1" not in context()["projection"]["material_refs"]
    await call("inspect_evidence", ref="E1")
    restored = context()
    assert "old config" in str(restored)
    assert "E1" not in restored["projection"]["material_refs"]


async def test_compact_page_rehydrates_from_own_original(tmp_path):
    store = SQLiteDomainStore(tmp_path / "compact.db")
    record, call, context, actor, hooks = archive_case(store)
    record()
    await call("query_topology")
    page = await call("recall_context", ref="history")
    original = results(context())[-1]["result"]
    await call("query_topology")
    initial = context()
    reduced = fit(store, actor, initial, hooks["project"], len(json.dumps(initial)))
    record = next(
        row for row in reduced["projection"]["history_index"] if row["turn"] == page["turn"]
    )
    brief = record["actions"][0]["result"]
    assert brief["ref"] == original["ref"] == "history"
    assert brief["remaining"] == original["remaining"]
    assert "history" not in brief
    await call("recall_context", ref=page["turn"])
    assert results(context())[-1]["result"]["actions"][-1]["result"] == original


def test_effective_provider_ceiling():
    from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel

    for configured, provider in ((10000, 5000), (5000, 10000)):
        model = OpenAIStructuredModel(
            None,
            api_key=None,
            base_url=None,
            model=None,
            roles=None,
            context_limit_tokens=configured,
            provider_context_tokens=provider,
        )
        assert model.token_bound == 5000


def test_oversize_non_interaction_page_is_lossless():
    from anthill.context.recall import RecallTarget, _bounded_rows, recall_page

    value = {"body": "测试" * 5000}
    rows = _bounded_rows([{"section": "symptoms", "value": value}])
    target = RecallTarget(kind="symptom", ref="S1")
    offset = 0
    fragments = []
    while offset is not None:
        page, following = recall_page(target, rows, offset)
        assert following is None or following > offset
        fragments.extend(page["fragments"])
        offset = following
    assert all(piece["section"] == "symptoms" for piece in fragments)
    assert json.loads("".join(piece["json_fragment"] for piece in fragments)) == value
