"""Exercise isolated M2 candidates with the actual context, transport and Host receipts."""

import json
from copy import deepcopy
from dataclasses import replace

import httpx
import pytest
from test_ca_a_structural_discovery import query, read, run_captures
from test_evidence_lifecycle import select as evidence
from test_runtime_evaluation import CASE, WAIT

from anthill.context.checkpoint import checkpoint
from anthill.context.material_ranges import Ranges, Span
from anthill.context.working_set_facts import read_attempts, request_facts
from anthill.context.working_set_projection import validate_candidate
from anthill.contracts.errors import ContractViolation
from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host import loop, runtime
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def forbid_body(*args, **kwargs):
    pytest.fail("Empty intersection attempted an archive read")


def observe_production(monkeypatch, inspect):
    original = runtime.runtime_hooks

    def hooks(**kwargs):
        bound = original(**kwargs)
        project = bound["project"]

        def render(tx, case, actor, history, *, events, state=None):
            view = project(tx, case, actor, history, events=events, state=state)
            if state is not None:
                return view
            request = view["source_revision"].request

            def candidate(selection, **changes):
                test = replace(request, choice=selection,
                               access=changes.pop("_access", request.access))
                local = {**checkpoint(tx, case, actor), "_request": test, **changes}
                return project(tx, case, actor, history, events=events, state=local)

            inspect(tx, request.facts, request.choice, candidate, view, request.access)
            return view

        return {**bound, "project": render}

    monkeypatch.setattr(runtime, "runtime_hooks", hooks)


async def test_real_windows_reuse_folding_and_recall(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "windows.db")
    submitted, checked = [], set()
    text = "left-mark\ncenter-mark\nright-mark\n"

    def inspect(tx, facts, choice, candidate, view, access):
        if facts.t < 3:
            return
        checked.add(facts.t)
        assert json.dumps(view).count("center-mark") == 1
        if facts.t != 6:
            return
        assert facts.focus and facts.previous == choice.selected_ranges
        [full] = choice.selected_ranges.spans
        for selected in (Ranges(), Ranges([Span(full.source, 10, 22)]), facts.previous):
            # Perturb only the upper bound to exercise each entry's intersection.
            limited = replace(choice, selected_ranges=selected)
            turns = [t for t, _ in view["source_revision"]["units"]]
            for folded in ([], turns[:-1]):
                with monkeypatch.context() as guard:
                    if not selected:
                        guard.setattr(RawOutputStore, "_read", forbid_body)
                    output = candidate(limited, folded=folded)
                raw = json.dumps(output)
                analysis_calls = [
                    msg["tool_calls"][0]["function"]["name"] for msg in output["native_history"]
                    if msg.get("content") == "NAT applies only on return traffic."
                ]
                assert analysis_calls == ["read_cli", "read_observation"]
                assert raw.count("center-mark") == int(bool(selected))
                assert raw.count("left-mark") == int(selected == facts.previous)
                assert raw.count("right-mark") == int(selected == facts.previous)
                assert output["source_revision"]["presentation"]["resident"] == [
                    ["O1", "stdout", s.start, s.end,
                     "E1" if selected == facts.previous else f"window:O1:{s.start}:{s.end}"]
                    for s in selected.spans
                ]
                assert ("E1" in output["material_refs"]) == (selected == facts.previous)
        hole = Ranges([Span(full.source, 0, 10), Span(full.source, 22, full.end)])
        split = candidate(replace(choice, selected_ranges=hole))
        assert "center-mark" not in json.dumps(split)
        assert "E1" not in split["material_refs"]
        assert [b["byte_range"] for b in split["evidence_bodies"]] == [[0, 10], [22, full.end]]
        with pytest.raises(ContractViolation, match="UNAUTHORIZED"):
            candidate(choice, _access=replace(access, authorized=Ranges()))
        mismatch = deepcopy(view)
        tool = next(m for m in mismatch["native_history"] if m["role"] == "tool")
        tool["tool_call_id"] = "wrong-call"
        with pytest.raises(ContractViolation, match="HISTORY_MISMATCH"):
            validate_candidate(tx, choice, mismatch, dict)
        corrupt = deepcopy(view)
        first_tool = next(m for m in corrupt["native_history"]
                          if m["role"] == "tool" and "center-mark" in m["content"])
        first_tool["content"] = first_tool["content"].replace("center-mark", "forged-mark")
        with pytest.raises(ContractViolation, match="ARCHIVE_SOURCE_CHANGED"):
            validate_candidate(tx, choice, corrupt, dict)
        with pytest.raises(ContractViolation, match="OUT_OF_BOUNDS"):
            validate_candidate(tx, replace(choice, selected_ranges=Ranges()), view, dict)

    def analysis(ctx, payload):
        if len(submitted) <= 2:
            payload["choices"][0]["message"]["content"] = "NAT applies only on return traffic."

    observe_production(monkeypatch, inspect)
    steps = iter([[read("ip addr")], [("read_observation", {"purpose": "Verify output.", "observation": "O1"})],
                  [("search_observations", {"purpose": "Locate matches.", "observations": ["O1"], "query": "center"})],
                  [evidence([1, 3])], [("inspect_evidence", {"ref": "E1"})],
                  [("recall_context", {"purpose": "Recheck prior findings.", "ref": "T1"})], [query()]])
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]),
                       {"EXAMPLE": {"ip addr": text}}, submitted=submitted, wire_reply=analysis)
    assert checked >= {3, 4, 5, 6, 7}
    assert all(json.dumps(wire).count("center-mark") == 1 for wire in submitted[1:])
    with store.transaction(write=False) as tx:
        actor = tx.execution(CASE)[0]
        history = read_attempts(tx, CASE, actor)
        assert all(a.actual == history[1].actual for a in history[2:])


