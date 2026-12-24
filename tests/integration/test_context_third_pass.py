"""Context v0.2 regressions using the production projection and local SQLite cases."""

import json

import pytest
from test_context_second_pass import fit, results

from anthill.context.checkpoint import checkpoint, present
from anthill.host.exceptions import ModelCallFailed
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.tools.feedback import action_feedback
from tests.archive_fixture import archive_case, capacity_candidate


@pytest.mark.parametrize("unit", ["abcd", "路"])
async def test_continuation_tracks_all_current_windows(tmp_path, unit):
    store = SQLiteDomainStore(tmp_path / "multi.db")
    record, call, context, actor, hooks = archive_case(store)
    data = unit.encode() * (24000 // len(unit.encode()))
    record(data=data)
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]])
    initial = context()
    current = fit(
        store,
        actor,
        initial,
        hooks["project"],
        len(json.dumps(initial, ensure_ascii=False).encode()) - 17000,
    )
    pos = 0
    while pos < len(data):
        view = current["projection"]
        if not pos:
            assert "E1" not in view["material_refs"] and not view.get("evidence_bodies")
            [missing] = view["undelivered"]
            assert missing["byte_range"] == [0, len(data)]
            assert view["source_revision"]["presentation"]["outstanding"] == [missing]
        else:
            # With pressure released, the unserved evidence tail is eligible again.
            [tail] = view["evidence_bodies"]
            assert tail["byte_range"] == [pos, len(data)]
            assert tail["text"].encode() == data[pos:]
            assert "E1" in view["material_refs"]
            assert not view["source_revision"]["presentation"]["outstanding"]
        end = min(len(data), pos + 8192 // len(unit.encode()) * len(unit.encode()))
        more = await call(presented=current, observation="O1", byte_range=[pos, end])
        assert more["result"]["text"].encode() == data[pos:end]
        pos = end
        current = context()
    assert "E1" in current["projection"]["material_refs"]
    assert not current["projection"]["source_revision"]["presentation"]["outstanding"]
    assert not current["projection"].get("evidence_bodies")


@pytest.mark.parametrize(
    "field", ["origins", "resident", "outstanding", "checkpoint_ref", "folded"]
)
async def test_candidate_requires_acquisition_identity(tmp_path, field):
    store = SQLiteDomainStore(tmp_path / "origin.db")
    record, call, context, actor, hooks = archive_case(store)
    record(data=b"a" * 4000)
    await call(byte_range=[0, 4000])
    initial = context()

    def corrupt(*args, **kwargs):
        view = hooks["project"](*args, **kwargs)
        revision = view["source_revision"]
        if field == "origins":
            revision[field] = []
        else:
            revision["presentation"][field] = ["absent"] if field == "folded" else []
        return view

    with pytest.raises(ModelCallFailed, match="CONTEXT_BLOCKED"):
        fit(store, actor, initial, corrupt, len(json.dumps(initial)) - 1000)
    assert context() == initial


async def test_folded_identity_survives_expiry(tmp_path):
    store = SQLiteDomainStore(tmp_path / "epoch.db")
    record, call, context, actor, hooks = archive_case(store)
    case = record(data=b"original " * 500).case_id
    first = await call(byte_range=[0, 4500])
    await call("query_topology")
    initial = context()
    folded = fit(store, actor, initial, hooks["project"], len(json.dumps(initial)) + 100)
    assert folded["projection"]["history_index"][0]["turn"] == first["turn"]
    with store.transaction() as tx:
        tx.record(case, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    view = context()["projection"]
    assert "original " not in str(view)
    action = view["history_index"][0]["actions"][0]
    assert action["outcome"] == "EXECUTED"
    assert action["status"] == "HISTORICAL_SOURCE_UNAVAILABLE"


async def test_nested_card_refreshes_epoch(tmp_path):
    store = SQLiteDomainStore(tmp_path / "nested.db")
    record, call, context, *_ = archive_case(store)
    case = record().case_id
    await call(byte_range=[0, 5])
    card = await call("recall_context", ref="O1")
    await call("recall_context", ref=card["turn"])
    with store.transaction() as tx:
        tx.record(case, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    row = results(context())[-1]["result"]["actions"][-1]
    assert row["result"]["observations"][0]["epoch_match"] == "HISTORICAL_OR_UNKNOWN"


def test_reused_result_protects_only_latest_submission():
    def batch(turn):
        return [
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": turn, "function": {"name": "save_diagnosis", "arguments": "{}"}}
                ],
            },
            {
                "role": "tool",
                "tool_call_id": turn,
                "content": json.dumps(
                    {"name": "save_diagnosis", "result": "R1", "outcome": "EXECUTED"}
                ),
            },
        ]

    view = present(
        {
            "source_revision": {},
            "_coverage": {},
            "native_history": batch("T1") + batch("T2"),
            "diagnostic_coverage": [{"result_ref": "R1"}],
        },
        [("T1", 1, 0, 2), ("T2", 2, 2, 4)],
        {"folded": ["T1", "T2"], "compact": [], "light": False},
    )
    assert view["source_revision"]["presentation"]["folded"] == ["T1"]
    assert view["native_history"] == batch("T2")


async def test_gaps_skip_island_and_keep_message_dependencies_separate(tmp_path):
    from anthill.evidence.pool import register_span

    store = SQLiteDomainStore(tmp_path / "island.db")
    record, call, _, actor, hooks = archive_case(store)
    data = b"x" * 8000
    row = record(data=data)
    await call(byte_range=[0, 2000])
    await call(byte_range=[3000, 4000])
    with store.transaction() as tx:
        raw = row.raw_output_refs[0]
        for a, b in [(0, 6000), (6000, 8000)]:
            register_span(tx, row.case_id, "O1", raw, a, data[a:b])
        state = checkpoint(tx, row.case_id, actor)
        events = [
            {"sequence": seq, "message": {"primitive": "REQUEST", "message_id": f"Q{seq}", "references": [ref]}}
            for seq, ref in [(11, "E1"), (12, "E2")]
        ]
        view = hooks["project"](
            tx, row.case_id, actor, tx.history(row.case_id, actor), events=events, state=state
        )
        view = capacity_candidate(tx, row.case_id, actor, hooks["project"], view,
                                  [("O1", 2000, 3000), ("O1", 4000, 8000)], events=events)
    assert view["source_revision"]["dependencies"] == [[11, "E1"], [12, "E2"]]
    assert not view.get("evidence_bodies")
    assert [(row["ref"], row["byte_range"]) for row in view["undelivered"]] == [
        ("E1", [2000, 3000]), ("E1", [4000, 6000]), ("E2", [6000, 8000]),
    ]
    assert all(row["inspect_evidence"] == {"ref": row["ref"]} for row in view["undelivered"])


async def test_historical_evidence_can_be_paged_without_current_grant(tmp_path):
    store = SQLiteDomainStore(tmp_path / "historical.db")
    record, call, context, actor, hooks = archive_case(store)
    data = (("路" * 700 + "\n") * 10).encode()
    case = record(data=data).case_id
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 10]])
    await call("query_topology", presented=context())
    with store.transaction() as tx:
        tx.record(case, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    await call("inspect_evidence", ref="E1")
    initial = context()

    def cost(view):
        size = len(json.dumps(view, ensure_ascii=False).encode())
        from anthill.context.capacity import Measurement

        return Measurement(size, size, 15000, 15000, 999999, "test")

    from anthill.context.checkpoint import prepare

    with store.transaction() as tx:
        reduced = prepare(tx, case, actor, initial, hooks["project"], cost)
    body = results(reduced)[-1]["result"]
    assert "text" not in body and body["byte_range"] == [0, len(data)]
    assert body["recall_context"]["ref"].endswith(":0:0")
    chunks = []
    assert body["current_citation"] is False
    while body.get("recall_context"):
        await call("recall_context", **body["recall_context"])
        view = context()
        assert "E1" not in view["projection"]["material_refs"]
        body = results(view)[-1]["result"]["interactions"][0]
        assert body["current_citation"] is False
        assert any(
            row[3:] == body["byte_range"]
            for row in view["projection"]["source_revision"]["presentation"]["historical"]
        )
        a, b = body["byte_range"]
        assert body["lines_read"] == [1 + data[:a].count(b"\n"), 1 + data[: b - 1].count(b"\n")]
        chunks.append(body["text"])
    assert "".join(chunks).encode() == data


async def test_skill_fold_keeps_body_and_recovers_exact_text(tmp_path):
    store = SQLiteDomainStore(tmp_path / "skill.db")
    _, call, context, actor, hooks = archive_case(store)
    first = await call("load_skill", skill_id="diagnostic.l3_reachability")
    original = results(context())[0]["content"]
    await call("query_topology")
    initial = context()
    reduced = fit(store, actor, initial, hooks["project"], 100000, rejected=True)
    view = reduced["projection"]
    assert view["resident_material"][0]["content"] == original
    action = view["history_index"][0]["actions"][0]
    assert action["status"] == "LOADED" and "content" not in action
    assert "content_digest" not in str(view)
    await call("recall_context", ref=first["turn"])
    recalled = results(context())[-1]["result"]["actions"][-1]
    assert recalled["content"] == original


async def test_empty_selection_preserves_partial_window_and_unseen_range(tmp_path):
    store = SQLiteDomainStore(tmp_path / "scp.db")
    record, call, context, actor, hooks = archive_case(store)
    case = record(data=b"z" * 4000).case_id
    await call(byte_range=[0, 4000])
    original = context()
    partial = fit(store, actor, original, hooks["project"], len(json.dumps(original)) - 1000)
    await call("record_evidence", observation_id="O1", line_ranges=[], presented=partial)
    original_manifest = partial["projection"]["source_revision"]["presentation"]
    [row] = original_manifest["resident"]
    end = row[3]
    assert 0 < end < 4000 and row == ["O1", "stdout", 0, end, f"window:O1:0:{end}"]
    assert original_manifest["outstanding"] == [
        {"ref": "window:O1:0:4000", "byte_range": [end, 4000], "reason": "CONTEXT_LIMIT"}
    ]
    with store.transaction(write=False) as tx:
        from anthill.context.working_set_facts import request_facts

        facts = request_facts(tx, case, actor, [])
        assert [(s.start, s.end) for _, r in facts.pending for s in r.spans] == [(end, 4000)]
    manifest = context()["projection"]["source_revision"]["presentation"]
    assert manifest["resident"] == [["O1", "stdout", 0, 4000, "window:O1:0:4000"]]
    assert not manifest["outstanding"] and not manifest.get("closed")


def test_local_counter_applies_chat_and_tools_without_network(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    from run_ctbench import _local_counter

    tools = [{"type": "function", "function": {"name": "wait"}}]
    messages = [{"role": "user", "content": "路径"}]

    def load(path, **opts):
        assert opts["local_files_only"] and not opts["trust_remote_code"]

        def render(rows, **kwargs):
            assert rows == messages and kwargs["enable_thinking"] is False
            assert kwargs["tokenize"] and kwargs["add_generation_prompt"]
            return [1, 2, 3] if kwargs.get("tools") == tools else [1]

        return SimpleNamespace(apply_chat_template=render)

    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=load)),
    )
    count = _local_counter(tmp_path, thinking=False)
    assert count(messages, tools) == 3
    assert count.method == "local_chat_template"
    with pytest.raises(ValueError, match="ignores tool"):
        count(messages, [{"type": "function", "function": {"name": "other"}}])
    with pytest.raises(ValueError, match="local tokenizer directory"):
        _local_counter(tmp_path / "absent", thinking=False)


