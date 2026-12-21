"""Offline counterexamples for the fourth Context v0.2 pass."""

import json

import pytest
from test_context_second_pass import fit, results

from anthill.context.checkpoint import checkpoint
from anthill.evidence.pool import register_span
from anthill.host.budget import BudgetResource as Budget
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case, capacity_candidate


@pytest.mark.parametrize("quota, deferred", [(6000, False), (5999, False), (6000, True)])
async def test_shared_overlapping_metered_window(tmp_path, quota, deferred):
    store = SQLiteDomainStore(tmp_path / "overlap.db")
    record, call, _, actor, hooks = archive_case(store, quotas={Budget.MODEL_RAW_BYTES: quota})
    data = b"x" * 8000
    row = record(data=data)
    case = row.case_id
    await call(byte_range=[3000, 4000])
    with store.transaction() as tx:
        register_span(tx, case, "O1", row.raw_output_refs[0], 0, data[:6000])
        state = checkpoint(tx, case, actor)
        events = [{"sequence": 11, "message": {"primitive": "REQUEST", "message_id": "Q1", "references": ["E1"]}}]
        v = hooks["project"](tx, case, actor, tx.history(case, actor), events=events, state=state)
        if deferred:
            v = capacity_candidate(tx, case, actor, hooks["project"], v,
                                   [("O1", 0, 3000), ("O1", 4000, 6000)], events=events)
        rev = v["source_revision"]
        assert not material_delivered(tx, case, actor)
        assert tx.budget(case)[1].available(Budget.MODEL_RAW_BYTES) == quota - 1000
        if deferred or quota < 6000:
            rows = rev["presentation"]["outstanding"]
            assert rows == v["undelivered"]
            assert [r["byte_range"] for r in rows] == [[0, 3000], [4000, 6000]]
            assert all(
                r["reason"] == ("CONTEXT_LIMIT" if deferred else "BUDGET_BLOCKED") for r in rows
            )
            assert "E1" not in v["material_refs"]
        else:
            assert rev["delivery_cost"][Budget.MODEL_RAW_BYTES] == 5000
            assert "E1" in v["material_refs"]
            assert not rev["presentation"]["outstanding"]


async def historical_case(store):
    record, call, context, actor, hooks = archive_case(store)
    case = record(data=("路" * 7000).encode()).case_id
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]])
    await call("query_topology", presented=context())
    with store.transaction() as tx:
        tx.record(case, kind="runtime_epochs", config_epoch="new", state_epoch="state")
    first = await call("inspect_evidence", ref="E1")
    reduced = fit(store, actor, context(), hooks["project"], 15000)
    assert "路" not in str(reduced) and "路" * 7000 in str(context())
    return call, context, actor, hooks["project"], first, reduced


