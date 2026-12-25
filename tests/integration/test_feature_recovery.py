"""Confirmed-window faults on the offline SQLite/Host path."""

import asyncio
from multiprocessing import get_context
from unittest.mock import patch

import pytest
from test_device_features import CASE, GDA, create
from test_diagnostic_ledger import item

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.ledger import LedgerEntry
from anthill.evidence.observations import ContextEpochs
from anthill.host import history, loop
from anthill.host.executor import runtime_hooks
from anthill.host.features import retry_features
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.topology import feature_enrichment
from tests.archive_fixture import archive_case

CONFIG = b"ospf 1\n! no hit\nrouter bgp 123\nnat outbound 1\n"


async def fixture(store, *, node=True):
    record, call, _, actor, hooks = archive_case(store, CASE)
    row = record(data=CONFIG, committed=False)
    row.payload["command_family"] = "running_config_daemon"
    with store.transaction() as tx:
        tx.append_observation(row)
        if node:
            create(tx, actor)
            tx.ensure_ledger_devices(CASE, "T0", ["CE"])
    actions: list[dict] = []
    for lines in ([1, 1], [2, 2], [3, 4]):
        action = await call(lines=lines)
        assert isinstance(action, dict) and action["outcome"] == "EXECUTED"
        actions.append(action)
    # Only the BGP prefix of the last tool result was delivered.
    last = actions[-1]["result"].copy()
    end = CONFIG.index(b"nat")
    last.update(text="router bgp 123\n", end_byte=end,
                material_ref=f"window:O1:{last['start_byte']}:{end}")
    actions[-1] = dict(actions[-1], result=last)
    return actor, hooks["authorize"], actions


def deliver(tx, actor, actions, turn="batch"):
    origins = [(a["turn"], a["ordinal"], a["result"]["material_ref"]) for a in actions]
    pins = [o[2] for o in origins]
    view = {"events": [], "projection": {
        "material_refs": pins, "feedback": actions, "source_revision": {"origins": origins},
    }}
    assert history.confirm_delivery(tx, CASE, actor, turn, view, (), pins)
    return origins


def fail(*args, **kwargs):
    raise RuntimeError("injected failure")


def restart(path):
    """Run actual recovery in a fresh interpreter, stopping before the next model call."""
    store = SQLiteDomainStore(path)
    roles = AgentRoleRegistry.from_package()
    hooks = runtime_hooks(roles=roles, store=store, read_gateway=None, allow_model_raw_output=True,
                          epochs=ContextEpochs(config_epoch="cfg", state_epoch="state"))
    detect = feature_enrichment.detect_features
    with patch.object(loop, "_turn", side_effect=RuntimeError("before invoke")), \
            patch.object(feature_enrichment, "detect_features", wraps=detect) as scan:
        with pytest.raises(RuntimeError, match="before invoke"):
            asyncio.run(loop.run_case(store, CASE, root=GDA, roles=roles, limits={}, quotas={},
                                      invoke=fail, recover=True, **hooks))
        scan.assert_called_once_with("router bgp 123\n")


async def test_mixed_batch_restarts_only_failed_prefix(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "mixed.db")
    actor, _, actions = await fixture(store)
    detect = feature_enrichment.detect_features

    def partial(text):
        return fail() if "bgp" in text else detect(text)

    monkeypatch.setattr(feature_enrichment, "detect_features", partial)
    with store.transaction() as tx:
        origins = deliver(tx, actor, actions)
        assert tx.feature_backlog(CASE) == ({actor: {origins[2]}}, set())
        receipts = list(tx.actor_events(CASE, actor, kinds=("material_delivered",)))
        assert len(receipts) == 1 and "feature_transition" in receipts[0][1]
        budget = tx.budget(CASE)[1].used
        assert [r["feature"] for r in tx.ledger_entries(CASE, "T0")] == [None, "OSPF"]
    child = get_context("spawn").Process(target=restart, args=(store.path,))
    child.start()
    child.join(30)
    assert child.exitcode == 0
    with store.transaction(write=False) as tx:
        assert tx.feature_backlog(CASE) == ({}, set())
        assert list(tx.actor_events(CASE, actor, kinds=("material_delivered",))) == receipts
        assert tx.budget(CASE)[1].used == budget
        assert [r["feature"] for r in tx.ledger_entries(CASE, "T0")] == [None, "BGP", "OSPF"]
        assert [e["added_features"] for _, e in tx.pending(CASE, actor)] == [["OSPF"], ["BGP"]]


