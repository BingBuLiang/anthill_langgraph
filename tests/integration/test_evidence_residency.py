"""Observation residency after selection, checked on the serialized SDK request."""

import json

import httpx
import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_evidence_lifecycle import select
from test_q1_context_retention import bodies, instruction_bytes
from test_runtime_evaluation import CASE, WAIT

from anthill.evidence.raw_outputs import RawOutputStore
from anthill.host.budget import BudgetResource as Budget
from anthill.host.history import delivery_receipt, material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from tests.archive_fixture import archive_case


async def test_same_batch_read_and_repeated_selection(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "same.db")
    wires = []
    raw = "nat outbound 2000\nacl number 2000\n"
    other = "ospf 1\n"

    def respond(ctx):
        n = len(wires)
        feedback = ctx["projection"]["feedback"]
        if n == 1:
            schema = next(t["function"] for t in wires[-1]["tools"]
                          if t["function"]["name"] == "record_evidence")
            assert "minItems" not in schema["parameters"]["properties"]["line_ranges"]
            return [read("ip addr")]
        if n == 2:
            return [select([1, 1]), read("ip route")]
        if n in (3, 4):
            assert [b["text"] for b in bodies(wires[-1])] == [raw, other]
            assert feedback[0]["result"]["evidence_refs"] == ["E1"]
            assert feedback[0]["result"]["status"] == ("RECORDED" if n == 3 else "UNCHANGED")
            if n == 3:
                assert feedback[1]["result"]["observation_id"] == "O2"
                return [select([1, 1])]
        return [WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": raw, "ip route": other}}, submitted=wires,
    )
    assert len(wires) >= 4 and len(reads) == 2
    with store.transaction(write=False) as tx:
        assert len(tx.spans(CASE)) == 1
        assert delivery_receipt(tx, CASE, tx.execution(CASE)[0], "E1")
        assert tx.budget(CASE)[1].used[Budget.MODEL_RAW_BYTES] == len(raw + other)


# Fixed budgets for the entire request excluding the variable instruction text.
@pytest.mark.parametrize(("padding", "budget", "paged", "retained"), [
    (4195, 33_700, False, False),
    (5600, 35_105, False, False),
    (5600, 33_700, True, True),
    (4195, 33_100, True, True),
    (4195, 32_403, True, False),
    (5600, 33_808, True, True),
    (5600, 32_403, True, False),
])
async def test_selection_allows_capacity_exit_and_restore(
    tmp_path, monkeypatch, padding, budget, paged, retained,
):
    limit = instruction_bytes() + budget
    store = SQLiteDomainStore(tmp_path / "fold.db")
    raw = "nat outbound 2000\nacl number 2000\n" + "z" * padding
    wires, sizes = [], []
    transport = httpx.MockTransport.handle_async_request

    async def capture(self, request):
        sizes.append(len(await request.aread()))
        return await transport(self, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", capture)

    def respond(ctx):
        n = len(wires)
        if n == 1:
            return [read("ip addr")]
        if n == 2:
            text = bodies(wires[-1])[0]["text"]
            if paged:
                assert text == raw[:len(raw) // 2]
            else:
                assert text == raw
            return [select([1, 1])]
        if n == 3:
            view = ctx["projection"]
            if retained:
                assert not view.get("evidence_bodies") and "E1" in view["material_refs"]
                [entry] = view["evidence_index"]
                assert entry["consumption"] == "RESIDENT" and entry["referenceable"]
                text = bodies(wires[-1])[0]["text"]
                assert text == raw[:len(raw) // 2]
                assert text[slice(*entry["byte_range"])] == "nat outbound 2000\n"
                return [WAIT]
            [span] = view["evidence_bodies"]
            assert span["material_ref"] == "E1" and span["text"] == "nat outbound 2000\n"
            assert "acl number" not in str(wires[-1])
            assert "E1" in ctx["projection"]["material_refs"]
            prior = next(json.loads(m["content"])["result"] for m in wires[-1]["messages"]
                         if m["role"] == "tool")
            assert prior["restore"]["observation"] == "O1"
            return [("read_observation", {"observation": "O1", "lines": [2, 2]})]
        if n == 4 and not retained:
            assert bodies(wires[-1])[0]["text"] == "acl number 2000\n"
        return [WAIT]

    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": raw}}, submitted=wires,
        provider_options={"max_input_bytes": limit},
    )
    assert len(wires) >= (3 if retained else 4) and len(reads) == 1 and max(sizes) <= limit


async def test_empty_ranges_never_read_archive_or_grant_receipts(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "empty.db")
    record, call, _, actor, _ = archive_case(store)
    case = record().case_id
    record("O2", device="OTHER")
    record("O3", epoch="old")
    with store.transaction(write=False) as tx:
        before = tx.budget(case)[1].used

    def unexpected(*args, **kwargs):
        pytest.fail("Empty selection accessed the archive")

    monkeypatch.setattr(RawOutputStore, "_read", staticmethod(unexpected))
    for oid, code in (("O2", "EVIDENCE_UNAVAILABLE"), ("O3", "EVIDENCE_VERSION_MISMATCH"),
                      ("O4", "EVIDENCE_UNAVAILABLE")):
        denied = await call("record_evidence", observation_id=oid, line_ranges=[])
        assert denied["reason_code"] == code
    empty = await call("record_evidence", observation_id="O1", line_ranges=[])
    assert empty["outcome"] == "EXECUTED"
    assert empty["result"] == {"status": "UNCHANGED", "observation_id": "O1", "evidence_refs": []}
    with store.transaction(write=False) as tx:
        assert not tx.spans(case) and not material_delivered(tx, case, actor)
        assert tx.budget(case)[1].used == {**before, Budget.EVIDENCE_ACCESS: 1}


async def test_restore_checks_authorization_and_scan_budget(tmp_path):
    store = SQLiteDomainStore(tmp_path / "limits.db")
    record, call, context, actor, _ = archive_case(store, quotas={Budget.ARCHIVE_SCAN_BYTES: 8})
    case = record(data=b"one\ntwo\n").case_id
    record("O2", data=b"private", device="OTHER")
    await call("record_evidence", observation_id="O1", line_ranges=[[1, 1]])
    denied = await call(observation="O2", lines=[1, 1], presented=context())
    assert denied["reason_code"] == "ARCHIVE_SOURCE_UNAVAILABLE"
    blocked = await call(observation="O1", lines=[2, 2])
    assert blocked["reason_code"] == "BUDGET_EXHAUSTED"
    assert "private" not in str(context())
    with store.transaction(write=False) as tx:
        assert tx.budget(case)[1].used[Budget.ARCHIVE_SCAN_BYTES] == 8
        assert material_delivered(tx, case, actor) == {"E1"}