async def test_request_report_and_receiver_only_evidence(tmp_path, monkeypatch):
    from test_hva_runtime import request
    from test_runtime_evaluation import HVA

    store = SQLiteDomainStore(tmp_path / "roles.db")
    submitted, scopes = [], {}
    monkeypatch.setattr(loop, "PROVIDER_BACKOFF", (0.001, 0.002))
    retries = []
    checkpoints = {}
    run = runtime.run_case

    async def restart(db, case, **options):
        dispatch = loop.dispatch

        def cut(tx, case, turn, ordinal, **kwargs):
            actor = tx.turn(case, turn)[0]
            if tx.invocation(case, turn)["selected"] and actor not in checkpoints:
                checkpoints[actor] = request_facts(tx, case, actor, []), checkpoint(tx, case, actor)
                raise RuntimeError("after formal message")
            return dispatch(tx, case, turn, ordinal, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", cut)
            while True:
                try:
                    return await run(db, case, **options)
                except RuntimeError as error:
                    if str(error) != "after formal message":
                        raise
                    db = SQLiteDomainStore(db.path)
                    actor = next(reversed(checkpoints))
                    with db.transaction(write=False) as tx:
                        assert checkpoints[actor] == (
                            request_facts(tx, case, actor, []), checkpoint(tx, case, actor)
                        )
                    options["recover"] = True

    monkeypatch.setattr(runtime, "run_case", restart)
    text = "one-line\nnext-line\n"

    def inspect(tx, facts, choice, candidate, view, access):
        for root in facts.active:
            scopes[root.kind] = facts.scope
            if root.kind == "assignment" and facts.t == 1:
                assert root.load and not facts.previous
                [span] = root.load.spans
                subset = Ranges([Span(span.source, 0, 9)])
                part = candidate(replace(choice, selected_ranges=subset))
                assert part["evidence_bodies"][0]["text"] == "one-line\n"
                assert "E1" not in part["material_refs"]
                assert "next-line" not in json.dumps(part)
                with monkeypatch.context() as guard:
                    guard.setattr(RawOutputStore, "_read", forbid_body)
                    empty = candidate(replace(choice, selected_ranges=Ranges()))
                assert not empty.get("evidence_bodies")
                empty["source_revision"]["presentation"]["outstanding"] = [
                    {"ref": "E1", "reason": "BUDGET_BLOCKED", "byte_range": [0, span.end]}
                ]
                with pytest.raises(ContractViolation, match="INVALID_BUDGET_GAP"):
                    validate_candidate(tx, choice, empty, dict)
            if root.kind == "conflict":
                from anthill.context.working_set import capacity_ranges

                assert root.load and not root.gap
                unprotected, conditional = capacity_ranges(choice, access)
                assert not (root.load & (unprotected | conditional))
                assert choice.pending_delivery.covers(root.load)
                assert json.dumps(view).count("one-line") == 1

    observe_production(monkeypatch, inspect)
    owner = iter([
        [read("ip addr")], [evidence([1, 2])],
        [("record_hypotheses", {"hypotheses": [{"mechanism": "Path is blocked.",
            "sources": ["E1"], "fault_targets": ["EXAMPLE"]}]})],
        [request("H1", "Verify the mechanism."), WAIT],
    ])

    def respond(ctx):
        if ctx["capability"] == HVA:
            if not ctx["projection"]["feedback"]:
                assert ctx["projection"]["evidence_bodies"][0]["text"] == text
                retries.append(submitted[-1]["messages"])
                if len(retries) == 1:
                    return httpx.Response(503)
                return [("record_claims", {"claims": [{"statement": "Path is open.",
                                                       "sources": ["E1"]}]})]
            return [("report", {"request_id": ctx["inbound"][0], "references": ["C1"],
                                "coverage": "PARTIAL", "verdict": "REFUTED",
                                "reason": "Observed path is open."}), WAIT]
        return next(owner, [WAIT])

    await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": text}},
                       submitted=submitted)
    assert scopes["assignment"] != scopes["conflict"]
    first, retry = retries
    assert first[:-1] == retry[:-1]
    before, after = (json.loads(m[-1]["content"]) for m in retries)
    costs = [item.pop("remaining_budget") for item in (before, after)]
    assert costs[0]["LLM_CALL"] == costs[1]["LLM_CALL"] + 1
    assert before == after
    assert set(checkpoints) == {scope[1] for scope in scopes.values()}
    for facts, _ in checkpoints.values():
        assert facts.previous and facts.active
        assert not any(e.identity.startswith("event:") for e in facts.events)
    with store.transaction(write=False) as tx:
        worker = read_attempts(tx, *scopes["assignment"])
        owner_inputs = read_attempts(tx, *scopes["conflict"])
        assert worker[0].actual and worker[0].actual == owner_inputs[1].actual
        assert not owner_inputs[0].actual


