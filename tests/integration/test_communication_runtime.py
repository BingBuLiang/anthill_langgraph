"""Offline persistent-role Host traces: real SQLite commits and native SDK serialization."""

import asyncio
import json
from collections import Counter
from time import time

import httpx
import pytest
from openai import AsyncOpenAI

from anthill.agents.models import AgentBlueprint
from anthill.agents.registry import AgentRoleRegistry
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.context import history
from anthill.host import loop
from anthill.host.dispatch import dispatch
from anthill.host.budget import BudgetResource
from anthill.infrastructure.agent_trajectory import export_agent_trajectory
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore

CASE = "case:offline"
WAIT = ("wait", {})
CALL = BudgetResource.LLM_CALL
TOKEN = BudgetResource.LLM_TOKEN


def ask(target="worker", content="Check the record.", refs=()):
    return "request", {"receiver": target, "instruction": content, "targets": list(refs)}


def report(request, content="Reviewed.", refs=()):
    return "report", {"request_id": request, "reason": content, "references": list(refs)}


def role(key, tool_tags=()):
    return AgentBlueprint(
        definition_id=key, name=key, definition_version=1, instructions=f"Work as {key}.",
        description="Examine supplied documents.", model="offline",
        capabilities=(key,), tool_tags=(*tool_tags, "wait"),
    )


def allow(tx, case, actor, operation, target):
    return True


def pin(tx, case, actor, ref):
    return ref if ref == "record@1" else None


def project(tx, case, actor, history, *, events=()):
    return {
        "calls": [reply.get("tool_calls", []) for reply, _ in history],
        "feedback": [event for _, events in history for event in events],
    }


def create(store, case_id=CASE):
    task = TaskContract(
        question="Check the records.", goal=DiagnosisGoal.single_symptom("Missing entry."),
        readable_devices=frozenset({"EXAMPLE"}),
    )
    with store.transaction() as tx:
        tx.create(CaseRecord(case_id=case_id, task=task))


@pytest.fixture
def store(tmp_path):
    db = SQLiteDomainStore(tmp_path / "case.db")
    create(db)
    return db


