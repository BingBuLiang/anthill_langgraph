"""File-backed domain repositories sharing one SQLite transaction."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from fcntl import LOCK_EX, LOCK_NB, flock
from hashlib import sha256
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

from anthill.case.records import CaseRecord, CaseStatus
from anthill.case.result import DiagnosisDecision
from anthill.contracts.base import strict_json
from anthill.contracts.errors import ContractViolation
from anthill.evidence.anchors import RawOutputWindow, capture_for, matches_binding
from anthill.evidence.observations import ObservationRecord, OutputStream, RawOutputRef
from anthill.evidence.pool import EvidenceSpan
from anthill.evidence.raw_outputs import (
    RawOutputError,
    RawOutputStore,
    RawSearchPage,
)
from anthill.host.budget import BudgetLedger
from anthill.host.policy import authorize_raw_stream
from anthill.infrastructure.storage.sqlite_schema import SCHEMA, SCHEMA_VERSION
from anthill.network.acquisition import AcquisitionResult
from anthill.network.inventory import AttestedInventory
from anthill.network.reads import ReadRequest
from anthill.topology.pool import Edge, Node, TopologyPool, canonical

_BUDGET = TypeAdapter(BudgetLedger)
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
            observation = tx.observation(case.case_id, observation_id)
        return authorize_raw_stream(case, current, observation, stream)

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
        observation_window: bool = False,
        account: Callable[[int], None] | None = None,
    ) -> RawOutputWindow:
        """Read material resolved through a trusted Case and committed Observation."""
        _, ref = self.authorized_raw_ref(case, observation_id, stream)
        outputs = self.raw_outputs(case.case_id)
        if byte_range is not None and line is None and before == after == 0:
            window = outputs.read_range(
                ref.digest, ref.captured_bytes, *byte_range,
                observation_window=observation_window, account=account,
            )
        elif line is not None and byte_range is None:
            window = outputs.read_lines(
                ref.digest, ref.captured_bytes, line, before=before, after=after,
                observation_window=observation_window, account=account,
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
                ref.digest for row in tx.observations(case_id) for ref in row.outputs
            }
            referenced.update(
                result.http_body_capture.digest
                for row in tx.observations(case_id)
                if (result := tx.acquisition(case_id, row.observation_id)) is not None
                and result.http_body_capture is not None
            )
        return candidates - referenced

    @contextmanager
    def exclusive_execution(self, case_id: str) -> Iterator[None]:
        """Exclude concurrent schedulers. The kernel releases this lock even after a crash."""
        key = sha256(case_id.encode()).hexdigest()
        path = self.path.with_name(f".{self.path.name}.{key}.lock")
        with path.open("ab") as lock:
            try:
                flock(lock, LOCK_EX | LOCK_NB)
            except BlockingIOError as exc:
                raise ContractViolation("EXECUTION_ALREADY_RUNNING") from exc
            yield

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

    def raw_outputs(self, case_id: str) -> RawOutputStore:
        if self._raw_for is None:
            raise ContractViolation("ARCHIVE_UNAVAILABLE")
        return self._raw_for(case_id)

    @property
    def changes(self) -> int:
        """Connection-local mutation fence, including writes inside nested savepoints."""
        return self._db.total_changes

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
            "INSERT INTO cases(case_id, revision, payload) VALUES (?, 0, ?) ON CONFLICT(case_id) DO NOTHING",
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

    def saved_result(self, case_id, ref):
        row = self._db.execute(
            """SELECT payload FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.kind')='result_proposed'
               AND json_extract(payload,'$.ref')=?""", (case_id, ref),
        ).fetchone()
        return loads(row["payload"]) if row else None

    def save_result(self, case_id, actor, proposal, fingerprint, snapshot=None):
        # BEGIN IMMEDIATE serializes allocation. Result events are append-only.
        task_id = self.instances(case_id)[actor]["task_id"]
        row = self._db.execute(
            """SELECT payload FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.kind')='result_proposed'
               AND json_extract(payload,'$.task_id') IS ? AND json_extract(payload,'$.actor')=?
               AND json_extract(payload,'$.fingerprint')=?""", (case_id, task_id, actor, fingerprint),
        ).fetchone()
        if row:
            return loads(row["payload"])["ref"]
        number = self._one(
            """SELECT count(*)+1 AS n FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.kind')='result_proposed'""", case_id,
        )["n"]
        ref = f"R{number}"
        self.record(case_id, kind="result_proposed", ref=ref, actor=actor, task_id=task_id,
                    proposal=proposal, fingerprint=fingerprint, snapshot=snapshot)
        return ref

    def finish_digest(self, result, identity):
        """Bind the immutable selection to the exact recorded native call, including its note."""
        actor, reply, _ = self.turn(result.case_id, identity[0])
        names = {"finish_diagnosis"}
        if self.get(result.case_id).diagnosis_result is not None:
            names.add("finish")  # Audit pre-rename commits only.
        matches = [item for item in (reply or {}).get("tool_calls", ())
                   if item["id"] == identity[1] and item["function"]["name"] in names]
        if len(matches) != 1:
            raise ContractViolation("DIAGNOSIS_RESPONSE_AUDIT_MISMATCH")
        call = matches[0]
        try:
            selected = strict_json(call["function"]["arguments"])["results"]
            unique = list(dict.fromkeys(selected))
        except (ValueError, TypeError, KeyError) as error:
            raise ContractViolation("DIAGNOSIS_RESPONSE_AUDIT_MISMATCH") from error
        if not isinstance(selected, list) or unique != [row.result_id for row in result.results]:
            raise ContractViolation("DIAGNOSIS_RESPONSE_AUDIT_MISMATCH")
        # Preserve the original audit digest for pre-M1 selections.
        payload = result.model_dump(mode="json")
        if result.partial_reason is None and not result.unresolved:
            del payload["partial_reason"], payload["unresolved"]
        data = [actor, identity, call, payload]
        return sha256(dumps(data, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def stop_digest(actor, reason, result):
        data = [actor, reason, result.model_dump(mode="json")]
        return sha256(dumps(data, sort_keys=True).encode()).hexdigest()

    def stop(self, case_id, actor, reason, result, excluded, unresolved_ledger):
        """Bind Host delivery to the actual stop, without fabricating a native tool call."""
        current = self.get(case_id)
        if (current.status != CaseStatus.RUNNING or self.execution(case_id)[0] != actor
                or self.instances(case_id)[actor]["status"] != "DONE"):
            raise ContractViolation("INVALID_CASE_STOP")
        audit = {}
        if result is not None:
            if (result.case_id != case_id or result.case_revision != current.revision + 1
                    or result.partial_reason != reason or not result.results
                    or any(item.decision != DiagnosisDecision.CONCLUDE
                           or (self.saved_result(case_id, item.result_id) or {}).get("actor") != actor
                           for item in result.results)):
                raise ContractViolation("INVALID_FORMAL_CONCLUSION_COMMIT")
            audit["result_digest"] = self.stop_digest(actor, reason, result)
        self._replace_case(current.advance(CaseStatus.STOPPED, result=result), current.revision, current)
        outcome = {"CANCELLED": "CANCELLED", "TIMEOUT": "TIMEOUT"}.get(reason, "FAILED")
        self.record(case_id, kind="stopped", actor=actor, outcome=outcome, reason_code=reason,
                    finalized_by="HOST", excluded=excluded, unresolved_ledger=unresolved_ledger,
                    open_requests=list(self.relations(case_id)), **audit)

    def complete(self, case_id: str, actor: str, result, identity: tuple[str, str], *, excluded=None) -> None:
        """Commit the single domain result with its execution audit, never an independent copy."""
        current = self.get(case_id)
        expected_status = {
            DiagnosisDecision.CONCLUDE: CaseStatus.COMPLETED,
            DiagnosisDecision.PARTIAL: CaseStatus.COMPLETED,
            DiagnosisDecision.ABSTAIN: CaseStatus.ABSTAINED,
        }[result.decision]
        if (current.status is not CaseStatus.RUNNING or self.execution(case_id)[0] != actor
                or result.case_id != case_id or result.case_revision != current.revision + 1
                or any((self.saved_result(case_id, item.result_id) or {}).get("actor") != actor
                       for item in result.results)):
            raise ContractViolation("INVALID_FORMAL_CONCLUSION_COMMIT")
        if self.instances(case_id)[actor]["turn"] != identity[0]:
            raise ContractViolation("DECISION_AUDIT_MISMATCH")
        for ref, source in result.source_bindings.items():
            observation = self.observation(case_id, source.span.observation_id)
            if not matches_binding(case_id, ref, source, observation, self.span(case_id, ref)):
                raise ContractViolation("DECISION_EVIDENCE_CHANGED")
        digest = self.finish_digest(result, identity)
        completed = current.advance(expected_status, result=result)
        self._replace_case(completed, current.revision, current)
        self.record(case_id, kind="finished", outcome=expected_status.value, actor=actor,
                    turn=identity[0], tool_call_id=identity[1], action_digest=digest,
                    finalized_by="GDA", excluded=excluded or {})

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

    def register_observation(
        self, record: ObservationRecord, *, acquisition_id: str,
    ) -> ObservationRecord:
        """Bind a stable adapter acquisition identity to one immutable observation."""
        if not acquisition_id:
            raise ContractViolation("OBSERVATION_ACQUISITION_ID_REQUIRED")
        case_id = record.case_id
        old = self._db.execute(
            "SELECT payload FROM observations WHERE case_id=? AND acquisition_id=?",
            (case_id, acquisition_id),
        ).fetchone()
        if old:
            prior = ObservationRecord.model_validate_json(old["payload"])
            if prior != record.model_copy(update={"observation_id": prior.observation_id}):
                raise ContractViolation("OBSERVATION_ID_CONFLICT")
            return prior
        number = self._db.execute(
            "SELECT coalesce(max(CAST(substr(observation_id,2) AS INTEGER)),0)+1 FROM observations WHERE case_id=?", (case_id,),
        ).fetchone()[0]
        stored = record.model_copy(update={"observation_id": f"O{number}"})
        self.append_observation(stored)
        self._db.execute(
            "UPDATE observations SET acquisition_id=? WHERE case_id=? AND observation_id=?",
            (acquisition_id, case_id, stored.observation_id),
        )
        return stored

    def register_acquisition(self, request: ReadRequest, result: AcquisitionResult) -> ObservationRecord:
        """Commit an acquisition and its case-local observation in one transaction."""
        self.get(request.case_id)
        if result.request_id != request.request_id:
            raise ContractViolation("ACQUISITION_REQUEST_MISMATCH")
        if result.http_body_capture is not None and self._raw_for is not None:
            ref = result.http_body_capture
            try:
                self._raw_for(request.case_id).assert_archived(ref.digest, ref.captured_bytes)
            except RawOutputError as exc:
                raise ContractViolation("ACQUISITION_ARCHIVE_UNAVAILABLE") from exc
        row = self._db.execute(
            "SELECT acquisition_id, observation_id, payload FROM acquisitions "
            "WHERE case_id=? AND (acquisition_id=? OR request_id=?)",
            (request.case_id, result.acquisition_id, request.request_id),
        ).fetchall()
        if row:
            payload = loads(row[0]["payload"])
            if (len(row) != 1 or row[0]["acquisition_id"] != result.acquisition_id
                    or payload != {"request": request.model_dump(mode="json"),
                                   "result": result.model_dump(mode="json")}):
                raise ContractViolation("ACQUISITION_ID_CONFLICT")
            observation = self.observation(request.case_id, row[0]["observation_id"])
            if observation is None or observation != self._acquisition_observation(
                request, result, row[0]["observation_id"]
            ):
                raise ContractViolation("ACQUISITION_OBSERVATION_CONFLICT")
            return observation
        number = self._db.execute(
            "SELECT coalesce(max(CAST(substr(observation_id,2) AS INTEGER)),0)+1 "
            "FROM observations WHERE case_id=?", (request.case_id,),
        ).fetchone()[0]
        observation = self._acquisition_observation(request, result, f"O{number}")
        self.append_observation(observation)
        self._db.execute(
            "INSERT INTO acquisitions(case_id, acquisition_id, request_id, observation_id, payload) "
            "VALUES (?, ?, ?, ?, ?)",
            (request.case_id, result.acquisition_id, request.request_id,
             observation.observation_id, dumps({"request": request.model_dump(mode="json"),
                                                "result": result.model_dump(mode="json")})),
        )
        return observation

    @staticmethod
    def _acquisition_observation(
        request: ReadRequest, result: AcquisitionResult, observation_id: str,
    ) -> ObservationRecord:
        return ObservationRecord(
            observation_id=observation_id, case_id=request.case_id,
            device=request.device, command=request.command,
            origin=result.origin, status=result.status, collected_at=result.collected_at,
            outputs=result.outputs, error=result.error,
        )

    def acquisition(self, case_id: str, observation_id: str) -> AcquisitionResult | None:
        """Recover the immutable acquisition associated with a published observation."""
        row = self._db.execute(
            "SELECT payload FROM acquisitions WHERE case_id=? AND observation_id=?",
            (case_id, observation_id),
        ).fetchone()
        return AcquisitionResult.model_validate(loads(row["payload"])["result"]) if row else None

    def next_span_id(self, case_id: str) -> str:
        # Rows are append-only and BEGIN IMMEDIATE serializes writers.
        number = self._db.execute(
            "SELECT coalesce(max(CAST(substr(span_id,2) AS INTEGER)),0)+1 FROM evidence_spans WHERE case_id=?", (case_id,),
        ).fetchone()[0]
        return f"E{number}"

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

    def span(
        self, case_id: str, span_id: str,
    ) -> EvidenceSpan | None:
        row = self._db.execute(
            "SELECT payload FROM evidence_spans WHERE case_id = ? AND span_id = ?",
            (case_id, span_id),
        ).fetchone()
        if row is not None:
            return EvidenceSpan.model_validate_json(row["payload"])
        return None

    def observation_spans(self, case_id: str, observation_id: str) -> tuple[EvidenceSpan, ...]:
        rows = self._db.execute(
            "SELECT payload FROM evidence_spans WHERE case_id = ? AND observation_id = ?",
            (case_id, observation_id),
        )
        return tuple(EvidenceSpan.model_validate_json(row["payload"]) for row in rows)

    def spans(
        self, case_id: str, *, limit: int = 12, device: str | None = None, command: str | None = None
    ) -> tuple[EvidenceSpan, ...]:
        """Newest first, with exact optional filters. Use limit=-1 for the whole case."""
        rows = self._db.execute(
            "SELECT e.payload FROM evidence_spans e JOIN observations o "
            "ON o.case_id=e.case_id AND o.observation_id=e.observation_id "
            "WHERE e.case_id = ? "
            "AND (? IS NULL OR json_extract(o.payload, '$.device') = ?) "
            "AND (? IS NULL OR json_extract(o.payload, '$.command') = ?) ORDER BY e.rowid DESC LIMIT ?",
            (case_id, device, device, command, command, limit),
        )
        return tuple(EvidenceSpan.model_validate_json(row["payload"]) for row in rows)

    def retain_span(self, case_id: str, span: EvidenceSpan) -> tuple[EvidenceSpan, bool]:
        existing = self.span(case_id, span.span_id)
        if existing is not None and existing != span:
            raise ContractViolation("SPAN_CONTENT_CONFLICT")
        source = self.observation(case_id, span.observation_id)
        if source is None or source.case_id != case_id:
            raise ContractViolation("EVIDENCE_SPAN_INVALID")
        capture_for(source, span)
        if existing is not None:
            return existing, False
        duplicate = self._db.execute(
            "SELECT payload FROM evidence_spans WHERE case_id=? AND observation_id=? "
            "AND json_extract(payload, '$.stream')=? "
            "AND json_extract(payload, '$.start_line')=? AND json_extract(payload, '$.end_line')=?",
            (case_id, span.observation_id, span.stream, span.start_line, span.end_line),
        ).fetchone()
        if duplicate is not None:
            return EvidenceSpan.model_validate_json(duplicate["payload"]), False
        self._db.execute(
            "INSERT INTO evidence_spans VALUES (?, ?, ?, ?)",
            (case_id, span.span_id, span.observation_id, span.model_dump_json()),
        )
        return span, True

    def append_observation(self, record: ObservationRecord) -> None:
        self._require_archive_available(record)
        self._db.execute(
            "INSERT INTO observations(case_id, observation_id, payload) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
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
        """Verify archive bytes and their canonical index before committing a reference."""
        if self._raw_for is None:
            return
        archive = self._raw_for(record.case_id)
        for ref in record.outputs:
            try:
                archive.verify_index(ref.digest, ref.captured_bytes, ref.total_lines, ref.index_digest)
            except RawOutputError as exc:
                raise ContractViolation(
                    f"observation {record.observation_id} declares archived stream "
                    f"{ref.stream!r} but archive is not available: {exc}"
                ) from exc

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

    def diagnosis_event(self, case_id: str, sequence: int) -> dict[str, JsonValue] | None:
        row = self._db.execute(
            "SELECT payload FROM diagnosis_events WHERE case_id = ? AND sequence = ?",
            (case_id, sequence),
        ).fetchone()
        return loads(row["payload"]) if row is not None else None

    def cognition_events(self, case_id: str, task_id: str):
        rows = self._db.execute(
            """SELECT payload FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.task_id')=?
               AND json_extract(payload,'$.kind') IN ('cognition_committed','relation_retracted')
               ORDER BY sequence""", (case_id, task_id),
        )
        return tuple(loads(row["payload"]) for row in rows)

    def diagnosis_events(self, case_id: str) -> tuple[dict[str, JsonValue], ...]:
        rows = self._db.execute(
            "SELECT payload FROM diagnosis_events WHERE case_id = ? ORDER BY sequence",
            (case_id,),
        )
        return tuple(loads(row["payload"]) for row in rows)

    @contextmanager
    def savepoint(self):
        """Roll back a rejected action without losing the surrounding execution receipt."""
        self._db.execute("SAVEPOINT action")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK TO action")
            raise
        finally:
            self._db.execute("RELEASE action")

    def execution(self, case_id: str) -> tuple[str | None, dict | None]:
        row = self._one("SELECT owner, limits FROM cases WHERE case_id=?", case_id)
        return row["owner"], loads(row["limits"]) if row["limits"] else None

    def enter_finalization(self, case_id):
        self._db.execute(
            "UPDATE cases SET limits=json_set(limits, '$.phase', 'FINALIZING') WHERE case_id=?",
            (case_id,),
        )
        self.record(case_id, kind="phase_changed", phase="FINALIZING")

    def initialize_execution(self, case_id: str, owner: str, limits: dict) -> None:
        result = self._db.execute(
            "UPDATE cases SET owner=?, limits=? WHERE case_id=? AND owner IS NULL",
            (owner, dumps(limits, allow_nan=False), case_id),
        )
        _check_cas(result.rowcount, "ROOT_OWNER", case_id)

    def add_task(self, case_id: str, task_id: str, scope: tuple[str, ...]) -> None:
        self._db.execute(
            "INSERT INTO diagnostic_tasks(case_id, task_id, scope) VALUES (?,?,?)",
            (case_id, task_id, dumps(scope)),
        )

    def set_task_scope(self, case_id: str, task_id: str, scope: tuple[str, ...]) -> None:
        changed = self._db.execute(
            "UPDATE diagnostic_tasks SET scope=? WHERE case_id=? AND task_id=?",
            (dumps(scope), case_id, task_id),
        )
        _check_cas(changed.rowcount, "TASK_SCOPE", task_id)

    def tasks(self, case_id: str) -> dict[str, tuple[str, ...]]:
        return {row["task_id"]: tuple(loads(row["scope"])) for row in self._db.execute(
            "SELECT task_id, scope FROM diagnostic_tasks WHERE case_id=?", (case_id,),
        )}

    def create_ledger_item(self, case_id, task_id, device, feature=None, *, source,
                           question_key=None, definition=None):
        params = (case_id, task_id, device, feature, question_key)
        row = self._db.execute(
            """SELECT item_id FROM diagnostic_ledger WHERE case_id=? AND task_id=?
               AND device=? AND feature IS ? AND question_key IS ?""", params,
        ).fetchone()
        if row:
            return row["item_id"]
        # The case journal sequence is stable across replay and never recycled on deletion.
        seq = self._next_sequence(case_id)
        item_id = f"L{seq:03d}"
        self.append_diagnosis_event(case_id, seq, dict(
            kind="ledger_created", item_id=item_id, task_id=task_id, device=device,
            feature=feature, source=source, question_key=question_key, definition=definition or {},
        ))
        self._db.execute(
            """INSERT INTO diagnostic_ledger
               (case_id, task_id, device, feature, question_key, definition, item_id, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
            (*params, dumps(definition or {}), item_id),
        )
        return item_id

    def ensure_ledger_devices(self, case_id, task_id, devices):
        for device in sorted(set(devices)):
            self.create_ledger_item(case_id, task_id, device, source="DEVICE")

    def ensure_ledger_features(self, case_id, task_id, features):
        for device, feature in sorted(set(features)):
            self.create_ledger_item(case_id, task_id, device, feature, source="FEATURE")

    def upsert_ledger(self, case_id, task_id, items):
        for item in items:
            item_id = item.item_id or self.create_ledger_item(
                case_id, task_id, item.device, item.feature, source="GDA",
            )
            self._db.execute(
                """UPDATE diagnostic_ledger SET status=?1, refs=coalesce(?2,refs),
                   note=coalesce(?3,note) WHERE case_id=?4 AND task_id=?5 AND item_id=?6
                   AND (status<>?1 OR refs<>?2 OR note<>?3)""",
                (item.status, dumps(item.refs) if "refs" in item.model_fields_set else None,
                 item.note if "note" in item.model_fields_set else None, case_id, task_id, item_id),
            )

    def ledger_entries(self, case_id, task_id):
        rows = self._db.execute(
            """SELECT item_id, device, feature, status, refs, note, definition
               FROM diagnostic_ledger WHERE case_id=? AND task_id=?
               ORDER BY device, feature, question_key IS NOT NULL, rowid""", (case_id, task_id),
        )
        result = []
        for row in rows:
            entry = dict(row)
            entry.update(loads(entry.pop("definition")))
            entry["refs"] = loads(entry["refs"])
            result.append(entry)
        return result

    def add_instance(
        self, case_id: str, role: str, *, fingerprint: str,
        task_id: str | None = None, hypothesis_id: str | None = None,
    ) -> str:
        # Instances are retained for the Case lifetime. BEGIN IMMEDIATE serializes allocation.
        row = self._one(
            """INSERT INTO instances(case_id,agent_id,capability,task_id,hypothesis_id,
                                     status,ready,fingerprint)
               SELECT ?, 'A' || (COUNT(*)+1), ?, ?, ?, 'RUNNING', COALESCE(MAX(ready),0)+1, ?
               FROM instances WHERE case_id=? RETURNING agent_id""",
            case_id, role, task_id, hypothesis_id, fingerprint, case_id,
        )
        return row["agent_id"]

    def instances(self, case_id: str) -> dict[str, dict]:
        """The ready position is the FIFO; an interrupted turn stays at its head."""
        return {r["agent_id"]: dict(r) for r in self._db.execute(
            """SELECT i.*, m.turn FROM instances i LEFT JOIN model_turns m
               ON m.case_id=i.case_id AND m.actor=i.agent_id AND m.finished=0
               WHERE i.case_id=? ORDER BY i.ready NULLS LAST, i.rowid""", (case_id,),
        )}

    def change_status(self, case_id: str, actor: str, expected: str, status: str) -> bool:
        return bool(self._db.execute(
            """UPDATE instances SET status=?, ready=CASE WHEN ?='RUNNING' THEN
                   (SELECT COALESCE(MAX(ready),0)+1 FROM instances WHERE case_id=?) END
               WHERE case_id=? AND agent_id=? AND status=?""",
            (status, status, case_id, case_id, actor, expected),
        ).rowcount)

    def relations(self, case_id: str) -> dict[str, tuple[str, str]]:
        return {r["request_id"]: (r["caller"], r["callee"]) for r in self._db.execute(
            "SELECT request_id, caller, callee FROM open_requests WHERE case_id=? ORDER BY position",
            (case_id,),
        )}

    def active_request(self, case_id: str, actor: str) -> str | None:
        """The oldest open inbound request is the verifier's sole assignment."""
        row = self._db.execute(
            "SELECT request_id FROM open_requests WHERE case_id=? AND callee=? ORDER BY position LIMIT 1",
            (case_id, actor),
        ).fetchone()
        return row["request_id"] if row else None

    def open_request(self, case_id: str, request_id: str, caller: str, callee: str) -> None:
        self._db.execute("INSERT INTO open_requests(case_id, request_id, caller, callee) VALUES (?,?,?,?)",
                         (case_id, request_id, caller, callee))

    def reassign_request(self, case_id, request_id, expected_callee, new_callee):
        result = self._db.execute(
            "UPDATE open_requests SET callee=? WHERE case_id=? AND request_id=? AND callee=?",
            (new_callee, case_id, request_id, expected_callee),
        )
        _check_cas(result.rowcount, "OPEN_REQUEST", request_id)

    def request_transitions(self, case_id, request_id):
        rows = self._db.execute(
            """SELECT sequence, payload FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.request_id')=?
               AND json_extract(payload,'$.kind') IN ('request_reassigned','closed')
               ORDER BY sequence""", (case_id, request_id),
        )
        return [(r["sequence"], loads(r["payload"])) for r in rows]

    def close_request(self, case_id: str, request_id: str, callee: str) -> None:
        result = self._db.execute(
            "DELETE FROM open_requests WHERE case_id=? AND request_id=? AND callee=?",
            (case_id, request_id, callee),
        )
        _check_cas(result.rowcount, "OPEN_REQUEST", request_id)

    def handoff_count(self, case_id: str) -> int:
        return self._one(
            "SELECT COUNT(*) AS n FROM messages WHERE case_id=? AND primitive='HANDOFF'", case_id,
        )["n"]

    def transfer_owner(self, case_id: str, actor: str, target: str) -> None:
        result = self._db.execute(
            "UPDATE cases SET owner=? WHERE case_id=? AND owner=?", (target, case_id, actor),
        )
        _check_cas(result.rowcount, "ROOT_OWNER", actor)

    def next_request_id(self, case_id):
        # Serialized by the dispatch write transaction. Closed messages remain immutable.
        count = self._one("SELECT count(*) AS n FROM messages WHERE case_id=? AND primitive='REQUEST'",
                          case_id)["n"]
        return f"Q{count + 1}"

    def add_message(self, case_id, message_id, primitive, sender, receiver, payload, request_id=None):
        body = {k: v for k, v in payload.items() if k != "claim_basis" and v is not None}
        self._db.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?)",
            (case_id, message_id, primitive, sender, receiver, dumps(body, ensure_ascii=False),
             dumps(payload.get("claim_basis", {})), request_id),
        )

    def message(self, case_id: str, message_id: str, *, include_basis=False) -> dict:
        row = dict(self._one(
            "SELECT * FROM messages WHERE case_id=? AND message_id=?", case_id, message_id,
        ))
        row.update(loads(row.pop("content")))
        basis = row.pop("pins")
        if include_basis:
            row["claim_basis"] = loads(basis)
        return row

    def _next_sequence(self, case_id: str) -> int:
        return self._one(
            "SELECT COALESCE(MAX(sequence),0)+1 AS next FROM diagnosis_events WHERE case_id=?",
            case_id,
        )["next"]

    def record(self, case_id: str, **event) -> int:
        seq = self._next_sequence(case_id)
        self.append_diagnosis_event(case_id, seq, event)
        return seq

    def enqueue(self, case_id: str, actor: str, sequence: int) -> None:
        self._db.execute(
            "INSERT INTO inbox(case_id,recipient,sequence) VALUES (?,?,?)",
            (case_id, actor, sequence),
        )
        self.change_status(case_id, actor, "SUSPENDED", "RUNNING")

    def invocation(self, case_id: str, turn: str) -> dict:
        row = self._one(
            """SELECT payload FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.kind')='invoked'
               AND json_extract(payload,'$.turn')=?""", case_id, turn,
        )
        return loads(row["payload"])

    def turn_basis(self, case_id: str, turn: str) -> dict | None:
        return self.invocation(case_id, turn)["basis"]

    def pending(self, case_id: str, actor: str) -> list[tuple[int, dict]]:
        # Keep queued and cancelled REQUEST bodies out of every authorization path.
        active = self.active_request(case_id, actor)
        return [(r["sequence"], loads(r["payload"])) for r in self._db.execute(
            """SELECT i.sequence,e.payload FROM inbox i JOIN diagnosis_events e
               USING(case_id,sequence) JOIN instances a ON a.case_id=i.case_id AND a.agent_id=i.recipient
               LEFT JOIN messages m ON m.case_id=i.case_id
                    AND m.message_id=json_extract(e.payload,'$.message_id')
               WHERE i.case_id=? AND i.recipient=? AND i.confirmed IS NULL
               AND (a.hypothesis_id IS NULL OR m.primitive IS NOT 'REQUEST' OR m.message_id=?)
               AND (a.capability != 'diagnosis.scoping' OR m.primitive IS NOT 'REQUEST'
                    OR EXISTS (SELECT 1 FROM open_requests q WHERE q.case_id=i.case_id
                               AND q.request_id=m.message_id AND q.callee=i.recipient))
               ORDER BY (json_extract(e.payload,'$.kind')='retry'
                         AND json_extract(e.payload,'$.reason_code')='OUTPUT_TRUNCATED') DESC,
                        i.sequence""", (case_id, actor, active),
        )]

    def confirmed(self, case_id: str, actor: str) -> list[tuple[int, dict]]:
        return [(r["sequence"], loads(r["payload"])) for r in self._db.execute(
            """SELECT i.sequence,e.payload FROM inbox i JOIN diagnosis_events e
               USING(case_id,sequence) WHERE i.case_id=? AND i.recipient=?
               AND i.confirmed IS NOT NULL ORDER BY i.sequence""", (case_id, actor),
        )]

    def confirm(self, case_id: str, actor: str, turn: str, sequences) -> None:
        for sequence in sequences:
            result = self._db.execute(
                """UPDATE inbox SET confirmed=? WHERE case_id=? AND recipient=?
                   AND sequence=? AND confirmed IS NULL""",
                (turn, case_id, actor, sequence),
            )
            _check_cas(result.rowcount, "DELIVERY", str(sequence))

    def claim_turn(self, case_id: str, actor: str, turn: str) -> None:
        result = self._db.execute(
            """INSERT INTO model_turns(case_id,actor,turn)
               SELECT case_id,agent_id,? FROM instances
               WHERE case_id=? AND agent_id=? AND status='RUNNING'""", (turn, case_id, actor),
        )
        _check_cas(result.rowcount, "ACTIVE_TURN", actor)

    def save_reply(self, case_id: str, turn: str, reply: dict) -> None:
        result = self._db.execute(
            """UPDATE model_turns SET reply=? WHERE case_id=? AND turn=?
               AND reply IS NULL AND finished=0""", (dumps(reply), case_id, turn),
        )
        _check_cas(result.rowcount, "MODEL_REPLY", turn)

    def end_turn(self, case_id: str, turn: str) -> None:
        closed = self._db.execute(
            """UPDATE model_turns SET finished=1
               WHERE case_id=? AND turn=? AND finished=0 RETURNING actor""", (case_id, turn),
        ).fetchone()
        if closed:
            self.change_status(case_id, closed["actor"], "RUNNING", "RUNNING")

    def turn(self, case_id: str, turn: str) -> tuple[str, dict | None, bool]:
        row = self._one(
            "SELECT * FROM model_turns WHERE case_id=? AND turn=?", case_id, turn,
        )
        return row["actor"], loads(row["reply"]) if row["reply"] else None, bool(row["finished"])

    def history(self, case_id: str, actor: str) -> list[tuple[dict, list[dict]]]:
        """Completed tool exchanges. Independent delivery events live in the actor journal."""
        return [(loads(r["reply"]), self.actions(case_id, r["turn"])) for r in self._db.execute(
            """SELECT turn, reply FROM model_turns WHERE case_id=? AND actor=?
               AND reply IS NOT NULL AND finished=1 ORDER BY rowid""", (case_id, actor),
        )]

    def history_count(self, case_id: str, actor: str) -> int:
        """Preserve history's reply decoding checks without fetching each turn's actions."""
        rows = self._db.execute(
            """SELECT reply FROM model_turns WHERE case_id=? AND actor=?
               AND reply IS NOT NULL AND finished=1 ORDER BY rowid""", (case_id, actor),
        )
        count = 0
        for row in rows:
            loads(row["reply"])
            count += 1
        return count

    def actor_events(self, case_id: str, actor: str, *, kinds=None):
        rows = self._db.execute(
            """SELECT sequence, payload FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.actor')=?
               AND (? OR json_extract(payload,'$.kind') IN (SELECT value FROM json_each(?)))
               ORDER BY sequence""", (case_id, actor, kinds is None, dumps(kinds)),
        )
        for row in rows:
            yield row["sequence"], loads(row["payload"])

    def external_started(self, case_id: str, turn: str, ordinal: int) -> bool:
        return self._db.execute(
            """SELECT 1 FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.kind')='external_started'
               AND json_extract(payload,'$.turn')=? AND json_extract(payload,'$.ordinal')=?""",
            (case_id, turn, ordinal),
        ).fetchone() is not None

    def actions(self, case_id: str, turn: str) -> list[dict]:
        return [loads(r["payload"]) for r in self._db.execute(
            """SELECT payload FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.kind')='action'
               AND json_extract(payload,'$.turn')=? ORDER BY sequence""", (case_id, turn),
        )]

    def feature_backlog(self, case_id):
        """Latest incomplete detection by reader and staged features by device."""
        windows, devices = {}, set()
        for row in self._db.execute(
            """SELECT payload FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.kind') IN
                   ('pending_feature_detection','pending_features')
               ORDER BY sequence""", (case_id,),
        ):
            event = loads(row["payload"])
            if event["kind"] == "pending_feature_detection":
                windows[event["actor"]] = set(map(tuple, event["origins"]))
            elif event["features"]:
                devices.add(event["device"])
            else:
                devices.discard(event["device"])
        return {actor: pins for actor, pins in windows.items() if pins}, devices

    def pending_features(self, case_id: str, device: str) -> dict[str, list[str | None]]:
        """Latest Case-local feature -> [observation, task] snapshot, including a clear."""
        return self.pending_feature_snapshot(case_id, device)[0]

    def pending_feature_snapshot(self, case_id: str, device: str):
        """Keep legacy first sources and optional exact hits from the same event."""
        row = self._db.execute(
            """SELECT payload FROM diagnosis_events WHERE case_id=?
               AND json_extract(payload,'$.kind')='pending_features'
               AND json_extract(payload,'$.device')=? ORDER BY sequence DESC LIMIT 1""",
            (case_id, device),
        ).fetchone()
        if not row:
            return {}, {}
        event = loads(row["payload"])
        return event["features"], event.get("sources", {})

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
            edge = Edge.model_validate_json(row["payload"])
            if row["source_id"] != edge.source or row["target_id"] != edge.target:
                raise ContractViolation("TOPOLOGY_ENDPOINT_STORAGE_MISMATCH")
            edge_rows[row["edge_id"]] = edge
        return TopologyPool(
            case_id=case_id,
            nodes={row["node_id"]: Node.model_validate_json(row["payload"]) for row in nodes},
            edges=edge_rows,
        )

    def topology_at(self, case_id: str, pin: str) -> Node | Edge | None:
        """Read an archived exact delivery without making it current or granting access."""
        for event in self.diagnosis_events(case_id):
            if event["kind"] == "topology_archived" and pin in event["entities"]:
                model = Node if pin.startswith("topology:node:") else Edge
                return model.model_validate(event["entities"][pin])
        return None

    def replace_topology(self, before: TopologyPool, after: TopologyPool) -> None:
        """Persist a validated graph delta inside the caller's Case transaction."""
        if before.case_id != after.case_id or canonical(
            self.topology(after.case_id).model_dump()
        ) != canonical(before.model_dump()):
            raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")
        after.validate_graph()
        case_id = after.case_id
        if before.nodes.keys() - after.nodes.keys() or before.edges.keys() - after.edges.keys():
            raise ContractViolation("TOPOLOGY_RETRACTION_REQUIRED")
        if any(after.nodes[k].type != node.type for k, node in before.nodes.items()):
            raise ContractViolation("TOPOLOGY_NODE_TYPE_CHANGED")
        if set(after.edges) != {f"e{i}" for i in range(1, len(after.edges) + 1)}:
            raise ContractViolation("TOPOLOGY_EDGE_SEQUENCE_INVALID")
        for key, old in before.edges.items():
            edge = after.edges[key]
            if (edge.source, edge.relation, edge.target) != (old.source, old.relation, old.target) or (
                old.retracted and edge.model_dump_json() != old.model_dump_json()
            ):
                raise ContractViolation("TOPOLOGY_EDGE_IDENTITY_CHANGED")
        self._db.executemany(
            """INSERT INTO topology_nodes VALUES (?, ?, ?)
               ON CONFLICT(case_id, node_id) DO UPDATE SET payload = excluded.payload""",
            ((case_id, ref, node.model_dump_json()) for ref, node in after.nodes.items()
             if node is not before.nodes.get(ref)),
        )
        self._db.executemany(
            """INSERT INTO topology_edges VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(case_id, edge_id) DO UPDATE SET payload = excluded.payload""",
            ((case_id, ref, edge.source, edge.target,
              edge.model_dump_json())
             for ref, edge in after.edges.items() if edge is not before.edges.get(ref)),
        )

    def budget(self, case_id: str) -> tuple[int, BudgetLedger]:
        row = self._one("SELECT revision, payload FROM budget_ledgers WHERE case_id = ?", case_id)
        return row["revision"], _BUDGET.validate_json(row["payload"])

    def create_budget(self, case_id: str, budget: BudgetLedger) -> None:
        created = self._db.execute(
            "INSERT INTO budget_ledgers VALUES (?, 0, ?) ON CONFLICT(case_id) DO NOTHING",
            (case_id, _budget_payload(budget)),
        )
        if created.rowcount != 1:
            raise ContractViolation("BUDGET_ALREADY_EXISTS")

    def replace_budget(self, case_id: str, budget: BudgetLedger, *, expected_revision: int) -> None:
        revision, current = self.budget(case_id)
        _check_cas(int(revision == expected_revision), "BUDGET", case_id)
        payload = _budget_payload(budget)
        if current == budget:
            return
        current.validate_successor(budget)
        result = self._db.execute(
            """UPDATE budget_ledgers SET revision = revision + 1, payload = ?
               WHERE case_id = ? AND revision = ?""",
            (payload, case_id, expected_revision),
        )
        _check_cas(result.rowcount, "BUDGET", case_id)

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


def _next_revision(revision: int, expected: int) -> None:
    if expected < 0 or revision != expected + 1:
        raise ContractViolation("replacement revision must be expected_revision + 1")


def _check_cas(affected: int, entity: str, identity: str) -> None:
    if affected != 1:
        raise ContractViolation(f"{entity}_REVISION_CONFLICT: {identity}")