def _foldable_registration():
    from anthill.agents.registry import AgentRoleRegistry
    from anthill.evidence.observations import ContextEpochs
    from anthill.host.executor import runtime_hooks
    from anthill.tools.registry import registered_foldable

    runtime_hooks(
        roles=AgentRoleRegistry.from_package(), read_gateway=None, store=None,
        epochs=ContextEpochs(config_epoch="cfg", state_epoch="state"),
    )
    return sorted(registered_foldable())


@pytest.mark.parametrize("name", _foldable_registration())
async def test_rejected_action_round_trip_for_every_foldable_tool(tmp_path, name):
    store = SQLiteDomainStore(tmp_path / "negative.db")
    _, call, context, actor, hooks = archive_case(store)
    args = {"invalid_argument": "unique rejected proposal"}
    if name == "read_observation":
        args["observation"] = "O1"
        args["purpose"] = "Verify captured output."
    if name == "search_observations":
        args["observations"] = ["O1"]
    if name in {"query_topology", "search_observations", "search_evidence", "recall_context"}:
        args["purpose"] = "Check the missing route."
    failed = await call(name, **args)
    if name == "load_skill":
        assert action_feedback(failed)["status"] == "FAILED"
    else:
        assert failed["outcome"] == "REJECTED"
    original = {k: v for k, v in results(context())[0].items() if k != "name"}
    await call("query_topology")
    folded = fit(store, actor, context(), hooks["project"], 100000, rejected=True)
    row = folded["projection"]["history_index"][0]
    assert row["turn"] == failed["turn"]
    action = row["actions"][0]
    assert json.loads(action["arguments"]) == args
    body_action = {k: v for k, v in action.items() if k not in {"name", "arguments"}}
    assert body_action == original
    await call("recall_context", ref=failed["turn"])
    [outcome] = results(context())[-1]["result"]["actions"]
    assert outcome["arguments"] == args
    assert all(outcome[k] == v for k, v in original.items())
    with store.transaction(write=False) as tx:
        assert len(tx.history("case:access", actor)) == 3


async def test_recall_search_keeps_original_public_restore_arguments(tmp_path):
    store = SQLiteDomainStore(tmp_path / "locations.db")
    record, call, context, *_ = archive_case(store)
    record()
    original = await call("search_observations", query="beta")
    await call("recall_context", ref=original["turn"])
    public = results(context())[-1]["result"]["actions"][-1]["result"]
    assert public["matches"] == [{"line": 1, "read": {"observation": "O1", "lines": [1, 2]}}]
    assert not {"match_locations", "scanned_range", "scanned_ranges"} & public.keys()
    assert "blob_digest" not in public and "archive_revision" not in public