@pytest.mark.parametrize("pressure", [70, 85])
async def test_soft_capacity_preserves_bytes(tmp_path, monkeypatch, pressure):
    store = SQLiteDomainStore(tmp_path / "soft.db")
    submitted = []
    text = "soft-marker\n" * 150

    def count(messages, tools):
        if len(submitted) == 2:
            return 100 if "history_index" in messages[-1]["content"] else 1918 * pressure // 100 + 1
        return 100

    steps = iter([[read("ip addr"), query(), query()], [query()]])
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]),
                       {"EXAMPLE": {"ip addr": text}}, submitted=submitted,
                       provider_options={"provider_input_token_count": count})
    assert len(submitted) >= 3
    assert json.dumps(submitted[2]).count("soft-marker") == 150
    with store.transaction(write=False) as tx:
        actor = tx.execution(CASE)[0]
        attempts = read_attempts(tx, CASE, actor)
        assert attempts[2].actual == attempts[1].actual
        state = checkpoint(tx, CASE, actor)
        assert not {"exits", "segments", "deferred"} & state.keys()
        assert bool(state["folded"]) == (pressure == 85)


@pytest.mark.parametrize("unit", ["a", "路"])
async def test_measured_reductions_do_not_change_original_choice(tmp_path, monkeypatch, unit):
    from anthill.context.capacity import measure_request
    from anthill.context.checkpoint import fit_selected
    from anthill.context.working_set_projection import Reduction
    from anthill.host.exceptions import ModelCallFailed

    store = SQLiteDomainStore(tmp_path / "limits.db")
    checked = set()
    width = len(unit.encode())
    raw = unit * (4500 // width) + "\n"

    def inspect(tx, facts, choice, candidate, view, access):
        if facts.t not in {2, 3, 5} or facts.t in checked:
            return
        checked.add(facts.t)

        def render(cuts):
            return candidate(choice, _reductions=cuts)

        def measure(output, limit=100_000):
            text = json.dumps(output.get("evidence_bodies", []), ensure_ascii=False)
            body = {"model": "offline", "messages": output["native_history"] + [
                {"role": "user", "content": text}
            ], "tools": []}
            return measure_request(body, 8192, 6000, limit, lambda *_: 100, planning=True)

        def hard(output):
            return measure(output, measure(view).size - 1100)

        assert fit_selected(choice, access, render, measure) == (view, (), measure(view))
        if facts.t == 2:
            assert choice.pending_delivery == choice.selected_ranges
            split, cuts, final = fit_selected(choice, access, render, hard)
            assert [cut.step for cut in cuts] == [7] and not final.blocked
            [prefix] = split["source_revision"]["presentation"]["resident"]
            assert prefix[2] == 0 and 0 < prefix[3] < len(raw.encode())
            assert split["material_refs"] == [f"window:O1:0:{prefix[3]}"]
            with pytest.raises(ModelCallFailed, match="CONTEXT_BLOCKED"):
                fit_selected(choice, access, render, lambda output: measure(output, 1))
            with pytest.raises(ContractViolation, match="INVALID_REDUCTION"):
                render((Reduction(6, choice.selected_ranges, hard(view)),))
            return
        if facts.t == 3:
            with pytest.raises(ContractViolation, match="CAPACITY_ORDER"):
                render((Reduction(6, choice.selected_ranges, measure(view)),))
            shortened, cuts, final = fit_selected(choice, access, render, hard)
            assert len(cuts) == 1
            cut = cuts[0]
            assert cut.step == 6 and cut.before.blocked and not final.blocked
            assert 0 <= final.byte_limit - final.size < width
            assert cut.before.tokens == final.tokens == 100
            [removed] = cut.removed.spans
            assert 0 < removed.start < removed.end == len(raw.encode())
            assert len(shortened["evidence_bodies"][0]["text"].encode()) == removed.start
            less = Ranges([Span(removed.source, removed.start + width, removed.end)])
            assert hard(render((replace(cut, removed=less),))).blocked
            with pytest.raises(ContractViolation, match="UNEXPLAINED_GAP"):
                validate_candidate(tx, choice, shortened, dict)
            assert choice.selected_ranges == facts.previous
            assert render(()) == view
        else:
            assert not choice.keep
            reduced, cuts, final = fit_selected(choice, access, render, hard)
            assert len(cuts) == 1
            cut = cuts[0]
            assert cut.step == 5 and cut.removed == choice.selected_ranges and not final.blocked
            assert not reduced["source_revision"]["presentation"]["resident"]

    observe_production(monkeypatch, inspect)
    steps = iter([[read("ip addr")], [query()], [query()], [query()]])
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]),
                       {"EXAMPLE": {"ip addr": raw}})
    assert checked == {2, 3, 5}
    with store.transaction(write=False) as tx:
        attempts = read_attempts(tx, CASE, tx.execution(CASE)[0])
        assert all(a.actual == attempts[1].actual for a in attempts[2:])


