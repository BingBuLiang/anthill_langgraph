"""M2-C offline selection through the real SQLite projection and SDK renderer."""

from dataclasses import replace
from json import dumps, loads
from unittest.mock import Mock

import pytest
from test_decision_projection import wire

from anthill.agents.registry import AgentRoleRegistry
from anthill.context.capacity import Measurement
from anthill.context.checkpoint import checkpoint, prepare
from anthill.context.decision_history import Delivery, Receipt
from anthill.context.decision_projection import DecisionInputs
from anthill.context.projection import load_context, model_input, validate_projection
from anthill.contracts.errors import PermissionDenied
from anthill.host.budget import BudgetResource
from anthill.host.exceptions import ModelCallFailed
from anthill.host.executor import runtime_hooks
from anthill.host.history import record_reply
from anthill.host.instances import create_agent
from anthill.infrastructure.agent_backends.structured_openai import OpenAIStructuredModel
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case

CASE = "case:access"


def test_capacity_compares_excess_against_last_accepted_request():
    cost = Measurement(800, 2010, 900, 850, 2000, "fixed", "initial")
    assert replace(cost, tokens=802, size=1950).improves(cost)
    assert not replace(cost, tokens=790, size=2030).improves(cost)
    assert not replace(cost, tokens=901, size=1950).improves(cost)
    both = replace(cost, tokens=950)
    assert not replace(both, tokens=940, size=2011).improves(both)
    assert replace(both, tokens=940).improves(both)
    soft = replace(cost, size=1950)
    smaller = replace(soft, size=1940)
    assert not smaller.improves(soft)
    assert not smaller.improves(soft, rejected=True)
    assert replace(smaller, wire_digest="changed").improves(soft, rejected=True)


class Offline:
    def __init__(self, path, texts, *, reads=(), quotas=None, switch=None, read_outcome="REJECTED"):
        self.path = path
        self.store = SQLiteDomainStore(path)
        self.record, self.call, _, self.actor, _ = archive_case(self.store, quotas=quotas)
        self.roles = AgentRoleRegistry.from_package()
        self.hooks = runtime_hooks(
            roles=self.roles, read_gateway=None, store=self.store, allow_model_raw_output=True,
            decision_source=lambda *_: self.inputs,
        )
        self.project = self.hooks["project"]
        self.backend = OpenAIStructuredModel(
            Mock(), roles=self.roles, api_key="offline_key", base_url="https://offline.invalid/v1",
            model="offline", provider_input_token_count=lambda *_: 100,
        )
        keys = frozenset(f"turn{i}" for i in range(len(texts)))
        self.inputs = DecisionInputs(keys, keys, (), dict.fromkeys(keys, "revision"))
        self.proofs = []
        with self.store.transaction() as tx:
            execution = self.load(tx)["projection"]["source_revision"]["execution"]
            if switch is not None:
                self.actor = create_agent(
                    tx, CASE, self.roles.get("diagnosis.verifier"), task_id="T0", hypothesis_id="H1"
                ).agent_id
            bindings = {}
            for i, text in enumerate(texts):
                if switch is not None and i in (0, switch):
                    if i:
                        tx.close_request(CASE, "Q1", self.actor)
                    rid = "Q2" if i else "Q1"
                    bindings = {"report": rid}
                    tx.add_message(CASE, rid, "REQUEST", "A1", self.actor,
                                   {"hypothesis": "H1@2" if i else "H1@1"})
                    tx.open_request(CASE, rid, "A1", self.actor)
                    tx.record(CASE, actor="A1", kind="action", turn="send-" + rid, name="request",
                              outcome="ACCEPTED", request_id=rid, ordinal=0)
                key = f"turn{i}"
                tx.claim_turn(CASE, self.actor, key)
                presentation = {"resident": [], "ws_protected_before": []}
                tx.record(CASE, kind="invoked", turn=key, actor=self.actor, selected=[], visible=[],
                          bindings=bindings,
                          basis={"presentation": presentation, "execution": execution})
                attempt = dict(actor=self.actor, turn=key, attempt=1, wire_sha256="fixture" + key)
                tx.record(CASE, kind="provider_request",
                          payload=dict(attempt, presentation=presentation))
                tx.record(CASE, kind="provider_response",
                          payload=dict(attempt, acknowledged_feedback=[]))
                calls = []
                if i in reads:
                    args = {"observation": "O1", "purpose": "compare", "lines": [1, 2]}
                    calls.append({"id": "id-" + key, "type": "function", "function": {
                        "name": "read_observation", "arguments": dumps(args),
                    }})
                record_reply(tx, CASE, self.actor, key,
                             {"role": "assistant", "content": text, "tool_calls": calls})
                if calls:
                    reason = "REPEAT" if read_outcome == "REJECTED" else "READ_FAILED"
                    seq = tx.record(CASE, kind="action", actor=self.actor, turn=key, ordinal=0,
                                    name="read_observation", outcome=read_outcome,
                                    reason_code=reason)
                    receipt = Receipt(0, "id-" + key, seq)
                    self.proofs.append(Delivery((CASE, self.actor), key, "proof-" + key,
                                                (receipt,), text, "unchanged"))
                tx.end_turn(CASE, key)

    def load(self, tx):
        return load_context(tx, CASE, self.actor, self.roles, self.hooks["authorize"],
                            self.hooks["resolve"], self.project)

    def validate(self, tx, context):
        validate_projection(tx, CASE, self.actor, context["owner"], model_input(context),
                            self.hooks["resolve"], self.hooks["authorize"], self.project)

    def measure(self, context):
        return self.backend.measure(self.roles.get(context["capability"]), model_input(context),
                                    [], 100_000)

    def fit(self, tx, context, measure, **options):
        return prepare(tx, CASE, self.actor, context, self.project, measure, **options)


