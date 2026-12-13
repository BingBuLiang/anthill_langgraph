"""Offline v1.1 execution traces: real SQLite commits and native SDK serialization."""

import asyncio
import json
from collections import Counter
from time import time

import httpx
import pytest
from openai import AsyncOpenAI

from anthill.agents.models import AgentBlueprint
from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import ContractViolation
from anthill.host import loop
from anthill.host.dispatch import dispatch
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

CASE = "case:offline"
WAIT = ("wait", {})
CALL = BudgetResource.LLM_CALL
TOKEN = BudgetResource.LLM_TOKEN


def ask(target="worker", content="Check the record.", refs=()):
    return "request", {"receiver": target, "content": content, "references": list(refs)}


def report(content, refs=()):
    return "report", {"content": content, "references": list(refs)}


def role(key, tool_tags=()):
    return AgentBlueprint(
        definition_id=key, name=key, definition_version=1, instructions=f"Work as {key}.",
        description="Examine supplied documents.", model="offline",
        capabilities=(key,), tool_tags=tool_tags, max_turns=1, max_seconds=10,
    )


def allow(tx, case, actor, operation, target):
    return True


def pin(tx, case, actor, ref):
    return ref if ref == "record@1" else None


def project(tx, case, actor, history):
    return {
        "calls": [reply["tool_calls"] for reply, _ in history],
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
    calls=30, tokens=3000, limits=None, finish_reason="tool_calls", confirmation=None, **options,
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
        calls = [
            {"id": f"call-{index}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}
            for index, (name, args) in enumerate(actions)
        ]
        return httpx.Response(200, json={
            "id": "response", "model": "offline", "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "finish_reason": finish_reason,
                         "message": {"role": "assistant", "content": None, "tool_calls": calls}}],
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
                    reply.usage.total_tokens, trusted)

        try:
            result = await asyncio.wait_for(loop.run_case(
                store, case_id, root=root,
                roles=roles or AgentRoleRegistry(map(role, ("origin", "worker"))),
                invoke=invoke, authorize=authorize, resolve=resolve, project=project,
                limits={"deadline": time() + 10, "capacity": 12, "depth": 5, "token_bound": 100,
                        **(limits or {})},
                quotas={CALL: calls, TOKEN: tokens}, **options,
            ), timeout=15)
        finally:
            if errors:
                raise errors[0]
    return result, wires


def snapshot(store, case_id=CASE):
    with store.transaction(write=False) as tx:
        ledger = tx.budget(case_id, "execution")[1]
        return tx.instances(case_id), tx.relations(case_id), tx.diagnosis_events(case_id), ledger


def messages(wires, primitive):
    return [item["message"] for ctx in wires for item in ctx["events"]
            if "message" in item and item["message"]["primitive"] == primitive]


def actions(log, name):
    return [e for e in log if e["kind"] == "action" and e["name"] == name]


async def test_t01_t03_t13_t24_nested_reverse_delegation_uses_current_caller(store):
    schemas = []

    async def respond(ctx, n, wire):
        schemas.append(wire["tools"])
        if not ctx["inbound"]:
            return [ask("editor"), WAIT] if n == 1 else [WAIT]
        if ctx["capability"] == "editor":
            return [ask("origin"), WAIT] if n == 1 else [report("reviewed")]
        assert "task" not in ctx
        return [report("nested")]

    roles = AgentRoleRegistry(map(role, ("origin", "editor")))
    _, wires = await run(store, respond, roles=roles)
    rows, opened, log, ledger = snapshot(store)
    assert not opened and len(rows) == 3
    assert all(schema == schemas[0] for schema in schemas)
    first, second = messages(wires, "REQUEST")
    inner, outer = messages(wires, "REPORT")
    assert first["receiver"] == second["sender"] == inner["receiver"] == outer["sender"]
    assert inner["request_id"] == second["message_id"] and inner["sender"] == second["receiver"]
    assert outer["request_id"] == first["message_id"] and outer["receiver"] == first["sender"]
    assert sum(e["kind"] == "closed" for e in log) == 2
    assert ledger.used == {CALL: len(wires), TOKEN: 10 * len(wires)}
    assert not ledger.reservations


async def test_t02_t05_t18_concurrent_same_text_out_of_order_and_replay(store):
    both = asyncio.Event()
    parent_continued = asyncio.Event()
    release = asyncio.Event()
    children = []

    async def respond(ctx, n, wire):
        if not ctx["inbound"]:
            if n == 1:
                return [ask(), ask()]
            parent_continued.set()
            if any(e.get("message", {}).get("content") == "second" for e in ctx["events"]):
                release.set()
            return [WAIT]
        assert not ctx["workbench"]["calls"]
        children.append(ctx["instance_handle"])
        if len(children) == 2:
            both.set()
        await both.wait()
        await parent_continued.wait()
        if ctx["instance_handle"] == children[0]:
            await release.wait()
            return [report("first")]
        return [report("second"), report("must not commit")]

    _, wires = await run(store, respond)
    assert len(set(children)) == 2
    reports = messages(wires, "REPORT")
    assert [r["content"] for r in reports] == ["second", "first"]
    before = snapshot(store)
    requests = actions(before[2], "request")
    assert len({r["request_id"] for r in requests}) == 2
    with store.transaction() as tx:
        for row in requests + actions(before[2], "report"):
            assert dispatch(tx, CASE, row["turn"], row["ordinal"], roles=None,
                            authorize=None, resolve=None) == row
        with pytest.raises(ContractViolation, match="INVALID_ACTION_IDENTITY"):
            dispatch(tx, CASE, requests[0]["turn"], 10, roles=None, authorize=None, resolve=None)
    assert snapshot(store) == before


async def test_t06_t14_pins_not_upgraded_receipts_not_inherited(store):
    create(store, "case:other")

    def resolve(tx, case, actor, ref):
        if case == CASE and tx.instances(case)[actor]["capability"] == "origin":
            return {"record": "record@1", "record@1": "record@1"}.get(ref)
        return None

    async def respond(ctx, n, wire):
        if not ctx["inbound"]:
            return [ask(refs=["foreign"]), ask(refs=["record"]), WAIT] if n == 1 else [WAIT]
        message = ctx["events"][0]["message"]
        assert message["references"] == [] and message["references_withheld"] is True
        return [report("independent reading")]

    _, wires = await run(store, respond, resolve=resolve)
    denied, accepted = actions(snapshot(store)[2], "request")
    assert denied["reason_code"] == "REFERENCE_DENIED" and "request_id" not in denied
    [answer] = messages(wires, "REPORT")
    assert answer["request_id"] == accepted["request_id"]
    with store.transaction(write=False) as tx:
        assert tx.message(CASE, answer["request_id"])["references"] == ["record@1"]
        with pytest.raises(KeyError):
            tx.message("case:other", answer["request_id"])


@pytest.mark.parametrize("fault", ["PROVIDER_ERROR", "TIMEOUT", "START_FAILED"])
async def test_t10_t20_t32_real_failure_closes_without_report(store, monkeypatch, fault):
    if fault == "START_FAILED":
        original = asyncio.create_task
        attempts = 0

        def fail_child(coro, **kwargs):
            nonlocal attempts
            if getattr(coro, "cr_code", None) is loop._turn.__code__:
                attempts += 1
                if attempts == 2:
                    raise RuntimeError("executor unavailable")
            return original(coro, **kwargs)

        monkeypatch.setattr(asyncio, "create_task", fail_child)

    async def respond(ctx, n, wire):
        if not ctx["inbound"]:
            return [ask(), WAIT] if n == 1 else [WAIT]
        if fault == "TIMEOUT":
            raise TimeoutError
        return None

    _, wires = await run(store, respond)
    rows, opened, log, ledger = snapshot(store)
    assert not opened and len(rows) == 2 and not messages(wires, "REPORT")
    [receipt] = [item["system"] for ctx in wires for item in ctx["events"]
                 if item.get("system", {}).get("kind") == "closed"]
    assert receipt["request_id"] == actions(log, "request")[0]["request_id"]
    assert receipt["reason_code"] == fault
    assert len(ledger.reservations) == int(fault != "START_FAILED")


async def test_t11_reservation_race_and_limits_are_real(store):
    async def respond(ctx, n, wire):
        if not ctx["inbound"]:
            return [ask(), ask(), ask("missing"), WAIT] if n == 1 else [WAIT]
        await asyncio.sleep(0.02)
        return [report("ok")]

    _, wires = await run(store, respond, calls=2)
    rows, opened, log, ledger = snapshot(store)
    assert len(wires) == 2
    assert ledger.used[CALL] + sum(r[CALL] for r in ledger.reservations.values()) == 2
    uncertain = {e["turn"] for e in log if e["kind"] == "usage_uncertain"}
    assert uncertain == ledger.reservations.keys()
    assert not opened
    assert all(row["status"] == "DONE" for row in rows.values())
    assert [e["reason_code"] for e in log if e["kind"] == "stopped"] == ["BUDGET_EXHAUSTED"]
    assert actions(log, "request")[-1]["reason_code"] == "INVALID_TARGET"
    assert any(e.get("reason_code") == "BUDGET_EXHAUSTED" for e in log if e["kind"] == "closed")


@pytest.mark.parametrize(("guard", "code"), [
    ({"depth": 0}, "DEPTH_LIMIT_REACHED"), ({"capacity": 1}, "CAPACITY_LIMIT"),
    ({}, "POLICY_DENIED"),
])
async def test_t14_t20_rejected_before_real_acceptance(store, guard, code):
    async def respond(ctx, n, wire):
        return [ask()] if n == 1 else [WAIT]

    def authorize(tx, case, actor, op, target):
        return op != "request" or bool(guard)

    await run(store, respond, limits=guard, authorize=authorize)
    rows, opened, log, _ = snapshot(store)
    assert len(rows) == 1 and not opened
    [feedback] = actions(log, "request")
    assert feedback["reason_code"] == code and "request_id" not in feedback


async def test_t18_failed_transaction_rolls_back_and_original_action_replays(store, monkeypatch):
    async def respond(ctx, n, wire):
        return [ask()]

    def crash(*args, **kwargs):
        dispatch(*args, **kwargs)
        raise RuntimeError("after write, before commit")

    monkeypatch.setattr(loop, "dispatch", crash)
    with pytest.raises(RuntimeError, match="before commit"):
        await run(store, respond)
    rows, opened, log, ledger = snapshot(store)
    assert len(rows) == 1 and not opened and not actions(log, "request")
    [turn] = ledger.completed
    authority = dict(roles=AgentRoleRegistry(map(role, ("origin", "worker"))),
                     authorize=allow, resolve=pin)
    with store.transaction() as tx:
        first = dispatch(tx, CASE, turn, 0, **authority)
    with SQLiteDomainStore(store.path).transaction() as tx:
        assert dispatch(tx, CASE, turn, 0, **authority) == first
        assert len(tx.relations(CASE)) == 1
        assert tx.budget(CASE, "execution")[1].used[CALL] == 1


async def test_t10_failure_seals_children_but_keeps_separate_sibling(store):
    async def respond(ctx, n, wire):
        if not ctx["inbound"]:
            return [ask("worker"), ask("other"), WAIT] if n == 1 else [WAIT]
        if ctx["capability"] == "worker":
            return [ask("leaf")] if n == 1 else None
        if ctx["capability"] == "leaf":
            await asyncio.sleep(1)
        return [report("independent")]

    roles = AgentRoleRegistry(map(role, ("origin", "worker", "other", "leaf")))
    _, wires = await run(store, respond, roles=roles)
    rows, opened, log, _ = snapshot(store)
    assert not opened
    outcomes = {rows[e["actor"]]["capability"]: e["outcome"] for e in log
                if e["kind"] == "closed"}
    assert outcomes == {"worker": "FAILED", "leaf": "CANCELLED", "other": "REPORTED"}
    assert len(messages(wires, "REPORT")) == 1


async def test_t32_tool_failure_rolls_back_its_write_without_failing_the_instance(store):
    def inspect(tx, case, actor, args):
        tx.record(case, kind="uncommitted")
        raise RuntimeError("private fault")

    async def respond(ctx, n, wire):
        if n == 1:
            return [("inspect", {})]
        if n == 2:
            [failure] = ctx["workbench"]["feedback"]
            assert failure["reason_code"] == "TOOL_ERROR"
            assert "private fault" not in str(failure)
        return [WAIT]

    schema = {"type": "function", "function": {"name": "inspect", "parameters": {}}}
    await run(store, respond, roles=AgentRoleRegistry([role("origin", ("inspect",))]),
              tools={"inspect": (schema, inspect)})
    assert not any(e["kind"] == "uncommitted" for e in snapshot(store)[2])


async def test_t11_missing_bound_never_sends_a_provider_request(store):
    async def respond(ctx, n, wire):
        pytest.fail("Unbounded authorization must not reach the SDK")

    result, wires = await run(store, respond, limits={"token_bound": None})
    assert result["reason_code"] == "COST_BOUND_UNAVAILABLE" and not wires
    assert not snapshot(store)[3].reservations


async def test_truncated_calls_never_dispatch_even_if_arguments_parse(store):
    async def respond(ctx, n, wire):
        return [ask()]

    result, wires = await run(store, respond, finish_reason="length")
    assert result["reason_code"] == "INVALID_MODEL_OUTPUT"
    rows, opened, log, ledger = snapshot(store)
    assert not actions(log, "request") and not opened and len(rows) == 1
    assert ledger.used[CALL] == len(wires) == 1


async def test_t06_revision_advances_while_report_is_in_flight(store):
    version = 1

    def resolve(tx, case_id, actor, ref):
        if ref == "record":
            return f"record@{version}"
        return ref if ref == "record@1" else None

    async def respond(ctx, n, wire):
        nonlocal version
        if ctx["inbound"]:
            version = 2
            return [report("Original revision only.", ["record@1"])]
        return [ask(refs=["record"]), WAIT] if n == 1 else [WAIT]

    _, wires = await run(store, respond, resolve=resolve)
    [original] = messages(wires, "REQUEST")
    [answer] = messages(wires, "REPORT")
    assert version == 2 and answer["request_id"] == original["message_id"]
    assert original["references"] == answer["references"] == ["record@1"]


def inform(target, content="Notice", refs=()):
    return "inform", {"receiver": target, "content": content, "references": list(refs)}


@pytest.mark.parametrize("already_waiting", [True, False])
async def test_t04_t27_direct_cross_branch_never_preempts_or_loses_a_wakeup(store, already_waiting):
    receiver_ready = asyncio.Event()
    notice_sent = asyncio.Event()

    def authorize(tx, case, actor, operation, target):
        if operation == "describe_task" and tx.instances(case)[target]["capability"] == "reader":
            return False
        return True

    async def respond(ctx, n, wire):
        if not ctx["inbound"]:
            return [ask("reader", "Confidential task."), ask("writer"), WAIT] if n == 1 else [WAIT]
        if ctx["capability"] == "reader":
            if n == 1:
                receiver_ready.set()
                if not already_waiting:
                    await notice_sent.wait()
                    with store.transaction(write=False) as tx:
                        actor = ctx["instance_handle"]
                        assert tx.instances(CASE)[actor]["status"] == "RUNNING"
                        assert len(tx.pending(CASE, actor)) == 2
                    assert len(ctx["events"]) == 1
                return [WAIT, WAIT]
            assert n == 2
            assert ctx["events"][0]["message"]["content"] == "Notice"
            return [report("read")]
        await receiver_ready.wait()
        if n == 1:
            [reader] = [x for x in ctx["active"] if x["capability"] == "reader"]
            assert set(reader) == {"instance_handle", "capability"}
            assert "Confidential" not in str(ctx)
            with store.transaction(write=False) as tx:
                status = tx.instances(CASE)[reader["instance_handle"]]["status"]
                assert status == ("WAITING" if already_waiting else "RUNNING")
            return [inform(reader["instance_handle"])]
        notice_sent.set()
        return [report("sent")]

    roles = AgentRoleRegistry(map(role, ("origin", "reader", "writer")))
    _, wires = await run(store, respond, roles=roles, authorize=authorize)
    [notice] = messages(wires, "INFORM")
    assert not notice["request_id"] and len(messages(wires, "REPORT")) == 2
    assert len(actions(snapshot(store)[2], "request")) == 2


async def test_t19_ordered_inbox_batches_leave_real_backlog(store):
    async def respond(ctx, n, wire):
        if ctx["inbound"]:
            return [*(inform(ctx["inbound"], text) for text in ("a", "b", "c")), report("d")]
        return [ask(), WAIT] if n == 1 else [WAIT]

    _, wires = await run(store, respond, limits={"inbox_capacity": 1})
    batches = [w for w in wires if not w["inbound"] and any("message" in e for e in w["events"])]
    assert [w["backlog"] for w in batches] == [3, 2, 1, 0]
    assert [w["events"][0]["message"]["content"] for w in batches] == list("abcd")
    assert len({w["events"][0]["sequence"] for w in batches}) == 4
    with store.transaction(write=False) as tx:
        assert not tx.pending(CASE, wires[0]["instance_handle"])


async def test_t12_no_ack_on_failed_or_uncertain_input_replays_only_undelivered_items(store):
    retried = []

    def allow_retry(tx, case_id, actor, error):
        retried.append((actor, error))
        return len(retried) == 1

    def confirm(ctx, attempted, sequences):
        return None if ctx["inbound"] and attempted == 2 else sequences

    async def respond(ctx, n, wire):
        if not ctx["inbound"]:
            return [ask(), WAIT] if n == 1 else [WAIT]
        if n == 1:
            return None
        if n == 2:
            return [inform(ctx["inbound"]), WAIT]
        assert n == 3
        return [report("done")]

    _, wires = await run(store, respond, retry=allow_retry, confirmation=confirm)
    delegated = [ctx for ctx in wires if ctx["inbound"]]
    assert len(delegated) == 3
    assert len({ctx["events"][0]["sequence"] for ctx in delegated}) == 1
    assert retried == [(delegated[0]["instance_handle"], "PROVIDER_ERROR")]
    before = snapshot(store)
    [sent] = actions(before[2], "inform")
    with store.transaction() as tx:
        assert dispatch(tx, CASE, sent["turn"], 0, roles=None, authorize=None, resolve=None) == sent
    assert before == snapshot(store)
    assert len(messages(wires, "INFORM")) == len(messages(wires, "REPORT")) == 1
    assert len(before[3].reservations) == 1


async def test_t12_confirmation_cannot_name_an_unselected_event(store):
    async def respond(ctx, n, wire):
        return [report("forged")] if ctx["inbound"] else ([ask(), WAIT] if n == 1 else [WAIT])

    def confirm(ctx, attempted, sequences):
        return [sequences[0] + 1] if ctx["inbound"] else sequences

    _, wires = await run(store, respond, confirmation=confirm)
    assert not messages(wires, "REPORT")
    child = next(ctx for ctx in wires if ctx["inbound"])
    with store.transaction(write=False) as tx:
        assert tx.pending(CASE, child["instance_handle"])[0][0] == child["events"][0]["sequence"]
        assert any(e.get("reason_code") == "INVALID_INPUT_CONFIRMATION"
                   for e in tx.diagnosis_events(CASE))


@pytest.mark.parametrize("first", [True, False])
async def test_t22_t29_wait_intent_and_both_terminal_outcomes(store, first):
    async def respond(ctx, n, wire):
        if ctx["inbound"]:
            return [WAIT, report("valid"), ask(), WAIT]
        if n == 1:
            return ([WAIT, WAIT, report("not an owner"), ask()] if first
                    else [ask(), report("not an owner"), WAIT, WAIT])
        if n == 2:
            assert not ctx["events"]
            feedback = ctx["workbench"]["feedback"]
            [rejection] = [e for e in feedback if e["name"] == "report"]
            assert rejection["reason_code"] == "INVALID_ACTION"
        return [WAIT]

    _, wires = await run(store, respond)
    log = snapshot(store)[2]
    assert len(actions(log, "request")) == 1
    assert [e["outcome"] for e in actions(log, "report")] == ["REJECTED", "ACCEPTED"]
    assert [r["content"] for r in messages(wires, "REPORT")] == ["valid"]


@pytest.mark.parametrize("new_path", [False, True])
async def test_t26_quiescence_wakes_once_per_real_path_not_per_wait_or_rejection(store, new_path):
    async def respond(ctx, n, wire):
        if ctx["inbound"]:
            return [WAIT]
        if n == 1:
            return [ask(), WAIT]
        assert ctx["events"][0]["system"]["reason_code"] == "GLOBAL_QUIESCENCE"
        if new_path and n == 2:
            return [ask(), WAIT]
        return [ask("missing"), WAIT, WAIT]

    result, wires = await run(store, respond)
    instances, opened, log, ledger = snapshot(store)
    assert result["reason_code"] == "GLOBAL_QUIESCENCE"
    assert len([e for e in log if e["kind"] == "quiescence"]) == 1 + int(new_path)
    assert not opened and all(row["status"] == "DONE" for row in instances.values())
    assert ledger.used[CALL] == len(wires) == 3 + 2 * int(new_path)
    assert len([e for e in log if e["kind"] == "closed"]) == 1 + int(new_path)


async def test_t14_t27_discovery_is_neither_communication_nor_cross_case_authority(store):
    create(store, "case:other")

    async def wait(ctx, n, wire):
        return [WAIT]

    _, foreign = await run(store, wait, case_id="case:other")
    foreign_handle = foreign[0]["instance_handle"]

    def authorize(tx, case, actor, op, target):
        if op == "discover_instance" and tx.instances(case)[target]["capability"] == "private":
            return False
        return op != "inform"

    async def respond(ctx, n, wire):
        if not ctx["inbound"]:
            return [ask("private"), ask(), WAIT] if n == 1 else [WAIT]
        if ctx["capability"] == "private":
            return [WAIT]
        assert {x["capability"] for x in ctx["active"]} == {"origin"}
        reader = ctx["active"][0]["instance_handle"]
        return [inform(reader), inform(foreign_handle), report("no delivery")]

    roles = AgentRoleRegistry(map(role, ("origin", "private", "worker")))
    _, wires = await run(store, respond, roles=roles, authorize=authorize)
    outcomes = actions(snapshot(store)[2], "inform")
    assert [e["reason_code"] for e in outcomes] == ["POLICY_DENIED", "INVALID_TARGET"]
    assert not messages(wires, "INFORM")


async def test_t12_t19_partial_confirmation_is_not_a_high_water_mark(store):
    def confirm(ctx, attempted, sequences):
        if not ctx["inbound"] and attempted == 2:
            return sequences[::2]
        return sequences

    async def respond(ctx, n, wire):
        if ctx["inbound"]:
            return [inform(ctx["inbound"], "first"), inform(ctx["inbound"], "middle"),
                    report("last")]
        return [ask(), WAIT] if n == 1 else [WAIT]

    _, wires = await run(store, respond, confirmation=confirm)
    batches = [[e["sequence"] for e in w["events"] if "message" in e]
               for w in wires if not w["inbound"]]
    assert len(batches[1]) == 3 and batches[2] == [batches[1][1]]
    assert len(actions(snapshot(store)[2], "inform")) == 2


async def test_t14_delivery_rechecks_reference_rights_after_enqueue(store):
    revoked = False

    def resolve(tx, case_id, actor, ref):
        return None if revoked else pin(tx, case_id, actor, ref)

    def revoke(tx, case_id, actor, args):
        nonlocal revoked
        revoked = True
        return "done"

    async def respond(ctx, n, wire):
        if ctx["inbound"]:
            [incoming] = ctx["events"]
            assert incoming["message"]["references"] == []
            assert incoming["message"]["references_withheld"]
            return [report("No access to cited source.")]
        return [ask(refs=["record@1"]), ("revoke", {}), WAIT] if n == 1 else [WAIT]

    roles = AgentRoleRegistry([role("origin", ("revoke",)), role("worker")])
    schema = {"type": "function", "function": {"name": "revoke", "parameters": {}}}
    _, wires = await run(store, respond, resolve=resolve, roles=roles,
                         tools={"revoke": (schema, revoke)})
    assert len(messages(wires, "REPORT")) == 1
