"""A repeated archive restore is not another physical read or a new principal."""

from dataclasses import replace

import pytest
from test_p2_material_visibility import MARKER, READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, GDA, diagnose
from test_runtime_p2a import ABSTAIN, finish

from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.enums import BudgetResource as Budget
from anthill.contracts.enums import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry

SIZE = len((MARKER + "\n").encode())
REFRESH = ("read_cli", READ[1] | {"refresh_reason": "Compare a fresh sample."})


def restore(store, bounds=None):
    with store.transaction(write=False) as tx:
        observation = tx.observations(CASE)[0]
    args = {"observation_ids": [observation.observation_id]}
    if bounds is not None:
        args["byte_range"] = list(bounds)
    return "restore_evidence", args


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
            return [restore(store, (0, 20))]
        if items[0]["name"] == "restore_evidence":
            with store.transaction(write=False) as tx:
                used = tx.budget(CASE, "execution")[1].used
                charges.append((used[Budget.MODEL_RAW_BYTES], used[Budget.ARCHIVE_SCAN_BYTES]))
            n = len(charges)
            result = items[0]["result"]
            if n in (2, 4):
                assert result["reused"] and charges[-1] == charges[-2]
            if n == 1:
                return [restore(store, (0, 20))]
            if n == 2:
                return [restore(store)]
            if n == 3:
                return [restore(store, (0, SIZE))]
            assert MARKER in result["text"] and n == 4
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await recorded(store, monkeypatch, replay, respond)
    assert result.status == CaseStatus.ABSTAINED and replay.reads == 1
    assert [v for v, _ in charges] == [20, 20, SIZE, SIZE]
    with store.transaction(write=False) as tx:
        used = tx.budget(CASE, "execution")[1].used
        assert used[Budget.EVIDENCE_ACCESS] == 4 and used[Budget.NETWORK_READ] == 1


@pytest.mark.parametrize(
    "order",
    [
        ("repeat", "fresh", "denied"),
        ("denied", "repeat", "fresh"),
        ("fresh", "repeat", "denied"),
        ("denied", "fresh", "repeat"),
    ],
)
async def test_observe_and_recovery_batch_keeps_tools_available(tmp_path, monkeypatch, order):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    replay = Replay()
    menus = []

    def respond(ctx):
        items = ctx["workbench"]["feedback"]
        assert {"restore_evidence", "read_cli", "propose_hypotheses"} <= menus[-1]
        n = len(menus)
        if n == 1:
            return [READ]
        if n == 2:
            return [restore(store)]
        if n == 3:
            proposals = {
                "repeat": restore(store),
                "fresh": REFRESH,
                "denied": ("read_cli", READ[1] | {"device": "OUTSIDE"}),
            }
            return [proposals[key] for key in order]
        if n == 4:
            by_kind = dict(zip(order, items, strict=True))
            assert by_kind["repeat"]["result"]["reused"]
            assert by_kind["fresh"]["outcome"] == "EXECUTED"
            assert by_kind["denied"]["outcome"] == "REJECTED"
            return [ABSTAIN]
        return [finish(items)]

    result, _ = await recorded(store, monkeypatch, replay, respond, menus=menus)
    assert result.status == CaseStatus.ABSTAINED and replay.reads == 2
    with store.transaction(write=False) as tx:
        assert len(tx.observations(CASE)) == 2
        assert not any(e["kind"] == "cognition_committed" for e in tx.diagnosis_events(CASE))


@pytest.mark.parametrize("opportunities", [0, 1, 2, 3, 5])
async def test_settlement_uses_role_envelope_not_case_balance(tmp_path, monkeypatch, opportunities):
    store = SQLiteDomainStore(tmp_path / "envelope.db")
    replay = Replay()
    base = AgentRoleRegistry.from_package()
    roles = AgentRoleRegistry(
        replace(base.get(key), initial_limits={"llm_calls": opportunities})
        if key == GDA
        else base.get(key)
        for key in base.ids()
    )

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
        roles=roles,
        quotas={Budget.LLM_CALL: 24, Budget.NETWORK_READ: 1},
    )
    assert replay.reads == int(opportunities > 0) and len(wires) == min(3, opportunities)
    assert result.status == (CaseStatus.ABSTAINED if opportunities >= 3 else CaseStatus.STOPPED)
    with store.transaction(write=False) as tx:
        assert tx.get(CASE).status == result.status
        ledger = tx.budget(CASE, "execution")[1]
        assert ledger.used.get(Budget.LLM_CALL, 0) == len(wires) and not ledger.reservations
        if opportunities < 3:
            assert any(
                e.get("reason_code") == "TURN_LIMIT_REACHED" for e in tx.diagnosis_events(CASE)
            )
