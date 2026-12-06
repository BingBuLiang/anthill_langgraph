"""File-backed domain repositories sharing one SQLite transaction."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from json import dumps, loads
from pathlib import Path
from sqlite3 import (
    SQLITE_BUSY,
    SQLITE_LOCKED,
    Connection,
    IntegrityError,
    OperationalError,
    Row,
    connect,
)
from time import monotonic, sleep

from pydantic import JsonValue, TypeAdapter

from anthill.case.budget import BudgetLedger
from anthill.case.context import resolve_context_need
from anthill.case.discovery import DiscoveryExecution
from anthill.case.discovery_records import DiscoveryProgressEvent, DiscoveryRoundRecord
from anthill.case.discovery_state import (
    DiscoveryAction,
    DiscoveryAttemptRecord,
    DiscoveryAttemptStatus,
    DiscoveryBinding,
)
from anthill.case.inventory import AttestedInventory
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.sqlite_schema import MIGRATIONS, SCHEMA_VERSION
from anthill.contracts.case import CaseRecord
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedStatus
from anthill.contracts.enums import BudgetResource, CaseStatus, DiagnosisDecision
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.observations import ObservationRecord, OutputStream, RawOutputRef
from anthill.contracts.relations import NetworkRelation
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.scoping import ScopingResult
from anthill.contracts.scoping_discovery import DiscoveryRecord
from anthill.evidence.ledger import EvidenceInvalidation
from anthill.network.context import NetworkContextView, RelationRegistration, register_relations
from anthill.network.raw_outputs import (
    RawOutputError,
    RawOutputStore,
    RawOutputWindow,
    RawSearchPage,
)

_BUDGET = TypeAdapter(BudgetLedger)
_BUSY_TIMEOUT_SECONDS = 5
_NEED_LIFECYCLE_FIELDS = {
    "status",
    "revision",
    "resolution_refs",
    "blocked_reason",
    "block_code",
    "superseded_by",
}


class SQLiteDomainStore:
    """Open or migrate a domain database, with one connection per transaction.

    Repository calls are synchronous like the existing CaseRepository port.
    Keep transaction blocks short and perform external calls outside them.
    """

    def __init__(self, path: str | Path, *, read_only: bool = False) -> None:
        self.path = Path(path).resolve()
        self.read_only = read_only
        if read_only:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            _enable_wal(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise ContractViolation(
                        f"unsupported SQLite schema version {version}; maximum is {SCHEMA_VERSION}"
                    )
                for next_version, migration in enumerate(MIGRATIONS[version:], version + 1):
                    for statement in migration.strip().rstrip(";").split(";"):
                        db.execute(statement)
                    db.execute(f"PRAGMA user_version = {next_version}")

    def raw_outputs(self, case_id: str) -> RawOutputStore:
        return RawOutputStore(self.path.with_name(f"{self.path.name}.raw_outputs"), case_id)

    def authorized_raw_ref(
        self,
        case: CaseRecord,
        observation_id: str,
        stream: OutputStream,
    ) -> tuple[ObservationRecord, RawOutputRef]:
        """Resolve an authorized, committed stream in its Case."""
        with self.transaction(write=False) as tx:
            try:
                current = tx.get(case.case_id)
            except KeyError as exc:
                raise RawOutputError("RAW_OUTPUT_CASE_NOT_FOUND") from exc
            if current.task != case.task:
                raise RawOutputError("RAW_OUTPUT_CASE_CONTEXT_MISMATCH")
            observation = tx.observation(case.case_id, observation_id)
        if observation is None:
            raise RawOutputError("RAW_OUTPUT_OBSERVATION_NOT_COMMITTED")
        if (
            observation.raw_archive_status != "AVAILABLE" or observation.request is None
            or not observation.matches_request(observation.request)
        ):
            raise RawOutputError("RAW_OUTPUT_UNAVAILABLE")
        ReadPermissionPolicy.for_task(current.task).check(current.task, observation.request)
        ref = next((item for item in observation.raw_output_refs if item.stream == stream), None)
        if ref is None:
            raise RawOutputError("RAW_OUTPUT_STREAM_UNAVAILABLE")
        return observation, ref

    def read_raw_output(
        self,
        case: CaseRecord,
        observation_id: str,
        stream: OutputStream,
        *,
        byte_range: tuple[int, int] | None = None,
        line: int | None = None,
        before: int = 0,
        after: int = 0,
        account: Callable[[int], None] | None = None,
    ) -> RawOutputWindow:
        """Read material resolved through a trusted Case and committed Observation."""
        _, ref = self.authorized_raw_ref(case, observation_id, stream)
        outputs = self.raw_outputs(case.case_id)
        if byte_range is not None and line is None and before == after == 0:
            window = outputs.read_range(
                ref.digest, ref.captured_bytes, *byte_range, account=account,
            )
        elif line is not None and byte_range is None:
            window = outputs.read_lines(
                ref.digest, ref.captured_bytes, line, before=before, after=after, account=account,
            )
        else:
            raise RawOutputError("RAW_OUTPUT_SELECT_BYTE_RANGE_OR_LINE")
        return replace(window, observation_id=observation_id, ref=ref)

    def search_raw_output(
        self, case: CaseRecord, observation_id: str, stream: OutputStream,
        needle: bytes, start: int, end: int, *, account: Callable[[int], None],
    ) -> RawSearchPage:
        _, ref = self.authorized_raw_ref(case, observation_id, stream)
        return self.raw_outputs(case.case_id).search(
            ref.digest, ref.captured_bytes, needle, start, end, account=account,
        )

    def orphan_raw_digests(self, case_id: str) -> frozenset[str]:
        """Read-only diagnostic snapshot. A publisher may still be committing a reference."""
        candidates = self.raw_outputs(case_id).digests()
        with self.transaction(write=False) as tx:
            tx.get(case_id)
            referenced = {
                ref.digest for row in tx.observations(case_id) for ref in row.raw_output_refs
            }
        return candidates - referenced

    def _connect(self) -> Connection:
        location = self.path.as_uri() + "?mode=ro" if self.read_only else self.path
        db = connect(location, uri=self.read_only, isolation_level=None,
                     timeout=_BUSY_TIMEOUT_SECONDS)
        try:
            db.row_factory = Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA synchronous = FULL")
        except BaseException:
            db.close()
            raise
        return db

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[DomainTransaction]:
        """Commit on normal exit and roll back on error. Use write=False for consistent reads."""
        try:
            with closing(self._connect()) as db, db:
                if not write:
                    db.execute("PRAGMA query_only = ON")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield DomainTransaction(db, raw_for=self.raw_outputs)
        except IntegrityError as exc:
            raise ContractViolation(f"SQLite domain constraint failed: {exc}") from exc


class DomainTransaction:
    """Repositories bound to the connection owned by SQLiteDomainStore.transaction()."""

    def __init__(
        self,
        db: Connection,
        *,
        raw_for: Callable[[str], RawOutputStore] | None = None,
    ) -> None:
        self._db = db
        self._raw_for = raw_for

    def _one(self, sql: str, *args: object) -> Row:
        row = self._db.execute(sql, args).fetchone()
        if row is None:
            raise KeyError(args)
        return row

    def get(self, case_id: str) -> CaseRecord:
        row = self._one("SELECT payload FROM cases WHERE case_id = ?", case_id)
        return CaseRecord.model_validate_json(row["payload"])

    def case_ids(self) -> tuple[str, ...]:
        return tuple(row["case_id"] for row in self._db.execute(
            "SELECT case_id FROM cases ORDER BY case_id"
        ))

    def create(self, case: CaseRecord) -> None:
        if case.revision != 0 or case.status is not CaseStatus.CREATED or case.diagnosis_result:
            raise ContractViolation("a new Case must have status CREATED and revision 0")
        result = self._db.execute(
            "INSERT INTO cases VALUES (?, 0, ?) ON CONFLICT(case_id) DO NOTHING",
            (case.case_id, case.model_dump_json()),
        )
        if result.rowcount != 1:
            raise ContractViolation(f"CASE_ALREADY_EXISTS: {case.case_id}")

    def replace(self, case: CaseRecord, expected_revision: int) -> None:
        _next_revision(case.revision, expected_revision)
        current = self.get(case.case_id)
        _check_cas(int(current.revision == expected_revision), "CASE", case.case_id)
        if current.task != case.task:
            raise ContractViolation("the Case task contract is frozen")
        transitions = {
            CaseStatus.CREATED: {CaseStatus.CREATED, CaseStatus.RUNNING, CaseStatus.FAILED},
            CaseStatus.RUNNING: {
                CaseStatus.RUNNING, CaseStatus.COMPLETED, CaseStatus.ABSTAINED, CaseStatus.FAILED,
            },
        }
        if case.status not in transitions.get(current.status, set()):
            raise ContractViolation(f"ILLEGAL_CASE_TRANSITION: {current.status} -> {case.status}")
        if case.diagnosis_result is not None or case.status is CaseStatus.COMPLETED:
            raise ContractViolation("FORMAL_CONCLUSION_REQUIRES_ATOMIC_COMMIT")
        self._replace_case(case, expected_revision, current)

    def complete(
        self,
        case: CaseRecord,
        expected_revision: int,
        *,
        sequence: int,
        audit: dict[str, JsonValue],
    ) -> None:
        _next_revision(case.revision, expected_revision)
        current = self.get(case.case_id)
        _check_cas(int(current.revision == expected_revision), "CASE", case.case_id)
        result = case.diagnosis_result
        if (current.status is not CaseStatus.RUNNING or case.status is not CaseStatus.COMPLETED
            or result is None or result.case_id != case.case_id
            or result.case_revision != case.revision
            or result.proposal.case_revision != expected_revision
            or result.proposal.decision is not DiagnosisDecision.CONCLUDE
            or result.proposal.scope_revision != self.scope(case.case_id).revision
        ):
            raise ContractViolation("INVALID_FORMAL_CONCLUSION_COMMIT")
        payload = audit.get("payload")
        if (
            audit.get("kind") != "diagnosis_turn" or not isinstance(payload, dict)
            or payload.get("proposal") != result.proposal.model_dump(mode="json")
            or payload.get("host_admission") != result.host_admission
        ):
            raise ContractViolation("DECISION_AUDIT_MISMATCH")
        versions = {item.evidence_id: item.version for item in self.evidence(case.case_id)}
        if any(versions.get(ref) != version for ref, version in result.evidence_versions.items()):
            raise ContractViolation("DECISION_EVIDENCE_CHANGED")
        findings = {item.finding_id for item in self.findings(case.case_id)}
        if {ref for row in result.proposal.contradictions for ref in row.finding_refs} - findings:
            raise ContractViolation("DECISION_FINDINGS_CHANGED")
        self._replace_case(case, expected_revision, current)
        self.append_diagnosis_event(case.case_id, sequence, audit)

    def _replace_case(
        self, case: CaseRecord, expected_revision: int, current: CaseRecord
    ) -> None:
        if current.task != case.task:
            raise ContractViolation("the Case task contract is frozen")
        result = self._db.execute(
            "UPDATE cases SET revision = ?, payload = ? WHERE case_id = ? AND revision = ?",
            (case.revision, case.model_dump_json(), case.case_id, expected_revision),
        )
        _check_cas(result.rowcount, "CASE", case.case_id)

    def scope(self, case_id: str, revision: int | None = None) -> InvestigationScope:
        if revision is not None:
            row = self._one(
                "SELECT payload FROM scopes WHERE case_id = ? AND revision = ?", case_id, revision
            )
        else:
            row = self._one(
                "SELECT payload FROM scopes WHERE case_id = ? ORDER BY revision DESC LIMIT 1",
                case_id,
            )
        return InvestigationScope.model_validate_json(row["payload"])

    def create_scope(self, scope: InvestigationScope) -> None:
        if (
            scope.revision != 0
            or scope.task_contract_revision != self.get(scope.case_id).task.revision
        ):
            raise ContractViolation("initial Scope must match the task revision and start at 0")
        result = self._db.execute(
            "INSERT INTO scopes VALUES (?, 0, ?) ON CONFLICT(case_id, revision) DO NOTHING",
            (scope.case_id, scope.model_dump_json()),
        )
        if result.rowcount != 1:
            raise ContractViolation(f"SCOPE_ALREADY_EXISTS: {scope.case_id}")

    def replace_scope(self, scope: InvestigationScope, expected_revision: int) -> None:
        _next_revision(scope.revision, expected_revision)
        current = self.scope(scope.case_id)
        if (scope.scope_id, scope.task_contract_revision) != (
            current.scope_id,
            current.task_contract_revision,
        ):
            raise ContractViolation("Scope identity and task revision are frozen")
        result = self._db.execute(
            """INSERT INTO scopes (case_id, revision, payload)
               SELECT ?, ?, ? WHERE
                   (SELECT MAX(revision) FROM scopes WHERE case_id = ?) = ?""",
            (
                scope.case_id,
                scope.revision,
                scope.model_dump_json(),
                scope.case_id,
                expected_revision,
            ),
        )
        _check_cas(result.rowcount, "SCOPE", scope.case_id)

    def context(self, case_id: str) -> CaseContext:
        row = self._one("SELECT revision FROM case_contexts WHERE case_id = ?", case_id)
        needs = self._db.execute(
            "SELECT payload FROM context_needs WHERE case_id = ? ORDER BY rowid", (case_id,)
        )
        return CaseContext(
            case_id=case_id,
            revision=row["revision"],
            needs=tuple(ContextNeed.model_validate_json(need["payload"]) for need in needs),
        )

    def create_context(self, context: CaseContext) -> None:
        self._db.execute(
            "INSERT INTO case_contexts VALUES (?, ?)", (context.case_id, context.revision)
        )
        for need in context.needs:
            self._insert_need(need)

    def _insert_need(self, need: ContextNeed) -> None:
        self._db.execute(
            "INSERT INTO context_needs VALUES (?, ?, ?, ?)",
            (need.case_id, need.need_id, need.revision, need.model_dump_json()),
        )

    def replace_context(self, context: CaseContext, expected_revision: int) -> None:
        """Persist changes made by the Case Context domain functions since the given revision."""
        current = self.context(context.case_id)
        _check_cas(int(current.revision == expected_revision), "CONTEXT", context.case_id)
        if context == current:
            return
        count = len(current.needs)
        if [need.need_id for need in context.needs[:count]] != [
            need.need_id for need in current.needs
        ]:
            raise ContractViolation("existing Context Needs must retain identity and order")

        updates: list[tuple[ContextNeed, ContextNeed]] = []
        additions = context.needs[count:]
        revision_delta = sum(need.revision + 1 for need in additions)
        for old, new in zip(current.needs, context.needs[:count], strict=True):
            if new == old:
                continue
            if new.revision <= old.revision:
                raise ContractViolation(f"CONTEXT_NEED_REVISION_CONFLICT: {new.need_id}")
            if old.model_dump(exclude=_NEED_LIFECYCLE_FIELDS) != new.model_dump(
                exclude=_NEED_LIFECYCLE_FIELDS
            ):
                raise ContractViolation(f"Context Need definition is frozen: {new.need_id}")
            if old.resolution_refs and new.resolution_refs != old.resolution_refs:
                raise ContractViolation(f"CONTEXT_NEED_ANSWER_CONFLICT: {new.need_id}")
            if old.terminal and not (
                old.status is ContextNeedStatus.RESOLVED
                and new.status is ContextNeedStatus.SUPERSEDED
            ):
                raise ContractViolation(f"cannot revise a terminal Context Need: {new.need_id}")
            updates.append((old, new))
            revision_delta += new.revision - old.revision
        if revision_delta <= 0 or context.revision != expected_revision + revision_delta:
            raise ContractViolation("Context revision must reflect the number of Need changes")

        result = self._db.execute(
            "UPDATE case_contexts SET revision = ? WHERE case_id = ? AND revision = ?",
            (context.revision, context.case_id, expected_revision),
        )
        _check_cas(result.rowcount, "CONTEXT", context.case_id)
        for old, new in updates:
            result = self._db.execute(
                """UPDATE context_needs SET revision = ?, payload = ?
                   WHERE case_id = ? AND need_id = ? AND revision = ?""",
                (new.revision, new.model_dump_json(), new.case_id, new.need_id, old.revision),
            )
            _check_cas(result.rowcount, "CONTEXT_NEED", new.need_id)
        for need in additions:
            self._insert_need(need)

    def resolve_need(
        self, case_id: str, need_id: str, *, expected_revision: int, resolution_refs: Sequence[str]
    ) -> CaseContext:
        """Resolve via the Need's own CAS and preserve same-answer replay semantics."""
        if expected_revision < 0:
            raise ContractViolation("expected Need revision must be non-negative")
        context = self.context(case_id)
        need = context.need(need_id)
        if need is None:
            raise KeyError(need_id)
        if need.status is not ContextNeedStatus.RESOLVED:
            _check_cas(int(need.revision == expected_revision), "CONTEXT_NEED", need_id)
        updated = resolve_context_need(context, need_id, resolution_refs=resolution_refs)
        self.replace_context(updated, context.revision)
        return updated

    def observations(self, case_id: str) -> tuple[ObservationRecord, ...]:
        rows = self._db.execute(
            "SELECT payload FROM observations WHERE case_id = ? ORDER BY rowid", (case_id,)
        )
        return tuple(ObservationRecord.model_validate_json(row["payload"]) for row in rows)

    def observation(self, case_id: str, observation_id: str) -> ObservationRecord | None:
        row = self._db.execute(
            "SELECT payload FROM observations WHERE case_id = ? AND observation_id = ?",
            (case_id, observation_id),
        ).fetchone()
        return ObservationRecord.model_validate_json(row["payload"]) if row else None

    def observation_page(
        self, case_id: str, after: int, filters: dict[str, str],
    ) -> tuple[tuple[int, ObservationRecord], ...]:
        fields = {
            "device": "$.device", "capability": "$.operation", "vrf": "$.request.scope.vrf",
            "archive_status": "$.raw_archive_status", "afi_safi": "$.request.scope.afi_safi",
            "table": "$.request.scope.table", "section": "$.request.args.section",
        }
        conditions = ["case_id = ?", "rowid > ?"]
        values: list[str | int] = [case_id, after]
        for key, value in filters.items():
            if key == "stream":
                conditions.append(
                    "EXISTS (SELECT 1 FROM json_each(payload, '$.raw_output_refs') "
                    "WHERE json_extract(value, '$.stream') = ?)"
                )
            else:
                conditions.append("json_extract(payload, ?) = ?")
                values.append(fields[key])
            values.append(value)
        where = " AND ".join(conditions)
        rows = self._db.execute(
            f"SELECT rowid, payload FROM observations WHERE {where} ORDER BY rowid LIMIT 13",
            values,
        )
        return tuple(
            (row["rowid"], ObservationRecord.model_validate_json(row["payload"])) for row in rows
        )

    def span(self, case_id: str, span_id: str) -> EvidenceSpan | None:
        row = self._db.execute(
            "SELECT payload FROM evidence_spans WHERE case_id = ? AND span_id = ?",
            (case_id, span_id),
        ).fetchone()
        return EvidenceSpan.model_validate_json(row["payload"]) if row else None

    def spans(self, case_id: str, *, limit: int = 12) -> tuple[EvidenceSpan, ...]:
        rows = self._db.execute(
            "SELECT payload FROM evidence_spans WHERE case_id = ? ORDER BY rowid DESC LIMIT ?",
            (case_id, limit),
        )
        return tuple(EvidenceSpan.model_validate_json(row["payload"]) for row in rows)

    def retain_span(self, case_id: str, span: EvidenceSpan) -> tuple[EvidenceSpan, bool]:
        existing = self.span(case_id, span.span_id)
        if existing is not None:
            provenance = {"retained_by", "receipt_id"}
            if existing.model_dump(exclude=provenance) != span.model_dump(exclude=provenance):
                raise ContractViolation(f"conflicting span ID: {span.span_id}")
            return existing, False
        rows = self._db.execute(
            "SELECT payload FROM evidence_spans WHERE case_id = ? AND observation_id = ?",
            (case_id, span.observation_id),
        )
        prior = [EvidenceSpan.model_validate_json(row["payload"]) for row in rows]
        if len(prior) >= 8 or (
            sum(row.end_byte - row.start_byte for row in prior)
            + span.end_byte - span.start_byte > 8192
        ):
            raise ContractViolation("SPAN_RETENTION_LIMIT")
        self._db.execute(
            "INSERT INTO evidence_spans VALUES (?, ?, ?, ?)",
            (case_id, span.span_id, span.observation_id, span.model_dump_json()),
        )
        return span, True

    def append_observation(self, record: ObservationRecord) -> None:
        self._require_archive_available(record)
        self._db.execute(
            "INSERT INTO observations VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (record.case_id, record.observation_id, record.model_dump_json()),
        )
        row = self._one(
            "SELECT payload FROM observations WHERE case_id = ? AND observation_id = ?",
            record.case_id,
            record.observation_id,
        )
        stored = ObservationRecord.model_validate_json(row["payload"])
        if stored.model_dump(mode="json") != record.model_dump(mode="json"):
            raise ContractViolation(f"conflicting observation ID: {record.observation_id}")

    def _require_archive_available(self, record: ObservationRecord) -> None:
        r"""拒绝"声明已归档、实际没有归档"的观测写入（SDO-P0.4 / 审计 R-07）。

        `raw_archive_status="AVAILABLE"` 是一个**内容寻址声明**：它承诺
        `raw_output_refs` 里的每个 `digest` 都能被 `RawOutputStore` 打开。该声明
        原先没有任何入库期校验，于是任何能调用 `append_observation()` 的代码
        都能写一条指向不存在摘要的记录，污染直到下游读盘才暴露。

        本方法把"声明与事实"的核对提前到写入点，且**只做廉价核对**：存在性 +
        大小 + 文件属性（由 `RawOutputStore.assert_archived()` 完成），**不重算
        摘要**——重算会把整份回显在事务提交期再读一遍。摘要一致性属于消费期
        责任，由 `RawOutputStore._verified()` 在真正读取时重算。

        **这不是写入权限**：它只证明"这条记录指向的归档此刻确实存在"，不证明
        "写这条记录的调用者有权写"。可信生产者身份仍由装配点与
        `ReadPermissionPolicy` 决​定（审计 R-07：摘要/内容寻址/能力 ID 都不能
        代替写权限）。

        Note:
            `_raw_for` 为 `None`（未绑定归档根的事务，常见于纯内存/单元测试装配）
            时跳过核对：此时没有归档根可核对，不是"通过"，而是"不适用"。
        """
        if record.raw_archive_status != "AVAILABLE" or self._raw_for is None:
            return
        archive = self._raw_for(record.case_id)
        for ref in record.raw_output_refs:
            try:
                archive.assert_archived(ref.digest, ref.captured_bytes)
            except RawOutputError as exc:
                raise ContractViolation(
                    f"observation {record.observation_id} declares archived stream "
                    f"{ref.stream!r} but archive is not available: {exc}"
                ) from exc

    def evidence(
        self, case_id: str, *, include_invalid: bool = False
    ) -> tuple[EvidenceRecord, ...]:
        rows = self._db.execute(
            """SELECT e.payload FROM evidence e WHERE e.case_id = ? AND
               (? OR NOT EXISTS (
                   SELECT 1 FROM evidence_invalidations i
                   WHERE i.case_id = e.case_id AND i.evidence_id = e.evidence_id
               )) ORDER BY e.rowid""",
            (case_id, include_invalid),
        )
        return tuple(EvidenceRecord.model_validate_json(row["payload"]) for row in rows)

    def append_evidence(self, record: EvidenceRecord) -> None:
        self._db.execute(
            "INSERT INTO evidence VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (record.case_id, record.evidence_id, record.observation_id, record.model_dump_json()),
        )
        row = self._one(
            "SELECT payload FROM evidence WHERE case_id = ? AND evidence_id = ?",
            record.case_id,
            record.evidence_id,
        )
        if EvidenceRecord.model_validate_json(row["payload"]) != record:
            raise ContractViolation(f"conflicting evidence ID: {record.evidence_id}")

    def mark_evidence_invalid(
        self, case_id: str, evidence_id: str, reason: str
    ) -> EvidenceInvalidation:
        self._one(
            "SELECT 1 FROM evidence WHERE case_id = ? AND evidence_id = ?", case_id, evidence_id
        )
        event = EvidenceInvalidation(
            evidence_id=evidence_id, reason=reason, recorded_at=datetime.now(UTC)
        )
        self.append_invalidation(case_id, event)
        return event

    def append_invalidation(self, case_id: str, event: EvidenceInvalidation) -> None:
        payload = event.model_dump_json()
        self._db.execute(
            """INSERT INTO evidence_invalidations SELECT ?, ?, ?
               WHERE NOT EXISTS (
                   SELECT 1 FROM evidence_invalidations
                   WHERE case_id = ? AND evidence_id = ? AND payload = ?
               )""",
            (case_id, event.evidence_id, payload, case_id, event.evidence_id, payload),
        )

    def invalidations(self, case_id: str, evidence_id: str) -> tuple[EvidenceInvalidation, ...]:
        rows = self._db.execute(
            """SELECT payload FROM evidence_invalidations
               WHERE case_id = ? AND evidence_id = ? ORDER BY rowid""",
            (case_id, evidence_id),
        )
        return tuple(EvidenceInvalidation.model_validate_json(row["payload"]) for row in rows)

    def case_invalidations(self, case_id: str) -> tuple[EvidenceInvalidation, ...]:
        rows = self._db.execute(
            "SELECT payload FROM evidence_invalidations WHERE case_id = ? ORDER BY rowid",
            (case_id,),
        )
        return tuple(EvidenceInvalidation.model_validate_json(row["payload"]) for row in rows)

    def network_view(self, case_id: str) -> NetworkContextView:
        row = self._one("SELECT revision FROM network_views WHERE case_id = ?", case_id)
        relations = self._db.execute(
            "SELECT payload FROM network_relations WHERE case_id = ? ORDER BY rowid", (case_id,)
        )
        discoveries = self._db.execute(
            "SELECT payload FROM topology_discoveries WHERE case_id = ? ORDER BY rowid", (case_id,)
        )
        return NetworkContextView(
            case_id=case_id,
            revision=row["revision"],
            relations=tuple(
                NetworkRelation.model_validate_json(relation["payload"]) for relation in relations
            ),
            discoveries=tuple(
                DiscoveryRecord.model_validate_json(item["payload"]) for item in discoveries
            ),
        )

    def append_finding(self, case_id: str, finding: VerificationFinding) -> None:
        self._db.execute(
            "INSERT INTO findings VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (case_id, finding.finding_id, finding.model_dump_json()),
        )
        row = self._one(
            "SELECT payload FROM findings WHERE case_id = ? AND finding_id = ?",
            case_id,
            finding.finding_id,
        )
        saved = VerificationFinding.model_validate_json(row["payload"])
        if saved == finding:
            return
        reason = finding.unresolved_reason or ""
        previous_reason = saved.unresolved_reason
        if (
            saved.assertion_truth.value != "UNKNOWN"
            or saved.model_copy(update={"unresolved_reason": finding.unresolved_reason}) != finding
            or not reason.startswith(f"{previous_reason}; ACQUISITION_FAILED[" if previous_reason
                                     else "ACQUISITION_FAILED[")
        ):
            raise ContractViolation(f"conflicting finding ID: {finding.finding_id}")
        self._db.execute(
            "UPDATE findings SET payload = ? WHERE case_id = ? AND finding_id = ?",
            (finding.model_dump_json(), case_id, finding.finding_id),
        )

    def append_diagnosis_event(
        self, case_id: str, sequence: int, event: dict[str, JsonValue]
    ) -> None:
        self._db.execute(
            "INSERT INTO diagnosis_events VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (case_id, sequence, dumps(event, sort_keys=True)),
        )
        row = self._one(
            "SELECT payload FROM diagnosis_events WHERE case_id = ? AND sequence = ?",
            case_id, sequence,
        )
        if row["payload"] != dumps(event, sort_keys=True):
            raise ContractViolation(f"conflicting diagnosis event: {case_id}:{sequence}")

    def diagnosis_events(self, case_id: str) -> tuple[dict[str, JsonValue], ...]:
        rows = self._db.execute(
            "SELECT payload FROM diagnosis_events WHERE case_id = ? ORDER BY sequence",
            (case_id,),
        )
        return tuple(loads(row["payload"]) for row in rows)

    def create_repair_run(
        self, run_id: str, case_id: str, case_revision: int, header: dict[str, JsonValue],
    ) -> None:
        case = self.get(case_id)
        if (
            case.status is not CaseStatus.COMPLETED or case.diagnosis_result is None
            or case.revision != case_revision
        ):
            raise ContractViolation("REPAIR_DIAGNOSIS_CHANGED")
        self._db.execute(
            "INSERT INTO repair_runs (run_id, case_id, payload) VALUES (?, ?, ?)",
            (run_id, case_id, dumps(header, sort_keys=True)),
        )

    def append_repair_event(
        self,
        run_id: str,
        *,
        expected_sequence: int,
        candidate_revision: int,
        kind: str,
        payload: dict[str, JsonValue],
    ) -> None:
        next_revision = candidate_revision + int(kind == "candidate")
        if kind == "analysis" and candidate_revision == 0:
            raise ContractViolation("REPAIR_ANALYSIS_WITHOUT_CANDIDATE")
        updated = self._db.execute(
            """UPDATE repair_runs SET sequence = sequence + 1, candidate_revision = ?, finished = ?
               WHERE run_id = ? AND sequence = ? AND candidate_revision = ? AND finished = 0""",
            (next_revision, int(kind == "stopped"), run_id, expected_sequence, candidate_revision),
        )
        if updated.rowcount != 1:
            raise ContractViolation("REPAIR_RUN_OR_CANDIDATE_CHANGED")
        event = {
            "kind": kind,
            "recorded_at": datetime.now(UTC).isoformat(),
            "candidate_revision": next_revision or None,
            "payload": payload,
        }
        self._db.execute(
            "INSERT INTO repair_events VALUES (?, ?, ?)",
            (run_id, expected_sequence + 1, dumps(event, sort_keys=True)),
        )

    def repair_run(self, run_id: str) -> dict[str, JsonValue]:
        row = self._one(
            "SELECT payload, case_id, finished FROM repair_runs WHERE run_id = ?", run_id,
        )
        events = [
            loads(event["payload"]) for event in self._db.execute(
                "SELECT payload FROM repair_events WHERE run_id = ? ORDER BY sequence", (run_id,),
            )
        ]
        return {
            "run_id": run_id,
            "case_id": row["case_id"],
            "state": "FINISHED" if row["finished"] else "INCOMPLETE",
            "input": loads(row["payload"]),
            "events": events,
        }

    def scoping_results(self, case_id: str) -> tuple[ScopingResult, ...]:
        """Read committed results from the existing diagnosis event log."""
        rows = self._db.execute(
            """SELECT json_extract(payload, '$.payload') AS result FROM diagnosis_events
               WHERE case_id = ? AND json_extract(payload, '$.kind') = 'scoping_result'
               ORDER BY sequence""",
            (case_id,),
        )
        results = []
        for row in rows:
            result = loads(row["result"])
            legacy_fields = (result.pop("candidates", ()), result.pop("suggested_next_steps", ()))
            if any(legacy_fields):
                raise ContractViolation(
                    "LEGACY_SCOPING_RESULT_UNSUPPORTED: use the original Git revision to inspect this Case"
                )
            results.append(ScopingResult.model_validate({
                key: value for key, value in result.items()
                if key not in {
                    "parent_action_id", "role", "remaining_llm_calls", "task_revision", "epochs",
                    "primitive", "task_type",
                }
            }))
        return tuple(results)

    def findings(self, case_id: str) -> tuple[VerificationFinding, ...]:
        rows = self._db.execute(
            "SELECT payload FROM findings WHERE case_id = ? ORDER BY rowid", (case_id,)
        )
        return tuple(VerificationFinding.model_validate_json(row["payload"]) for row in rows)

    def create_network_view(self, case_id: str) -> None:
        self._db.execute("INSERT INTO network_views VALUES (?, 0)", (case_id,))

    def append_topology_discoveries(
        self, case_id: str, records: Sequence[DiscoveryRecord], *, expected_revision: int,
    ) -> None:
        if not records:
            return
        if any(record.revision != expected_revision + 1 for record in records):
            raise ContractViolation("DISCOVERY_REVISION_MISMATCH")
        result = self._db.execute(
            "UPDATE network_views SET revision = revision + 1 WHERE case_id = ? AND revision = ?",
            (case_id, expected_revision),
        )
        _check_cas(result.rowcount, "NETWORK_VIEW", case_id)
        self._db.executemany(
            "INSERT INTO topology_discoveries VALUES (?, ?, ?)",
            ((case_id, record.ref, record.model_dump_json()) for record in records),
        )

    def register_relations(
        self, case_id: str, relations: Sequence[NetworkRelation], *, expected_revision: int
    ) -> RelationRegistration:
        if expected_revision < 0:
            raise ContractViolation("expected Network View revision must be non-negative")
        current = self.network_view(case_id)
        registered = register_relations(current, relations)
        if not registered.added:
            return registered
        result = self._db.execute(
            "UPDATE network_views SET revision = ? WHERE case_id = ? AND revision = ?",
            (registered.view.revision, case_id, expected_revision),
        )
        _check_cas(result.rowcount, "NETWORK_VIEW", case_id)
        self._db.executemany(
            "INSERT INTO network_relations VALUES (?, ?, ?)",
            (
                (case_id, relation.relation_id, relation.model_dump_json())
                for relation in registered.view.relations[len(current.relations) :]
            ),
        )
        return registered

    def budget(self, case_id: str, stage: str) -> tuple[int, BudgetLedger]:
        row = self._one(
            "SELECT revision, payload FROM budget_ledgers WHERE case_id = ? AND stage = ?",
            case_id,
            stage,
        )
        return row["revision"], _BUDGET.validate_json(row["payload"])

    def create_budget(self, case_id: str, stage: str, budget: BudgetLedger) -> None:
        self._db.execute(
            "INSERT INTO budget_ledgers VALUES (?, ?, 0, ?)",
            (case_id, stage, _budget_payload(budget)),
        )

    def replace_budget(
        self, case_id: str, stage: str, budget: BudgetLedger, *, expected_revision: int
    ) -> None:
        revision, current = self.budget(case_id, stage)
        identity = f"{case_id}/{stage}"
        _check_cas(int(revision == expected_revision), "BUDGET", identity)
        payload = _budget_payload(budget)
        if current == budget:
            return
        _check_budget_successor(current, budget)
        result = self._db.execute(
            """UPDATE budget_ledgers SET revision = revision + 1, payload = ?
               WHERE case_id = ? AND stage = ? AND revision = ?""",
            (payload, case_id, stage, expected_revision),
        )
        _check_cas(result.rowcount, "BUDGET", identity)

    def extend_verification_budget(
        self, case_id: str, limits: Mapping[BudgetResource, int], *, expected_revision: int,
    ) -> None:
        """Apply a trusted operator's cumulative limit increase to a settled Case."""
        revision, current = self.budget(case_id, "VERIFICATION")
        _check_cas(int(revision == expected_revision), "BUDGET", f"{case_id}/VERIFICATION")
        if self.get(case_id).status is not CaseStatus.ABSTAINED or current.reservations:
            raise ContractViolation("BUDGET_EXTENSION_REQUIRES_SETTLED_CASE")
        if not limits or any(value <= current.limits.get(key, 0) for key, value in limits.items()):
            raise ContractViolation("BUDGET_EXTENSION_REQUIRES_INCREASE")
        updated = replace(current, limits=current.limits | dict(limits))
        self._db.execute(
            """UPDATE budget_ledgers SET revision = revision + 1, payload = ?
               WHERE case_id = ? AND stage = 'VERIFICATION' AND revision = ?""",
            (_budget_payload(updated), case_id, expected_revision),
        )
        self.append_diagnosis_event(case_id, len(self.diagnosis_events(case_id)) + 1, {
            "kind": "verification_budget_extended",
            "recorded_at": datetime.now(UTC).isoformat(),
            "payload": {
                "previous_revision": revision,
                "limits": {resource.value: amount for resource, amount in limits.items()},
            },
        })

    def create_discovery_binding(self, case_id: str, binding: DiscoveryBinding) -> None:
        self._db.execute(
            "INSERT INTO discovery_bindings VALUES (?, ?)", (case_id, binding.model_dump_json())
        )

    def discovery_binding(self, case_id: str) -> DiscoveryBinding | None:
        row = self._db.execute(
            "SELECT payload FROM discovery_bindings WHERE case_id = ?", (case_id,)
        ).fetchone()
        return None if row is None else DiscoveryBinding.model_validate_json(row["payload"])

    def register_action(self, action: DiscoveryAction) -> None:
        self._db.execute(
            "INSERT INTO discovery_actions VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (action.case_id, action.action_id, action.model_dump_json()),
        )
        row = self._one(
            "SELECT payload FROM discovery_actions WHERE case_id = ? AND action_id = ?",
            action.case_id,
            action.action_id,
        )
        if DiscoveryAction.model_validate_json(row["payload"]) != action:
            raise ContractViolation(f"DISCOVERY_ACTION_CONFLICT: {action.action_id}")

    def create_discovery_attempt(self, attempt: DiscoveryAttemptRecord) -> None:
        self._db.execute(
            "INSERT INTO discovery_attempts VALUES (?, ?, ?, ?, ?, ?)",
            (
                attempt.case_id,
                attempt.attempt_id,
                attempt.action_id,
                attempt.status,
                attempt.lease_token,
                attempt.model_dump_json(),
            ),
        )

    def discovery_attempt(self, case_id: str, attempt_id: str) -> DiscoveryAttemptRecord | None:
        row = self._db.execute(
            "SELECT payload FROM discovery_attempts WHERE case_id = ? AND attempt_id = ?",
            (case_id, attempt_id),
        ).fetchone()
        return None if row is None else DiscoveryAttemptRecord.model_validate_json(row["payload"])

    def discovery_attempts(
        self, case_id: str, *, in_flight: bool = False
    ) -> tuple[DiscoveryAttemptRecord, ...]:
        rows = self._db.execute(
            """SELECT payload FROM discovery_attempts WHERE case_id = ? AND
               (NOT ? OR status IN ('RESERVED', 'RUNNING')) ORDER BY rowid""",
            (case_id, in_flight),
        )
        return tuple(DiscoveryAttemptRecord.model_validate_json(row["payload"]) for row in rows)

    def transition_discovery_attempt(
        self, attempt: DiscoveryAttemptRecord, status: DiscoveryAttemptStatus
    ) -> None:
        transitions = {
            DiscoveryAttemptStatus.RESERVED: {
                DiscoveryAttemptStatus.RUNNING,
                DiscoveryAttemptStatus.RELEASED,
            },
            DiscoveryAttemptStatus.RUNNING: {
                DiscoveryAttemptStatus.COMMITTED,
                DiscoveryAttemptStatus.UNCERTAIN,
            },
        }
        if status not in transitions.get(attempt.status, set()):
            raise ContractViolation(f"ILLEGAL_DISCOVERY_ATTEMPT_TRANSITION: {attempt.attempt_id}")
        updated = attempt.model_copy(update={"status": status})
        result = self._db.execute(
            """UPDATE discovery_attempts SET status = ?, payload = ?
               WHERE case_id = ? AND attempt_id = ? AND status = ? AND lease_token = ?""",
            (
                status,
                updated.model_dump_json(),
                attempt.case_id,
                attempt.attempt_id,
                attempt.status,
                attempt.lease_token,
            ),
        )
        _check_cas(result.rowcount, "DISCOVERY_ATTEMPT", attempt.attempt_id)

    def executions(self, case_id: str) -> tuple[DiscoveryExecution, ...]:
        rows = self._db.execute(
            """SELECT e.payload AS execution, o.payload AS observation
               FROM discovery_executions e JOIN observations o USING (case_id, observation_id)
               WHERE e.case_id = ? ORDER BY e.rowid""",
            (case_id,),
        )
        return tuple(_discovery_execution(row) for row in rows)

    def append_execution(self, execution: DiscoveryExecution) -> None:
        request = execution.admission.request
        observation = execution.observation
        if request is None or observation is None or not observation.matches_request(request):
            raise ContractViolation("a discovery execution must reference a matching observation")
        existing = self.execution(request.case_id, request.request_id)
        if existing is not None:
            if existing != execution:
                raise ContractViolation(f"conflicting discovery request ID: {request.request_id}")
            return
        row = self._one(
            "SELECT payload FROM observations WHERE case_id = ? AND observation_id = ?",
            observation.case_id,
            observation.observation_id,
        )
        if ObservationRecord.model_validate_json(row["payload"]) != observation:
            raise ContractViolation(f"conflicting observation ID: {observation.observation_id}")
        try:
            self._db.execute(
                "INSERT INTO discovery_executions VALUES (?, ?, ?, ?)",
                (
                    request.case_id,
                    request.request_id,
                    observation.observation_id,
                    execution.model_dump_json(exclude={"observation"}),
                ),
            )
        except IntegrityError as exc:
            raise ContractViolation(
                f"observation already linked to an execution: {observation.observation_id}"
            ) from exc

    def execution(self, case_id: str, request_id: str) -> DiscoveryExecution | None:
        row = self._db.execute(
            """SELECT e.payload AS execution, o.payload AS observation
               FROM discovery_executions e JOIN observations o USING (case_id, observation_id)
               WHERE e.case_id = ? AND e.request_id = ?""",
            (case_id, request_id),
        ).fetchone()
        return None if row is None else _discovery_execution(row)

    def inventory(self, case_id: str, source_ref: str) -> AttestedInventory | None:
        row = self._db.execute(
            "SELECT payload FROM case_inventories WHERE case_id = ? AND source_ref = ?",
            (case_id, source_ref),
        ).fetchone()
        return None if row is None else AttestedInventory.model_validate_json(row["payload"])

    def inventories(self, case_id: str) -> tuple[AttestedInventory, ...]:
        rows = self._db.execute(
            "SELECT payload FROM case_inventories WHERE case_id = ? ORDER BY source_ref",
            (case_id,),
        )
        return tuple(AttestedInventory.model_validate_json(row["payload"]) for row in rows)

    def append_inventory(self, case_id: str, inventory: AttestedInventory) -> None:
        self._db.execute(
            "INSERT INTO case_inventories VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (case_id, inventory.source_ref, inventory.model_dump_json()),
        )
        if self.inventory(case_id, inventory.source_ref) != inventory:
            raise ContractViolation(f"conflicting inventory source: {inventory.source_ref}")

    def append_discovery_event(self, case_id: str, event: DiscoveryProgressEvent) -> None:
        self._db.execute(
            "INSERT INTO discovery_progress_events VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (case_id, event.request_id, event.model_dump_json()),
        )
        row = self._one(
            "SELECT payload FROM discovery_progress_events WHERE case_id = ? AND request_id = ?",
            case_id,
            event.request_id,
        )
        if DiscoveryProgressEvent.model_validate_json(row["payload"]) != event:
            raise ContractViolation(f"conflicting discovery progress event: {event.request_id}")

    def discovery_events(self, case_id: str) -> tuple[DiscoveryProgressEvent, ...]:
        rows = self._db.execute(
            "SELECT payload FROM discovery_progress_events WHERE case_id = ? ORDER BY rowid",
            (case_id,),
        )
        return tuple(DiscoveryProgressEvent.model_validate_json(row["payload"]) for row in rows)

    def pending_discovery_events(
        self, case_id: str, consumer_id: str, *, limit: int
    ) -> tuple[DiscoveryProgressEvent, ...]:
        rows = self._db.execute(
            """SELECT e.payload FROM discovery_progress_events AS e
               WHERE e.case_id = ? AND NOT EXISTS (
                   SELECT 1 FROM discovery_event_receipts AS r
                   WHERE r.case_id = e.case_id AND r.request_id = e.request_id AND r.consumer_id = ?
               ) ORDER BY e.rowid LIMIT ?""",
            (case_id, consumer_id, limit),
        )
        return tuple(DiscoveryProgressEvent.model_validate_json(row["payload"]) for row in rows)

    def acknowledge_discovery_event(self, case_id: str, consumer_id: str, request_id: str) -> None:
        self._db.execute(
            """INSERT INTO discovery_event_receipts VALUES (?, ?, ?, ?)
               ON CONFLICT (case_id, consumer_id, request_id) DO NOTHING""",
            (case_id, consumer_id, request_id, datetime.now(UTC).isoformat()),
        )

    def append_discovery_round(self, case_id: str, record: DiscoveryRoundRecord) -> None:
        self._db.execute(
            "INSERT INTO discovery_rounds VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (case_id, record.round_number, record.model_dump_json()),
        )
        row = self._one(
            "SELECT payload FROM discovery_rounds WHERE case_id = ? AND round_number = ?",
            case_id,
            record.round_number,
        )
        if DiscoveryRoundRecord.model_validate_json(row["payload"]) != record:
            raise ContractViolation(f"conflicting discovery round: {record.round_number}")

    def discovery_rounds(self, case_id: str) -> tuple[DiscoveryRoundRecord, ...]:
        rows = self._db.execute(
            "SELECT payload FROM discovery_rounds WHERE case_id = ? ORDER BY round_number",
            (case_id,),
        )
        return tuple(DiscoveryRoundRecord.model_validate_json(row["payload"]) for row in rows)


