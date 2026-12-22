"""Exercise isolated decision candidates over an offline Host/SQLite snapshot."""

import json
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_runtime_evaluation import CASE, WAIT

from anthill.agents.registry import AgentRoleRegistry
from anthill.context.checkpoint import checkpoint
from anthill.context.decision_history import Delivery, Receipt, reconstruct
from anthill.context.decision_projection import Decisions
from anthill.context.decision_selection import select
from anthill.context.material_ranges import Ranges, Span
from anthill.context.projection import model_input, validate_projection
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host import loop
from anthill.host.history import covered_spans, projected_results, raw_spans
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

TEXT = "left-mark\ncenter-mark\nright-mark\n"
READ = ("read_observation", {"observation": "O1", "purpose": "Verify output."})


A = "<assessment>A</assessment>"
G = "<gap>B</gap>"
P = "<plan>C</plan>"
FULL = "\n".join([A, G, P])


async def snapshot(tmp_path, monkeypatch, inspect, texts=(), *, split=False, parallel=False):
    store = SQLiteDomainStore(tmp_path / "decision.db")
    load = loop.load_context
    samples = []

    def capture(tx, case, actor, roles, authorize, resolve, project):
        context = load(tx, case, actor, roles, authorize, resolve, project)
        view = context["projection"]
        request = view["source_revision"].request
        if request.facts.t != 4 or samples:
            return context
        history = tx.history(case, actor)
        before = tx.diagnosis_events(case)

        # Fixed M2-A proofs for this comparison, never imported as live deliveries.
        proofs = []
        for sequence, action in tx.actor_events(case, actor, kinds=("action",)):
            key = action["turn"]
            _, reply, _ = tx.turn(case, key)
            i = action["ordinal"]
            if parallel and i == 1:
                continue  # Only the first receipt in the parallel batch is confirmed.
            call = reply["tool_calls"][i]
            proofs.append(Delivery((case, actor), key, f"input-{key}",
                                   (Receipt(i, call["id"], sequence),),
                                   None if split else reply.get("content")))
        frozen = reconstruct(tx, case, actor, deliveries=proofs)
        ids = frozenset(t.turn for t in frozen.turns)
        selection = select(frozen, authorized=ids, revisions={})

        def candidate(native, choice=request.choice, *, folded=(), protected=(),
                      verify=False, **options):
            fixed = replace(selection, h=tuple(t.turn for t in frozen.turns if t.turn in native),
                            protected=selection.protected + tuple(protected))
            decisions = replace(Decisions(frozen, fixed, ids), **options)
            state = {**checkpoint(tx, case, actor), "_request": replace(request, choice=choice),
                     "_decisions": decisions, "folded": list(folded)}
            output = project(tx, case, actor, history, events=context["events"], state=state)
            assert output["source_revision"].matches(output)
            output.pop("skill_catalog", None)
            visible = model_input({**context, "projection": output})
            assert isinstance(visible, dict)
            if verify:
                # Supply the same fixed offline decision to the existing authorization check.
                def rebuild(*args, events, state):
                    return project(*args, events=events, state={
                        **state, "_decisions": decisions, "folded": list(folded),
                    })

                def validate(value):
                    validate_projection(tx, case, actor, context["owner"], value,
                                        resolve, authorize, rebuild)

                validate(visible)
                if "current_investigation" in output:
                    for field in ("assessment", "turn"):
                        corrupt = deepcopy(visible)
                        corrupt["projection"]["current_investigation"][0][field] = "forged"
                        with pytest.raises(PermissionDenied, match="MODEL_INPUT_VIEW_CHANGED"):
                            validate(corrupt)
            return visible

        samples.extend(inspect(tx, actor, request, candidate))
        assert before == tx.diagnosis_events(case)
        return context

    steps = iter([[read("ip addr")], [READ, query()] if parallel else [READ], [query()]])
    content = iter(texts)

    def annotate(ctx, payload):
        payload["choices"][0]["message"]["content"] = next(content, None)

    with monkeypatch.context() as patch:
        patch.setattr(loop, "load_context", capture)
        await run_captures(store, patch, lambda _: next(steps, [WAIT]),
                           {"EXAMPLE": {"ip addr": TEXT}}, wire_reply=annotate)
    assert samples
    return store, samples


