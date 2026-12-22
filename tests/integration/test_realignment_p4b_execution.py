"""A repeated archive restore is not another physical read or a new principal."""


import sqlite3

import pytest
from test_p2_material_visibility import MARKER, READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, diagnose
from test_runtime_p2a import ABSTAIN, finish

from anthill.host.budget import BudgetResource as Budget
from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


SIZE = len((MARKER + "\n").encode())
REFRESH = ("read_cli", READ[1] | {"refresh_reason": "Compare a fresh sample."})


def restore(store, bounds=None):
    with store.transaction(write=False) as tx:
        observation = tx.observations(CASE)[0]
    args = {"observation": observation.observation_id, "purpose": "Verify the marker."}
    if bounds is not None:
        args["byte_range"] = list(bounds)
    return "read_observation", args


async def recorded(store, monkeypatch, replay, respond, **kwargs):
    return await diagnose(
        store,
        monkeypatch,
        respond,
        environment=replay.environment(),
        host_policy=READ_POLICY,

        allow_model_raw_output=True,
        **kwargs,
    )


async def test_restore_same_and_enlarged_visible_ranges_have_no_backend_repeat(
    tmp_path, monkeypatch
):
    store = SQLiteDomainStore(tmp_path / "repeat.db")
    replay = Replay()
    charges = []

    def respond(ctx):
        items = ctx["projection"]["feedback"]
        if not items:
            return [READ]
        if items[0]["name"] == "read_cli":
            assert items[0]["result"]["raw_delivery"] == "ARCHIVE_DELIVERY_BUDGET"
            return [restore(store, (0, 10))]
        if items[0]["name"] == "read_observation":
            with store.transaction(write=False) as tx:
                used = tx.budget(CASE)[1].used
                charges.append((used[Budget.MODEL_RAW_BYTES], used[Budget.ARCHIVE_SCAN_BYTES]))
            n = len(charges)
            result = items[0]["result"]
            if n in (2, 4):
                assert result["status"] == "OK" and result["text"] == MARKER[:10 if n == 2 else 20]
                assert charges[-1] == charges[-2]
            if n == 1:
                return [restore(store, (0, 10))]
            if n in (2, 3):
                return [restore(store, (0, 20))]
            assert n == 4
            return [ABSTAIN]
        return [finish(items)]

    # The automatic full window cannot fit. Only the two selected prefixes can be disclosed.
    result, _ = await recorded(store, monkeypatch, replay, respond, quotas={Budget.NETWORK_READ: 1, Budget.MODEL_RAW_BYTES: 20})
    assert result.status == CaseStatus.ABSTAINED and replay.reads == 1
    assert charges == [(10, SIZE), (10, SIZE), (20, 2 * SIZE), (20, 2 * SIZE)]
    with store.transaction(write=False) as tx:
        assert not tx.spans(CASE)
        assert {(r["start_byte"], r["end_byte"]) for e in tx.diagnosis_events(CASE)
                if e.get("name") == "read_observation" and (r := e.get("result"))} == {(0, 10), (0, 20)}
        used = tx.budget(CASE)[1].used
        assert used[Budget.EVIDENCE_ACCESS] == 4 and used[Budget.NETWORK_READ] == 1


@pytest.mark.parametrize(
    "order",
    [
        ("repeat", "cached", "denied"),
        ("denied", "repeat", "cached"),
        ("cached", "repeat", "denied"),
        ("denied", "cached", "repeat"),
    ],
)
async def test_observe_and_recovery_batch_keeps_tools_available(tmp_path, monkeypatch, order):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    replay = Replay()
    menus, wires = [], []

    def respond(ctx):
        items = ctx["projection"]["feedback"]
        assert {"read_observation", "read_cli", "record_hypotheses"} <= menus[-1]
        n = len(menus)
        if n == 1:
            return [READ]
        if n == 2:
            return [restore(store)]
        if n == 3:
            assert items[0]["result"]["status"] == "OK"
            assert items[0]["result"]["text"] == MARKER + "\n"
            proposals = {
                "repeat": restore(store, (0, SIZE)),
                "cached": ("read_cli", READ[1] | {"purpose": "Review the same snapshot."}),
                "denied": ("read_cli", READ[1] | {"device": "OUTSIDE"}),
            }
            return [proposals[key] for key in order] + [REFRESH]
        if n == 4:
            by_kind = dict(zip((*order, "refresh"), items, strict=True))
            restored = by_kind["repeat"]["result"]
            assert restored["status"] == "OK" and restored["text"] == MARKER + "\n"
            assert by_kind["cached"]["outcome"] == "EXECUTED"
            cached = by_kind["cached"]["result"]
            assert cached["reused"] and "physical_reads" not in cached
            assert cached["observation_id"] == restored["observation_id"]
            assert "raw_delivery" not in cached and cached["text"] == restored["text"]
            with store.transaction(write=False) as tx:
                saved = tx.actions(CASE, items[0]["turn"])[order.index("cached")]["result"]
                assert saved["physical_reads"] == 0 and saved["raw_delivery"] == "ATTACHED"
                assert saved["material_ref"] == restored["material_ref"]
            assert str(wires[-1]).count(MARKER) == 2
            assert by_kind["refresh"]["outcome"] == "REJECTED"
            assert by_kind["denied"]["outcome"] == "REJECTED"
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await recorded(store, monkeypatch, replay, respond, menus=menus, submitted=wires)
    assert result.status == CaseStatus.ABSTAINED and replay.reads == 1
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 1
        assert not any(e["kind"] == "cognition_committed" for e in tx.diagnosis_events(CASE))