async def test_failure_receipt_atomicity_and_partial_clear(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "outer.db")
    actor, authorize, actions = await fixture(store, node=False)
    original = DomainTransaction.record

    def interrupt(tx, case, **event):
        if event["kind"] == "material_delivered":
            assert tx.feature_backlog(case)[0][actor]
            fail()
        return original(tx, case, **event)

    with monkeypatch.context() as fault:
        fault.setattr(history, "confirmed_features", fail)
        with patch.object(DomainTransaction, "record", interrupt), pytest.raises(RuntimeError):
            with store.transaction() as tx:
                deliver(tx, actor, actions)
        with store.transaction() as tx:
            assert tx.feature_backlog(CASE) == ({}, set())
            assert not list(tx.actor_events(CASE, actor, kinds=("material_delivered",)))
            first, empty = deliver(tx, actor, actions[:2])
        with store.transaction() as tx:
            last, = deliver(tx, actor, actions[2:], "later")
            assert tx.feature_backlog(CASE)[0] == {actor: {first, empty, last}}

    store = SQLiteDomainStore(store.path)
    with store.transaction() as tx:
        retry_features(tx, CASE, lambda *args: False)
        assert tx.feature_backlog(CASE)[0] == {actor: {first, empty, last}}
        detect = feature_enrichment.detect_features
        with patch.object(feature_enrichment, "detect_features",
                          side_effect=lambda text: fail() if "bgp" in text else detect(text)):
            retry_features(tx, CASE, authorize)
        assert tx.feature_backlog(CASE) == ({actor: {last}}, {"CE"})
    with store.transaction() as tx:
        retry_features(tx, CASE, authorize)
        assert tx.feature_backlog(CASE) == ({}, {"CE"})
        assert tx.pending_features(CASE, "CE") == {
            "BGP": ["O1", "T0"], "OSPF": ["O1", "T0"],
        }
        create(tx, actor)
        assert tx.feature_backlog(CASE) == ({}, set())
        assert not tx.ledger_entries(CASE, "T0")


@pytest.mark.parametrize("node_first", [True, False])
async def test_ledger_fault_rolls_back_only_enrichment(tmp_path, node_first):
    store = SQLiteDomainStore(tmp_path / "ledger.db")
    actor, authorize, actions = await fixture(store, node=node_first)
    closed = item("CE", "BGP", "INVESTIGATED", note="Existing finding", refs=["E1"])
    original = DomainTransaction.ensure_ledger_features

    def interrupt(tx, case, task, features):
        original(tx, case, task, features)
        assert tx.ledger_entries(case, task)[-1]["feature"] == "OSPF"
        fail()

    with store.transaction() as tx:
        tx.ensure_ledger_devices(CASE, "T0", ["CE"])
        tx.upsert_ledger(CASE, "T0", [LedgerEntry.model_validate(closed)])
        with patch.object(DomainTransaction, "ensure_ledger_features", interrupt):
            deliver(tx, actor, actions)
            if not node_first:
                assert create(tx, actor)["status"] == "UPDATED"
        assert not tx.topology(CASE).nodes["CE"].properties
        assert tx.ledger_entries(CASE, "T0") == [item("CE", refs=[], note=""), closed]
        assert not tx.pending(CASE, actor)
        assert tx.feature_backlog(CASE) == ({}, {"CE"})
        assert set(tx.pending_features(CASE, "CE")) == {"BGP", "OSPF"}
        used = tx.budget(CASE)[1].used
    with SQLiteDomainStore(store.path).transaction() as tx:
        with patch.object(feature_enrichment, "detect_features") as scan:
            retry_features(tx, CASE, authorize)
            retry_features(tx, CASE, authorize)
            scan.assert_not_called()
        assert tx.feature_backlog(CASE) == ({}, set())
        assert tx.budget(CASE)[1].used == used
        assert len(list(tx.actor_events(CASE, actor, kinds=("material_delivered",)))) == 1
        assert [e["added_features"] for _, e in tx.pending(CASE, actor)] == [["BGP", "OSPF"]]
        assert tx.ledger_entries(CASE, "T0") == [
            item("CE", refs=[], note=""), closed, item("CE", "OSPF", refs=[], note=""),
        ]


async def test_missing_archive_keeps_gap_and_prevents_unverified_detection(tmp_path):
    store = SQLiteDomainStore(tmp_path / "archive.db")
    actor, authorize, actions = await fixture(store)
    with store.transaction() as tx, patch.object(history, "confirmed_features", fail):
        origin, = deliver(tx, actor, actions[2:])
    archive = store.path.with_name(store.path.name + ".raw_outputs")
    offline = archive.rename(tmp_path / "offline")
    with store.transaction() as tx, patch.object(feature_enrichment, "detect_features") as scan:
        retry_features(tx, CASE, authorize)
        scan.assert_not_called()
        assert tx.feature_backlog(CASE) == ({actor: {origin}}, set())
    offline.rename(archive)
    with store.transaction() as tx:
        retry_features(tx, CASE, authorize)
        assert tx.feature_backlog(CASE) == ({}, set())
        assert [r["feature"] for r in tx.ledger_entries(CASE, "T0")] == [None, "BGP"]


