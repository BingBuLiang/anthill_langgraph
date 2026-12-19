"""Replay interleaved production Host turns using the offline SDK transport."""

import asyncio
import json
from collections import Counter
from contextlib import nullcontext

import pytest
from test_host_concurrent_scheduling import transport as transport
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, HVA, WAIT, diagnose, inconclusive

from anthill.experiments.model_audit import archive_sdk_http
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.trace_replay.renderer import export


@pytest.mark.parametrize("archive", [False, True], ids=["no-archive-sdk", "archive-sdk"])
async def test_four_way_replay(tmp_path, monkeypatch, transport, archive):
    db = tmp_path / "state.sqlite3"
    store = SQLiteDomainStore(db)
    full = asyncio.Event()
    sibling_returned = asyncio.Event()
    counts = Counter()

    async def gate(ctx, n, active):
        if ctx["capability"] == HVA:
            if len(active) == 4:
                full.set()
            await full.wait()
            if ctx["instance_handle"] == "A2":
                await sibling_returned.wait()

    trace = transport(gate)

    def respond(ctx):
        actor = ctx["instance_handle"]
        counts[actor] += 1
        if ctx["capability"] == HVA:
            return [inconclusive(ctx["inbound"][0], "No evidence."), WAIT]
        if counts[actor] == 1:
            return [hypotheses(4)]
        if counts[actor] == 2:
            return [request(f"H{i}", "Check path.") for i in range(1, 5)] + [WAIT]
        return [WAIT]

    def identify(ctx, payload):
        if ctx["instance_handle"] == "A3":
            sibling_returned.set()
        payload["usage"]["completion_tokens_details"] = {
            "reasoning_tokens": int(ctx["instance_handle"][1:])
        }

    with archive_sdk_http(tmp_path, None) if archive else nullcontext():
        async with asyncio.timeout(10):
            await diagnose(
                store, monkeypatch, respond, wire_reply=identify, max_concurrent_model_calls=4
            )
    assert max(active for _, _, active in trace) == 4
    assert (tmp_path / "sdk").exists() == archive
    html = export(db, CASE, tmp_path, sdk_root=tmp_path).read_text()
    events = json.loads(html.split('id="data">', 1)[1].split("</script>", 1)[0])["events"]
    with store.transaction(write=False) as tx:
        assert [e["raw"] for e in events] == list(tx.diagnosis_events(CASE))

    calls, latest = {}, {}
    rounds = Counter()
    requests, responses = [], []
    for e in events:
        raw, kind = e["raw"], e["kind"]
        p = raw.get("payload", raw)
        if kind == "invoked":
            actor = raw["actor"]
            rounds[actor] += 1
            latest[actor] = raw["turn"]
            calls[raw["turn"]] = (actor, len(calls) + 1, rounds[actor])
        turn = p.get("turn") or p.get("invocation")
        if kind in ("sent", "closed"):
            turn = latest[raw["actor"]]
        if turn:
            assert (e["agent"], e["call"], e["turn"]) == calls[turn], e["step"]
        elif kind in ("agent_created", "quiescence"):
            assert e["call"] is None
        if kind == "provider_request":
            requests.append(turn)
            assert ("request" in e) == archive
            if archive:
                assert e["audit"]["body_sha256"] == p["wire_sha256"]
                context = json.loads(e["request"]["messages"][-1]["content"])
                assert context["instance_handle"] == e["agent"]
        if kind == "provider_response":
            responses.append(turn)
            assert ("usage" in e) == archive
            if archive:
                details = e["usage"]["completion_tokens_details"]
                assert details["reasoning_tokens"] == int(e["agent"][1:])
        if kind == "action":
            assert e["tool"]["name"] == raw["name"]
    assert rounds == counts
    assert requests != responses and Counter(requests) == Counter(responses)
