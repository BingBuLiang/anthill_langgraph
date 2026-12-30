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
READ = ("read_observation", {"observation_id": "O1", "line_range": [1, 3]})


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

        def candidate(h=5, choice=request.choice, *, folded=(), forced=(),
                      verify=False, **options):
            selection = select(frozen, authorized=ids, revisions={}, h=h, forced=forced)
            source = view["source_revision"].decisions.inputs
            assert source.authorized == ids
            options.setdefault("allow_absent_content", source.allow_absent_content)
            decisions = replace(Decisions(frozen, selection, ids, inputs=source), **options)
            state = {**checkpoint(tx, case, actor), "_request": replace(request, choice=choice),
                     "_decisions": decisions, "folded": list(folded)}
            output = project(tx, case, actor, history, events=context["events"], state=state)
            assert output["source_revision"].matches(output)
            output.pop("skill_catalog", None)
            # Receipt identities exist only before the public model projection.
            if choice == request.choice and output.get("evidence_bodies"):
                pins = set(output["material_refs"])
                parts = raw_spans(tx, case, projected_results(output, dict), pins)
                assert parts[0] == {("O1", "stdout"): [(0, len(TEXT), TEXT.encode())]}
                assert covered_spans(tx, case, parts, pins) == [f"window:O1:0:{len(TEXT)}"]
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
                if "investigation_memory" in output:
                    for field in ("assessment", "turn", "first_turn"):
                        corrupt = deepcopy(visible)
                        corrupt["projection"]["investigation_memory"][0][field] = "forged"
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


async def wire(monkeypatch, context, *, verify=None, tools=None):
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
    checked = []

    def validate(restored):
        assert restored == context
        if verify:
            verify(restored)
        checked.append(restored)

    backend.validate_input = validate
    with monkeypatch.context() as patch:
        patch.setattr(httpx, "AsyncClient", Offline)
        await backend.invoke(roles.get(context["capability"]), context, tools or [], 100_000)
    assert len(checked) == 1
    return sent[0]