async def test_staged_duplicate_is_scoped_independently_of_node_creator(tmp_path):
    store = SQLiteDomainStore(tmp_path / "tasks.db")
    root, _, actions = await fixture(store, node=False)
    with store.transaction() as tx:
        actors = {}
        for task in ("T1", "T2", "T3"):
            tx.add_task(CASE, task, ())
            actors[task] = tx.add_instance(CASE, GDA, task_id=task, fingerprint="fixture")
            tx.ensure_ledger_devices(CASE, task, ["CE"])
        tx.change_status(CASE, actors["T2"], "RUNNING", "SUSPENDED")
        tx.change_status(CASE, actors["T3"], "RUNNING", "DONE")
        for task in ("T1", "T2"):
            action = dict(actions[0], actor=actors[task], turn=f"read-{task}")
            tx.record(CASE, **action)
            deliver(tx, actors[task], [action], f"delivery-{task}")
        assert create(tx, root)["status"] == "UPDATED"
        assert not tx.ledger_entries(CASE, "T0") and not tx.pending(CASE, root)
        assert len(tx.topology(CASE).nodes["CE"].properties["observed_features"]) == 1
        device = item("CE", refs=[], note="")
        for task in ("T1", "T2"):
            assert tx.ledger_entries(CASE, task) == [device, item("CE", "OSPF", refs=[], note="")]
        assert tx.ledger_entries(CASE, "T3") == [device] and not tx.pending(CASE, actors["T3"])
        assert [e["added_features"] for _, e in tx.pending(CASE, actors["T1"])] == [["OSPF"]]
        assert not tx.pending(CASE, actors["T2"])


async def test_explicit_batch_rolls_back_if_supplement_fails(tmp_path):
    store = SQLiteDomainStore(tmp_path / "explicit.db")
    record, call, _, actor, _ = archive_case(store, CASE)
    row = record(data=CONFIG, committed=False)
    row.payload["command_family"] = "running_config_daemon"
    with store.transaction() as tx:
        tx.append_observation(row)
        create(tx, actor)
    action = await call(lines=[1, 1])
    with store.transaction() as tx:
        deliver(tx, actor, [action])
        assert not tx.ledger_entries(CASE, "T0")
    original = DomainTransaction.ensure_ledger_features

    def interrupt(tx, case, task, features):
        original(tx, case, task, features)
        assert len(tx.ledger_entries(case, task)) == 3
        fail()

    proposal = [item("CE", "Routing", "INVESTIGATING", note="Check return path.")]
    with patch.object(DomainTransaction, "ensure_ledger_features", autospec=True,
                      side_effect=interrupt) as supplement:
        result = await call("update_ledger", updates=proposal)
        assert result and result["outcome"] == "FAILED"
        supplement.assert_called_once()
    with store.transaction(write=False) as tx:
        assert not tx.ledger_entries(CASE, "T0")


async def test_restart_synchronizes_without_node_then_merges_once(tmp_path):
    store = SQLiteDomainStore(tmp_path / "staged.db")
    actor, authorize, actions = await fixture(store, node=False)
    closed = item("CE", "OSPF", "INVESTIGATED", note="Existing finding", refs=["E1"])
    with store.transaction() as tx:
        tx.ensure_ledger_devices(CASE, "T0", ["CE"])
        tx.upsert_ledger(CASE, "T0", [LedgerEntry.model_validate(closed)])
        with patch.object(DomainTransaction, "ensure_ledger_features", side_effect=fail):
            deliver(tx, actor, actions)
        assert tx.feature_backlog(CASE) == ({}, {"CE"})
        assert tx.ledger_entries(CASE, "T0")[1:] == [closed]
        budget = tx.budget(CASE)[1].used

    with SQLiteDomainStore(store.path).transaction() as tx:
        retry_features(tx, CASE, lambda *args: False)
        assert tx.ledger_entries(CASE, "T0")[1:] == [closed]
        with patch.object(feature_enrichment, "detect_features") as scan:
            retry_features(tx, CASE, authorize)
            retry_features(tx, CASE, authorize)
            scan.assert_not_called()
        expected = [item("CE", "BGP", note="", refs=[]), closed]
        assert tx.ledger_entries(CASE, "T0")[1:] == expected
        assert not tx.topology(CASE).nodes
        assert set(tx.pending_features(CASE, "CE")) == {"OSPF", "BGP"}
        assert create(tx, actor)["status"] == "UPDATED"
        assert not tx.pending_features(CASE, "CE")
        assert tx.ledger_entries(CASE, "T0")[1:] == expected
        assert len(list(tx.actor_events(CASE, actor, kinds=("material_delivered",)))) == 1
        assert tx.budget(CASE)[1].used == budget


async def test_staged_features_recheck_source_authority(tmp_path):
    store = SQLiteDomainStore(tmp_path / "authority.db")
    actor, authorize, actions = await fixture(store, node=False)
    with store.transaction() as tx:
        deliver(tx, actor, actions)
        assert not tx.ledger_entries(CASE, "T0")
        tx.ensure_ledger_devices(CASE, "T0", ["CE"])
        case = tx.get(CASE)
        revoked = case.model_copy(update={
            "task": case.task.model_copy(update={"readable_devices": frozenset()}),
        })
        with patch.object(DomainTransaction, "get", return_value=revoked):
            retry_features(tx, CASE, authorize)
        assert tx.ledger_entries(CASE, "T0") == [item("CE", refs=[], note="")]
        assert set(tx.pending_features(CASE, "CE")) == {"OSPF", "BGP"}
        retry_features(tx, CASE, authorize)
        assert {r["feature"] for r in tx.ledger_entries(CASE, "T0")} == {None, "BGP", "OSPF"}