def _discovery_execution(row: Row) -> DiscoveryExecution:
    return DiscoveryExecution.model_validate(
        {
            **loads(row["execution"]),
            "observation": ObservationRecord.model_validate_json(row["observation"]),
        }
    )


def _enable_wal(db: Connection) -> None:
    # The journal-mode transition can return SQLITE_BUSY before the busy handler runs.
    deadline = monotonic() + _BUSY_TIMEOUT_SECONDS
    while True:
        try:
            if db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                raise ContractViolation("could not enable WAL for the SQLite domain database")
            return
        except OperationalError as exc:
            if exc.sqlite_errorcode not in {SQLITE_BUSY, SQLITE_LOCKED} or monotonic() >= deadline:
                raise
            sleep(0.02)


def _budget_payload(budget: BudgetLedger) -> str:
    # Re-run the domain ledger's validation before serializing its mutable dictionaries.
    return _BUDGET.dump_json(replace(budget)).decode()


def _check_budget_successor(current: BudgetLedger, updated: BudgetLedger) -> None:
    if (
        current.limits != updated.limits
        or any(updated.planned.get(key) != amounts for key, amounts in current.planned.items())
        or any(updated.completed.get(key) != amounts for key, amounts in current.completed.items())
        or not current.released <= updated.released
    ):
        raise ContractViolation("budget limits and existing ledger entries are immutable")
    used = dict(current.used)
    for key in updated.completed.keys() - current.completed.keys():
        for resource, amount in updated.completed[key].items():
            used[resource] = used.get(resource, 0) + amount
    if any(used.get(resource, 0) != updated.used.get(resource, 0) for resource in BudgetResource):
        raise ContractViolation("budget usage must match new settlements")


def _next_revision(revision: int, expected: int) -> None:
    if expected < 0 or revision != expected + 1:
        raise ContractViolation("replacement revision must be expected_revision + 1")


def _check_cas(affected: int, entity: str, identity: str) -> None:
    if affected != 1:
        raise ContractViolation(f"{entity}_REVISION_CONFLICT: {identity}")