async def test_historical_page_never_grants_live_receipt(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "historical.db")
    submitted, observed = [], set()
    dispatch = loop.dispatch

    def change_epoch(tx, case, turn, ordinal, **kwargs):
        result = dispatch(tx, case, turn, ordinal, **kwargs)
        if len(submitted) == 3:
            tx.record(case, kind="runtime_epochs", config_epoch="new", state_epoch="state")
        return result

    def inspect(tx, facts, choice, candidate, view, access):
        if facts.t < 5:
            return
        observed.add(facts.t)
        assert "E1" not in view["material_refs"]
        assert not view["source_revision"]["presentation"]["resident"]
        assert json.dumps(view).count("old-config") == 1
        assert json.dumps(view).count("old-tail") == 1
        [full] = choice.selected_ranges.spans
        for selected in [Ranges(), Ranges([Span(full.source, 0, 11)])]:
            with monkeypatch.context() as guard:
                if not selected:
                    guard.setattr(RawOutputStore, "_read", forbid_body)
                limited = candidate(replace(choice, selected_ranges=selected))
            assert json.dumps(limited).count("old-config") == int(bool(selected))
            assert "old-tail" not in json.dumps(limited)
            assert "E1" not in limited["material_refs"]
            assert "HISTORICAL_ONLY" in json.dumps(limited)

    monkeypatch.setattr(loop, "dispatch", change_epoch)
    observe_production(monkeypatch, inspect)
    steps = iter([[read("ip addr")], [evidence([1, 2])], [query()],
                  [("inspect_evidence", {"ref": "E1"})], [("recall_context", {"purpose": "Recheck prior findings.", "ref": "T4"})]])
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]),
                       {"EXAMPLE": {"ip addr": "old-config\nold-tail\n"}}, submitted=submitted)
    assert observed >= {5, 6}
    with store.transaction(write=False) as tx:
        attempts = read_attempts(tx, CASE, tx.execution(CASE)[0])
        assert not attempts[3].actual
        assert attempts[4].actual == attempts[1].actual
        assert all(pin.startswith("historical:") for pin, _ in attempts[4].references)