async def test_hard_only_exact_fold_restart_and_revoke(tmp_path, monkeypatch):
    body = "unique text " * 200
    host = Offline(tmp_path / "case.db", [body, "latest"])
    with host.store.transaction() as tx:
        initial = host.load(tx)
        soft = host.fit(tx, initial, lambda c: replace(host.measure(c), tokens=900, work=1000))
        assert soft == initial
        limit = host.measure(initial).size - 100
        result = host.fit(tx, initial, lambda c: replace(host.measure(c), byte_limit=limit))
        host.validate(tx, result)
        assert host.measure(result).size <= limit
        assert checkpoint(tx, CASE, host.actor, decision_mode=True)["folded"] == ["turn0"]
        assert not checkpoint(tx, CASE, host.actor)["folded"]
    sent = await wire(monkeypatch, model_input(result))
    assert body not in str(sent)
    with SQLiteDomainStore(host.path).transaction() as tx:
        restored = host.load(tx)
        assert restored == result
        host.inputs = replace(host.inputs, authorized=frozenset())
        with pytest.raises(PermissionDenied):
            host.validate(tx, restored)


@pytest.mark.parametrize("blocked", [False, True])
def test_frozen_groups_are_request_local(tmp_path, blocked):
    host = Offline(tmp_path / "case.db", ["<gap>" + str(i) * 1200 + "</gap>" for i in range(2)]
                   + ["plain"] * 5)
    host.inputs = replace(host.inputs, recoverable=frozenset())
    with host.store.transaction() as tx:
        initial = host.load(tx)
        assert "last_assessment_and_gap" not in initial["projection"]
        limit = host.measure(initial).size - (300 if not blocked else 1800)
        result = host.fit(tx, initial, lambda c: replace(host.measure(c), byte_limit=limit))
        revision = result["projection"]["source_revision"]
        expected = ((("turn0", 0), "6A-2"), (("turn1", 0), "6C"))
        assert revision.decisions.omissions == (expected if blocked else expected[:1])
        assert revision.decisions.selection.latest.key == ("turn1", 0)
        expected = {("turn0", 0), ("turn1", 0)} if blocked else {("turn0", 0)}
        assert revision.coverage.omitted == expected
        assert revision.coverage.independent == (set() if blocked else {("turn1", 0)})
        host.validate(tx, result)
        assert host.load(tx) == initial
        assert not list(tx.actor_events(CASE, host.actor, kinds=("context_checkpoint",)))


