"""Offline loopback bridge and Case termination regression tests."""

import asyncio
import json
import sys
import threading
from concurrent.futures import wait
from http.client import HTTPConnection
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from test_harness_topology import CASE, GDA, HVA, MASTER, VRRP, Offline, read, run

from anthill.contracts.errors import PermissionDenied, ToolCallbackTimeout
from anthill.host.exceptions import BudgetExceeded
from anthill.infrastructure.agent_backends import harness


@pytest.mark.parametrize(("error", "status"), [
    (None, 504),  # The bridge stops waiting while the callback is still running.
    (TimeoutError, 504),  # The callback itself raises.
    (PermissionDenied, 403),
    (RuntimeError, 500),
])
async def test_callback_failure_survives_next_request(tmp_path, monkeypatch, error, status):
    codes = []
    started = threading.Event()
    release = asyncio.Event()
    callbacks = []

    async def invoke(*args):
        callbacks.append(asyncio.current_task())
        started.set()
        if error:
            raise error()
        try:
            await release.wait()
        finally:
            await asyncio.sleep(0)
        return {}

    def wait_for_callback(futures, timeout):
        assert timeout == 135
        if not error and codes == [200]:
            assert started.wait(5)
            return wait(futures, timeout=0)
        return wait(futures, timeout=timeout)

    class SDK:
        def __init__(self, **kwargs):
            self.url = urlsplit(kwargs["env"]["ANTHILL_CALLBACK"])

        def run(self, *args, **kwargs):
            def post(path, body):
                conn = HTTPConnection(self.url.netloc, timeout=5)
                conn.request("POST", self.url.path + path, json.dumps(body))
                response = conn.getresponse()
                codes.append(response.status)
                response.read()
                conn.close()

            request = dict(messages=["probe"], tools=[{"name": "probe"}], system="test",
                           max_tokens=10)
            post("/v1/messages", request)
            post("", dict(name="probe", args={}, call_id="tool_1_0"))
            post("/v1/messages", request)
            if error is None:
                raise RuntimeError("SDK retry failed")

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "deepseek_harness", SimpleNamespace(DeepSeekHarness=SDK))
    monkeypatch.setattr(harness, "wait", wait_for_callback)
    tools = SimpleNamespace(
        actor="A4", role="test", roles={"test": SimpleNamespace(instructions="test")},
        menu={"probe": {}}, handoff=False, yielded=False, reminder=None,
        invoke=AsyncMock(side_effect=invoke),
        callback_status=lambda calls, ordinal: dict(
            turn=None, action_recorded=False, delivery_confirmed=False,
        ),
    )
    model = harness.HarnessBackend.__new__(harness.HarnessBackend)
    model.root = model.launcher = tmp_path
    model.archive = tmp_path / "dsh.jsonl"
    model.sequence = 0
    model.provider = lambda *_: ("probe", {})
    try:
        with pytest.raises(error or ToolCallbackTimeout) as caught:
            await model.run_session(tools, "test", lambda *_: None)
        assert type(caught.value) is (error or ToolCallbackTimeout)
        assert codes == [200, status, status]
        assert model.sequence == tools.invoke.await_count == 1
        audits = [row for row in map(json.loads, model.archive.read_text().splitlines())
                  if row["kind"] == "tool_callback_timeout"]
        if error is None:
            assert callbacks[0].cancelled()
            assert audits == [dict(actor="A4", kind="tool_callback_timeout", data=dict(
                call_id="tool_1_0", name="probe", ordinal=0, turn=None,
                action_recorded=False, delivery_confirmed=False,
            ))]
        else:
            assert not audits
    finally:
        release.set()


@pytest.mark.parametrize(("error", "reason"), [
    (ToolCallbackTimeout, "TOOL_CALLBACK_TIMEOUT"),
    (TimeoutError, "HARNESS_TIMEOUT"),
    (BudgetExceeded, "BUDGET_EXHAUSTED"),
])
async def test_verifier_failure_preserves_commit(tmp_path, monkeypatch, error, reason):
    session = Offline.run_session

    async def fail_after_claim(self, tools, prompt, charge):
        try:
            return await session(self, tools, prompt, charge)
        except TimeoutError:
            assert tools.role == HVA
            assert tools.callback_status(tools._turn_calls, 0) == dict(
                turn=tools.turn, action_recorded=True, delivery_confirmed=False,
            )
            assert tools.callback_status(list(tools._turn_calls), 0)["turn"] is None
            raise error() from None

    monkeypatch.setattr(Offline, "run_session", fail_after_claim)
    actions = {
        GDA: [
            ("record_evidence", dict(path="EXAMPLE/display_vrrp_verbose.txt",
                                     line_ranges=[[1, 3]])),
            ("update_hypothesis", dict(hypotheses=[dict(mechanism="VRRP fault")])),
            ("request", dict(receiver=HVA, hypothesis="H1@1")),
        ],
        HVA: [
            ("read_evidence", dict(evidence_id="E1")),
            ("update_claim", dict(claims=[dict(statement="VRRP state", sources=["E1"])])),
        ],
    }
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, actions, mode="disabled")
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        stop, = [e for e in events if e["kind"] == "stopped"]
        assert stop["reason_code"] == reason and stop["open_requests"] == ["Q1"]
        assert sum(e.get("name") == "update_claim" for e in events) == 1
        assert not tx.relations(CASE)
        for row in tx.instances(CASE).values():
            assert row["status"] == "DONE" and not row["turn"]


@pytest.mark.parametrize("dispatched", [False, True])
async def test_cancelled_read_settles_once(tmp_path, monkeypatch, dispatched):
    from anthill.host.budget import BudgetResource
    from anthill.network.gateway import GatekeepingReadGateway

    session = Offline.run_session

    async def interrupted(self, tools, prompt, charge):
        with pytest.raises(asyncio.CancelledError):
            await session(self, tools, prompt, charge)
        raise ToolCallbackTimeout()

    monkeypatch.setattr(Offline, "run_session", interrupted)
    gateway_read = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(GatekeepingReadGateway, "read", gateway_read)
    monkeypatch.setattr(GatekeepingReadGateway, "was_dispatched", lambda *_: dispatched)
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, [read(VRRP)], live=True)
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        action, = [e for e in events if e.get("name") == "read_cli" and e["kind"] == "action"]
        assert action["feedback"]["status"] == "FAILED"
        assert sum(e["kind"] == "read_unconfirmed" for e in events) == int(dispatched)
        budget = tx.budget(CASE)[1]
        assert sum(r.get(BudgetResource.NETWORK_READ, 0)
                   for r in budget.reservations.values()) == int(dispatched)
        gateway_read.assert_awaited_once()
        assert not tx.observations(CASE)


async def test_case_timer_expiry(tmp_path, monkeypatch):
    from anthill.host import harness as host

    original = host.run_harness_case

    async def expire(store, case_id, roles, hooks, model, limits, finish):
        return await original(store, case_id, roles, hooks, model, dict(limits, deadline=0), finish)

    async def pending(*args):
        await asyncio.sleep(0)
        pytest.fail("Case timeout did not cancel the session")

    monkeypatch.setattr(host, "run_harness_case", expire)
    monkeypatch.setattr(Offline, "run_session", pending)
    store, _ = await run(tmp_path, {"EXAMPLE": {VRRP: MASTER}}, [], mode="disabled")
    with store.transaction(write=False) as tx:
        stop, = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "stopped"]
        assert stop["reason_code"] == "CASE_DEADLINE_REACHED"
