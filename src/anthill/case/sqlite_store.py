"""File-backed domain repositories sharing one SQLite transaction."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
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
from anthill.case.inventory import AttestedInventory
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.sqlite_schema import SCHEMA, SCHEMA_VERSION
from anthill.contracts.case import CaseRecord
from anthill.contracts.communication import (
    AgentEndpoint,
    CommunicationAction,
    CommunicationEnvelope,
    ReportEnvelope,
    RequestEnvelope,
    VerificationReportPayload,
    VerificationRequestPayload,
    communication_message_id,
    root_task_ref,
)
from anthill.contracts.enums import BudgetResource, CaseStatus, DiagnosisDecision
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.observations import ObservationRecord, OutputStream, RawOutputRef
from anthill.contracts.relations import TopologyEdge, TopologyNode
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.scoping import ScopingResult
from anthill.evidence.ledger import EvidenceInvalidation
from anthill.network.context import TopologyPool
from anthill.network.raw_outputs import (
    RawOutputError,
    RawOutputStore,
    RawOutputWindow,
    RawSearchPage,
)

_BUDGET = TypeAdapter(BudgetLedger)
_COMMUNICATION = TypeAdapter(CommunicationEnvelope)
_BUSY_TIMEOUT_SECONDS = 5


class SQLiteDomainStore:
    """Open or initialize a supported domain database, with one connection per transaction.

    Repository calls are synchronous like the existing CaseRepository port.
    Keep transaction blocks short and perform external calls outside them.
    """

    def __init__(self, path: str | Path, *, read_only: bool = False) -> None:
        self.path = Path(path).resolve()
        self.read_only = read_only
        if read_only or self.path.is_file():
            # Compatibility check without changing the journal mode or creating sidecars.
            location = self.path.as_uri() + "?mode=ro&immutable=1"
            # An older store can have its entire schema in an uncheckpointed WAL.
            wal = self.path.with_name(f"{self.path.name}-wal")
            with closing(connect(location, uri=True)) as db:
                _schema_version(db, allow_empty=not read_only and not wal.exists())
        if read_only:
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if _schema_version(db, allow_empty=True) == 0:
                    for statement in SCHEMA.strip().rstrip(";").split(";"):
                        db.execute(statement)
                    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            _enable_wal(db)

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
            CaseStatus.CREATED: {CaseStatus.CREATED, CaseStatus.RUNNING, CaseStatus.STOPPED, CaseStatus.FAILED},
            CaseStatus.RUNNING: {
                CaseStatus.RUNNING, CaseStatus.COMPLETED, CaseStatus.ABSTAINED,
                CaseStatus.STOPPED, CaseStatus.FAILED,
            },
        }
        if case.status not in transitions.get(current.status, set()):
            raise ContractViolation(f"ILLEGAL_CASE_TRANSITION: {current.status} -> {case.status}")
        if case.diagnosis_result is not None or case.status in {CaseStatus.COMPLETED, CaseStatus.ABSTAINED}:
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
        expected_status = {
            DiagnosisDecision.CONCLUDE: CaseStatus.COMPLETED,
            DiagnosisDecision.PARTIAL: CaseStatus.COMPLETED,
            DiagnosisDecision.ABSTAIN: CaseStatus.ABSTAINED,
        }.get(result.proposal.decision) if result else None
        if (current.status is not CaseStatus.RUNNING or case.status is not expected_status
            or result is None or result.case_id != case.case_id
            or result.case_revision != case.revision
            or result.proposal.case_revision != expected_revision
            or result.proposal.scope_revision != self.scope(case.case_id).revision
        ):
            raise ContractViolation("INVALID_FORMAL_CONCLUSION_COMMIT")
        payload = audit.get("payload")
        if (
            audit.get("kind") != "diagnosis_turn" or not isinstance(payload, dict)
            or payload.get("proposal") != result.proposal.model_dump(mode="json")
            or payload.get("host_admission") != result.host_admission
            or result.action_identity != (payload.get("invocation"), payload.get("tool_call_id"))
            or not result.action_digest or payload.get("action_digest") != result.action_digest
        ):
            raise ContractViolation("DECISION_AUDIT_MISMATCH")
        versions = {item.evidence_id: item.version for item in self.evidence(case.case_id)}
        if any(versions.get(ref) != version for ref, version in result.evidence_versions.items()):
            raise ContractViolation("DECISION_EVIDENCE_CHANGED")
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

    def material_index(self, case_id: str) -> dict[str, str]:
        return {f'E{row["ordinal"]}': row["material_ref"] for row in self._db.execute(
            "SELECT ordinal, material_ref FROM material_names WHERE case_id = ?", (case_id,),
        )}

    def material_names(self, case_id: str, refs: list[str]) -> dict[str, str]:
        """Allocate immutable presentation names in the caller's immediate transaction."""
        names = {ref: name for name, ref in self.material_index(case_id).items()}
        ordinal = max((int(name[1:]) for name in names.values()), default=0)
        for ref in refs:
            if ref not in names:
                ordinal += 1
                self._db.execute("INSERT INTO material_names VALUES (?, ?, ?)", (case_id, ordinal, ref))
                names[ref] = f"E{ordinal}"
        return names

    def material_watermarks(self, case_id: str) -> tuple[int, ...]:
        """Identify appends to the existing immutable material and invalidation tables."""
        return tuple(self._db.execute(
            """SELECT
                 (SELECT coalesce(max(rowid), 0) FROM observations WHERE case_id = :case),
                 (SELECT coalesce(max(rowid), 0) FROM evidence WHERE case_id = :case),
                 (SELECT coalesce(max(rowid), 0) FROM evidence_invalidations WHERE case_id = :case),
                 (SELECT coalesce(max(rowid), 0) FROM evidence_spans WHERE case_id = :case)""",
            {"case": case_id},
        ).fetchone())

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

    def span(
        self, case_id: str, span_id: str, *, include_delivered: bool = False,
    ) -> EvidenceSpan | None:
        row = self._db.execute(
            "SELECT payload FROM evidence_spans WHERE case_id = ? AND span_id = ?",
            (case_id, span_id),
        ).fetchone()
        if row is not None:
            return EvidenceSpan.model_validate_json(row["payload"])
        if not include_delivered:
            return None
        delivery = self._db.execute(
            """SELECT json_extract(payload, '$.payload') AS content
            FROM diagnosis_events
            WHERE case_id = ?
              AND json_extract(payload, '$.kind') = 'evidence_window_delivered'
              AND json_extract(payload, '$.payload.evidence_ref') = ?
            ORDER BY sequence DESC LIMIT 1""",
            (case_id, span_id),
        ).fetchone()
        if delivery is None:
            return None
        entry = loads(delivery["content"])
        return EvidenceSpan(
            span_id=span_id, observation_id=entry["observation_id"], stream=entry["stream"],
            start_byte=entry["start_byte"], end_byte=entry["end_byte"],
            blob_digest=entry["blob_digest"], slice_digest=entry["slice_digest"],
            retained_by=entry["actor"], receipt_id=entry["receipt_id"],
        )

    def spans(self, case_id: str, *, limit: int = 12) -> tuple[EvidenceSpan, ...]:
        rows = self._db.execute(
            "SELECT payload FROM evidence_spans WHERE case_id = ? ORDER BY rowid DESC LIMIT ?",
            (case_id, limit),
        )
        return tuple(EvidenceSpan.model_validate_json(row["payload"]) for row in rows)

    def retain_span(self, case_id: str, span: EvidenceSpan) -> tuple[EvidenceSpan, bool]:
        if span.end_byte - span.start_byte > 2048:
            raise ContractViolation("SPAN_RETENTION_LIMIT")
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

    def communication(
        self, case_id: str, message_id: str, *, receiver: AgentEndpoint,
    ) -> CommunicationEnvelope | None:
        """Read the named authoritative record for one actual receiver.

        This lookup is not disclosure authorization or proof of delivery.
        """
        row = self._db.execute(
            """SELECT payload FROM communication_envelopes
               WHERE case_id = ? AND message_id = ? AND receiver_role = ?""",
            (case_id, message_id, receiver.role),
        ).fetchone()
        return _COMMUNICATION.validate_json(row["payload"]) if row is not None else None

    def communication_sent(
        self, case_id: str, message_id: str, *, sender: AgentEndpoint,
    ) -> CommunicationEnvelope | None:
        """Lookup for Host deduplication by original actor, not recipient delivery."""
        row = self._db.execute(
            """SELECT payload FROM communication_envelopes
               WHERE case_id = ? AND message_id = ? AND sender_role = ?""",
            (case_id, message_id, sender.role),
        ).fetchone()
        return _COMMUNICATION.validate_json(row["payload"]) if row is not None else None

    def append_communication(
        self, envelope: CommunicationEnvelope, *, action: CommunicationAction,
    ) -> CommunicationEnvelope:
        """Commit a Host-authorized action in the caller's domain transaction."""
        envelope = _COMMUNICATION.validate_json(envelope.model_dump_json())
        case_id = envelope.case_ref
        if envelope.message_id != communication_message_id(
            envelope.primitive, case_id, envelope.sender, action,
        ):
            raise ContractViolation("COMMUNICATION_ACTION_ID_MISMATCH")
        existing = self._db.execute(
            "SELECT payload FROM communication_envelopes WHERE case_id = ? AND message_id = ?",
            (case_id, envelope.message_id),
        ).fetchone()
        if existing is not None:
            saved = _COMMUNICATION.validate_json(existing["payload"])
            if saved != envelope:
                raise ContractViolation("COMMUNICATION_ACTION_CONFLICT")
            return saved
        case = self.get(case_id)
        scope = self.scope(case_id)
        if envelope.task_ref != root_task_ref(case_id, case.task.revision):
            raise ContractViolation("COMMUNICATION_TASK_MISMATCH")
        if (
            case.status is not CaseStatus.RUNNING
            or case.revision != envelope.case_revision
            or scope.revision != envelope.scope_revision
            or scope.task_contract_revision != case.task.revision
        ):
            raise ContractViolation("COMMUNICATION_ACCEPTANCE_CONTEXT_CHANGED")
        if isinstance(envelope, RequestEnvelope) and envelope.sender.role == "diagnosis.verifier":
            assert envelope.correlation_ref is not None
            parent = self.communication(case_id, envelope.correlation_ref, receiver=envelope.sender)
            if (
                not isinstance(parent, RequestEnvelope)
                or not isinstance(parent.payload, VerificationRequestPayload)
                or parent.task_ref != envelope.task_ref
                or not any(
                    event["kind"] == "verification_assignment"
                    and isinstance(event["payload"], dict)
                    and event["payload"].get("request_ref") == parent.message_id
                    for event in self.diagnosis_events(case_id)
                )
            ):
                raise ContractViolation("COMMUNICATION_PARENT_REQUEST_MISMATCH")
        if isinstance(envelope, ReportEnvelope):
            request = self.communication(case_id, envelope.correlation_ref, receiver=envelope.sender)
            if (
                not isinstance(request, RequestEnvelope)
                or request.sender != envelope.receiver
                or request.task_ref != envelope.task_ref
                or request.payload.kind != envelope.payload.kind
            ):
                raise ContractViolation("COMMUNICATION_REQUEST_MISMATCH")
            if isinstance(envelope.payload, VerificationReportPayload):
                assert isinstance(request.payload, VerificationRequestPayload)
                if envelope.payload.request_ref != request.message_id or not any(
                    event["kind"] == "verification_assignment"
                    and isinstance(event["payload"], dict)
                    and event["payload"].get("request_ref") == request.message_id
                    and event["payload"].get("assignment_ref") == envelope.payload.assignment_ref
                    for event in self.diagnosis_events(case_id)
                ):
                    raise ContractViolation("COMMUNICATION_VERIFICATION_GOAL_MISMATCH")
        self._db.execute(
            """INSERT INTO communication_envelopes (
                case_id, message_id, primitive, sender_role, receiver_role,
                invocation, call_id, correlation_ref, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                case_id, envelope.message_id, envelope.primitive,
                envelope.sender.role,
                envelope.receiver.role,
                action.invocation, action.call_id, envelope.correlation_ref,
                envelope.model_dump_json(),
            ),
        )
        return envelope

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
                    "primitive", "task_type", "handoff_mode",
                }
            }))
        return tuple(results)


    def topology(self, case_id: str) -> TopologyPool:
        self._one("SELECT case_id FROM cases WHERE case_id = ?", case_id)
        nodes = self._db.execute(
            "SELECT node_id, payload FROM topology_nodes WHERE case_id = ? ORDER BY node_id",
            (case_id,),
        )
        edges = self._db.execute(
            "SELECT edge_id, source_id, target_id, payload FROM topology_edges "
            "WHERE case_id = ? ORDER BY edge_id",
            (case_id,),
        )
        edge_rows = {}
        for row in edges:
            edge = TopologyEdge.model_validate_json(row["payload"])
            if row["source_id"] != edge.source or row["target_id"] != (
                edge.target if isinstance(edge.target, str) else None
            ):
                raise ContractViolation("TOPOLOGY_ENDPOINT_STORAGE_MISMATCH")
            edge_rows[row["edge_id"]] = edge
        return TopologyPool(
            case_id=case_id,
            nodes={row["node_id"]: TopologyNode.model_validate_json(row["payload"]) for row in nodes},
            edges=edge_rows,
        )

    def replace_topology(self, before: TopologyPool, after: TopologyPool) -> None:
        """Persist a validated graph delta inside the caller's Case transaction."""
        if before.case_id != after.case_id or self.topology(after.case_id) != before:
            raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")
        after.validate_graph()
        case_id = after.case_id
        self._db.executemany(
            "DELETE FROM topology_edges WHERE case_id = ? AND edge_id = ?",
            ((case_id, ref) for ref in before.edges.keys() - after.edges.keys()),
        )
        self._db.executemany(
            "DELETE FROM topology_nodes WHERE case_id = ? AND node_id = ?",
            ((case_id, ref) for ref in before.nodes.keys() - after.nodes.keys()),
        )
        self._db.executemany(
            """INSERT INTO topology_nodes VALUES (?, ?, ?)
               ON CONFLICT(case_id, node_id) DO UPDATE SET payload = excluded.payload""",
            ((case_id, ref, node.model_dump_json()) for ref, node in after.nodes.items()
             if node != before.nodes.get(ref)),
        )
        self._db.executemany(
            """INSERT INTO topology_edges VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(case_id, edge_id) DO UPDATE SET payload = excluded.payload""",
            ((case_id, ref, edge.source, edge.target if isinstance(edge.target, str) else None,
              edge.model_dump_json())
             for ref, edge in after.edges.items() if edge != before.edges.get(ref)),
        )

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
        if self.get(case_id).status is not CaseStatus.STOPPED or current.reservations:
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

def _schema_version(db: Connection, *, allow_empty: bool) -> int:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return version
    if allow_empty and version == 0 and db.execute("SELECT 1 FROM sqlite_schema").fetchone() is None:
        return version
    raise ContractViolation(
        f"unsupported SQLite schema version {version}; expected {SCHEMA_VERSION}. "
        "Open historical Cases with their original Anthill version or use a new database path."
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