def test_provider_retry_and_failed_trials_do_not_commit(tmp_path):
    pair = "<assessment>a</assessment><gap>b</gap>"
    plan = "<plan>" + "details" * 300 + "</plan>"
    host = Offline(tmp_path / "case.db", [pair + plan, "plain" * 300, "latest"])
    with host.store.transaction() as tx:
        initial = host.load(tx)
        with pytest.raises(ModelCallFailed):
            host.fit(tx, initial, lambda c: replace(host.measure(c), byte_limit=1))
        assert host.load(tx) == initial
        result = initial
        for folded, visible in [(["turn0"], True), (["turn0", "turn1"], True),
                                (["turn0", "turn1"], False)]:
            reduced = host.fit(tx, result, host.measure, rejected=True)
            assert host.measure(reduced).size < host.measure(result).size
            assert checkpoint(tx, CASE, host.actor, decision_mode=True)["folded"] == folded
            view = reduced["projection"]
            assert "last_assessment_and_gap" not in view
            assert ("investigation_memory" in view) == visible
            host.validate(tx, reduced)
            result = reduced
        with pytest.raises(ModelCallFailed):
            host.fit(tx, result, host.measure, rejected=True)


def test_fold_is_bound_to_turn_not_replacement_or_slot(tmp_path):
    host = Offline(tmp_path / "case.db", ["a", "b", None, None, None], reads=(2, 3, 4))
    host.inputs = replace(host.inputs, deliveries=tuple(host.proofs[:1]))
    with host.store.transaction() as tx:
        initial = host.load(tx)
        limit = host.measure(initial).size - 1
        result = host.fit(tx, initial, lambda c: replace(host.measure(c), byte_limit=limit))
        assert checkpoint(tx, CASE, host.actor, decision_mode=True)["folded"] == ["turn2"]
        host.validate(tx, result)
    for count in (2, 3):
        host.inputs = replace(host.inputs, deliveries=tuple(host.proofs[:count]))
        with SQLiteDomainStore(host.path).transaction() as tx:
            fresh = host.load(tx)
            revision = fresh["projection"]["source_revision"]
            assert revision.decisions.selection.h == tuple(f"turn{i}" for i in range(1, 5))
            assert revision.decisions.selection.protected == tuple(
                f"turn{i}" for i in range(count + 2, 5)
            )
            assert [k for k, _ in revision["units"]] == ["turn1", "turn3", "turn4"]
            host.validate(tx, fresh)


def test_soft_stop_and_rollback(tmp_path):
    host = Offline(tmp_path / "case.db", ["<gap>A</gap>", "unique", "<gap>B</gap>"])

    def measure(context):
        tokens = 580 if len(context["projection"]["native_history"]) == 2 else 900
        return replace(host.measure(context), tokens=tokens, work=1000,
                       size=tokens)

    with pytest.raises(RuntimeError, match="abort"):
        with host.store.transaction() as tx:
            result = host.fit(tx, host.load(tx), measure)
            revision = result["projection"]["source_revision"]
            assert revision.coverage.independent == {("turn0", 0)}
            assert result["projection"]["investigation_memory"] == [
                {"turn": "T1", "gap": "<gap>A</gap>"}
            ]
            assert not revision.decisions.omissions
            assert [k for k, _ in revision["units"]] == ["turn1", "turn2"]
            assert measure(result).tokens == 580
            host.validate(tx, result)
            raise RuntimeError("abort")
    with host.store.transaction() as tx:
        assert not checkpoint(tx, CASE, host.actor, decision_mode=True)["folded"]
        assert len(host.load(tx)["projection"]["native_history"]) == 3


async def test_default_selection_and_recall_without_index(tmp_path, monkeypatch):
    host = Offline(tmp_path / "case.db", [f"<gap>fact-{i}</gap>" for i in range(100)])
    with host.store.transaction() as tx:
        context = host.load(tx)
        assert host.fit(tx, context, host.measure) is context
        view = context["projection"]
        assert "history_index" not in view
        assert view["investigation_memory"] == [
            {"turn": f"T{i + 1}", "gap": f"<gap>fact-{i}</gap>"} for i in range(88, 96)
        ]
        assert [g.key for g in view["source_revision"].decisions.selection.m] == [
            (f"turn{i}", 0) for i in range(88, 96)
        ]
        host.validate(tx, context)
    sent = await wire(monkeypatch, model_input(context))
    assert [m["content"] for m in sent["messages"] if m["role"] == "assistant"] == [
        f"<gap>fact-{i}</gap>" for i in range(96, 100)
    ]
    with host.store.transaction() as tx:
        recall = host.hooks["tools"]["recall_context"][1]
        known = recall(tx, CASE, host.actor, {"ref": "T1", "purpose": "Check history."})
        assert known["target"]["ref"] == "turn0" and not known["new_knowledge"]
        host.inputs = replace(host.inputs, authorized=host.inputs.authorized - {"turn0"})
        with pytest.raises(PermissionDenied, match="RECALL_UNAVAILABLE"):
            recall(tx, CASE, host.actor, {"ref": "T1", "purpose": "Check history."})
        with pytest.raises(PermissionDenied):
            host.validate(tx, context)


