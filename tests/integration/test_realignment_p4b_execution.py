"""A repeated archive restore is not another physical read or a new principal."""


import pytest
from test_p2_material_visibility import MARKER, READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, diagnose
from test_runtime_p2a import ABSTAIN, finish

from anthill.host.resources import BudgetResource as Budget
from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry

SIZE = len((MARKER + "\n").encode())
REFRESH = ("read_cli", READ[1] | {"refresh_reason": "Compare a fresh sample."})


def restore(store, bounds=None):
    with store.transaction(write=False) as tx:
        observation = tx.observations(CASE)[0]
    args = {"observation": observation.observation_id}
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
        capabilities=CapabilityRegistry(()),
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
        items = ctx["workbench"]["feedback"]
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
                assert result["status"] == "ALREADY_VISIBLE" and "text" not in result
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
        assert {(s.start_byte, s.end_byte) for s in tx.spans(CASE)} == {(0, 10), (0, 20)}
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
    menus = []

    def respond(ctx):
        items = ctx["workbench"]["feedback"]
        assert {"read_observation", "read_cli", "record_hypotheses"} <= menus[-1]
        n = len(menus)
        if n == 1:
            return [READ]
        if n == 2:
            return [restore(store)]
        if n == 3:
            assert items[0]["result"]["status"] == "ALL_OBSERVATION_TEXT_DELIVERED"
            assert "text" not in items[0]["result"]
            proposals = {
                "repeat": restore(store, (0, SIZE)),
                "cached": ("read_cli", READ[1] | {"purpose": "Review the same snapshot."}),
                "denied": ("read_cli", READ[1] | {"device": "OUTSIDE"}),
            }
            return [proposals[key] for key in order] + [REFRESH]
        if n == 4:
            by_kind = dict(zip((*order, "refresh"), items, strict=True))
            assert by_kind["repeat"]["result"]["status"] == "ALREADY_VISIBLE"
            assert "text" not in by_kind["repeat"]["result"]
            assert by_kind["cached"]["outcome"] == "EXECUTED"
            cached = by_kind["cached"]["result"]
            assert cached["reused"] and cached["physical_reads"] == 0
            assert cached["raw_delivery"] == "ALREADY_VISIBLE"
            assert by_kind["refresh"]["outcome"] == "REJECTED"
            assert by_kind["denied"]["outcome"] == "REJECTED"
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await recorded(store, monkeypatch, replay, respond, menus=menus)
    assert result.status == CaseStatus.ABSTAINED and replay.reads == 1
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 1
        assert not any(e["kind"] == "cognition_committed" for e in tx.diagnosis_events(CASE))


@pytest.mark.parametrize("opportunities", [0, 1, 2, 3, 5])
async def test_settlement_respects_explicit_case_balance(tmp_path, monkeypatch, opportunities):
    store = SQLiteDomainStore(tmp_path / "envelope.db")
    replay = Replay()
    def respond(ctx):
        items = ctx["workbench"]["feedback"]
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
    from datetime import datetime, UTC
    from hashlib import sha256
    from json import dumps

    from anthill.evidence.excerpts import EvidenceSpan
    from anthill.evidence.ledger import EvidenceInvalidation
    from anthill.host.decision_sources import material_delivered

    store = SQLiteDomainStore(tmp_path / "denied.db")
    replay = Replay()
    calls = []

    def respond(ctx):
        if len(calls) == 1:
            return [READ]
        if len(calls) == 2:
            assert ctx["workbench"]["feedback"][0]["result"]["raw_delivery"] == "ARCHIVE_DELIVERY_BUDGET"
            with store.transaction() as tx:
                assert not tx.spans(CASE)
                [row] = tx.observations(CASE)
                oid = row.observation_id
                raw = row.raw_output_refs[0]
                if failure == "invalidated":
                    tx.append_invalidation(CASE, EvidenceInvalidation(
                        evidence_id=f"ev:{oid}:raw-cli", reason="Withdrawn", recorded_at=datetime.now(UTC),
                    ))
                else:
                    key = dumps([CASE, oid, "stdout", raw.digest, 0, 20]).encode()
                    tx.retain_span(CASE, EvidenceSpan(
                        span_id="span:" + sha256(key).hexdigest(), observation_id=oid,
                        stream="stdout", start_byte=0, end_byte=20, blob_digest=raw.digest,
                        slice_digest="f" * 64, retained_by="prior", receipt_id="prior",
                    ))
            return [restore(store, (0, 20))]
        [feedback] = ctx["workbench"]["feedback"]
        if len(calls) == 3:
            if failure == "invalidated":
                assert feedback["outcome"] == "REJECTED" and feedback["reason_code"] == "ARCHIVE_SOURCE_STALE"
            else:
                assert feedback["result"] == {"status": "FAILED", "reason_code": "SPAN_CONTENT_CONFLICT"}
            return [ABSTAIN]
        return [finish([feedback])]

    result, wires = await recorded(store, monkeypatch, replay, respond, submitted=calls,
                                   quotas={Budget.NETWORK_READ: 1, Budget.MODEL_RAW_BYTES: 20})
    assert result.status == CaseStatus.ABSTAINED
    assert MARKER[:20] not in dumps(calls) and "SPAN_RETENTION_LIMIT" not in dumps(calls)
    with store.transaction(write=False) as tx:
        assert [s.receipt_id for s in tx.spans(CASE)] == (["prior"] if failure == "collision" else [])
        assert not any(pin.startswith("span:") for pin in material_delivered(tx, CASE, wires[0]["instance_handle"]))
        ledger = tx.budget(CASE)[1]
        assert ledger.used.get(Budget.MODEL_RAW_BYTES, 0) == 0 and not ledger.reservations
        assert ledger.used.get(Budget.ARCHIVE_SCAN_BYTES, 0) == (SIZE if failure == "collision" else 0)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("lost_reply", [True, False])
