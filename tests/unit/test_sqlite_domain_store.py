"""File-backed repository tests for P3-F1."""

import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier

import pytest

from anthill.host.budget import BudgetLedger
from anthill.infrastructure.storage.sqlite_schema import SCHEMA_VERSION
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.host.budget import BudgetResource
from anthill.case.records import CaseStatus
from anthill.evidence.observations import ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.evidence.observations import ObservationRecord

CASE_ID = "case:p3-f1"
READ = BudgetResource.NETWORK_READ


@pytest.fixture
def store(tmp_path: Path) -> SQLiteDomainStore:
    store = SQLiteDomainStore(tmp_path / "cases" / "state.sqlite3")
    question = "Destination 192.0.2.1 is unreachable from CE."
    task = TaskContract(
        question=question,
        goal=DiagnosisGoal.single_symptom(question, object_hints=("CE",)),
        readable_devices=frozenset({"CE"}),
    )
    with store.transaction() as tx:
        tx.create(CaseRecord(case_id=CASE_ID, task=task))
        tx.create_budget(CASE_ID, BudgetLedger({READ: 3}))
    return store


def test_case_has_exactly_one_immutable_budget(store: SQLiteDomainStore) -> None:
    with store.transaction() as tx:
        revision, original = tx.budget(CASE_ID)
        larger = BudgetLedger({READ: 1000})
        with pytest.raises(ContractViolation, match="BUDGET_ALREADY_EXISTS"):
            tx.create_budget(CASE_ID, larger)
        with pytest.raises(ContractViolation, match="budget limits"):
            tx.replace_budget(CASE_ID, larger, expected_revision=revision)
        assert tx.budget(CASE_ID) == (revision, original)

    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        assert tx.budget(CASE_ID) == (revision, original)


def test_schema_and_commits_are_visible_in_a_new_process(store: SQLiteDomainStore) -> None:
    with store.transaction() as tx:
        case = tx.get(CASE_ID)
        tx.replace(case.model_copy(update={"status": CaseStatus.RUNNING, "revision": 1}), 0)
        revision, budget = tx.budget(CASE_ID)
        budget.reserve("pending", {READ: 1})
        budget.reserve("charged", {READ: 1})
        budget.commit("charged", {READ: 1})
        budget.reserve("released", {READ: 1})
        budget.release("released")
        tx.replace_budget(CASE_ID, budget, expected_revision=revision)

    process = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json
import sys
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.host.budget import BudgetResource

with SQLiteDomainStore(sys.argv[1]).transaction(write=False) as tx:
    case = tx.get(sys.argv[2])
    revision, budget = tx.budget(case.case_id)
    print(json.dumps({
        "status": case.status, "revision": case.revision,
        "budget": [revision, budget.used[BudgetResource.NETWORK_READ], list(budget.reservations),
                   list(budget.completed), sorted(budget.released)],
    }))