async def test_directory_then_fragmented_recall_and_revoked_replay(tmp_path, record_property):
    body = "旧轮次" * 6400
    host = Offline(tmp_path / "case.db", [str(i) for i in range(8)] + [body] + ["later"] * 5)
    sizes = []

    async def page(ref, cursor=None):
        event = await host.call("recall_context", ref=ref, **({"cursor": cursor} if cursor else {}))
        assert event["outcome"] == "EXECUTED"
        host.inputs = replace(host.inputs, authorized=host.inputs.authorized | {event["turn"]})
        with host.store.transaction() as tx:
            view = host.load(tx)
            host.validate(tx, view)
            msg = view["projection"]["native_history"][-1]
            sizes.append(len(msg["content"].encode()))
            result = loads(msg["content"])["result"]
            assert not result["new_knowledge"]
            return result

    first = await page("history")
    assert len(first["history"]) == 8
    second = await page("history", first["next_cursor"])
    assert second["history"][0] == {"ref": "T9", "actions": []}
    cursor = None
    chunks = ""
    while True:
        current = await page("T9", cursor)
        for item in current["actions"]:
            assert item["offset"] == len(chunks)
            chunks += item["json_fragment"]
        cursor = current.get("next_cursor")
        if not cursor:
            break
    assert loads(chunks) == {"assistant": body}
    assert len(sizes) > 3 and sum(sizes) >= len(body.encode())
    record_property("recall_tool_message_bytes", sizes)
    with host.store.transaction() as tx:
        # Unconfirmed pages occupy H and cannot be folded until their receipt is proven.
        pending = host.load(tx)
        with pytest.raises(ModelCallFailed, match="LLM_INPUT_LIMIT"):
            host.fit(tx, pending, host.measure, rejected=True)
        seq, page_event = list(tx.actor_events(CASE, host.actor, kinds=("action",)))[-2]
        origin = page_event["turn"]
        proof = Delivery((CASE, host.actor), origin, "page", (Receipt(0, "call_" + origin, seq),))
        host.inputs = replace(host.inputs, deliveries=(proof,),
                              recoverable=host.inputs.recoverable | {origin})
        view = host.load(tx)
        adapted = host.fit(tx, view, host.measure, rejected=True)
        assert checkpoint(tx, CASE, host.actor, decision_mode=True)["folded"] == [origin]
        host.validate(tx, adapted)
        assert host.measure(adapted).size < host.measure(view).size
    host.inputs = replace(host.inputs, authorized=host.inputs.authorized - {"turn8"})
    with host.store.transaction() as tx, pytest.raises(PermissionDenied):
        host.load(tx)


def test_exhausted_recall_budget_cannot_justify_fold(tmp_path):
    host = Offline(tmp_path / "case.db", ["unique" * 500, "last"],
                   quotas={BudgetResource.EVIDENCE_ACCESS: 0})
    with host.store.transaction() as tx:
        initial = host.load(tx)
        assert not initial["projection"]["source_revision"].decisions.inputs.recoverable
        with pytest.raises(ModelCallFailed):
            host.fit(tx, initial, host.measure, rejected=True)