async def test_observation_survives_exit_without_turn_or_index(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        turns = [e["turn"] for _, e in tx.actor_events(CASE, actor, kinds=("response",))]
        control = candidate(h=2)
        detached = candidate(h=1, verify=True)
        assert detached == candidate(h=1)
        assert "history_index" not in detached["projection"]
        assert (control["projection"]["observation_bodies"]
                == detached["projection"]["observation_bodies"])
        assert detached["projection"]["observation_bodies"][0]["text"] == TEXT
        full, = request.choice.selected_ranges.spans
        raw, = tx.observation(CASE, "O1").outputs
        assert full.source.blob_digest == raw.digest
        assert full.source.stream == raw.stream == "stdout"
        for context in (control, detached):
            revision = context["projection"]["source_revision"]
            # Re-reading resident lines yields UNCHANGED; the first read owns the bytes.
            assert revision["origins"] == [[turns[0], 0, f"window:O1:0:{len(TEXT)}"]]
        return control, detached

    store, contexts = await snapshot(tmp_path, monkeypatch, inspect)
    for index, context in enumerate(contexts):
        body = await wire(monkeypatch, context)
        assert json.dumps(body).count("center-mark") == 1
        messages = body["messages"]
        assert len([m for m in messages if m["role"] == "assistant"]) == 2 - index
        projection = json.loads(messages[-1]["content"])["projection"]
        projection["native_history"] = messages[1:-1]
        private = context["projection"]
        pins = set(private["material_refs"])
        assert not any(pin.startswith("window:") for pin in projection["material_refs"])
        [body] = projection["observation_bodies"]
        assert body["line_range"] == [1, 3] and body["text"] == TEXT
        assert pins == {f"window:O1:0:{len(TEXT)}"}
        assert private["source_revision"]["presentation"]["resident"] == [
            ["O1", "stdout", 0, len(TEXT), f"window:O1:0:{len(TEXT)}"]
        ]


def turns(tx, actor):
    return [e["turn"] for _, e in tx.actor_events(CASE, actor, kinds=("response",))]


async def test_plan_preserved_in_sdk_copy(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        _, second, _ = turns(tx, actor)
        normal = candidate(verify=True)
        protected = candidate(forced={second}, folded={second})
        assert tx.turn(CASE, second)[1]["content"] == FULL
        coverage = normal["projection"]["source_revision"].coverage
        assert coverage.covered == coverage.independent == coverage.omitted == set()
        assert "investigation_memory" not in normal["projection"]
        return normal, protected

    _, contexts = await snapshot(tmp_path, monkeypatch, inspect, [None, FULL, P])
    normal, original = [await wire(monkeypatch, c) for c in contexts]
    replies = [m for m in normal["messages"] if m["role"] == "assistant"]
    assert replies[1]["content"] == FULL
    assert replies[2]["content"] == P
    assert json.loads(replies[1]["tool_calls"][0]["function"]["arguments"]) == READ[1]
    assert normal == original


@pytest.mark.parametrize("text, split, absent", [
    (P, False, True), (P, False, False), (FULL, True, True), ("only if " + FULL, False, True),
])
async def test_backend_compatibility_and_unproven_plan(tmp_path, monkeypatch, text, split, absent):
    def inspect(tx, actor, request, candidate):
        return [candidate(h=2, allow_absent_content=absent)]

    _, (context,) = await snapshot(tmp_path, monkeypatch, inspect, [None, text], split=split)
    body = await wire(monkeypatch, context)
    message = next(m for m in body["messages"] if m["role"] == "assistant")
    assert message["content"] == text
    assert message["tool_calls"][0]["function"]["name"] == "read_observation"


async def test_material_four_combinations_and_disjoint_slices(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        choice = request.choice
        full, = choice.selected_ranges.spans
        pieces = Ranges([Span(full.source, 0, 8), Span(full.source, 6, 10),
                         Span(full.source, 22, full.end)])
        outputs = []
        for keep in (False, True):
            for ranges in (Ranges(), pieces, choice.selected_ranges):
                selected = replace(choice, selected_ranges=ranges)
                shown = candidate(h=5 if keep else 1, choice=selected)
                projection = shown["projection"]
                assert "history_index" not in projection
                if keep and not ranges:
                    result = json.loads(projection["native_history"][3]["content"])
                    assert result["status"] == "UNCHANGED"
                    assert result["observation_id"] == "O1" and result["line_ranges"] == [[1, 3]]
                    assert "text" not in result and "segments" not in result
                if ranges == pieces:
                    assert [b["line_range"] for b in projection["observation_bodies"]] == [
                        [1, 1], [3, 3],
                    ]
                outputs.append(shown)
        wrong = Ranges([replace(full, source=replace(full.source, blob_digest="other"))])
        with pytest.raises(ContractViolation, match="UNAUTHORIZED"):
            candidate(h=1, choice=replace(choice, selected_ranges=wrong))
        return outputs

    _, contexts = await snapshot(tmp_path, monkeypatch, inspect)
    for i, context in enumerate(contexts):
        raw = json.dumps(await wire(monkeypatch, context))
        assert raw.count("center-mark") == int(i % 3 == 2)
        assert raw.count("left-mark") == raw.count("right-mark") == int(i % 3 != 0)


async def test_partition_rebinds_in_one_candidate_and_rejects_revocation(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        first, second, last = turns(tx, actor)
        full = candidate()
        folded = candidate(folded={first}, verify=True)
        assert "investigation_memory" not in full["projection"]
        assert not full["projection"]["source_revision"].coverage.independent
        assert folded["projection"]["source_revision"].coverage.independent == {(first, 0)}
        assert folded["projection"]["investigation_memory"] == [
            {"turn": "T1", "assessment": A, "gap": G}
        ]
        moved = candidate(h=2, verify=True)
        projection = moved["projection"]
        assert projection["investigation_memory"] == [
            {"turn": "T1", "assessment": A, "gap": G},
        ]
        coverage = projection["source_revision"].coverage
        assert coverage.independent == {(first, 0)} and coverage.covered == set()
        cut = candidate(h=2, omissions=(((first, 0), "6C"),))
        assert cut["projection"]["source_revision"].coverage.omitted == {(first, 0)}
        assert "investigation_memory" not in cut["projection"]
        partial = candidate(h=1, omissions=(((first, 0), "6A-2"),))["projection"]
        assert partial["source_revision"].coverage.omitted == {(first, 0)}
        assert partial["source_revision"].coverage.independent == {(second, 0)}
        assert partial["investigation_memory"] == [{"turn": "T2", "gap": G}]
        with pytest.raises(PermissionDenied):
            candidate(authorized=frozenset({second, last}))
        with pytest.raises(PermissionDenied):
            candidate(h=1, authorized=frozenset({second, last}))
        with pytest.raises(ContractViolation, match="OMISSION"):
            candidate(h=1, omissions=(((first, 0), "6C"),))
        return [moved]

    _, (context,) = await snapshot(tmp_path, monkeypatch, inspect, [FULL, G, FULL])
    body = await wire(monkeypatch, context)
    messages = body["messages"]
    assert [m["role"] for m in messages] == [
        "system", "user", "assistant", "tool", "assistant", "tool", "user",
    ]
    assert json.loads(messages[1]["content"]) == {
        "notice": context["projection"]["investigation_guidance"],
        "investigation_memory": [{"turn": "T1", "assessment": A, "gap": G}],
    }
    projection = json.loads(messages[-1]["content"])["projection"]
    assert "investigation_memory" not in projection
    assert "investigation_guidance" not in projection
    assert "source_revision" not in projection


async def test_parallel_partial_confirmation_protects_whole_suffix(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        _, second, last = turns(tx, actor)
        context = candidate(h=1, forced={last}, folded={second, last}, verify=True)
        assert "investigation_memory" not in context["projection"]
        return [context]

    _, (context,) = await snapshot(tmp_path, monkeypatch, inspect, [None, FULL, P], parallel=True)
    body = await wire(monkeypatch, context)
    first, left, right, last, _ = body["messages"][1:-1]
    assert first["content"] == FULL and last["content"] == P
    assert [call["id"] for call in first["tool_calls"]] == [
        left["tool_call_id"], right["tool_call_id"],
    ]


async def test_last_native_occurrence_disappears_without_refreshing_age(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        first, second, _ = turns(tx, actor)
        held = candidate(h=2)
        moved = candidate(h=2, folded={second}, verify=True)
        assert "investigation_memory" not in held["projection"]
        assert not held["projection"]["source_revision"].coverage.independent
        for context in (moved, candidate(h=1)):
            projection = context["projection"]
            assert projection["source_revision"].coverage.covered == set()
            assert projection["source_revision"].coverage.independent == {(second, 0)}
            assert projection["investigation_memory"] == [
                {"first_turn": "T1", "turn": "T2", "assessment": A, "gap": G},
            ]
            assert "last_assessment_and_gap" not in projection
        return [moved]

    await snapshot(tmp_path, monkeypatch, inspect, [FULL, A + G, P])


async def test_protected_and_native_cover_only_the_same_run(tmp_path, monkeypatch):
    def inspect(tx, actor, request, candidate):
        first, second, _ = turns(tx, actor)
        projection = candidate(h=1, forced={second}, verify=True)["projection"]
        assert projection["investigation_memory"] == [{"turn": "T1", "gap": G}]
        assert projection["source_revision"].coverage.independent == {(first, 0)}
        return [projection]

    await snapshot(tmp_path, monkeypatch, inspect, [G + FULL * 15, FULL, FULL])


async def test_observation_and_overlapping_evidence_on_wire(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "overlap.db")
    steps = iter([
        [read("ip addr")],
        [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 2], [2, 3]]})],
        [WAIT],
    ])
    submitted = []
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]),
                       {"EXAMPLE": {"ip addr": TEXT}}, submitted=submitted)
    for i in (1, 2):
        messages = submitted[i]["messages"]
        view = json.loads(messages[-1]["content"])["projection"]
        assert "evidence_bodies" not in view
        [body] = view["observation_bodies"]
        assert body["observation_id"] == "O1" and body["line_range"] == [1, 3]
        assert body["text"] == TEXT and json.dumps(messages).count("center-mark") == 1
        hidden = {"material_ref", "byte_range", "start_byte", "end_byte", "evidence_id"}
        assert hidden.isdisjoint(body)
        if i == 1:
            assert body["evidence_refs"] == []
        else:
            assert body["evidence_refs"] == [
                {"ref": "E1", "line_range": [1, 2]}, {"ref": "E2", "line_range": [2, 3]},
            ]
            assert {e["evidence_id"]: e["consumption"] for e in view["evidence_index"]} == {
                "E1": "RESIDENT", "E2": "RESIDENT",
            }