async def test_handoff_without_receiver_budget_keeps_demand(tmp_path, monkeypatch):
    from test_evidence_lifecycle import SCOPING
    from test_runtime_evaluation import GDA

    from anthill.host.budget import BudgetResource as Budget

    store = SQLiteDomainStore(tmp_path / "blocked.db")
    raw = "private-observation\n"
    owner = iter([[read("ip addr")], [evidence([1, 1])],
                  [("handoff", {"receiver": GDA, "references": ["E1"]})]])
    receivers = []

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return next(owner, [WAIT])
        projection = ctx["projection"]
        assert raw.strip() not in json.dumps(projection)
        assert "E1" not in projection["material_refs"]
        [gap] = projection["undelivered"]
        assert gap["reason"] == "BUDGET_BLOCKED" and gap["byte_range"] == [0, len(raw)]
        receivers.append(ctx["instance_handle"])
        return [WAIT]

    await run_captures(store, monkeypatch, respond, {"EXAMPLE": {"ip addr": raw}},
                       root=SCOPING, quotas={Budget.MODEL_RAW_BYTES: len(raw),
                                             Budget.NETWORK_READ: 1})
    assert receivers
    with store.transaction(write=False) as tx:
        actor = tx.execution(CASE)[0]
        facts = request_facts(tx, CASE, actor, [], require_protection=True)
        assert not facts.previous and not facts.grace and facts.pending
        assert tx.budget(CASE)[1].used[Budget.MODEL_RAW_BYTES] == len(raw)