@pytest.mark.parametrize("gain", [False, True])
async def test_remeasure_migrated_assessment_and_observation(tmp_path, monkeypatch, gain):
    host = Offline(tmp_path / "case.db", [])
    host.record()
    text = "<assessment>material finding</assessment>"

    def annotate(tx, case, actor, turn, message):
        record_reply(tx, case, actor, turn, {**message, "content": text})

    with monkeypatch.context() as patch:
        patch.setattr("tests.archive_fixture.record_reply", annotate)
        first = await host.call(line_range=[1, 1])
    second = await host.call("search_observations", query="absent")
    origin = first["turn"]
    keys = frozenset({origin, second["turn"]})
    with host.store.transaction() as tx:
        seq = next(n for n, e in tx.actor_events(CASE, host.actor, kinds=("action",))
                   if e["turn"] == origin)
        proof = Delivery((CASE, host.actor), origin, "proof", (Receipt(0, "call_" + origin, seq),),
                         text, "first")
        host.inputs = DecisionInputs(keys, keys, (proof,), {})
        initial = host.load(tx)
        trials = []

        def measure(ctx):
            measured = host.measure(ctx)
            view = ctx["projection"]
            revision = view["source_revision"]
            moved = origin not in dict(revision["units"])
            if moved:
                assert revision.coverage.independent == {(origin, 0)}
                assert view["investigation_memory"] == [{"turn": "T1", "assessment": text}]
                assert view["evidence_bodies"][0]["text"] == "alpha beta gamma"
                trials.append(measured.size)
            return replace(measured, tokens=500 if moved and gain else 900, work=1000,
                           size=900 if not moved else (800 if gain else 1000))

        result = host.fit(tx, initial, measure)
        assert trials
        assert (result != initial) == gain
        assert result["projection"]["material_refs"] == initial["projection"]["material_refs"]
        assert not list(tx.actor_events(CASE, host.actor, kinds=("material_delivered",)))
        host.validate(tx, result)


def test_old_assignment_before_current_and_no_promotion(tmp_path):
    texts = [f"<gap>{i}</gap>" for i in range(5)] + ["last"] * 5
    host = Offline(tmp_path / "case.db", texts, switch=4)

    def measure(ctx):
        rev = ctx["projection"]["source_revision"]
        used = 1200 - 20 * len(rev.coverage.independent) - 70 * len(rev.coverage.omitted)
        return Measurement(used, used, 880, 800, 5000, "fixture")

    with host.store.transaction() as tx:
        initial = host.load(tx)
        memory = [
            {"turn": f"T{i + 1}", "gap": texts[i], "request_id": "Q1", "hypothesis": "H1@1"}
            for i in range(4)
        ] + [{"turn": "T5", "gap": texts[4]}]
        assert initial["projection"]["investigation_memory"] == memory
        result = host.fit(tx, initial, measure)
        rev = result["projection"]["source_revision"]
        assert rev.decisions.omissions == (
            *(((f"turn{i}", 0), "6A-1") for i in range(4)), (("turn4", 0), "6C")
        )
        assert rev.decisions.selection.latest.task.request == "Q2"
        assert rev.coverage.omitted == {(f"turn{i}", 0) for i in range(5)}
        host.validate(tx, result)
        restored = host.load(tx)
        assert restored["projection"]["investigation_memory"] == memory
        recall = host.hooks["tools"]["recall_context"][1]
        assert recall(tx, CASE, host.actor, {"ref": "T2", "purpose": "Check history."})["target"]["ref"] == "turn1"


async def test_window_advances_without_backfill_and_forced_turn_wins(tmp_path):
    host = Offline(tmp_path / "case.db", ["a" * 1200, "b" * 1200, "c", "d"])
    host.record()
    with host.store.transaction() as tx:
        initial = host.load(tx)
        limit = host.measure(initial).size - 1600
        result = host.fit(tx, initial, lambda c: replace(host.measure(c), byte_limit=limit))
        assert checkpoint(tx, CASE, host.actor, decision_mode=True)["folded"] == ["turn0", "turn1"]
        host.validate(tx, result)
    event = await host.call("search_observations", query="absent")
    last = event["turn"]
    with host.store.transaction() as tx:
        seq = next(n for n, row in tx.actor_events(CASE, host.actor, kinds=("action",))
                   if row["turn"] == last)
        proof = Delivery((CASE, host.actor), last, "next", (Receipt(0, "call_" + last, seq),))
        host.inputs = replace(host.inputs, authorized=host.inputs.authorized | {last},
                              deliveries=(proof,))
        fresh = host.load(tx)
        rev = fresh["projection"]["source_revision"]
        assert rev.decisions.selection.h == ("turn1", "turn2", "turn3", last)
        assert [k for k, _ in rev["units"]] == ["turn2", "turn3", last]
        host.inputs = replace(host.inputs, forced=frozenset({"turn1"}))
        with pytest.raises(PermissionDenied):
            host.validate(tx, fresh)
        revised = host.load(tx)
        assert revised["projection"]["source_revision"]["units"][0][0] == "turn1"
        host.validate(tx, revised)
