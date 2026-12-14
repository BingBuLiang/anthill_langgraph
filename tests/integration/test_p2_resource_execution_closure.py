"""First receipt, read reuse and finite-resource checks at the real execution boundary."""

import json
from collections import Counter

import pytest
from test_p2_material_visibility import MARKER, READ, Replay
from test_realignment_p4b_execution import SIZE, recorded, restore
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, feedback_from_wire
from test_runtime_p2a import ABSTAIN, PROPOSE, finish

from anthill.host.resources import BudgetResource as Budget
from anthill.case.records import CaseStatus
from anthill.ctbench.client import HTTPReply
from anthill.ctbench.session import CTBenchEnvironment
from anthill.host.history import delivered_messages
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("transition", ["request", "handoff"])
@pytest.mark.parametrize("workbench", [True, False])
async def test_overlap_and_independent_principals_charge_once_each(
    tmp_path, monkeypatch, transition, workbench
):
    store = SQLiteDomainStore(tmp_path / "receipts.db")
    replay = Replay()
    first = GDA if transition == "request" else "diagnosis.scoping"
    second = HVA if transition == "request" else GDA
    counts = Counter()
    actors = {}
    pins = []
    submitted = []

    def respond(ctx):
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        actor = actors[role] = ctx["instance_handle"]
        items = feedback_from_wire(ctx, submitted[-1])
        if n == 2:
            raw = items[0]["result"]
            assert sum((m.get("content") or "").count(MARKER) for m in submitted[-1]["messages"]) == 1
            if workbench:
                assert raw["text_in_workbench"] and "text" not in raw
                [window] = ctx["workbench"]["evidence_working_set"]
                assert window["evidence_ref"] == raw["material_ref"]
                assert window["text"] == MARKER + "\n"
            else:
                assert raw["text"] == MARKER + "\n"
        if role == first:
            if n == 1:
                return [READ]
            if n == 2:
                assert raw["raw_delivery"] == "ATTACHED"
                pins.append(raw["material_ref"])
                return [restore(store, (0, SIZE))]
            if n == 3:
                repeated = items[0]["result"]
                assert repeated["status"] == "ALREADY_VISIBLE" and "text" not in repeated
                assert repeated["material_ref"] == pins[0]
                action = (
                    transition,
                    {"receiver": second, "content": "Check the same material.", "references": pins},
                )
                return [action, WAIT]
            if n == 4:
                assert ctx["events"][0]["message"]["primitive"] == "REPORT"
                return [ABSTAIN]
            return [finish(items)]
        if n == 1:
            assert MARKER not in str(submitted[-1])
            with store.transaction(write=False) as tx:
                assert pins[0] not in material_delivered(tx, CASE, actor)
            return [restore(store)]
        if n == 2:
            assert raw["material_ref"] == pins[0]
            return [restore(store, (0, SIZE))]
        if n == 3:
            assert items[0]["result"]["status"] == "ALREADY_VISIBLE"
            assert "text" not in items[0]["result"]
            if transition == "request":
                return [("report", {"request_id": ctx["inbound"][0], "content": "The record was independently restored."}), WAIT]
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await recorded(
        store, monkeypatch, replay, respond, root=first, workbench_enabled=workbench, submitted=submitted,
    )
    assert result.status == CaseStatus.ABSTAINED and replay.reads == 1
    with store.transaction(write=False) as tx:
        assert all(pins[0] in material_delivered(tx, CASE, actor) for actor in actors.values())
        ledger = tx.budget(CASE)[1]
        assert ledger.used[Budget.MODEL_RAW_BYTES] == 2 * SIZE
        assert ledger.used[Budget.ARCHIVE_SCAN_BYTES] == 2 * SIZE
        assert {e["actor"] for e in tx.diagnosis_events(CASE)
                if e["kind"] == "material_delivered" and pins[0] in e.get("raw_spans", ())} == set(actors.values())
        assert ledger.used[Budget.NETWORK_READ] == 1 and not ledger.reservations