async def test_reinspect_after_folding_uses_new_acquisition(tmp_path):
    store = SQLiteDomainStore(tmp_path / "repeat.db")
    call, context, actor, project, first, reduced = await historical_case(store)
    await call("query_topology", presented=reduced)
    folded = fit(store, actor, context(), project, 100000, rejected=True)
    assert first["turn"] in folded["projection"]["source_revision"]["presentation"]["folded"]
    second = await call("inspect_evidence", ref="E1", presented=folded)
    limited = fit(store, actor, context(), project, 15000)
    assert "路" * 7000 in str(context())
    v = limited["projection"]
    [resident] = v["source_revision"]["presentation"]["historical"]
    assert resident[:4] == [second["turn"], 0, "E1", 0]
    end = resident[-1]
    assert 0 < end < 21000 and end % 3 == 0
    [body] = results(limited)[-1]["result"]["text_segments"]
    assert body == {"byte_range": [0, end], "text": "路" * (end // 3)}
    assert "E1" not in v["material_refs"]
    assert results(limited)[-1]["result"]["recall_context"]["ref"] == (
        f"historical:{second['turn']}:0:{end}"
    )


async def test_page_residency_independent_of_history(tmp_path):
    store = SQLiteDomainStore(tmp_path / "page.db")
    call, context, actor, project, _, reduced = await historical_case(store)
    next_page = results(reduced)[-1]["result"]["recall_context"]
    await call("recall_context", presented=reduced, **next_page)
    first = context()
    next_page = results(first)[-1]["result"]["interactions"][0]["recall_context"]
    await call("recall_context", presented=first, **next_page)
    page = await call("recall_context", presented=context(), **next_page)
    view = context()
    ranges = view["projection"]["source_revision"]["presentation"]["historical"]
    assert len(ranges) == 3 and ranges[-1][0] == page["turn"]
    assert sorted(r[3:] for r in ranges) == [[0, 1599], [1599, 3198], [3198, 21000]]
    await call("query_topology", presented=view)
    for _ in range(10):
        view = fit(store, actor, context(), project, 100000, rejected=True)
        assert view == context()
        p = view["projection"]["source_revision"]["presentation"]
        assert p["historical"] == ranges
        if page["turn"] in p["folded"]:
            break
    assert page["turn"] in p["folded"]
    # Force the optional second pass independently of a hard rejection, which can
    # legitimately evict bodies after exhausting the history candidates.
    with store.transaction(write=False) as tx:
        state = checkpoint(tx, "case:access", actor)
        state["compact"] = list(state["folded"])
        compact = project(
            tx, "case:access", actor, tx.history("case:access", actor), events=[], state=state
        )
        assert compact["source_revision"]["presentation"]["historical"] == ranges
        assert compact["resident_material"] == view["projection"]["resident_material"]
    assert any(r.get("text") == "路" * 533 for r in view["projection"]["resident_material"])


@pytest.mark.parametrize("corruption", ["utf8", "short", "body", "extra"])
async def test_material_validation_binds_source_and_range(tmp_path, corruption):
    from anthill.host.exceptions import ModelCallFailed

    store = SQLiteDomainStore(tmp_path / "invalid.db")
    record, call, context, actor, hooks = archive_case(store)
    record(data=("路" * 2000).encode())
    await call(byte_range=[0, 6000])
    initial = context()

    def corrupt(*args, **kwargs):
        v = hooks["project"](*args, **kwargs)
        for m in v["native_history"]:
            if m["role"] != "tool":
                continue
            event = json.loads(m["content"])
            r = event["result"]
            if "continuation" in r:
                if corruption == "body":
                    r["text"] = "山" * len(r["text"])
                elif corruption == "extra":
                    v["resident_material"] = [
                        {"action": [998, 0], "text": "extra", "current_citation": False}
                    ]
                else:
                    r["continuation"]["byte_range"][1] = r["end_byte"] + (
                        1 if corruption == "utf8" else 3
                    )
                m["content"] = json.dumps(event, ensure_ascii=False)
        return v

    with pytest.raises(ModelCallFailed, match="CONTEXT_BLOCKED"):
        fit(
            store,
            actor,
            initial,
            corrupt,
            len(json.dumps(initial, ensure_ascii=False).encode()) - 2500,
        )
    assert initial == context()


async def test_rejected_attempt_keeps_block_diagnostic(tmp_path, monkeypatch):
    import httpx
    from test_ca_a_structural_discovery import run_captures
    from test_provider_capacity import LIMIT
    from test_runtime_evaluation import CASE

    store = SQLiteDomainStore(tmp_path / "no-gain.db")
    wires = []
    await run_captures(
        store,
        monkeypatch,
        lambda _: httpx.Response(400, json={"error": LIMIT}),
        {"EXAMPLE": {"ip addr": "unused"}},
        submitted=wires,
    )
    assert len(wires) == 1
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        [blocked] = [e for e in events if e["kind"] == "context_blocked"]
        assert blocked["reason_code"] == "LLM_INPUT_LIMIT"
        assert not any(e["kind"] in ("context_checkpoint", "material_delivered") for e in events)


async def test_checkpoint_rejects_mismatched_acquisition(tmp_path):
    from anthill.context.checkpoint import _digest

    store = SQLiteDomainStore(tmp_path / "bad_checkpoint.db")
    _, context, actor, _, _, reduced = await historical_case(store)
    case = "case:access"
    with store.transaction() as tx:
        _, row = list(tx.actor_events(case, actor, kinds=("context_checkpoint",)))[-1]
        state = row["state"]
        state["segments"] = {"historical:E1": 1}  # invalid UTF-8 cut, never a valid boundary
        state["checkpoint_ref"] = _digest(
            case, actor, {k: v for k, v in state.items() if k != "checkpoint_ref"}
        )[:24]
        row["digest"] = _digest(case, actor, [state, row["source_boundary"], row["input_digest"]])
        tx.record(case, **row)
    assert "segments" not in context()["projection"]["source_revision"]["presentation"]
    assert "路" * 7000 in str(context()) and "路" not in str(reduced)


def test_fragmented_nested_recall_binds_identity_but_refreshes_epoch():
    from anthill.context.recall import _interaction_rows, _page_key, interaction_page

    def rows(epoch, oid="O1"):
        return [
            {
                "turn": "t",
                "name": "recall_context",
                "result": {
                    "observations": [{"observation_id": oid, "epoch_match": epoch}],
                    "detail": "路" * 13500,
                },
            }
        ]

    old = rows("CURRENT")
    new = rows("HISTORICAL_OR_UNKNOWN")
    chunks = _interaction_rows(old)
    key = _page_key("c", "a", "t", chunks, 0)
    assert key == _page_key("c", "a", "t", _interaction_rows(new), 0)
    assert not interaction_page("c", "a", "t", rows("CURRENT", "O2"), [0, key, 1])
    page = interaction_page("c", "a", "t", new, [0, key, 1])
    parts = []
    while True:
        parts.extend(i["json_fragment"] for i in page["interactions"])
        if not page["remaining"]:
            break
        page = interaction_page("c", "a", "t", new, [page["item_range"][1], page["next_cursor"], 1])
    assert json.loads("".join(parts)) == new[0]


async def test_repeat_results_can_share_details_without_losing_attempts(tmp_path):
    store = SQLiteDomainStore(tmp_path / "index.db")
    _, call, context, actor, hooks = archive_case(store)
    turns = [(await call("query_topology"))["turn"] for _ in range(8)]
    initial = context()
    reduced = fit(
        store,
        actor,
        initial,
        hooks["project"],
        len(json.dumps(initial, ensure_ascii=False).encode()),
    )
    index = reduced["projection"]["history_index"]
    assert [r["turn"] for r in index] == turns[: len(index)]
    assert any("result_in" in r["actions"][0] for r in index[1:])
    assert reduced == context()
    for r in index:
        if "result_in" in r["actions"][0]:
            await call("recall_context", ref=r["turn"])
            assert (
                results(context())[-1]["result"]["actions"][-1]["result"]
                == results(initial)[turns.index(r["turn"])]["result"]
            )
            break


def test_historical_result_keeps_public_fields_without_live_guidance():
    from anthill.context.history import _project_feedback, _public_action

    event = {
        "name": "read_cli",
        "outcome": "EXECUTED",
        "result": {
            "raw_delivery": "ALREADY_VISIBLE",
            "claims": [],
            "command": "show state",
            "request": {"private": True},
            "_archive_digest": "internal",
        },
    }
    assert _public_action(event)["result"] == {
        "raw_delivery": "ALREADY_VISIBLE",
        "claims": [],
        "command": "show state",
    }
    assert "guidance" in _project_feedback(event)["result"]


async def test_no_archive_template_count_and_wire_receipts(tmp_path, monkeypatch):
    import sys
    from hashlib import sha256
    from types import SimpleNamespace

    from run_ctbench import _local_counter
    from test_ca_a_structural_discovery import query
    from test_runtime_evaluation import CASE, WAIT, diagnose

    calls = []

    def template(messages, *, tools=None, **opts):
        if tools:
            calls.append(json.dumps([messages, tools], sort_keys=True))
        return [0] * (101 if tools else 1)

    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(
            AutoTokenizer=SimpleNamespace(
                from_pretrained=lambda *a, **kw: SimpleNamespace(apply_chat_template=template)
            )
        ),
    )
    count = _local_counter(tmp_path, thinking=False)
    store = SQLiteDomainStore(tmp_path / "wire.db")
    wires = []
    await diagnose(
        store,
        monkeypatch,
        lambda _: [query()] if len(wires) == 1 else [WAIT],
        submitted=wires,
        provider_options={"provider_input_token_count": count},
    )
    assert len(wires) >= 2
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        requests = [
            e["payload"]
            for e in events
            if e["kind"] == "provider_request" and "presentation" in e["payload"]
        ]
        for r, wire in zip(requests, wires, strict=True):
            assert json.dumps([wire["messages"], wire["tools"]], sort_keys=True) in calls
            encoded = json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode()
            assert len(encoded) == r["request_bytes"]
            assert sha256(encoded).hexdigest() == r["wire_sha256"]
            assert r["input_tokens"] == 101 and r["count_method"] == "local_chat_template"
            assert r["presentation"]["output_reserve"] == wire["max_tokens"]
            assert r["presentation"]["safety_reserve"] > 0
            assert any(
                e["kind"] == "provider_response"
                and e["payload"]["wire_sha256"] == r["wire_sha256"]
                and e["payload"]["prompt_tokens"] == 20
                for e in events
            )


async def test_equal_bytes_from_different_observations_do_not_share_budget(tmp_path):
    store = SQLiteDomainStore(tmp_path / "different.db")
    record, call, _, actor, hooks = archive_case(store, quotas={Budget.MODEL_RAW_BYTES: 6000})
    data = b"x" * 8000
    row = record(data=data)
    record("O2", data=data)
    await call(observation="O2", byte_range=[3000, 4000])
    with store.transaction() as tx:
        register_span(tx, row.case_id, "O1", row.raw_output_refs[0], 0, data[:6000])
        events = [{"sequence": 11, "message": {"primitive": "REQUEST", "message_id": "Q1", "references": ["E1"]}}]
        v = hooks["project"](tx, row.case_id, actor, tx.history(row.case_id, actor), events=events)
        [gap] = v["undelivered"]
        assert gap["reason"] == "BUDGET_BLOCKED" and gap["byte_range"] == [0, 6000]


def test_replay_keeps_attempts_and_historical_sources_separate():
    import shutil
    import subprocess
    from pathlib import Path

    from anthill import trace_replay

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to exercise the replay templates")
    root = Path(trace_replay.__file__).parent / "templates"
    scripts = "\n".join((root / name).read_text() for name in ("context.js", "context-data.js"))
    subprocess.run(
        [node],
        input=scripts
        + """
    const esc=String,fold=(s,v)=>s+JSON.stringify(v),empty=String
    const p={native:['t'],folded:[],resident:[],outstanding:[],safety_reserve:512}
    const req={kind:'provider_request',call:1,raw:{payload:{wire_sha256:'h',presentation:p}},step:2}
    const retry={...req,step:3}
    const past=[req,retry,{kind:'provider_response',call:1,step:4,
      raw:{payload:{wire_sha256:'h',prompt_tokens:40}}}]
    if(providerUsage(req)!==null||providerUsage(retry).prompt_tokens!==40)throw Error('wrong retry')
    if(!presentationView(req).includes('512'))throw Error('no archive')
    const row={status:'HISTORICAL_ONLY',resident_body:true,observation_id:'O1',byte_range:[3,6]}
    const projection={history_index:[{sequence:7,actions:[{result:{interactions:[row]}}]}],
      resident_material:[{action:[7,0],text:'路',current_citation:false}]}
    const messages=[{role:'user',content:JSON.stringify({projection})}]
    const data=profile({request:{messages,tools:[]}})
    if(data.windows[0].ref!=='O1/stdout/3/6')throw Error('lost historical coordinates')
    """,
        text=True,
        check=True,
    )


@pytest.mark.parametrize("large_first", [True, False])
def test_blocked_span_cannot_pay_for_sibling_capture(tmp_path, large_first):
    store = SQLiteDomainStore(tmp_path / "scan.db")
    record, _, _, actor, hooks = archive_case(store, quotas={Budget.MODEL_RAW_BYTES: 500})
    data = b"a" * 4000
    row = record(data=data)
    case = row.case_id
    ranges = [(0, 3000), (3000, 3200), (3200, 3400)]
    with store.transaction() as tx:
        pins = {}
        for a, b in ranges if large_first else reversed(ranges):
            pins[a] = register_span(tx, case, "O1", row.raw_output_refs[0], a, data[a:b]).span_id
        state = checkpoint(tx, case, actor)
        message = {"primitive": "REQUEST", "message_id": "Q1", "references": list(pins.values())}
        view = hooks["project"](
            tx, case, actor, [], events=[{"sequence": 11, "message": message}], state=state
        )
        assert set(view["material_refs"]) == {pins[3000], pins[3200]}
        assert [r["ref"] for r in view["undelivered"]] == [pins[0]]
        assert view["source_revision"]["delivery_cost"] == {
            Budget.MODEL_RAW_BYTES: 400,
            Budget.ARCHIVE_SCAN_BYTES: len(data),
        }
        assert not material_delivered(tx, case, actor)