async def test_sdk_byte_limit_segments_only_new_delivery(tmp_path, monkeypatch):
    from test_q1_context_retention import bodies, instruction_bytes

    from anthill.context import projection

    store = SQLiteDomainStore(tmp_path / "bytes.db")
    submitted, sizes, cuts = [], [], []
    raw = "路" * 1800 + "content-end\n"
    limit = instruction_bytes() + 32403
    transport = httpx.MockTransport.handle_async_request
    check = projection.validate_candidate

    def verify(tx, choice, view, *args, **kwargs):
        actual = check(tx, choice, view, *args, **kwargs)
        if len(submitted) == 1 and kwargs["reductions"]:
            [cut] = kwargs["reductions"]
            assert cut.step == 7 and cut.before.size > limit and not cut.provider_limit
            assert cut.before.tokens == 100
            assert choice.pending_delivery - actual == cut.removed
            cuts.append(cut)
        return actual

    async def capture(self, request):
        sizes.append(len(await request.aread()))
        return await transport(self, request)

    monkeypatch.setattr(projection, "validate_candidate", verify)
    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", capture)
    steps = iter([[read("ip addr")], [query()]])
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]),
                       {"EXAMPLE": {"ip addr": raw}}, submitted=submitted,
                       provider_options={"max_input_bytes": limit,
                                         "provider_input_token_count": lambda *_: 100})
    assert cuts and max(sizes) <= limit
    prefix = bodies(submitted[1])[0]["text"]
    assert 0 < len(prefix) < len(raw) and raw.startswith(prefix)
    assert limit - sizes[1] < len("路".encode())
    with store.transaction(write=False) as tx:
        actor = tx.execution(CASE)[0]
        attempts = read_attempts(tx, CASE, actor, require_protection=True)
        [first] = attempts[1].actual.spans
        assert first.start == 0 and first.end == len(prefix.encode())
        assert attempts[2].actual.covers(cuts[-1].removed)


async def test_large_explicit_read_keeps_longest_utf8_prefix(tmp_path):
    from test_context_second_pass import results

    from anthill.context.capacity import Measurement
    from anthill.context.checkpoint import prepare
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "long.db")
    record, call, context, actor, hooks = archive_case(store, CASE)
    data = "路".encode() * 8000
    record(data=data)
    await call(byte_range=[0, len(data)])
    original = context()

    def measure(candidate):
        size = sum(b - a for _, _, a, b, _ in
                   candidate["projection"]["source_revision"]["presentation"]["resident"])
        return Measurement(size, len(json.dumps(candidate)), 16_001, 16_001, 1_000_000, "test")

    with store.transaction() as tx:
        fitted = prepare(tx, CASE, actor, original, hooks["project"], measure)
    [action] = results(fitted)
    result = action["result"]
    assert result["text"].encode() == data[:15_999]
    assert result["remaining_ranges"] == [[15_999, len(data)]]
    assert result["continuation"] == {"observation": "O1", "byte_range": [15_999, len(data)]}
    revision = fitted["projection"]["source_revision"]
    assert revision.request is original["projection"]["source_revision"].request
    assert [cut.step for cut in revision.reductions] == [7]
    await call("query_topology", presented=fitted)
    with store.transaction(write=False) as tx:
        facts = request_facts(tx, CASE, actor, [])
        [seen] = facts.previous.spans
        assert (seen.start, seen.end) == (0, 15_999)
        assert [(part.start, part.end) for _, r in facts.pending
                for part in r.spans] == [(15_999, len(data))]


async def test_hard_pressure_keeps_unrelated_protected_window(tmp_path, monkeypatch):
    """A token threshold on O2 cannot justify a redundant cut to O1."""
    store = SQLiteDomainStore(tmp_path / "minimal.db")
    wires = []
    captures = {"EXAMPLE": {"ip addr": "first\n"}, "SECOND": {"ip addr": "second\n"}}

    def count(messages, tools):
        return 8192 if len(wires) == 2 and "second" in json.dumps(messages) else 100

    steps = iter([[read("ip addr", device) for device in captures], [query()]])
    _, contexts, _ = await run_captures(
        store, monkeypatch, lambda _: next(steps, [WAIT]), captures, submitted=wires,
        provider_options={"provider_input_token_count": count},
    )
    rows = contexts[2]["projection"]["observation_summary"]
    assert [row["visible_ranges"] for group in rows.values() for row in group] == [[[0, 6]], [[0, 5]]]
    with store.transaction(write=False) as tx:
        actor = tx.execution(CASE)[0]
        attempts = read_attempts(tx, CASE, actor)
        assert attempts[2].protection == attempts[1].actual
        assert [(s.source.observation_id, s.start, s.end)
                for s in attempts[2].actual.spans] == [("O1", 0, 6), ("O2", 0, 5)]