async def wire(monkeypatch, context):
    sent = []

    async def receive(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "offline", "object": "chat.completion", "created": 1, "model": "offline",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ok"}}],
        })

    class Offline(httpx.AsyncClient):
        def __init__(self, **options):
            super().__init__(**{**options, "transport": httpx.MockTransport(receive)})

    roles = AgentRoleRegistry.from_package()
    backend = OpenAIStructuredModel(
        Mock(), roles=roles, api_key="offline_key", base_url="https://offline.invalid/v1",
        model="offline", provider_input_token_count=lambda *_: 100,
    )
    with monkeypatch.context() as patch:
        patch.setattr(httpx, "AsyncClient", Offline)
        await backend.invoke(roles.get(context["capability"]), context, [], 100_000)
    return sent[0]


async def test_observation_survives_exit_without_turn_or_index(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        turns = [e["turn"] for _, e in tx.actor_events(CASE, actor, kinds=("response",))]
        control = candidate(set(turns[1:]))
        detached = candidate({turns[2]}, verify=True)
        assert detached == candidate({turns[2]})
        assert "history_index" not in detached["projection"]
        assert "evidence_bodies" not in control["projection"]
        assert detached["projection"]["evidence_bodies"][0]["text"] == TEXT
        full, = request.choice.selected_ranges.spans
        raw, = tx.observation(CASE, "O1").raw_output_refs
        assert full.source.blob_digest == raw.digest
        assert full.source.stream == raw.stream == "stdout"
        for context in (control, detached):
            revision = context["projection"]["source_revision"]
            assert revision["origins"] == [[turns[1], 0, f"window:O1:0:{len(TEXT)}"]]
        return control, detached

    store, contexts = await snapshot(tmp_path, monkeypatch, inspect)
    for index, context in enumerate(contexts):
        body = await wire(monkeypatch, context)
        assert json.dumps(body).count("center-mark") == 1
        messages = body["messages"]
        assert len([m for m in messages if m["role"] == "assistant"]) == 2 - index
        projection = json.loads(messages[-1]["content"])["projection"]
        projection["native_history"] = messages[1:-1]
        pins = set(projection["material_refs"])
        with store.transaction(write=False) as tx:
            parts = raw_spans(tx, CASE, projected_results(projection, dict), pins)
            assert parts[0] == {("O1", "stdout"): [(0, len(TEXT), TEXT.encode())]}
            assert covered_spans(tx, CASE, parts, pins) == [f"window:O1:0:{len(TEXT)}"]


def turns(tx, actor):
    return [e["turn"] for _, e in tx.actor_events(CASE, actor, kinds=("response",))]


async def test_plan_removed_from_sdk_copy_only(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        first, second, last = turns(tx, actor)
        normal = candidate({first, second, last}, verify=True)
        protected = candidate({first, second, last}, protected={second}, folded={second})
        assert tx.turn(CASE, second)[1]["content"] == FULL
        assert normal["projection"]["source_revision"].coverage.covered == {second}
        assert "current_investigation" not in normal["projection"]
        return normal, protected

    _, contexts = await snapshot(tmp_path, monkeypatch, inspect, [None, FULL, P])
    trimmed, original = [await wire(monkeypatch, c) for c in contexts]
    replies = [m for m in trimmed["messages"] if m["role"] == "assistant"]
    assert replies[1]["content"] == A + "\n" + G
    assert replies[2]["content"] == P
    assert json.loads(replies[1]["tool_calls"][0]["function"]["arguments"]) == READ[1]
    replies[1]["content"] = FULL
    assert trimmed == original


@pytest.mark.parametrize("text, split, absent", [
    (P, False, True), (P, False, False), (FULL, True, True), ("only if " + FULL, False, True),
])
async def test_backend_compatibility_and_unproven_plan(tmp_path, monkeypatch, text, split, absent):
    def inspect(tx, actor, request, candidate):
        _, second, last = turns(tx, actor)
        return [candidate({second, last}, allow_absent_content=absent)]

    _, (context,) = await snapshot(tmp_path, monkeypatch, inspect, [None, text], split=split)
    body = await wire(monkeypatch, context)
    message = next(m for m in body["messages"] if m["role"] == "assistant")
    if text == P and absent:
        assert "content" not in message
    else:
        assert message["content"] == text
    assert message["tool_calls"][0]["function"]["name"] == "read_observation"


async def test_material_four_combinations_and_disjoint_slices(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        first, second, last = turns(tx, actor)
        choice = request.choice
        full, = choice.selected_ranges.spans
        pieces = Ranges([Span(full.source, 0, 8), Span(full.source, 6, 10),
                         Span(full.source, 22, full.end)])
        outputs = []
        for keep in (False, True):
            for ranges in (Ranges(), pieces, choice.selected_ranges):
                selected = replace(choice, selected_ranges=ranges)
                shown = candidate({first, second, last} if keep else {last}, selected)
                projection = shown["projection"]
                assert "history_index" not in projection
                if keep and not ranges:
                    result = json.loads(projection["native_history"][3]["content"])["result"]
                    assert result["restore"] == {"observation": "O1", "byte_range": [0, full.end]}
                    assert "text" not in result
                if ranges == pieces:
                    assert [b["byte_range"] for b in projection["evidence_bodies"]] == [
                        [0, 10], [22, full.end],
                    ]
                outputs.append(shown)
        wrong = Ranges([replace(full, source=replace(full.source, blob_digest="other"))])
        with pytest.raises(ContractViolation, match="UNAUTHORIZED"):
            candidate({last}, replace(choice, selected_ranges=wrong))
        return outputs

    _, contexts = await snapshot(tmp_path, monkeypatch, inspect)
    for i, context in enumerate(contexts):
        raw = json.dumps(await wire(monkeypatch, context))
        assert raw.count("center-mark") == int(i % 3 == 2)
        assert raw.count("left-mark") == raw.count("right-mark") == int(i % 3 != 0)


async def test_partition_rebinds_in_one_candidate_and_rejects_revocation(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        first, second, last = turns(tx, actor)
        all_ids = {first, second, last}
        full = candidate(all_ids)
        folded = candidate(all_ids, folded={first}, verify=True)
        projection = folded["projection"]
        assert projection["current_investigation"] == [
            {"turn": "T1", "assessment": "A", "gap": "B"},
        ]
        coverage = projection["source_revision"].coverage
        assert coverage.independent == {first} and coverage.covered == {second, last}
        cut = candidate(all_ids, folded={first}, omissions=((first, "6A-2"),))
        assert cut["projection"]["source_revision"].coverage.omitted == {first}
        assert "current_investigation" not in cut["projection"]
        assert "current_investigation" not in full["projection"]
        with pytest.raises(PermissionDenied):
            candidate(all_ids, authorized=frozenset({second, last}))
        with pytest.raises(PermissionDenied):
            candidate({last}, authorized=frozenset({second, last}))
        with pytest.raises(ContractViolation, match="OMISSION"):
            candidate({last}, omissions=((first, "6C"),))
        return [folded]

    _, (context,) = await snapshot(tmp_path, monkeypatch, inspect, [FULL, G, FULL])
    body = await wire(monkeypatch, context)
    projection = json.loads(body["messages"][-1]["content"])["projection"]
    assert projection["current_investigation"][0]["turn"] == "T1"
    assert "source_revision" not in projection


async def test_parallel_partial_confirmation_protects_whole_suffix(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        _, second, last = turns(tx, actor)
        return [candidate(set(), folded={second, last}, verify=True)]

    _, (context,) = await snapshot(tmp_path, monkeypatch, inspect, [None, FULL, P], parallel=True)
    body = await wire(monkeypatch, context)
    first, left, right, last, _ = body["messages"][1:-1]
    assert first["content"] == FULL and last["content"] == P
    assert [call["id"] for call in first["tool_calls"]] == [
        left["tool_call_id"], right["tool_call_id"],
    ]


async def test_last_native_occurrence_disappears_without_refreshing_age(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        first, second, last = turns(tx, actor)
        held = candidate({second, last})
        assert held["projection"]["source_revision"].coverage.covered == {first}
        assert "current_investigation" not in held["projection"]
        moved = candidate({second, last}, folded={second}, verify=True)
        assert moved["projection"]["current_investigation"] == [
            {"turn": "T1", "assessment": "A", "gap": "B"},
        ]
        return [moved]

    await snapshot(tmp_path, monkeypatch, inspect, [FULL, A + G, P])
