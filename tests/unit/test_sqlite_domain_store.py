"""File-backed repository tests for P3-F1."""

import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.context import activate_context_need
from anthill.case.scoping import initialize_scope
from anthill.case.sqlite_schema import MIGRATIONS, SCHEMA_VERSION
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedStatus
from anthill.contracts.enums import BudgetResource, CaseStatus, ObjectType, ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.relations import (
    NetworkRelation,
    NetworkRelationKind,
    NetworkRelationType,
    RelationOrigin,
)
from anthill.contracts.scopes import ContextNeedKind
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
    scope = initialize_scope(task=task, case_id=CASE_ID, known_topology=("CE",))
    needs = tuple(
        ContextNeed(
            case_id=CASE_ID,
            need_id=f"need-{i}",
            kind=ContextNeedKind.OBJECT_IDENTITY,
            question=f"Which device owns interface {i}?",
            purpose="resolve the device identity",
        )
        for i in (1, 2)
    )
    with store.transaction() as tx:
        tx.create(CaseRecord(case_id=CASE_ID, task=task))
        tx.create_scope(scope)
        tx.create_context(CaseContext(case_id=CASE_ID, revision=2, needs=needs))
        tx.create_network_view(CASE_ID)
        tx.create_budget(CASE_ID, "DISCOVERY", BudgetLedger({READ: 3}))
    return store


def test_migration_and_commits_are_visible_in_a_new_process(store: SQLiteDomainStore) -> None:
    with store.transaction() as tx:
        case = tx.get(CASE_ID)
        tx.replace(case.model_copy(update={"status": CaseStatus.RUNNING, "revision": 1}), 0)
        scope = tx.scope(CASE_ID)
        tx.replace_scope(scope.model_copy(update={"revision": 1, "rationale": "revised"}), 0)
        revision, budget = tx.budget(CASE_ID, "DISCOVERY")
        budget.reserve("pending", {READ: 1})
        budget.reserve("charged", {READ: 1})
        budget.commit("charged", {READ: 1})
        budget.reserve("released", {READ: 1})
        budget.release("released")
        tx.replace_budget(CASE_ID, "DISCOVERY", budget, expected_revision=revision)

    process = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json
import sys
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource

with SQLiteDomainStore(sys.argv[1]).transaction(write=False) as tx:
    case = tx.get(sys.argv[2])
    revision, budget = tx.budget(case.case_id, "DISCOVERY")
    print(json.dumps({
        "status": case.status,
        "scope_revisions": [tx.scope(case.case_id, 0).revision, tx.scope(case.case_id).revision],
        "needs": [need.need_id for need in tx.context(case.case_id).needs],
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
        "status": "RUNNING",
        "scope_revisions": [0, 1],
        "needs": ["need-1", "need-2"],
        "budget": [1, 1, ["pending"], ["charged"], ["released"]],
    }
    with sqlite3.connect(store.path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("legacy_version", [1, 2, 3])
def test_migrate_preserves_previously_saved_case(
    tmp_path: Path, store: SQLiteDomainStore, legacy_version: int
) -> None:
    path = tmp_path / "legacy.sqlite3"
    with store.transaction(write=False) as tx:
        saved_case = tx.get(CASE_ID)
        saved_context = tx.context(CASE_ID)
        saved_scope = tx.scope(CASE_ID)
    with sqlite3.connect(path) as db:
        db.executescript("".join(MIGRATIONS[:legacy_version]))
        db.execute(f"PRAGMA user_version = {legacy_version}")
        db.execute("INSERT INTO cases VALUES (?, 0, ?)", (CASE_ID, saved_case.model_dump_json()))
        db.execute("INSERT INTO scopes VALUES (?, 0, ?)", (CASE_ID, saved_scope.model_dump_json()))
        db.execute("INSERT INTO case_contexts VALUES (?, ?)", (CASE_ID, saved_context.revision))
        db.executemany(
            "INSERT INTO context_needs VALUES (?, ?, ?, ?)",
            (
                (CASE_ID, need.need_id, need.revision, need.model_dump_json())
                for need in saved_context.needs
            ),
        )

    with SQLiteDomainStore(path).transaction(write=False) as tx:
        assert tx.get(CASE_ID) == saved_case
        assert tx.scope(CASE_ID) == saved_scope
        assert tx.context(CASE_ID) == saved_context
        assert tx.discovery_events(CASE_ID) == ()
        assert tx.discovery_attempts(CASE_ID) == ()
        assert tx.discovery_binding(CASE_ID) is None
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)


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


def test_stale_case_and_scope_cannot_overwrite_new_versions(store: SQLiteDomainStore) -> None:
    with store.transaction(write=False) as tx:
        case = tx.get(CASE_ID)
        scope = tx.scope(CASE_ID)
    with store.transaction() as tx:
        tx.replace(case.model_copy(update={"status": CaseStatus.RUNNING, "revision": 1}), 0)
        tx.replace_scope(scope.model_copy(update={"revision": 1, "rationale": "winner"}), 0)

    other = SQLiteDomainStore(store.path)
    with other.transaction() as tx:
        with pytest.raises(ContractViolation, match="CASE_REVISION_CONFLICT"):
            tx.replace(case.model_copy(update={"status": CaseStatus.FAILED, "revision": 1}), 0)
        with pytest.raises(ContractViolation, match="SCOPE_REVISION_CONFLICT"):
            tx.replace_scope(scope.model_copy(update={"revision": 1, "rationale": "stale"}), 0)
        with pytest.raises(ContractViolation, match="task contract is frozen"):
            new_task = case.task.model_copy(update={"readable_devices": frozenset({"CE", "ISP"})})
            tx.replace(case.model_copy(update={"revision": 2, "task": new_task}), 1)
        assert tx.get(CASE_ID).status is CaseStatus.RUNNING
        assert tx.scope(CASE_ID).rationale == "winner"
        assert tx.scope(CASE_ID, 0) == scope


def test_need_cas_conflict_and_same_answer_replay(store: SQLiteDomainStore) -> None:
    with store.transaction() as tx:
        context = tx.context(CASE_ID)
        active = activate_context_need(context, "need-1")
        tx.replace_context(active, context.revision)

    with store.transaction() as tx:
        with pytest.raises(ContractViolation, match="CONTEXT_NEED_REVISION_CONFLICT"):
            tx.resolve_need(CASE_ID, "need-1", expected_revision=0, resolution_refs=("ref",))

    ready = Barrier(2)

    def resolve(need_id: str, expected: int) -> None:
        ready.wait(timeout=5)
        with store.transaction() as tx:
            tx.resolve_need(
                CASE_ID, need_id, expected_revision=expected, resolution_refs=(f"ref:{need_id}",)
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(resolve, "need-1", 1)
        second = pool.submit(resolve, "need-2", 0)
        first.result(timeout=10)
        second.result(timeout=10)

    with store.transaction() as tx:
        resolved = tx.context(CASE_ID)
        assert resolved.revision == 5
        assert all(need.status is ContextNeedStatus.RESOLVED for need in resolved.needs)
        assert (
            tx.resolve_need(
                CASE_ID, "need-1", expected_revision=1, resolution_refs=(" ref:need-1 ",)
            )
            == resolved
        )
        with pytest.raises(ContractViolation, match="CONTEXT_NEED_ANSWER_CONFLICT"):
            tx.resolve_need(CASE_ID, "need-1", expected_revision=1, resolution_refs=("other",))
        assert tx.scope(CASE_ID).revision == 0
        assert tx.network_view(CASE_ID).revision == 0


def test_relation_replay_preserves_view_revision_and_distinct_sources(
    store: SQLiteDomainStore,
) -> None:
    reported = NetworkRelation(
        relation_id="relation:reported",
        case_id=CASE_ID,
        kind=NetworkRelationKind.PHYSICAL,
        relation_type=NetworkRelationType.PHYSICAL_LINK,
        source_object=ObjectRef(
            object_type=ObjectType.INTERFACE, identity={"device": "CE", "name": "eth1"}
        ),
        target_object=ObjectRef(
            object_type=ObjectType.INTERFACE, identity={"device": "ISP", "name": "eth1"}
        ),
        origin=RelationOrigin.USER_REPORTED,
        source_refs=("report:link",),
    )
    declared = reported.model_copy(
        update={
            "relation_id": "relation:declared",
            "origin": RelationOrigin.LAB_DECLARED,
            "source_refs": ("lab:topology",),
        }
    )
    with store.transaction() as tx:
        assert tx.register_relations(CASE_ID, [reported], expected_revision=0).view.revision == 1
    with SQLiteDomainStore(store.path).transaction() as tx:
        assert tx.register_relations(CASE_ID, [reported], expected_revision=0).view.revision == 1
        with pytest.raises(ContractViolation, match="NETWORK_VIEW_REVISION_CONFLICT"):
            tx.register_relations(CASE_ID, [declared], expected_revision=0)
        conflict = reported.model_copy(update={"source_refs": ("report:other",)})
        with pytest.raises(ContractViolation, match="CONFLICTING_RELATION_ID"):
            tx.register_relations(CASE_ID, [conflict], expected_revision=1)
        view = tx.register_relations(CASE_ID, [declared], expected_revision=1).view
        assert view.revision == 2
        assert view.groups()[0].records == (reported, declared)
        assert tx.context(CASE_ID).revision == 2


def test_conflicting_observation_rolls_back_transaction(store: SQLiteDomainStore) -> None:
    record = ObservationRecord(
        observation_id="obs:one",
        request_id="request:one",
        case_id=CASE_ID,
        device="CE",
        operation="READ_BGP_PEER_STATUS",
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