@pytest.mark.parametrize("opportunities", [0, 1, 2, 3, 5])
async def test_settlement_respects_explicit_case_balance(tmp_path, monkeypatch, opportunities):
    store = SQLiteDomainStore(tmp_path / "envelope.db")
    replay = Replay()
    def respond(ctx):
        items = ctx["projection"]["feedback"]
        if not items:
            return [READ]
        if items[0]["name"] == "read_cli":
            return [ABSTAIN]
        return [finish(items)]

    result, wires = await recorded(
        store,
        monkeypatch,
        replay,
        respond,
        quotas={Budget.LLM_CALL: opportunities, Budget.NETWORK_READ: 1},
    )
    assert replay.reads == int(opportunities > 0) and len(wires) == min(3, opportunities)
    assert result.status == (CaseStatus.ABSTAINED if opportunities >= 3 else CaseStatus.STOPPED)
    with store.transaction(write=False) as tx:
        assert tx.get(CASE).status == result.status
        ledger = tx.budget(CASE)[1]
        assert ledger.used.get(Budget.LLM_CALL, 0) == len(wires) and not ledger.reservations
        if opportunities < 3:
            assert any(
                e.get("reason_code") == "BUDGET_EXHAUSTED" for e in tx.diagnosis_events(CASE)
            )


@pytest.mark.parametrize("failure", ["invalidated", "collision"])
async def test_restore_denial_does_not_publish_or_charge_raw_bytes(tmp_path, monkeypatch, failure):
    from json import dumps

    from anthill.evidence.pool import EvidenceSpan
    from anthill.host.history import material_delivered

    store = SQLiteDomainStore(tmp_path / "denied.db")
    replay = Replay()
    calls = []

    def respond(ctx):
        if len(calls) == 1:
            return [READ]
        if len(calls) == 2:
            assert ctx["projection"]["feedback"][0]["result"]["raw_delivery"] == "ARCHIVE_DELIVERY_BUDGET"
            with store.transaction() as tx:
                assert not tx.spans(CASE)
                [row] = tx.observations(CASE)
                raw = row.raw_output_refs[0]
                if failure == "invalidated":
                    tx.record(CASE, kind="runtime_epochs",config_epoch="withdrawn",state_epoch="changed")
                else:
                    data = tx.raw_outputs(CASE).read_range(raw.digest, raw.captured_bytes, 0, 20).data
                    tx.retain_span(CASE, EvidenceSpan.from_capture("E2", row, raw, 0, data))
            if failure != "invalidated":
                # Simulate corruption after insertion. The writer rejects forged digests.
                with sqlite3.connect(store.path) as db:
                    db.execute("UPDATE evidence_spans SET payload=json_set(payload,'$.slice_digest',?) "
                               "WHERE case_id=? AND span_id='E2'", ("f" * 64, CASE))
            if failure == "collision":
                return [("inspect_evidence", {"ref": "E2"})]
            return [restore(store, (0, 20))]
        [feedback] = ctx["projection"]["feedback"]
        if len(calls) == 3:
            if failure == "invalidated":
                assert feedback["outcome"] == "REJECTED" and feedback["reason_code"] == "ARCHIVE_SOURCE_STALE"
            else:
                assert feedback["reason_code"] == "EVIDENCE_ARCHIVE_INTEGRITY"
            return [ABSTAIN]
        return [finish([feedback])]

    result, wires = await recorded(store, monkeypatch, replay, respond, submitted=calls,
                                   quotas={Budget.NETWORK_READ: 1, Budget.MODEL_RAW_BYTES: 20})
    assert result.status == CaseStatus.ABSTAINED
    assert MARKER[:20] not in dumps(calls) and "SPAN_RETENTION_LIMIT" not in dumps(calls)
    with store.transaction(write=False) as tx:
        assert [s.span_id for s in tx.spans(CASE)] == (["E2"] if failure == "collision" else [])
        assert not any(pin.startswith("E") for pin in material_delivered(tx, CASE, wires[0]["instance_handle"]))
        ledger = tx.budget(CASE)[1]
        assert ledger.used.get(Budget.MODEL_RAW_BYTES, 0) == 0 and not ledger.reservations
        assert ledger.used.get(Budget.ARCHIVE_SCAN_BYTES, 0) == 0