async def run(
    store, respond, *, root="origin", roles=None, authorize=allow, resolve=pin, case_id=CASE,
    calls=30, tokens=3000, limits=None, finish_reason="tool_calls", confirmation=None, projection=project, **options,
):
    """Only the transport is mocked. The request body is the SDK's actual serialized input."""
    wires = []
    counts = Counter()
    errors = []

    async def upstream(request):
        wire = json.loads(await request.aread())
        ctx = json.loads(wire["messages"][-1]["content"])
        wires.append(ctx)
        actor = ctx["instance_handle"]
        counts[actor] += 1
        try:
            actions = await respond(ctx, counts[actor], wire)
        except TimeoutError:
            raise
        except Exception as exc:
            errors.append(exc)
            raise
        if actions is None:
            return httpx.Response(503, json={"error": {"message": "offline fault"}})
        reason = finish_reason(ctx) if callable(finish_reason) else finish_reason
        content = actions if isinstance(actions, str) else None
        calls = [
            {"id": f"call-{index}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}
            for index, (name, args) in enumerate(() if content is not None else actions)
        ]
        return httpx.Response(200, json={
            "id": "response", "model": "offline", "object": "chat.completion", "created": 1,
            "choices": [{
                "index": 0, "finish_reason": "stop" if content is not None else reason,
                "message": {"role": "assistant", "content": content, "tool_calls": calls},
            }],
            "usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10},
        })

    async with AsyncOpenAI(
        api_key="offline", base_url="https://mock.invalid/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream), trust_env=False),
    ) as sdk:
        async def invoke(definition, context, tools, bound):
            reply = await sdk.chat.completions.create(
                model=definition.model, tools=tools, max_tokens=bound,
                messages=[{"role": "system", "content": definition.instructions},
                          {"role": "user", "content": json.dumps(context)}],
            )
            choice = reply.choices[0]
            matched = next(w for w in reversed(wires)
                           if w["instance_handle"] == context["instance_handle"])
            assert matched == context
            trusted = [item["sequence"] for item in matched["events"]]
            if confirmation is not None:
                trusted = confirmation(matched, counts[matched["instance_handle"]], trusted)
            return (choice.message.model_dump(exclude_none=True), choice.finish_reason,
                    reply.usage.total_tokens, trusted, matched["projection"].get("material_refs", []))

        try:
            result = await asyncio.wait_for(loop.run_case(
                store, case_id, root=root,
                roles=roles or AgentRoleRegistry(map(role, ("origin", "worker"))),
                invoke=invoke, authorize=authorize, resolve=resolve, project=projection,
                limits={"deadline": time() + 10, "token_bound": 100, **(limits or {})},
                quotas={CALL: calls, TOKEN: tokens}, **options,
            ), timeout=15)
        finally:
            if errors:
                raise errors[0]
    return result, wires


def snapshot(store, case_id=CASE):
    with store.transaction(write=False) as tx:
        ledger = tx.budget(case_id)[1]
        return tx.instances(case_id), tx.relations(case_id), tx.diagnosis_events(case_id), ledger


def messages(wires, primitive):
    return [item["message"] for ctx in wires for item in ctx["events"]
            if "message" in item and item["message"]["primitive"] == primitive]


def actions(log, name):
    return [e for e in log if e["kind"] == "action" and e["name"] == name]


def inform(target, content="Notice", refs=()):
    return "inform", {"receiver": target, "note": content, "references": list(refs)}


def handoff(target):
    return "handoff", {"receiver": target, "references": ["record@1"]}


def journal_messages(tx, primitive):
    identities = dict.fromkeys(e["message_id"] for e in tx.diagnosis_events(CASE)
                              if e["kind"] in {"sent", "closed"} and "message_id" in e)
    return [m for identity in identities if
            (m := tx.message(CASE, identity))["primitive"] == primitive]


def inbound(ctx):
    return [e["message"]["message_id"] for e in ctx["events"]
            if e.get("message", {}).get("primitive") == "REQUEST"]


async def test_t01_t04_t05_same_worker_three_requests_one_persistent_history(store):
    pending = []

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            if n == 1:
                return [ask(), ask(content="Check a separate record."), WAIT]
            return [ask(), WAIT] if n == 2 else [WAIT]
        if n == 1:
            first, second = inbound(ctx)
            assert ctx["inbound"] == [first, second]
            pending.append(second)
            return [report(first), WAIT]
        if n == 2:
            [third] = inbound(ctx)
            assert ctx["inbound"] == [pending[0], third]
            assert ctx["projection"]["feedback"][0]["name"] == "report"
            return [report(pending[0]), report(third), WAIT]
        return [WAIT]

    _, wires = await run(store, respond)
    worker = [w for w in wires if w["capability"] == "worker"]
    assert len(worker) == 2
    assert {w["instance_handle"] for w in worker} == {"A2"}
    assert all("active" not in w for w in wires)
    with store.transaction(write=False) as tx:
        assert len(tx.instances(CASE)) == 2 and not tx.relations(CASE)
        requests = journal_messages(tx, "REQUEST")
        reports = journal_messages(tx, "REPORT")
        assert len(requests) == len(reports) == 3
        assert {m["request_id"] for m in reports} == {m["message_id"] for m in requests}
        assert {m["receiver"] for m in reports} == {"A1"}


async def test_handoff_without_wait_suspends_sender_until_followup_request(store):
    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            if n == 1:
                return [handoff("worker")]
            assert n == 2 and ctx["owner"] == "A2"
            [request] = inbound(ctx)
            [previous] = ctx["projection"]["feedback"]
            assert previous["name"] == "handoff" and previous["outcome"] == "ACCEPTED"
            return [report(request), WAIT]
        if n == 1:
            with store.transaction(write=False) as tx:
                sender = tx.instances(CASE)["A1"]
                assert sender["status"] == "SUSPENDED" and sender["turn"] is None
            return [ask("origin", refs=["record@1"]), WAIT]
        return [WAIT]

    _, wires = await run(store, respond)
    original = [w for w in wires if w["capability"] == "origin"]
    assert len(original) == 2 and original[0]["instance_handle"] == original[1]["instance_handle"]
    [request] = messages(wires, "REQUEST")
    [answer] = messages(wires, "REPORT")
    assert request["targets"] == ["record@1"]
    assert answer["request_id"] == request["message_id"] and answer["receiver"] == "A2"


async def test_t02_t03_t09_t33_t38_handoff_retains_the_original_caller(store):
    original_ref = []

    async def respond(ctx, n, wire):
        cap = ctx["capability"]
        if cap == "origin":
            if n == 1:
                return [ask("review"), handoff("relay"), WAIT]
            return [*(report(ref) for ref in inbound(ctx)), WAIT]
        if cap == "review" and n == 1:
            [ref] = inbound(ctx)
            original_ref.append(ref)
            assert ctx["owner"] == "A3"
            return [ask("origin"), report(ref), WAIT]
        if cap == "relay" and n == 1:
            assert not ctx["projection"]["calls"]
            return [ask("origin")]
        return [WAIT]

    roles = AgentRoleRegistry(map(role, ("origin", "review", "relay")))
    _, wires = await run(store, respond, roles=roles)
    assert [w["capability"] for w in wires[:4]] == ["origin", "review", "relay", "origin"]
    resumed = wires[3]
    assert resumed["projection"]["feedback"][1]["name"] == "handoff"
    assert resumed["owner"] == "A3"
    with store.transaction(write=False) as tx:
        assert tx.execution(CASE)[0] == "A3"
        reports = journal_messages(tx, "REPORT")
        returned = next(m for m in reports if m["request_id"] == original_ref[0])
        assert returned["receiver"] == "A1"
        assert not tx.relations(CASE)


@pytest.mark.parametrize("phase", ["already_waiting", "pending"])
async def test_t08_t11_t12_inform_wakes_same_role_without_empty_calls(store, phase):
    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            if n == 1:
                if phase == "pending":
                    return [ask(), inform("worker", refs=["record@1"]), WAIT]
                return [ask()]
            if n == 2 and phase == "already_waiting":
                return [inform("worker", refs=["record@1"]), WAIT]
            return [WAIT]
        if any(m.get("message", {}).get("primitive") == "INFORM" for m in ctx["events"]):
            [ref] = ctx["inbound"]
            return [report(ref), WAIT]
        return [WAIT]

    _, wires = await run(store, respond)
    worker = [w for w in wires if w["capability"] == "worker"]
    assert len(worker) == (1 if phase == "pending" else 2)
    assert {w["instance_handle"] for w in worker} == {"A2"}
    [note] = messages(wires, "INFORM")
    assert note["references"] == ["record@1"] and note["note"] == "Notice"
    with store.transaction(write=False) as tx:
        assert len(journal_messages(tx, "REQUEST")) == 1


async def test_t06_t10_t16_t39_bad_targets_and_exact_replay_do_not_change_authority(store):
    def policy(tx, case, actor, op, target):
        return op != "accept_handoff"

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            if n == 1:
                return [ask("origin"), handoff("origin"), handoff("relay"), ask(), WAIT]
            return [WAIT]
        [real] = inbound(ctx)
        return [handoff("origin"), report("r:unknown"), report(real), report(real), WAIT]

    roles = AgentRoleRegistry(map(role, ("origin", "worker", "relay")))
    await run(store, respond, roles=roles, authorize=policy)
    before = snapshot(store)
    with store.transaction() as tx:
        assert tx.execution(CASE)[0] == "A1"
        assert len(journal_messages(tx, "REQUEST")) == len(journal_messages(tx, "REPORT")) == 1
        assert not journal_messages(tx, "HANDOFF")
        attempts = actions(before[2], "report")
        assert [e["outcome"] for e in attempts] == ["REJECTED", "ACCEPTED", "REJECTED"]
        event = attempts[1]
        assert dispatch(tx, CASE, event["turn"], event["ordinal"], roles=None,
                        authorize=None, resolve=None) == event
    assert snapshot(store) == before


async def test_t07_t13_t23_native_history_keeps_mixed_order_and_real_outcomes(store):
    def read(tx, case, actor, args):
        if args.get("forbid"):
            tx.record(case, kind="rolled_back")
            raise PermissionDenied("Private fixture.")
        return args.get("record")

    schema = {"type": "function", "function": {"name": "read", "parameters": {}}}

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            if n == 1:
                return [ask(), ("read", {"record": "first"}), ("read", {"forbid": True}),
                        ("read", {}), ("read", {"record": "first"}), WAIT]
            assert "Private fixture" not in str(ctx["projection"]["feedback"])
            return [WAIT]
        [ref] = ctx["inbound"]
        return [WAIT, ("read", {"record": "worker"}), report(ref)]

    roles = AgentRoleRegistry([role("origin", ("read",)), role("worker", ("read",))])
    await run(store, respond, roles=roles, tools={"read": (schema, read)})
    _, _, events, ledger = snapshot(store)
    assert not any(e["kind"] == "rolled_back" for e in events)
    rows = actions(events, "read")
    assert [r.get("result") for r in rows] == ["first", None, None, "first", "worker"]
    assert [r["outcome"] for r in rows] == ["EXECUTED", "REJECTED", "EXECUTED",
                                           "EXECUTED", "EXECUTED"]
    assert ledger.used[CALL] == len([e for e in events if e["kind"] == "invoked"])
    assert len(actions(events, "report")) == 1


async def test_t21_request_cycle_is_not_execution_stall(store):
    async def respond(ctx, n, wire):
        target = {"origin": "review", "review": "editor", "editor": "origin"}[ctx["capability"]]
        if n == 1:
            return [ask(target), WAIT]
        return [*(report(ref) for ref in ctx["inbound"]), WAIT]

    roles = AgentRoleRegistry(map(role, ("origin", "review", "editor")))
    result, _ = await run(store, respond, roles=roles)
    assert result["reason_code"] == "GLOBAL_QUIESCENCE"
    with store.transaction(write=False) as tx:
        assert len(journal_messages(tx, "REQUEST")) == len(journal_messages(tx, "REPORT")) == 3
        assert not tx.relations(CASE)


async def test_t22_t36_plain_text_is_preserved_without_idle_calls(store):
    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin" and n == 1:
            return [ask(), WAIT]
        return "I have no new observation."

    result, wires = await run(store, respond)
    assert result["reason_code"] == "GLOBAL_QUIESCENCE"
    assert [w["capability"] for w in wires] == ["origin", "worker", "origin"]
    with store.transaction(write=False) as tx:
        [(reply, _)] = tx.history(CASE, "A2")
        assert reply["content"] == "I have no new observation."
        assert tx.budget(CASE)[1].used[CALL] == len(wires)


async def test_t37_worker_failure_closes_both_callers_without_killing_sibling(store):
    async def respond(ctx, n, wire):
        cap = ctx["capability"]
        if cap == "worker":
            assert len(ctx["inbound"]) == 2
            return None
        if cap == "sibling":
            return [report(ctx["inbound"][0]), WAIT]
        if cap == "review":
            return [ask(), WAIT] if n == 1 else [WAIT]
        if n == 1:
            return [inform("review"), ask(), ask("sibling"), WAIT]
        return [WAIT]

    roles = AgentRoleRegistry(map(role, ("origin", "review", "worker", "sibling")))
    _, wires = await run(store, respond, roles=roles)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        closures = [e for e in events if e["kind"] == "closed"]
        assert sorted(e["outcome"] for e in closures) == ["FAILED", "FAILED", "REPORTED"]
        failed = {event["request_id"] for event in closures if event["outcome"] == "FAILED"}
        assert {tx.message(CASE, identity)["sender"] for identity in failed} == {"A1", "A2"}
        assert {
            w["capability"] for w in wires for event in w["events"]
            if event.get("system", {}).get("request_id") in failed
        } == {"origin", "review"}
        assert sum(w["capability"] == "worker" for w in wires) == 1
        assert len(journal_messages(tx, "REPORT")) == 1
        assert not tx.relations(CASE)


async def test_t34_later_case_does_not_reuse_private_history(store):
    async def respond(ctx, n, wire):
        if n == 1:
            assert not ctx["projection"]["calls"]
        return [WAIT]

    create(store, "case:second")
    await run(store, respond)
    await run(store, respond, case_id="case:second")
    with store.transaction(write=False) as tx:
        for case in (CASE, "case:second"):
            assert set(tx.instances(case)) == {"A1"}
            assert tx.budget(case)[1].used[CALL] == 2


@pytest.mark.parametrize("calls,reason", [(1, "BUDGET_EXHAUSTED"), (3, "INVALID_MODEL_OUTPUT")])
async def test_t15_truncation_never_dispatches_native_actions(store, calls, reason):
    async def respond(ctx, n, wire):
        return [ask()]

    result, wires = await run(store, respond, finish_reason="length", calls=calls)
    assert result["reason_code"] == reason and len(wires) == min(calls, 2)
    with store.transaction(write=False) as tx:
        assert not journal_messages(tx, "REQUEST") and not tx.history(CASE, "A1")
        assert tx.budget(CASE)[1].used[CALL] == len(wires)
        assert tx.budget(CASE)[1].used[TOKEN] == 10 * len(wires)
        events = tx.diagnosis_events(CASE)
        assert sum(e["kind"] == "retry" for e in events) == 1
        assert sum(e.get("finish_reason") == "length" for e in events) == len(wires)


@pytest.mark.parametrize("second_length", [False, True])
async def test_output_correction_survives_restart_ahead_of_backlog(store, monkeypatch, second_length):
    first = []

    async def initial(ctx, n, wire):
        if ctx["capability"] == "origin":
            return [ask(content=f"Record {i}") for i in range(3)] + [WAIT]
        first.extend(inbound(ctx))
        return [report(first[0], "Incomplete output")]

    original = loop._turn

    async def interrupt(*args, **kwargs):
        await original(*args, **kwargs)
        if first:
            raise RuntimeError("after truncation")

    def reason(ctx):
        return "length" if ctx["capability"] == "worker" else "tool_calls"

    with monkeypatch.context() as fault:
        fault.setattr(loop, "_turn", interrupt)
        with pytest.raises(RuntimeError, match="after truncation"):
            await run(store, initial, finish_reason=reason, limits={"inbox_capacity": 1})

    async def resume(ctx, n, wire):
        if ctx["capability"] == "origin":
            return [WAIT]
        [event] = ctx["events"]
        if n == 1:
            assert event["system"]["reason_code"] == "OUTPUT_TRUNCATED"
            assert ctx["backlog"] == 2 and ctx["inbound"] == first
        else:
            assert event["message"]["instruction"] == f"Record {n - 1}"
        return [report(ctx["inbound"][0]), WAIT]

    reopened = SQLiteDomainStore(store.path)
    _, wires = await run(reopened, resume, recover=True,
                         finish_reason=reason if second_length else "tool_calls")
    assert sum(w["capability"] == "worker" for w in wires) == (1 if second_length else 3)
    with reopened.transaction(write=False) as tx:
        assert not tx.relations(CASE)
        assert sum(e["kind"] == "retry" for e in tx.diagnosis_events(CASE)) == 1
        answers = journal_messages(tx, "REPORT")
        assert len(answers) == (0 if second_length else 3)
        assert all(m["reason"] == "Reviewed." for m in answers)


async def test_t04_inbox_capacity_keeps_unconfirmed_backlog_in_commit_order(store):
    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            return [ask(content=f"Record {i}") for i in range(4)] + [WAIT] if n == 1 else [WAIT]
        return [*(report(ref) for ref in inbound(ctx)), WAIT]

    _, wires = await run(store, respond, limits={"inbox_capacity": 1})
    requests = messages(wires, "REQUEST")
    assert [m["instruction"] for m in requests] == [f"Record {i}" for i in range(4)]
    worker = [w for w in wires if w["capability"] == "worker"]
    assert len(worker) == 4
    assert all(len(inbound(ctx)) == 1 for ctx in worker)


async def test_t15_uncertain_wire_replays_only_unconfirmed_input(store):
    def confirm(ctx, n, sequences):
        if ctx["capability"] == "worker" and n == 1:
            return sequences[:1]
        return sequences

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            return [ask(), ask(content="Check a separate record."), WAIT] if n == 1 else [WAIT]
        return [WAIT] if n == 1 else [*(report(ref) for ref in ctx["inbound"]), WAIT]

    _, wires = await run(store, respond, confirmation=confirm)
    worker = [w for w in wires if w["capability"] == "worker"]
    assert len(worker) == 2
    accepted, retry = map(inbound, worker)
    assert len(accepted) == 2 and retry == accepted[1:]
    with store.transaction(write=False) as tx:
        assert len(journal_messages(tx, "REQUEST")) == len(journal_messages(tx, "REPORT")) == 2


async def test_t25_references_keep_exact_pin_and_denied_reference_never_reaches_wire(store):
    def resolve(tx, case, actor, ref):
        if actor == "A1":
            return {"record": "record@1", "record@1": "record@1"}.get(ref)
        return None

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            if n == 1:
                return [ask(refs=["foreign"]), ask(refs=["record"]), WAIT]
            return [WAIT]
        [message] = [e["message"] for e in ctx["events"] if "message" in e]
        assert not message["targets"]
        assert message["targets_withheld"] is True
        return [report(message["message_id"]), WAIT]

    await run(store, respond, resolve=resolve)
    with store.transaction(write=False) as tx:
        [stored] = journal_messages(tx, "REQUEST")
        assert stored["targets"] == ["record@1"]
        denied, accepted = actions(tx.diagnosis_events(CASE), "request")
        assert denied["reason_code"] == "REFERENCE_DENIED"
        assert "request_id" not in denied and "instance_handle" not in accepted


async def test_t16_rollback_leaves_no_request_and_original_action_can_replay(store, monkeypatch):
    async def respond(ctx, n, wire):
        return [ask()]

    def interrupt(*args, **kwargs):
        dispatch(*args, **kwargs)
        raise RuntimeError("before transaction commit")

    monkeypatch.setattr(loop, "dispatch", interrupt)
    with pytest.raises(RuntimeError, match="before transaction commit"):
        await run(store, respond)
    _, opened, event_log, ledger = snapshot(store)
    assert not opened and not actions(event_log, "request")
    [turn] = ledger.completed
    capability = AgentRoleRegistry(map(role, ("origin", "worker")))
    with store.transaction() as tx:
        event = dispatch(tx, CASE, turn, 0, roles=capability, authorize=allow, resolve=pin)
    with SQLiteDomainStore(store.path).transaction() as tx:
        assert dispatch(tx, CASE, turn, 0, roles=capability, authorize=allow, resolve=pin) == event
        assert len(tx.relations(CASE)) == 1
        assert tx.budget(CASE)[1].used[CALL] == 1


async def test_t18_missing_cost_bound_never_invokes_sdk(store):
    async def respond(ctx, n, wire):
        pytest.fail("No provider call without a trustworthy cost bound")

    result, wires = await run(store, respond, limits={"token_bound": None})
    assert not wires
    assert result["reason_code"] == "COST_BOUND_UNAVAILABLE"
    with store.transaction(write=False) as tx:
        assert not tx.budget(CASE)[1].used


async def test_t15_sdk_confirmation_cannot_name_unselected_event(store):
    def confirm(ctx, n, sequences):
        return [999999] if ctx["capability"] == "worker" else sequences

    async def respond(ctx, n, wire):
        if ctx["capability"] == "worker":
            return [report(ctx["inbound"][0])]
        return [ask(), WAIT] if n == 1 else [WAIT]

    await run(store, respond, confirmation=confirm)
    with store.transaction(write=False) as tx:
        assert not journal_messages(tx, "REPORT")
        events = tx.diagnosis_events(CASE)
        assert not any(999999 in event.get("confirmed", ()) for event in events)
        [closed] = [event for event in events if event["kind"] == "closed"]
        assert closed["reason_code"] == "INVALID_INPUT_CONFIRMATION"


async def test_t25_cross_case_reference_does_not_leak_shared_role_history(store):
    def resolve(tx, case, actor, ref):
        return "record@1" if case == CASE and actor == "A1" and ref == "record@1" else None

    async def respond(ctx, n, wire):
        return [ask(refs=["record@1"]), WAIT] if n == 1 else [WAIT]

    create(store, "case:foreign-reference")
    _, wires = await run(store, respond, case_id="case:foreign-reference", resolve=resolve)
    assert {wire["capability"] for wire in wires} == {"origin"}
    with store.transaction(write=False) as tx:
        foreign = tx.diagnosis_events("case:foreign-reference")
        [denial] = actions(foreign, "request")
        assert denial["reason_code"] == "REFERENCE_DENIED"
        assert not tx.relations("case:foreign-reference")


async def test_t06_other_open_request_cannot_be_reported_by_wrong_role(store):
    async def respond(ctx, n, wire):
        cap = ctx["capability"]
        if cap == "origin":
            return [ask("worker"), ask("sibling"), WAIT] if n == 1 else [WAIT]
        [correct] = inbound(ctx)
        if cap == "worker":
            with store.transaction(write=False) as tx:
                [other] = [ref for ref, (_, callee) in tx.relations(CASE).items()
                           if callee == "A3"]
            return [report(other, "Incorrect role."), report(correct), WAIT]
        return [report(correct), WAIT]

    roles = AgentRoleRegistry(map(role, ("origin", "worker", "sibling")))
    await run(store, respond, roles=roles)
    with store.transaction(write=False) as tx:
        attempts = actions(tx.diagnosis_events(CASE), "report")
        assert [e["outcome"] for e in attempts] == ["REJECTED", "ACCEPTED", "ACCEPTED"]
        assert {r["sender"] for r in journal_messages(tx, "REPORT")} == {"A2", "A3"}


async def test_t01_t23_t38_run_queue_inherits_no_private_history_or_priority(store):
    roles = AgentRoleRegistry(map(role, ("origin", "first", "second")))

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            if n <= 3:
                return [ask("first", f"Check {n}"), inform("second"), inform("second")]
            return [WAIT]
        if ctx["capability"] == "first":
            return [report(ctx["inbound"][0], f"Reply {n}"), WAIT]
        return "Nothing to add."

    _, wires = await run(store, respond, roles=roles)
    assert [w["capability"] for w in wires[:9]] == ["origin", "first", "second"] * 3
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        reader = list(history.read(tx, CASE, "A2"))
        observer = list(history.read(tx, CASE, "A3"))
        assert [item["sequence"] for item in reader] == sorted({item["sequence"] for item in reader})
        assert [e["call"]["function"]["name"] for e in reader if e["kind"] == "action"] == [
            "report", "wait",
        ] * 3
        assert [msg["instruction"] for e in reader for msg in e.get("received", ())] == [
            "Check 1", "Check 2", "Check 3",
        ]
        assert sum(e.get("outcome") == "NO_ACTION" for e in observer) == 3
        assert "Nothing to add." not in str(reader) and "Check 1" not in str(observer)
        assert all(row["status"] == "DONE" for row in tx.instances(CASE).values())


async def test_t36_no_action_never_generates_a_wakeup_and_preserves_new_input(store):
    def acknowledge(ctx, n, sequences):
        return [] if ctx["capability"] == "worker" and n == 1 else sequences

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin" and n == 1:
            return [ask(), WAIT]
        return ""

    outcome, wires = await run(store, respond, confirmation=acknowledge)
    assert outcome["reason_code"] == "GLOBAL_QUIESCENCE"
    assert [w["capability"] for w in wires] == ["origin", "worker", "worker", "origin"]
    assert wires[1]["events"] == wires[2]["events"]
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert sum(e.get("outcome") == "NO_ACTION" for e in events) == 3
        assert sum(e["kind"] == "quiescence" for e in events) == 1
        assert all(e.get("system", {}).get("outcome") != "NO_ACTION" for w in wires for e in w["events"])


async def test_t39_self_addresses_reject_without_waking_or_stealing_the_next_action(store):
    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin" and n == 1:
            return [ask("origin"), inform("origin"), handoff("origin"), inform("worker"), WAIT]
        return [WAIT]

    _, wires = await run(store, respond)
    assert [w["capability"] for w in wires] == ["origin", "worker", "origin"]
    assert [e["system"]["kind"] for e in wires[-1]["events"]] == ["quiescence"]
    with store.transaction(write=False) as tx:
        assert tx.execution(CASE)[0] == "A1"
        rejected = [e for e in tx.diagnosis_events(CASE) if e.get("outcome") == "REJECTED"]
        assert [e["name"] for e in rejected] == ["request", "inform", "handoff"]
        assert {e["reason_code"] for e in rejected} == {"SELF_TARGET"}
        assert not journal_messages(tx, "REQUEST") and not journal_messages(tx, "HANDOFF")
        [sent] = journal_messages(tx, "INFORM")
        assert sent["receiver"] == "A2" and not tx.relations(CASE)


async def test_t09_t11_handoff_does_not_move_unconfirmed_input(store):
    def confirm(ctx, n, sequences):
        return [] if ctx["capability"] == "origin" and n == 2 else sequences

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            if n == 1:
                return [ask(), WAIT]
            if n == 2:
                return [handoff("relay"), WAIT]
        if ctx["capability"] == "worker":
            return [inform("origin", "Private notice."), report(ctx["inbound"][0]), WAIT]
        return [WAIT]

    roles = AgentRoleRegistry(map(role, ("origin", "worker", "relay")))
    _, wires = await run(store, respond, roles=roles, confirmation=confirm)
    original = [ctx for ctx in wires if ctx["capability"] == "origin"]
    assert len(original) == 3 and original[1]["events"] == original[2]["events"]
    assert original[-1]["owner"] == "A3"
    for wire in wires:
        if wire["capability"] == "relay":
            assert "Private notice." not in str(wire) and "Reviewed." not in str(wire)
    with SQLiteDomainStore(store.path).transaction() as tx:
        before = tx.diagnosis_events(CASE)
        [action] = actions(before, "handoff")
        assert dispatch(tx, CASE, action["turn"], action["ordinal"], roles=None,
                        authorize=None, resolve=None) == action
        assert tx.execution(CASE)[0] == "A3" and tx.handoff_count(CASE) == 1
        assert len(tx.confirmed(CASE, "A1")) == 2 and not tx.pending(CASE, "A1")
        assert [m["receiver"] for m in journal_messages(tx, "REPORT")] == ["A1"]
        assert tx.diagnosis_events(CASE) == before


async def test_t05_t06_t16_unconfirmed_then_duplicate_and_late_report(store):
    completed = []

    def acknowledge(ctx, n, sequences):
        return [] if ctx["capability"] == "worker" and n == 1 else sequences

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            return [ask(), ask(content="Check a separate record."), WAIT] if n == 1 else [WAIT]
        if n == 1:
            completed.append(ctx["inbound"][0])
            return [report(completed[0]), WAIT]
        if n == 2:
            assert ctx["projection"]["feedback"][0]["reason_code"] == "REQUEST_NOT_DELIVERED"
            return [report(completed[0]), report(completed[0])]
        [other] = ctx["inbound"]
        assert other != completed[0]
        return [report(completed[0]), report(other), WAIT]

    _, wires = await run(store, respond, confirmation=acknowledge)
    assert len(messages(wires, "REPORT")) == 2
    with SQLiteDomainStore(store.path).transaction() as tx:
        before = tx.diagnosis_events(CASE)
        results = actions(before, "report")
        assert [e.get("reason_code", e["outcome"]) for e in results] == [
            "REQUEST_NOT_DELIVERED", "ACCEPTED", "REQUEST_CLOSED", "REQUEST_CLOSED", "ACCEPTED",
        ]
        for row in results:
            assert dispatch(tx, CASE, row["turn"], row["ordinal"], roles=None,
                            authorize=None, resolve=None) == row
        closed = [e["request_id"] for e in before if e["kind"] == "closed"]
        assert len(closed) == len(set(closed)) == 2
        assert not tx.relations(CASE) and tx.diagnosis_events(CASE) == before


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("crash", ["mid_receipt", "after_commit"])
async def test_t16_t37_failure_receipts_and_report_survive_restart(
    store, monkeypatch, crash, reported,
):
    roles = AgentRoleRegistry(map(role, ("origin", "review", "worker", "peer")))

    async def respond(ctx, n, wire):
        role_id = ctx["capability"]
        if role_id == "origin" and n == 1:
            return [inform("review"), ask(), ask(content="Check other."), ask("peer"), WAIT]
        if role_id == "review" and n == 1:
            return [ask(), WAIT]
        if role_id == "worker":
            if n == 1:
                assert len(ctx["inbound"]) == 3
                if reported:
                    first = next(e["message"]["message_id"] for e in ctx["events"]
                                 if e["message"]["sender"] == "A1")
                    return [report(first, "Actually reported.")]
            return None
        if role_id == "peer":
            return [report(ctx["inbound"][0]), WAIT]
        return [WAIT]

    enqueue = DomainTransaction.enqueue
    cleanup = loop.drain_cleanup

    def crash_during(tx, case, recipient, sequence):
        enqueue(tx, case, recipient, sequence)
        if tx.diagnosis_event(case, sequence).get("outcome") == "FAILED":
            raise RuntimeError("simulated interruption between receipts")

    def crash_after(tx, case):
        if tx.instances(case).get("A3", {}).get("status") == "DONE":
            raise RuntimeError("simulated interruption after terminal commit")
        cleanup(tx, case)

    with monkeypatch.context() as fault:
        if crash == "mid_receipt":
            fault.setattr(DomainTransaction, "enqueue", crash_during)
        else:
            fault.setattr(loop, "drain_cleanup", crash_after)
        with pytest.raises(RuntimeError, match="simulated interruption"):
            await run(store, respond, roles=roles)

    reopened = SQLiteDomainStore(store.path)
    rows, open_requests, log, _ = snapshot(reopened)
    failures = [e for e in log if e.get("outcome") == "FAILED" and e["kind"] == "closed"]
    still_open = sum(callee == "A3" for _, callee in open_requests.values())
    if crash == "mid_receipt":
        assert rows["A3"]["status"] == "RUNNING" and not failures
        assert still_open == 3 - reported
    else:
        assert rows["A3"]["status"] == "DONE" and not still_open
        assert len(failures) == 3 - reported
        assert rows["A1"]["status"] == rows["A2"]["status"] == "RUNNING"

    async def resume(ctx, n, wire):
        assert ctx["capability"] != "worker"
        if ctx["capability"] == "peer":
            return [report(ctx["inbound"][0]), WAIT]
        return [WAIT]

    _, wires = await run(reopened, resume, roles=roles, recover=True)
    notices = [(ctx["capability"], item["system"]) for ctx in wires for item in ctx["events"]
               if item.get("system", {}).get("outcome") == "FAILED"]
    expected = "PROVIDER_INTERRUPTED" if crash == "mid_receipt" else "PROVIDER_ERROR"
    assert len(notices) == 3 - reported
    assert {recipient for recipient, _ in notices} == {"origin", "review"}
    with reopened.transaction(write=False) as tx:
        journal = tx.diagnosis_events(CASE)
        [failure] = [e for e in journal if e["kind"] == "agent_failed"]
        assert failure["actor"] == "A3" and failure["reason_code"] == expected
        for recipient, notice in notices:
            assert notice["reason_code"] == expected and "message_id" not in notice
            assert rows[tx.message(CASE, notice["request_id"])["sender"]]["capability"] == recipient
        closed = [e for e in journal if e["kind"] == "closed"]
        assert len({e["request_id"] for e in closed}) == len(closed) == 4
        assert len(journal_messages(tx, "REPORT")) == 1 + reported
        assert not tx.relations(CASE)
    _, again = await run(SQLiteDomainStore(store.path), resume, roles=roles, recover=True)
    assert not again and snapshot(reopened)[2] == journal


async def test_t16_t37_failure_commits_before_persisted_report_dispatch(store, monkeypatch):
    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            return [ask(), WAIT] if n == 1 else [WAIT]
        return [report(ctx["inbound"][0])]

    def interrupt(tx, case, turn, ordinal, **options):
        if tx.turn(case, turn)[0] == "A2":
            raise RuntimeError("before report dispatch")
        return dispatch(tx, case, turn, ordinal, **options)

    with monkeypatch.context() as fault:
        fault.setattr(loop, "dispatch", interrupt)
        with pytest.raises(RuntimeError, match="before report dispatch"):
            await run(store, respond)

    with store.transaction() as tx:
        [request] = tx.relations(CASE)
        turn = tx.instances(CASE)["A2"]["turn"]
        assert tx.turn(CASE, turn)[1]["tool_calls"][0]["function"]["name"] == "report"
        loop.terminate(tx, CASE, "A2", "PROVIDER_INTERRUPTED")

    reopened = SQLiteDomainStore(store.path)
    with reopened.transaction() as tx:
        before = tx.diagnosis_events(CASE)
        with pytest.raises(ContractViolation, match="INACTIVE_TURN"):
            dispatch(tx, CASE, turn, 0, roles=None, authorize=None, resolve=None)
        assert tx.diagnosis_events(CASE) == before
        assert not tx.relations(CASE) and not journal_messages(tx, "REPORT")
        [closure] = [e for e in before if e["kind"] == "closed"]
        assert closure["request_id"] == request and closure["outcome"] == "FAILED"

    async def resume(ctx, n, wire):
        assert ctx["capability"] == "origin"
        return [WAIT]

    _, wires = await run(reopened, resume, recover=True)
    [receipt] = [item["system"] for ctx in wires for item in ctx["events"]
                 if item.get("system", {}).get("outcome") == "FAILED"]
    assert receipt["request_id"] == request
    assert [e for e in snapshot(reopened)[2] if e["kind"] == "closed"] == [closure]


async def test_t06_t10_delivery_denial_leaves_no_partial_actions(store):
    def authorize(tx, case, actor, op, target):
        return op != "receive" or tx.instances(case)[actor]["capability"] not in {"blocked", "origin"}

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            if n == 1:
                return [ask("blocked"), inform("blocked"), handoff("blocked"), ask(), WAIT]
            return [WAIT]
        assert ctx["capability"] == "worker"
        if n == 1:
            return [report(ctx["inbound"][0])]
        [feedback] = ctx["projection"]["feedback"]
        assert feedback["reason_code"] == "POLICY_DENIED"
        with store.transaction(write=False) as tx:
            assert set(tx.relations(CASE)) == set(ctx["inbound"])
            assert not tx.pending(CASE, "A1") and not journal_messages(tx, "REPORT")
        return [WAIT]

    roles = AgentRoleRegistry(map(role, ("origin", "worker", "blocked")))
    await run(store, respond, roles=roles, authorize=authorize)
    with store.transaction(write=False) as tx:
        assert set(tx.instances(CASE)) == {"A1", "A2"}
        assert tx.execution(CASE)[0] == "A1"
        assert not journal_messages(tx, "HANDOFF") and not journal_messages(tx, "INFORM")
        [sent] = journal_messages(tx, "REQUEST")
        assert sent["receiver"] == "A2"
        denied = [e for e in tx.diagnosis_events(CASE) if e.get("outcome") == "REJECTED"]
        assert [e["name"] for e in denied] == ["request", "inform", "handoff", "report"]
        assert {e["reason_code"] for e in denied} == {"POLICY_DENIED"}


async def test_t37_failed_inform_recipient_has_no_request_to_close(store):
    async def respond(ctx, n, wire):
        if ctx["capability"] == "worker":
            return None
        return [inform("worker"), WAIT] if n == 1 else [WAIT]

    _, wires = await run(store, respond)
    assert [e["system"]["kind"] for e in wires[-1]["events"]] == ["quiescence"]
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(CASE)
        [failure] = [e for e in journal if e["kind"] == "agent_failed"]
        assert failure["actor"] == "A2" and failure["reason_code"] == "PROVIDER_ERROR"
        assert not any(e["kind"] == "closed" for e in journal)
        assert not journal_messages(tx, "REPORT") and not tx.relations(CASE)


@pytest.mark.parametrize("report_first", [False, True])
async def test_t35_only_caller_can_cancel_and_first_terminal_wins(store, report_first):
    ids, reads = [], []
    roles = AgentRoleRegistry([
        role("origin"), role("worker", ("read",)), role("relay"),
    ])

    def read(tx, case, actor, args):
        async def perform():
            reads.append(actor)
            return "recorded observation"

        def commit(tx, value, error):
            assert not error
            tx.record(case, kind="observation", actor=actor, result=value)
            return value

        return perform, commit

    def cancel(ref):
        return "cancel_request", {"request_id": ref}

    async def respond(ctx, n, wire):
        actor = ctx["capability"]
        if actor == "origin":
            if n == 1:
                return [ask(), ask(content="Check a separate record."), handoff("relay")]
            if n == 2:
                assert ctx["owner"] == "A3"
                assert ctx["outbound"] == ids[int(report_first):]
                return [
                    cancel("r:unknown"), ("cancel_request", {"request_id": None} if report_first else {}),
                    ("cancel_request", {"request_id": ids[0], "receiver": "worker"}),
                    cancel(ids[0]), cancel(ids[0]), inform("worker"), WAIT,
                ]
            return [WAIT]
        if actor == "relay":
            return [cancel(ids[1]), WAIT] if n == 1 else [WAIT]
        if n == 1:
            ids.extend(ctx["inbound"])
            return [cancel(ids[1]), ("read", {}), *([report(ids[0])] if report_first else []), WAIT]
        assert n == 2 and ctx["inbound"] == [ids[1]]
        notices = [item["system"] for item in ctx["events"] if "system" in item]
        if report_first:
            assert not notices
        else:
            [notice] = notices
            assert notice == {
                "kind": "closed", "actor": "A1", "request_id": ids[0],
                "outcome": "CANCELLED", "reason_code": "CALLER_CANCELLED",
            }
        return [report(ids[0]), report(ids[1]), WAIT]

    schema = {"type": "function", "function": {"name": "read", "parameters": {}}}
    await run(store, respond, roles=roles, tools={"read": (schema, read, "external")})
    assert reads == ["A2"]
    with SQLiteDomainStore(store.path).transaction() as tx:
        log = tx.diagnosis_events(CASE)
        assert tx.execution(CASE)[0] == "A3"
        assert not tx.relations(CASE) and len(tx.instances(CASE)) == 3
        [observation] = [e for e in log if e["kind"] == "observation"]
        assert observation["result"] == "recorded observation"
        closed = [e for e in log if e["kind"] == "closed"]
        assert [e["request_id"] for e in closed] == ids
        assert [e["outcome"] for e in closed] == [
            "REPORTED" if report_first else "CANCELLED", "REPORTED",
        ]
        assert len(journal_messages(tx, "REPORT")) == 1 + report_first
        assert [e.get("reason_code", e["outcome"]) for e in actions(log, "cancel_request")] == [
            "POLICY_DENIED", "POLICY_DENIED", "REQUEST_CLOSED", "INVALID_ACTION",
            "INVALID_ACTION", "REQUEST_CLOSED" if report_first else "ACCEPTED", "REQUEST_CLOSED",
        ]
        assert actions(log, "report")[-2]["reason_code"] == "REQUEST_CLOSED"
        for event in actions(log, "cancel_request") + actions(log, "report"):
            assert dispatch(tx, CASE, event["turn"], event["ordinal"], roles=None,
                            authorize=None, resolve=None) == event
        assert tx.diagnosis_events(CASE) == log


@pytest.mark.parametrize("crash", ["before_commit", "after_commit"])
async def test_t37_direct_failures_and_cancellations_only_then_reject_done_after_restart(
    store, monkeypatch, crash,
):
    roles = AgentRoleRegistry(map(role, ("origin", "review", "worker", "peer")))

    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            return [inform("review"), ask(), ask("peer"), WAIT]
        if ctx["capability"] == "review":
            return [ask(), WAIT]
        if ctx["capability"] == "peer":
            assert len(ctx["inbound"]) == 3
            return [ask("review"), inform("worker", "Not confirmed."), WAIT]
        assert len(ctx["inbound"]) == 2
        return [ask("peer"), ask("peer", "Check a separate record.")] if n == 1 else None

    enqueue, cleanup = DomainTransaction.enqueue, loop.drain_cleanup

    def interrupt_notice(tx, case, recipient, sequence):
        enqueue(tx, case, recipient, sequence)
        if tx.diagnosis_event(case, sequence).get("outcome") == "CANCELLED":
            raise RuntimeError("during direct cleanup")

    def interrupt_after(tx, case):
        if tx.instances(case).get("A3", {}).get("status") == "DONE":
            raise RuntimeError("after direct cleanup")
        cleanup(tx, case)

    with monkeypatch.context() as fault:
        if crash == "before_commit":
            fault.setattr(DomainTransaction, "enqueue", interrupt_notice)
        else:
            fault.setattr(loop, "drain_cleanup", interrupt_after)
        with pytest.raises(RuntimeError, match="direct cleanup"):
            await run(store, respond, roles=roles)

    reopened = SQLiteDomainStore(store.path)
    rows, opened, log, _ = snapshot(reopened)
    if crash == "before_commit":
        assert rows["A3"]["status"] == "RUNNING" and len(opened) == 6
        assert not any(e["kind"] in {"agent_failed", "closed"} for e in log)
    else:
        assert rows["A3"]["status"] == "DONE"
        assert all(rows[role_id]["status"] == "RUNNING" for role_id in ("A1", "A2", "A4"))
        assert set(opened.values()) == {("A1", "A4"), ("A4", "A2")}

    async def resume(ctx, n, wire):
        actor = ctx["capability"]
        assert actor != "worker" and ctx["owner"] == "A1"
        if actor == "origin" and n == 1:
            return [ask(), inform("worker"), handoff("worker"), WAIT]
        if actor in {"peer", "review"} and n == 1:
            [live] = ctx["inbound"]
            return [report(live), WAIT]
        return [WAIT]

    _, wires = await run(reopened, resume, roles=roles, recover=True)
    notices = [(ctx["capability"], item["system"]) for ctx in wires for item in ctx["events"]
               if item.get("system", {}).get("kind") == "closed"]
    assert Counter((role_id, e["outcome"]) for role_id, e in notices) == {
        ("origin", "FAILED"): 1, ("review", "FAILED"): 1, ("peer", "CANCELLED"): 2,
    }
    with SQLiteDomainStore(store.path).transaction() as tx:
        journal = tx.diagnosis_events(CASE)
        failures = [e for e in journal if e["kind"] == "agent_failed"]
        expected = "PROVIDER_ERROR" if crash == "after_commit" else "PROVIDER_INTERRUPTED"
        assert failures == [{"kind": "agent_failed", "actor": "A3", "reason_code": expected}]
        trace = export_agent_trajectory(store.path.parent, CASE, journal, db_path=store.path)
        [step] = [e for e in json.loads(trace.read_text())["events"] if e["kind"] == "agent_failed"]
        assert step["role"] == "worker" and expected in step["detail"]
        assert len({event["request_id"] for _, event in notices}) == 4
        for recipient, notice in notices:
            assert notice["actor"] == "A3" and notice["reason_code"] == expected
            request = tx.message(CASE, notice["request_id"])
            party = request["sender" if notice["outcome"] == "FAILED" else "receiver"]
            assert rows[party]["capability"] == recipient
            assert "message_id" not in notice
            assert sum(event == notice for _, event in tx.confirmed(CASE, party)) == 1
        assert sum(e["kind"] == "closed" for e in journal) == 6
        assert len(journal_messages(tx, "REPORT")) == 2
        assert not tx.relations(CASE) and tx.handoff_count(CASE) == 0
        assert {r["capability"] for r in tx.instances(CASE).values()} == set(roles.ids())
        assert tx.execution(CASE)[0] == "A1"
        [(_, pending)] = tx.pending(CASE, "A3")
        assert tx.message(CASE, pending["message_id"])["note"] == "Not confirmed."
        denied = [e for e in journal if e.get("outcome") == "REJECTED"]
        assert [e["name"] for e in denied] == ["request", "inform", "handoff"]
        for event in denied:
            assert event["reason_code"] == "TARGET_UNAVAILABLE"
            assert dispatch(tx, CASE, event["turn"], event["ordinal"], roles=None,
                            authorize=None, resolve=None) == event
        assert tx.diagnosis_events(CASE) == journal
    _, again = await run(SQLiteDomainStore(store.path), resume, roles=roles, recover=True)
    assert not again and snapshot(reopened)[2] == journal


async def test_host_without_projection_delivers_request_and_report(store):
    async def respond(ctx, n, wire):
        assert ctx["projection"] == {}
        if ctx["inbound"]:
            return [report(ctx["inbound"][0], "Independently checked."), WAIT]
        return [ask(), WAIT] if n == 1 else [WAIT]

    _, wires = await run(store, respond, projection=None)
    request, = messages(wires, "REQUEST")
    reply, = messages(wires, "REPORT")
    assert reply["request_id"] == request["message_id"]
    assert reply["sender"] == request["receiver"]
    assert reply["receiver"] == request["sender"]
    _, relations, events, ledger = snapshot(store)
    assert not relations and not ledger.reservations
    assert events[-1]["reason_code"] == "GLOBAL_QUIESCENCE"


async def test_missing_required_tool_fails_before_sdk_call(store):
    with pytest.raises(ContractViolation, match="MISSING_REQUIRED_TOOLS origin: absent"):
        await run(store, None, roles=AgentRoleRegistry([role("origin", ("absent",))]))


def terminal_setup(store):
    from anthill.context.cognition import diagnosis_context
    from anthill.host.results import admit_finish, propose_result
    from anthill.reasoning.graph import load_task_graph

    def resolve(tx, case, actor, ref):
        candidate = tx.saved_result(case, ref)
        return ref if candidate and candidate["actor"] == actor else None

    def terminal_projection(tx, case, actor, turn_history, *, events):
        state = load_task_graph(tx, case, actor)
        view = diagnosis_context(tx, tx.get(case), actor, {}, state=state, graph_pins=set())
        return {**project(tx, case, actor, turn_history), **view,
                "material_refs": [item["result_ref"] for item in view.get("diagnostic_coverage", ())]}

    def save(tx, case, actor, args):
        return {"result": propose_result(tx, case, actor, args)}

    schema = {"type": "function", "function": {"name": "save_diagnosis", "parameters": {}}}
    return {
        "roles": AgentRoleRegistry([
            role("origin", ("save_diagnosis", "finish_diagnosis")), role("worker"),
        ]),
        "tools": {"save_diagnosis": (schema, save)},
        "resolve": resolve, "admit_finish": admit_finish, "projection": terminal_projection,
    }


PROPOSE = ("save_diagnosis", {"kind": "ABSTAIN", "reason": "Missing independent confirmation."})


async def test_save_grant_does_not_expose_or_authorize_finish(store):
    options = terminal_setup(store)
    options["roles"] = AgentRoleRegistry([role("origin", ("save_diagnosis",)), role("worker")])

    async def respond(ctx, n, wire):
        menu = {tool["function"]["name"] for tool in wire["tools"]}
        assert {"request", "inform", "save_diagnosis", "wait"} <= menu
        assert "finish_diagnosis" not in menu
        if n == 1:
            return [PROPOSE]
        if n == 2:
            proposal = ctx["projection"]["feedback"][-1]["result"]
            return [("finish_diagnosis", {"results": [proposal]})]
        return [WAIT]

    await run(store, respond, **options)
    _, _, log, _ = snapshot(store)
    [attempt] = actions(log, "finish_diagnosis")
    assert attempt["outcome"] == "REJECTED"
    assert not any(e["kind"] == "finished" for e in log)


async def test_t21_finish_commit_survives_crash_before_cleanup(store, monkeypatch):
    options = terminal_setup(store)
    cleanup = loop.drain_cleanup

    def crash(tx, case):
        if tx.get(case).diagnosis_result is not None:
            raise RuntimeError("cleanup interrupted")
        cleanup(tx, case)

    async def respond(ctx, n, wire):
        if ctx["inbound"]:
            return [WAIT]
        if n == 1:
            return [ask(), PROPOSE]
        proposal = ctx["projection"]["feedback"][-1]["result"]
        assert [row["result_ref"] for row in ctx["projection"]["diagnostic_coverage"]] == [proposal]
        return [("finish_diagnosis", {"note": "Close with the stated uncertainty.", "results": [proposal]}), ask()]

    monkeypatch.setattr(loop, "drain_cleanup", crash)
    with pytest.raises(RuntimeError, match="cleanup interrupted"):
        await run(store, respond, **options)
    rows, opened, log, ledger = snapshot(store)
    assert len(opened) == 1 and len(actions(log, "request")) == 1
    assert len([e for e in log if e["kind"] == "finished"]) == 1
    assert len(actions(log, "finish_diagnosis")) == 1
    assert {r["status"] for r in rows.values()} == {"DONE", "SUSPENDED"}
    monkeypatch.setattr(loop, "drain_cleanup", cleanup)
    for _ in range(2):
        end, wires = await run(SQLiteDomainStore(store.path), respond, recover=True, **options)
        assert not wires and end["outcome"] == "ABSTAINED"
    rows, opened, log, after = snapshot(store)
    assert not opened and all(r["status"] == "DONE" for r in rows.values())
    assert len([e for e in log if e["kind"] == "finished"]) == 1 and after == ledger
    assert [e["outcome"] for e in log if e["kind"] == "closed"] == ["CANCELLED"]
    with store.transaction(write=False) as tx:
        assert tx.finish_digest(tx.get(CASE).diagnosis_result, (end["turn"], end["tool_call_id"])) == end["action_digest"]


@pytest.mark.parametrize("explicit_wait", [True, False])
async def test_report_wait_or_no_op_suspends_until_the_next_request(store, explicit_wait):
    async def respond(ctx, n, wire):
        if ctx["capability"] == "origin":
            if n == 1:
                return [ask(), WAIT]
            if n == 3:
                [notice] = ctx["events"]
                assert notice["system"]["kind"] == "quiescence"
                with store.transaction(write=False) as tx:
                    worker = tx.instances(CASE)["A2"]
                    assert worker["status"] == "SUSPENDED" and worker["turn"] is None
                    assert not tx.pending(CASE, "A2") and not tx.relations(CASE)
                return [ask(), WAIT]
            return [WAIT]
        if n == 1:
            [request] = inbound(ctx)
            return [report(request), WAIT] if explicit_wait else [report(request)]
        if not explicit_wait and n == 2:
            assert not ctx["events"] and not ctx["inbound"] and not ctx["outbound"]
            return "No additional work."
        [next_request] = inbound(ctx)
        assert ctx["projection"]["feedback"][0]["name"] == "report"
        return [report(next_request), WAIT]

    _, wires = await run(store, respond)
    worker = [w for w in wires if w["capability"] == "worker"]
    assert len(worker) == (2 if explicit_wait else 3)
    assert {w["instance_handle"] for w in worker} == {"A2"}
    assert [m["request_id"] for m in messages(wires, "REPORT")] == [
        m["message_id"] for m in messages(wires, "REQUEST")
    ]
    assert len(messages(wires, "REPORT")) == 2