@pytest.mark.parametrize("raw_quota", [0, SIZE, 2 * SIZE])
async def test_finite_raw_authority_preserves_review_without_forging_support(
    tmp_path,
    monkeypatch,
    raw_quota,
):
    store = SQLiteDomainStore(tmp_path / "review.db")
    replay = Replay()
    counts = Counter()
    target = reference = None

    def respond(ctx):
        nonlocal target, reference
        role = ctx["capability"]
        counts[role] += 1
        n = counts[role]
        items = ctx["workbench"]["feedback"]
        if role == GDA:
            if n == 1:
                return [READ, PROPOSE]
            if n == 2:
                [target] = items[1]["result"]["hypotheses"]
                return [restore(store)]
            if n == 3:
                if raw_quota:
                    assert items[0]["outcome"] == "EXECUTED", items
                else:
                    assert items[0]["reason_code"] == "BUDGET_EXHAUSTED", items
                return [
                    (
                        "request",
                        {
                            "receiver": HVA,
                            "content": "Independently check this state.",
                            "targets": [target],
                        },
                    ),
                    WAIT,
                ]
            if n == 4:
                if raw_quota == 2 * SIZE:
                    reference = ctx["events"][0]["message"]["message_id"]
                else:
                    assert "message" not in ctx["events"][0]
                return [ABSTAIN]
            return [finish(items)]
        if n == 1:
            return [restore(store)]
        if raw_quota < 2 * SIZE:
            assert items[0]["reason_code"] == "BUDGET_EXHAUSTED" and MARKER not in str(ctx)
            return [WAIT]
        if n == 2:
            return [
                (
                    "report",
                    {
                        "request_id": ctx["inbound"][0],
                        "reviews": [{
                            "target_ref": target,
                            "verdict": "SUPPORTED",
                            "coverage": "PARTIAL",
                            "references": [items[0]["result"]["material_ref"]],
                            "reason": "The sample confirms the local record count only.",
                        }],
                    },
                ),
                WAIT,
            ]

    result, _ = await recorded(
        store,
        monkeypatch,
        replay,
        respond,
        quotas={
            Budget.NETWORK_READ: 1,
            Budget.MODEL_RAW_BYTES: raw_quota,
        },
    )
    assert result.status == CaseStatus.ABSTAINED and replay.reads == 1
    with store.transaction(write=False) as tx:
        owner = tx.execution(CASE)[0]
        if raw_quota == 2 * SIZE:
            assert (reference in dict(delivered_messages(tx, CASE, owner)))
        else:
            assert not any(e.get("name") == "report" for e in tx.diagnosis_events(CASE))
        ledger = tx.budget(CASE)[1]
        assert ledger.used.get(Budget.MODEL_RAW_BYTES, 0) == raw_quota


@pytest.mark.parametrize("illegal", [True, False])
async def test_learn_and_two_independent_observes_in_one_batch(tmp_path, monkeypatch, illegal):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    second_command = "display interface description"
    class TwoCaptures(Replay):
        def environment(self):
            return CTBenchEnvironment(self, 98, {"EXAMPLE": (READ[1]["command"], second_command)})

        async def request(self, path, payload=None):
            if payload and payload.get("command") == second_command:
                assert payload["device_name"] == "EXAMPLE"
                self.reads += 1
                return HTTPReply(200, json.dumps({
                    "status": "success", "device_name": "EXAMPLE", "command_executed": second_command,
                    "result": "A second, separate static capture.\n",
                }).encode())
            return await super().request(path, payload)

    replay = TwoCaptures()
    second = ("read_cli", READ[1] | ({"device": "UNAUTHORIZED"} if illegal else {"command": second_command}))
    submitted = []
    calls = 0

    def respond(ctx):
        nonlocal calls
        calls += 1
        items = feedback_from_wire(ctx, submitted[-1])
        if calls == 1:
            return [("load_skill", {"skill_id": "diagnostic.ospf"}), READ, second]
        if calls == 2:
            assert [row["ordinal"] for row in items] == [0, 1, 2]
            assert items[0]["result"]["status"] == "LOADED"
            assert items[2]["outcome"] == ("REJECTED" if illegal else "EXECUTED")
            assert items[1]["outcome"] == "EXECUTED"
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await recorded(store, monkeypatch, replay, respond, submitted=submitted)
    assert result.status == CaseStatus.ABSTAINED
    with store.transaction(write=False) as tx:
        assert replay.reads == len(tx.observations(CASE)) == (1 if illegal else 2)