async def test_recovery_cost_wire_usage_and_receipt_are_independent(tmp_path, monkeypatch, enabled, lost_reply):
    from anthill.host.decision_sources import material_delivered

    store = SQLiteDomainStore(tmp_path / "confirm.db")
    replay = Replay()
    bodies = []
    pins = []
    initial_pin = None

    from test_runtime_evaluation import feedback_from_wire

    def respond(ctx):
        nonlocal initial_pin
        feed = feedback_from_wire(ctx, bodies[-1])
        if len(bodies) == 1:
            return [READ]
        if len(bodies) == 2:
            first = feed[0]["result"]
            assert first["raw_delivery"] == "ATTACHED"
            initial_pin = first["material_ref"]
            return [restore(store, (0, 20)), restore(store, (12, SIZE)), restore(store, (0, 20))]
        if len(bodies) == 3:
            feedback = feed
            assert [item["result"]["text"] for item in feedback] == [
                MARKER[:20], (MARKER + "\n")[12:], MARKER[:20],
            ]
            pins.extend(item["result"]["material_ref"] for item in feedback)
            assert pins[0] == pins[2] != pins[1]
            with store.transaction(write=False) as tx:
                assert tx.budget(CASE)[1].used[Budget.MODEL_RAW_BYTES] == SIZE
                assert not material_delivered(tx, CASE, ctx["instance_handle"]).intersection(pins)
            return [ABSTAIN]
        return [finish(feed)]

    def reply(ctx, payload):
        if lost_reply and len(bodies) == 3:
            payload["choices"] = []

    result, wires = await recorded(store, monkeypatch, replay, respond, submitted=bodies,
                                    workbench_enabled=enabled, wire_reply=reply)
    actor = wires[0]["instance_handle"]
    assert replay.reads == 1 and len(pins) == 3
    assert result.status == (CaseStatus.STOPPED if lost_reply else CaseStatus.ABSTAINED)
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        confirmed = {pin for pin in material_delivered(tx, CASE, actor) if pin.startswith("span:")}
        assert confirmed == ({initial_pin} if lost_reply else {initial_pin, *pins})
        events = tx.diagnosis_events(CASE)
        requests = [e["payload"] for e in events if e["kind"] == "provider_request" and e["payload"]["actor"] == actor]
        responses = [e["payload"] for e in events if e["kind"] == "provider_response" and e["payload"]["actor"] == actor]
        assert len(requests) == len(bodies) == len(responses) + int(lost_reply)
        assert [item["message_content_bytes"] for item in requests] == [
            sum(len((m.get("content") or "").encode()) for m in body["messages"]) for body in bodies
        ]
        assert all(item["prompt_tokens"] == 20 for item in responses)
        assert tx.budget(CASE)[1].used[Budget.MODEL_RAW_BYTES] == SIZE
        assert {(s.start_byte, s.end_byte) for s in tx.spans(CASE)} == {(0, SIZE), (0, 20), (12, SIZE)}