def test_partial_shared_body_links_only_matching_index_ranges():
    body = {
        "observation_id": "O1", "stream": "stdout", "line_range": [3, 4], "text": "c\nd\n",
        "material_ref": "window:O1:4:8", "partial_for": "E1", "partial": True,
        "evidence_id": "E1", "read_evidence": {"evidence_id": "E1"},
    }
    rows = [
        {"observation_id": oid, "stream": stream, "line_range": lines, "evidence_id": f"E{i}",
         "referenceable": False}
        for i, (oid, stream, lines) in enumerate([
            ("O1", "stdout", [3, 8]), ("O1", "stdout", [1, 3]), ("O2", "stdout", [3, 4]),
            ("O1", "stderr", [3, 4]), ("O1", "stdout", [5, 6]),
        ], 1)
    ]
    ctx = {
        "events": [], "capability": "diagnosis.general", "owner": "A2", "instance_handle": "A2",
        "outbound": [], "stall_feedback": {"reason_code": "REPEATED_READ", "guidance": "retry"},
        "projection": {
            "feedback": [], "diagnostic_hypotheses": [], "evidence_bodies": [body],
            "evidence_index": rows,
            "source_revision": {"presentation": {"evidence_states": ["INDEX_ONLY"] * len(rows)}},
        },
    }
    original = deepcopy(ctx)
    visible = model_input(ctx)
    assert ctx == original
    view = visible["projection"]
    [part] = view["observation_bodies"]
    assert part["partial"] and part["text"] == body["text"]
    assert "partial_for" not in part and "evidence_id" not in part
    assert part["evidence_refs"] == [
        {"ref": "E1", "line_range": [3, 8]}, {"ref": "E2", "line_range": [1, 3]},
    ]
    assert all(e["consumption"] == "INDEX_ONLY" and not e["referenceable"]
               for e in view["evidence_index"])
    guidance = visible["stall_feedback"]["guidance"]
    assert "1 个原始观测片段" in guidance and "完整覆盖 0 条" in guidance