""",
            str(store.path),
            CASE_ID,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(process.stdout) == {
        "status": "RUNNING", "revision": 1,
        "budget": [1, 1, ["pending"], ["charged"], ["released"]],
    }
    with sqlite3.connect(store.path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("legacy_version", [0, 1, 8, 9, 10, 11, 12, 15, 17, 19, 20, 21, 22, 23, 24, 29, 30, 31, 32, 34])
@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_refuses_legacy_schema_without_touching_database_or_archive(
    tmp_path, legacy_version, journal_mode,
):
    path = tmp_path / "legacy.sqlite3"
    archive = tmp_path / "legacy.sqlite3.raw_outputs"
    archive.mkdir()
    (archive / "capture").write_bytes(b"original CLI capture")
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE discovery_executions (result TEXT)")
        db.execute("INSERT INTO discovery_executions VALUES ('historical')")
        if legacy_version == 12:
            db.execute("CREATE TABLE case_contexts (leads_json TEXT)")
            db.execute("INSERT INTO case_contexts VALUES ('[]')")
            db.execute("CREATE TABLE context_needs (payload TEXT)")
        if legacy_version == 11:
            db.execute("CREATE TABLE findings (payload TEXT)")
            db.execute("INSERT INTO findings VALUES ('archived verification result')")
        db.execute(f"PRAGMA user_version = {legacy_version}")
    db.execute(f"PRAGMA journal_mode = {journal_mode}")
    db.close()
    snapshot = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    for read_only in (False, True):
        with pytest.raises(ContractViolation, match="unsupported SQLite schema version"):
            SQLiteDomainStore(path, read_only=read_only)
        assert {
            p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
        } == snapshot


def test_new_schema_only_creates_current_tables(store):
    forbidden = {
        "discovery_executions", "discovery_rounds", "discovery_progress_events",
        "discovery_actions", "discovery_attempts", "discovery_bindings",
        "case_contexts", "context_needs", "discovery_event_receipts",
        "discovery_one_in_flight", "repair_runs", "repair_events", "findings",
    }
    with sqlite3.connect(store.path) as db:
        objects = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert forbidden.isdisjoint(objects)
    assert tables == {
        "cases", "observations",
        "topology_nodes", "topology_edges",
        "budget_ledgers", "case_inventories", "diagnosis_events", "evidence_spans",
        "diagnostic_tasks", "diagnostic_ledger_identity", "diagnostic_ledger",
        "messages", "instances", "inbox", "model_turns", "open_requests",
    }
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert tx.get(CASE_ID).status is CaseStatus.CREATED


@pytest.mark.parametrize("version", [8, 9, 10, 11, 12, 15, 17, 19, 20, 21, 22, 23, 24, 25, 26, 29, 30, 31, 32, 33, SCHEMA_VERSION + 1])
def test_refuses_legacy_schema_still_in_wal_without_opening_for_write(tmp_path, monkeypatch, version):
    path = tmp_path / "legacy.db"

    def unexpected(_):
        pytest.fail("Incompatible files must be rejected before opening a write connection")

    monkeypatch.setattr(SQLiteDomainStore, "_connect", unexpected)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA wal_autocheckpoint = 0")
        db.execute("CREATE TABLE discovery_executions (result TEXT)")
        db.execute(f"PRAGMA user_version = {version}")
        before = {file.name: file.read_bytes() for file in tmp_path.iterdir()}
        for read_only in (False, True):
            with pytest.raises(ContractViolation, match="unsupported SQLite schema version"):
                SQLiteDomainStore(path, read_only=read_only)
        assert {file.name: file.read_bytes() for file in tmp_path.iterdir()} == before


def test_open_refuses_newer_schema(tmp_path: Path) -> None:
    path = tmp_path / "future.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(ContractViolation, match="unsupported SQLite schema version"):
        SQLiteDomainStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION + 1,)
        assert db.execute("SELECT name FROM sqlite_schema").fetchall() == []


def test_concurrent_first_open_initializes_one_schema(tmp_path: Path) -> None:
    path = tmp_path / "shared.sqlite3"
    ready = Barrier(4)

    def open_store() -> None:
        ready.wait(timeout=5)
        SQLiteDomainStore(path)

    with ThreadPoolExecutor(max_workers=4) as pool:
        opens = [pool.submit(open_store) for _ in range(4)]
        for opened in opens:
            opened.result(timeout=10)

    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert db.execute("SELECT COUNT(*) FROM cases").fetchone() == (0,)


def test_stale_case_cannot_overwrite_frozen_task_or_new_version(store: SQLiteDomainStore) -> None:
    with store.transaction(write=False) as tx:
        case = tx.get(CASE_ID)
    with store.transaction() as tx:
        tx.replace(case.model_copy(update={"status": CaseStatus.RUNNING, "revision": 1}), 0)

    other = SQLiteDomainStore(store.path)
    with other.transaction() as tx:
        with pytest.raises(ContractViolation, match="CASE_REVISION_CONFLICT"):
            tx.replace(case.model_copy(update={"status": CaseStatus.FAILED, "revision": 1}), 0)
        with pytest.raises(ContractViolation, match="task contract is frozen"):
            new_task = case.task.model_copy(update={"readable_devices": frozenset({"CE", "ISP"})})
            tx.replace(case.model_copy(update={"revision": 2, "task": new_task}), 1)
        assert tx.get(CASE_ID) == case.advance(CaseStatus.RUNNING)


def test_topology_reopens_and_merges_sources_on_one_edge(store: SQLiteDomainStore) -> None:
    from anthill.topology.pool import UpsertNode, AddEdge
    for i in range(2):
        with SQLiteDomainStore(store.path).transaction() as tx:
            before = tx.topology(CASE_ID)
            current = before.model_copy(deep=True)
            support = dict(basis="observed", sources=[f"span:{i}"])
            for key in ("CE", "ISP"):
                current.apply(UpsertNode(id=key, type="device", **support))
            edge = AddEdge(source="CE", relation="connects", target="ISP", **support)
            assert current.apply(edge)["id"] == "e1"
            assert not current.apply(edge)["changed"]
            tx.replace_topology(before, current)
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        graph = tx.topology(CASE_ID)
        assert len(graph.nodes) == 2 and list(graph.edges) == ["e1"]
        assert graph.edges["e1"].supports[0].sources == ["span:0", "span:1"]


def test_conflicting_observation_rolls_back_transaction(store: SQLiteDomainStore) -> None:
    record = ObservationRecord(
        observation_id="obs:one",
        request_id="request:one",
        case_id=CASE_ID,
        device="CE",
        operation="READ_CLI",
        status=ObservationStatus.SUCCEEDED,
        collected_at=datetime.now(UTC),
        payload={"peers": []},
    )
    with pytest.raises(ContractViolation, match="conflicting observation ID"):
        with store.transaction() as tx:
            tx.append_observation(record)
            tx.append_observation(record.model_copy(update={"payload": {"peers": ["other"]}}))
    with store.transaction() as tx:
        assert tx.observations(CASE_ID) == ()
        tx.append_observation(record)
        tx.append_observation(record)
    with store.transaction(write=False) as tx:
        assert tx.observations(CASE_ID) == (record,)


def test_diagnosis_event_is_bound_to_exact_case_and_sequence(store: SQLiteDomainStore) -> None:
    with store.transaction() as tx:
        tx.append_diagnosis_event(CASE_ID, 1, {"kind": "first"})
        tx.append_diagnosis_event(CASE_ID, 2, {"kind": "committed"})
    with store.transaction(write=False) as tx:
        assert tx.diagnosis_event(CASE_ID, 2) == {"kind": "committed"}
        assert tx.diagnosis_event(CASE_ID, 1) == {"kind": "first"}
        assert tx.diagnosis_event(CASE_ID, 3) is None
        assert tx.diagnosis_event("case:other", 2) is None


def test_short_ids_persist_through_revisions_and_retirement(store):
    from anthill.topology.pool import operation
    def commit(**fields):
        with SQLiteDomainStore(store.path).transaction() as tx:
            before = tx.topology(CASE_ID)
            graph = before.model_copy(deep=True)
            basis = {} if "retract_edge" in fields else {"basis": "observed", "sources": ["span:x"]}
            result = graph.apply(operation.validate_python({**basis, **fields}))
            tx.replace_topology(before, graph)
            return result
    for key in ("a", "b"):
        commit(id=key, type="unknown", properties={"n": 1})
    link = dict(source="a", relation="link", target="b")
    assert commit(**link)["id"] == "e1"
    assert commit(**link, properties={"vrf": "blue"})["id"] == "e2"
    assert commit(edge_id="e1", properties={"vrf": "blue"})["existing_id"] == "e2"
    commit(node_id="a", property="n", value=True)
    commit(retract_edge="e2", reason="retired")
    assert commit(**link, properties={"vrf": "blue"})["id"] == "e3"
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        graph = tx.topology(CASE_ID)
        assert graph.nodes["a"].properties["n"][0].value is True
        assert graph.edges["e2"].reason == "retired"


def test_ledger_allocation(store):
    key = CASE_ID, "T0"
    with store.transaction() as tx:
        tx.add_task(*key, ())
        trace = []
        tx._db.set_trace_callback(trace.append)
        devices = [f"D{i}" for i in range(50)]
        features = [(d, f"Port {i}") for d in devices for i in range(10)]
        for scale in (1, 0):
            assert tx.ensure_ledger_devices(*key, devices) == 50 * scale
            assert tx.ensure_ledger_features(*key, features) == 500 * scale
        assert sum("MAX(seq)" in s for s in trace) == 1
        assert {r["item_id"] for r in tx.ledger_entries(*key)} == {f"I{i+1}" for i in range(550)}
        with pytest.raises(RuntimeError), tx.savepoint():
            tx.ensure_ledger_devices(*key, ["temporary"])
            raise RuntimeError
        tx.ensure_ledger_devices(*key, ["real"])
    with store.transaction(write=False) as tx:
        assert tx.ledger_entries(*key)[-1]["item_id"] == "I551"
        assert tx.ledger_entries(*key)[-1]["device"] == "real"


def test_concurrent_ledger_keys(store):
    from types import SimpleNamespace

    key = CASE_ID, "T0"
    with store.transaction() as tx:
        tx.add_task(*key, ())
        tx.add_task(CASE_ID, "T1", ())
    start = Barrier(2)

    def register(port):
        start.wait()
        with store.transaction() as tx:
            items = [SimpleNamespace(scope=scope, device=device, feature=name,
                                     status="PENDING", refs=[], note="")
                     for scope, device, name in [
                         ("TASK", None, "Path"), ("DEVICE", "CE", None),
                         ("DEVICE", "CE", port), ("DEVICE", "CE", "Path"),
                         ("DEVICE", "PE", "Path")]]
            return tx.upsert_ledger(*key, items)

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(register, ("port1", "port2"))
    assert sorted([a[0], b[0]]) == [1, 5]
    assert a[1][:2] == b[1][:2] == ["I1", "I2"]
    assert a[1][3:] == b[1][3:] == ["I4", "I5"]
    assert {a[1][2], b[1][2]} == {"I3", "I6"}
    with store.transaction() as tx:
        assert len(tx.ledger_entries(*key)) == len(tx.ledger_identities(*key)) == 6
        for scope, device, feature in [("TASK", None, None), ("DEVICE", None, "a"),
                                       ("TASK", "CE", "a"), ("TASK", None, "Path"),
                                       ("DEVICE", "CE", None), ("DEVICE", "CE", "Path"),
                                       ("DEVICE", " ", None), ("TASK", None, "\t")]:
            with pytest.raises(sqlite3.IntegrityError):
                tx._db.execute("INSERT INTO diagnostic_ledger_identity VALUES (?,?,?,?,?,?)",
                               (*key, 7, scope, device, feature))
        with pytest.raises(sqlite3.IntegrityError):
            tx._db.execute("INSERT INTO diagnostic_ledger(case_id,task_id,seq,status) "
                           "VALUES (?,'T1',1,'PENDING')", (CASE_ID,))