@pytest.mark.parametrize("after_fold", [55, 60])
async def test_soft_target_after_history_fold(tmp_path, monkeypatch, after_fold):
    """After T2's grace expires, step 5 may finish the original soft optimization."""
    store = SQLiteDomainStore(tmp_path / "target.db")
    submitted = []
    data = "marker-raw\n" * 150

    def count(messages, tools):
        if len(submitted) != 4 or "marker-raw" not in str(messages):
            return 100
        return 1918 * after_fold // 100 if "history_index" in messages[-1]["content"] else 1700

    steps = iter([[read("ip addr"), query(), query()], [query()], [query()], [query()]])
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]),
                       {"EXAMPLE": {"ip addr": data}}, submitted=submitted,
                       provider_options={"provider_input_token_count": count})
    assert "history_index" in submitted[4]["messages"][-1]["content"]
    with store.transaction(write=False) as tx:
        actor = tx.execution(CASE)[0]
        attempts = read_attempts(tx, CASE, actor)
        assert attempts[3].actual and not attempts[4].protection
        assert attempts[4].actual == (attempts[3].actual if after_fold == 55 else Ranges())
        assert attempts[5].actual == attempts[4].actual


async def test_latest_read_stays_with_its_turn_after_other_reads(tmp_path):
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "latest.db")
    record, call, context, _, _ = archive_case(store, CASE)
    for oid in ("O2", "O14"):
        record(oid, data=b"same-body\n")
    for turn in range(1, 13):
        if turn in (1, 4, 7, 11, 12):
            await call(observation="O14" if turn == 12 else "O2", presented=context())
        else:
            await call("query_topology", presented=context())

    projection = context()["projection"]
    messages = projection["native_history"]
    assert len(messages) == 24
    for assistant, tool in zip(messages[::2], messages[1::2], strict=True):
        assert assistant["tool_calls"][0]["id"] == tool["tool_call_id"]
    rows = [json.loads(m["content"])["result"] for m in messages[1::2]]
    for turn in (1, 4, 7):
        assert "text" not in rows[turn - 1]
        assert rows[turn - 1]["restore"] == {"observation": "O2", "byte_range": [0, 10]}
    assert [(r["observation_id"], r["text"]) for r in rows[-2:]] == [
        ("O2", "same-body\n"), ("O14", "same-body\n"),
    ]
    revision = projection["source_revision"]
    assert revision["origins"] == [
        [revision["units"][10][0], 0, "window:O2:0:10"],
        [revision["units"][11][0], 0, "window:O14:0:10"],
    ]
    for _ in range(6):
        await call("query_topology", presented=context())
    assert "same-body" not in json.dumps(context()["projection"])


async def test_latest_read_owns_overlap_after_another_turn(tmp_path):
    from test_context_second_pass import results
    from tests.archive_fixture import archive_case

    store = SQLiteDomainStore(tmp_path / "overlap.db")
    record, call, context, _, _ = archive_case(store, CASE)
    record(data=b"left-mid-right")
    await call(byte_range=[0, 14], presented=context())
    await call(byte_range=[5, 8], presented=context())
    await call("query_topology", presented=context())
    view = context()
    first, second, _ = results(view)
    assert first["result"]["restore"] == {"observation": "O1", "byte_range": [0, 14]}
    assert second["result"]["text"] == "mid"
    assert [(b["byte_range"], b["text"]) for b in view["projection"]["evidence_bodies"]] == [
        ([0, 5], "left-"), ([8, 14], "-right"),
    ]
