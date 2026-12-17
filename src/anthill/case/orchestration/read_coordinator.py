"""Admit, reuse, and commit diagnosis network reads."""

from asyncio import CancelledError
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from pydantic import JsonValue, ValidationError

from anthill.case.orchestration.diagnosis_read import (
    AdmittedDiagnosisRead,
    DiagnosisReadAlreadyObserved,
    admit_cli_read,
    admit_diagnosis_read,
    diagnosis_read_key,
    reusable_read_feedback,
)
from anthill.case.orchestration.dynamic_scoping import (
    SCOPING_ROLE,
)
from anthill.case.orchestration.progress import ProgressAndStallTracker
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.orchestration.verification_host import (
    VerificationHost,
)
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.case import CaseRecord
from anthill.contracts.context_pack import (
    ContextPack,
    EpochMatch,
    ReadFeedback,
)
from anthill.contracts.diagnosis import (
    CliReadProposal,
    DiagnosisReadProposal,
)
from anthill.contracts.enums import (
    BudgetResource,
    CaseStatus,
    EvidenceReadStatus,
    ObservationStatus,
)
from anthill.contracts.errors import (
    BudgetExceeded,
    CliCommandDenied,
    ContractViolation,
)
from anthill.contracts.goals import (
    VerificationAssignment,
)
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.observations import ObservationRecord
from anthill.evidence.ledger import InMemoryEvidenceLedger, supersede_stale_evidence
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.sealed_cli import seal_interface_facts
from anthill.network.cli_topology import extract_cli_topology, source_locator
from anthill.network.derivation import relations_from_observation_evidence
from anthill.network.gateway import GatekeepingReadGateway
from anthill.network.topology_query import material_anchor

_DiagnosisReadKey = tuple[str, str | None, str | None]


def _cli_admission_issue(exc: Exception) -> dict[str, JsonValue] | None:
    """Expose Host-owned CTBench command choices without weakening the gateway policy."""
    if not isinstance(exc, CliCommandDenied):
        return None
    return {
        "stage": "HOST_ADMISSION",
        "code": exc.code,
        "reason": exc.reason,
        "device": exc.device,
        "allowed_commands": list(exc.allowed_commands),
    }


def _complete_stdout_digest(observation: ObservationRecord) -> str | None:
    if (
        observation.raw_archive_status != "AVAILABLE"
        or observation.status is not ObservationStatus.SUCCEEDED
        or observation.truncated
    ):
        return None
    return next(
        (
            ref.digest
            for ref in observation.raw_output_refs
            if ref.stream == "stdout" and ref.capture_complete and ref.captured_bytes
        ),
        None,
    )


class DiagnosisReadCoordinator:
    def __init__(
        self,
        session: DiagnosisSession,
        progress: ProgressAndStallTracker,
        read_gateway: Callable[[CaseRecord, InMemoryObservationStore, str], GatekeepingReadGateway],
        persist_material: Callable[
            [DomainTransaction, str, InMemoryObservationStore, InMemoryEvidenceLedger], None
        ],
        read_wall_time_seconds: int,
    ) -> None:
        self.session = session
        self.progress = progress
        self.read_gateway = read_gateway
        self.persist_material = persist_material
        self.read_wall_time_seconds = read_wall_time_seconds
        self.raw_reads: dict[_DiagnosisReadKey, str] = {}
        self.read_evidence: dict[_DiagnosisReadKey, tuple[str, ...]] = {}
        self.read_results: dict[_DiagnosisReadKey, ReadFeedback] = {}
        for observation in session.committed_observations:
            if observation.request is not None and (
                observation.payload.get("config_epoch"),
                observation.payload.get("state_epoch"),
            ) == (session.epochs.config_epoch, session.epochs.state_epoch):
                if digest := _complete_stdout_digest(observation):
                    self.raw_reads[diagnosis_read_key(observation.request, session.epochs)] = digest
        session.archive_failed = any(
            row.raw_archive_status == "FAILED" for row in session.committed_observations
        )

    @staticmethod
    def read_identity(
        request: DiagnosisReadProposal | CliReadProposal,
    ) -> dict[str, JsonValue]:
        device = request.device.upper()
        if isinstance(request, CliReadProposal):
            return {"device": device, "command": request.command.strip()}
        return {
            "device": device,
            "operation": request.operation,
            "scope": request.scope.model_dump(mode="json"),
            "args": request.args,
        }

    def prepare_read(
        self,
        proposal: DiagnosisReadProposal,
        context: ContextPack,
        hypothesis_refs: set[str],
        seconds: float,
        *,
        role: str = "diagnosis.general",
        task_ref: str | None = None,
        available_reads: int | None = None,
        bind_hypothesis_version: Callable[[str, str], str] | None = None,
    ) -> AdmittedDiagnosisRead:
        session = self.session
        observations = InMemoryObservationStore()
        evidence_refs = {
            row.evidence_id for row in context.evidence_summary
            if row.active and row.epoch_match is not EpochMatch.MISMATCH
        }
        if role == "diagnosis.general" and set(proposal.evidence_refs) - evidence_refs:
            evidence_refs.update(session.current_general_evidence())
        try:
            admitted = admit_diagnosis_read(
                case=session.case,
                proposal=proposal,
                visible_evidence_ids=evidence_refs,
                hypothesis_refs=hypothesis_refs,
                budget=None,
                gateway=self.read_gateway(session.case, observations, role),
                observations=observations,
                remaining_seconds=seconds,
                task_ref=task_ref,
                bind_hypothesis_version=bind_hypothesis_version,
            )
        except ContractViolation as exc:
            if isinstance(exc.__cause__, ValidationError):
                errors = exc.__cause__.errors(
                    include_input=False, include_context=False, include_url=False
                )
                fields = "; ".join(
                    f"{'.'.join(map(str, row['loc'])) or 'parameters'}: {row['msg']}"
                    for row in errors[:4]
                )
                raise ContractViolation(f"{exc}: {fields}") from exc
            raise
        session.require_available_network_view(admitted.request)
        return self.bind_reusable_read(admitted, proposal.refresh_reason, available_reads=available_reads)

    def prepare_cli_read(
        self,
        proposal: CliReadProposal,
        hypothesis_refs: set[str],
        seconds: float,
        *,
        role: str = "diagnosis.general",
        task_ref: str | None = None,
        available_reads: int | None = None,
        bind_hypothesis_version: Callable[[str, str], str] | None = None,
    ) -> AdmittedDiagnosisRead:
        session = self.session
        observations = InMemoryObservationStore()
        admitted = admit_cli_read(
            case=session.case,
            proposal=proposal,
            hypothesis_refs=hypothesis_refs,
            budget=None,
            gateway=self.read_gateway(session.case, observations, role),
            observations=observations,
            remaining_seconds=seconds,
            task_ref=task_ref,
            bind_hypothesis_version=bind_hypothesis_version,
        )
        return self.bind_reusable_read(admitted, proposal.refresh_reason, available_reads=available_reads)

    def _observation_is_reusable(self, row: ObservationRecord) -> bool:
        return (
            row.status is ObservationStatus.SUCCEEDED
            and not row.truncated
            and (
                row.operation == READ_CLI
                or row.normalization_status not in {"FAILED", "UNSUPPORTED"}
            )
            and row.raw_archive_status != "FAILED"
            and all(
                expected is None or row.payload.get(name) == expected
                for name, expected in self.session.epochs.model_dump().items()
            )
            and row.collected_at
            >= datetime.now(UTC) - timedelta(seconds=self.read_wall_time_seconds)
        )

    def committed_read_feedback(self, request: ReadRequest) -> ReadFeedback | None:
        session = self.session
        key = diagnosis_read_key(request, session.epochs)
        previous = self.read_results.get(key)
        if previous is not None and reusable_read_feedback(previous, refresh_reason=None) is None:
            return None
        source = next(
            (
                row
                for row in reversed(session.committed_observations)
                if row.request is not None
                and (previous is None or previous.observation_id == row.observation_id)
                and diagnosis_read_key(row.request, session.epochs) == key
                and self._observation_is_reusable(row)
            ),
            None,
        )
        if source is None or source.request is None:
            return None
        refs = tuple(
            row.evidence_id
            for row in session.ledger.active_for_case(session.case.case_id)
            if row.observation_id == source.observation_id
        )
        if previous is not None and not set(previous.evidence_refs) <= set(refs):
            return None
        if not refs:
            return None
        if previous is not None:
            return previous
        return ReadFeedback(
            request=source.request,
            observation_id=source.observation_id,
            status=source.status,
            evidence_status=EvidenceReadStatus.ACQUIRED,
            evidence_refs=refs,
            truncated=False,
            adapter_calls=0,
            physical_reads=0,
            capture_scope=source.payload.get("capture_scope"),
        )

    def bind_reusable_read(
        self,
        admitted: AdmittedDiagnosisRead,
        refresh_reason: str | None,
        *,
        available_reads: int | None = None,
    ) -> AdmittedDiagnosisRead:
        session = self.session
        key = diagnosis_read_key(admitted.request, session.epochs)
        prior = self.read_results.get(key)
        if (
            not refresh_reason
            and prior is not None
            and (
                prior.evidence_status is EvidenceReadStatus.UNSUPPORTED
                or prior.error_code == "DEVICE_OUTPUT_UNRECOGNISED"
            )
        ):
            raise ContractViolation(
                "DIAGNOSIS_READ_PREVIOUSLY_UNAVAILABLE: "
                f"{prior.error_code or prior.evidence_status}; "
                "choose a different authorized observation or explain why the capability changed"
            )
        reusable = reusable_read_feedback(
            self.committed_read_feedback(admitted.request),
            refresh_reason=refresh_reason,
        )
        if reusable is not None:
            if (
                session.read_feedback is not None
                and session.read_feedback.reused
                and session.read_feedback.observation_id == reusable.observation_id
            ):
                raise DiagnosisReadAlreadyObserved(reusable.evidence_refs)
            return replace(admitted, reused_from=reusable)
        if available_reads is None:
            available_reads = session.budget.available(BudgetResource.NETWORK_READ)
        if available_reads <= 0:
            raise BudgetExceeded("NETWORK_READ_BUDGET_EXHAUSTED")
        return admitted

    async def commit_read(
        self,
        admitted: AdmittedDiagnosisRead,
        role: str,
        seconds: float,
        *,
        assignment: VerificationAssignment | None = None,
        host: VerificationHost | None = None,
        advance_footprint: Callable[[tuple[ObservationRecord, ...]], InvestigationScope] | None = None,
    ) -> bool:
        session = self.session
        reused = admitted.reused_from
        if reused is not None:
            observation = next(
                (
                    row
                    for row in reversed(session.committed_observations)
                    if row.observation_id == reused.observation_id
                ),
                None,
            )
            if observation is None:
                raise ContractViolation("REUSED_OBSERVATION_MISSING")
            feedback = reused.model_copy(
                update={
                    "request": admitted.request,
                    "adapter_calls": 0,
                    "physical_reads": 0,
                    "reused": True,
                }
            )
            session.uncommitted_read = None
            event = (
                "scoping_read_reused"
                if role == SCOPING_ROLE
                else "verification_observation_reused"
                if assignment is not None
                else "diagnosis_read_reused"
            )
            scope = advance_footprint((observation,)) if advance_footprint else session.scope

            def persist_reuse(tx: DomainTransaction) -> None:
                session.require_current_read_context(tx, ())
                if tx.get(session.case.case_id) != session.case:
                    raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
                tx.replace_scope(scope, session.scope.revision)

            session.trace.append(
                event,
                {
                    **feedback.model_dump(mode="json"),
                    "role": role,
                    "delegation_id": admitted.request.task_ref,
                    "source_observation_id": observation.observation_id,
                    "case_revision": session.case.revision,
                    "scope_revision": scope.revision,
                    "task_revision": session.case.task.revision,
                    "epochs": session.epochs.model_dump(mode="json"),
                    "remaining_network_reads": (
                        host.remaining_budget(assignment).get(BudgetResource.NETWORK_READ.value, 0)
                        if host is not None and assignment is not None
                        else session.budget.available(BudgetResource.NETWORK_READ)
                    ),
                },
                commit=persist_reuse if scope != session.scope else None,
            )
            session.scope = scope
            session.read_feedback = feedback
            return False

        if assignment is not None:
            session.trace.append("verification_read_dispatching", {
                "assignment_ref": assignment.assignment_ref,
                "request_id": admitted.request.request_id,
                "operation": admitted.request.operation,
                "device": admitted.request.device,
            })
        try:
            feedback, result = await admitted.execute(session.interpreter, remaining_seconds=seconds)
        except CancelledError:
            if role == SCOPING_ROLE:
                dispatched = admitted.gateway.was_dispatched(admitted.request.request_id)
                if assignment is not None and host is not None:
                    if not dispatched:
                        host.refund_read(assignment)
                else:
                    session.budget.commit(admitted.lease, {BudgetResource.NETWORK_READ: int(dispatched)})
                session.trace.append("scoping_read_interrupted", {
                    "request_id": admitted.request.request_id, "query_dispatched": dispatched,
                    "physical_reads": int(dispatched),
                }, commit=session.persist_budget)
            raise
        session.uncommitted_read = feedback
        (observation,) = admitted.observations.all_for_case(session.case.case_id)

        if session.store is not None and len(result.records) == 1:
            sealed = seal_interface_facts(
                session.case.case_id, observation, result.records[0],
                session.store.raw_outputs(session.case.case_id),
            )
            if sealed:
                result = result.model_copy(update={"records": (*result.records, *sealed)})
                feedback = feedback.model_copy(update={
                    "evidence_refs": (*feedback.evidence_refs, *(x.evidence_id for x in sealed)),
                })
                session.uncommitted_read = feedback

        staged = session.ledger.fork()
        for record in result.records:
            staged.append_once(record)
        invalidations = (
            supersede_stale_evidence(
                staged,
                case_id=session.case.case_id,
                new_records=result.records,
                source=f"observation:{observation.observation_id}",
                recorded_at=observation.collected_at,
                observation=observation,
            )
            if result.coverage is not None
            else ()
        )
        derivation = relations_from_observation_evidence(observation, result.records)
        cli_attributes = (
            extract_cli_topology(observation, session.store.raw_outputs(session.case.case_id))
            if session.store is not None else ()
        )
        attributes = (*derivation.attributes, *cli_attributes)
        observations = {row.observation_id: row for row in session.committed_observations}
        delivered = {
            f"receipt:{event['payload']['receipt_id']}": event["payload"]["observation_id"]
            for event in session.trace.events if event.get("kind") == "evidence_window_delivered"
            and event["payload"].get("substantive")
        } if attributes else {}

        def locate(ref: str):
            if record := staged.get(ref):
                return record.version
            if (locator := source_locator(ref)) is not None:
                root = observation if locator[0] == observation.observation_id else observations.get(locator[0])
                return material_anchor(root) if root is not None else None
            origin = delivered.get(ref, ref.removeprefix("observation:"))
            if ref.startswith("span:") and session.store is not None:
                with session.store.transaction(write=False) as tx:
                    span = tx.span(session.case.case_id, ref, include_delivered=True)
                origin = span.observation_id if span else ref
            row = observations.get(origin)
            return material_anchor(row) if row else None

        before = session.network_context
        topology = before.ingest(derivation.relations, attributes=attributes, locate=locate)
        successor = session.case.advance(CaseStatus.RUNNING)
        physical_reads = (
            feedback.adapter_calls if feedback.physical_reads is None else feedback.physical_reads
        )
        if assignment is not None and host is not None:
            if physical_reads == 0:
                host.refund_read(assignment)
            session.trace.append("verification_read_returned", {
                "assignment_ref": assignment.assignment_ref,
                "request_id": admitted.request.request_id,
                "observation_id": observation.observation_id,
                "query_dispatched": observation.query_dispatched,
                "physical_reads": physical_reads if observation.query_dispatched is not None else None,
                "status": observation.status.value,
            })
        else:
            session.budget.commit(admitted.lease, {BudgetResource.NETWORK_READ: physical_reads})

        scope = advance_footprint((observation,)) if advance_footprint else session.scope

        def persist_read(tx: DomainTransaction) -> None:
            session.require_current_read_context(tx, ())
            tx.replace(successor, session.case.revision)
            self.persist_material(tx, session.case.case_id, admitted.observations, staged)
            tx.replace_topology(session.network_context, topology)
            if scope != session.scope:
                tx.replace_scope(scope, session.scope.revision)
            session.persist_budget(tx)

        event = (
            "scoping_read"
            if role == SCOPING_ROLE
            else "verification_read"
            if assignment is not None
            else "diagnosis_read"
        )
        budget_revision = session.budget_revision
        try:
            session.trace.append(
                event,
                {
                    **feedback.model_dump(mode="json"),
                    "role": role,
                    "delegation_id": admitted.request.task_ref,
                    "new_topology_refs": sorted(topology.edges.keys() - before.edges.keys()),
                    **({
                        "topology_nodes_added": sorted(topology.nodes.keys() - before.nodes.keys()),
                        "topology_attributes_changed": topology.changed_attributes(before),
                    } if derivation.attributes else {}),
                    "initiator": observation.initiator,
                    "executor": observation.executor,
                    "raw_archive_status": observation.raw_archive_status,
                    "raw_archive_error": observation.raw_archive_error,
                    "normalization_status": observation.normalization_status,
                    "normalization_error": observation.normalization_error,
                    "case_revision": successor.revision,
                    "scope_revision": scope.revision,
                    "task_revision": session.case.task.revision,
                    "epochs": session.epochs.model_dump(mode="json"),
                    "remaining_network_reads": (
                        host.remaining_budget(assignment).get(BudgetResource.NETWORK_READ.value, 0)
                        if host is not None and assignment is not None
                        else session.budget.available(BudgetResource.NETWORK_READ)
                    ),
                },
                commit=persist_read,
            )
        except Exception:
            session.budget_revision = budget_revision
            raise
        session.uncommitted_read = None
        session.scope = scope
        session.committed_observations.append(observation)
        session.archive_failed |= observation.raw_archive_status == "FAILED"
        for record in result.records:
            session.ledger.append_once(record)
        for invalidation in invalidations:
            session.ledger.record_invalidation(invalidation)
        session.case, session.network_context, session.read_feedback = (
            successor,
            topology,
            feedback,
        )
        raw_key = diagnosis_read_key(admitted.request, session.epochs)
        if result.status is EvidenceReadStatus.ACQUIRED and not observation.truncated:
            semantic_refs = tuple(
                row.evidence_id for row in result.records if row.fact.get("kind") != "raw_cli"
            )
            if semantic_refs:
                self.read_evidence[raw_key] = semantic_refs
        self.read_results[raw_key] = feedback
        stdout = next((ref for ref in observation.raw_output_refs if ref.stream == "stdout"), None)
        digest = _complete_stdout_digest(observation)
        fresh_raw = digest is not None and digest != self.raw_reads.get(raw_key)
        if digest is not None:
            self.raw_reads[raw_key] = digest
        else:
            self.raw_reads.pop(raw_key, None)

        return (
            fresh_raw and session.allow_model_raw_output and bool(stdout and stdout.captured_bytes)
        )

    async def execute_read(self, proposal: DiagnosisReadProposal, *, defer_progress: bool = False) -> bool:
        session = self.session
        pending, session.pending_read = session.pending_read, None
        return await self._execute_admitted_read(proposal, pending, cli=False, defer_progress=defer_progress)

    async def execute_cli_read(self, proposal: CliReadProposal, *, defer_progress: bool = False) -> bool:
        session = self.session
        pending, session.pending_cli_read = session.pending_cli_read, None
        return await self._execute_admitted_read(proposal, pending, cli=True, defer_progress=defer_progress)

    async def _execute_admitted_read(
        self,
        proposal: DiagnosisReadProposal | CliReadProposal,
        pending: tuple[DiagnosisReadProposal | CliReadProposal, AdmittedDiagnosisRead] | None,
        *,
        cli: bool, defer_progress: bool,
    ) -> bool:
        if pending is None or pending[0] != proposal:
            raise ContractViolation("DIAGNOSIS_READ_TURN_NOT_COMMITTED")
        session = self.session
        fresh_raw = await self.commit_read(pending[1], "diagnosis.general", session.read_seconds())
        feedback = session.read_feedback
        assert feedback is not None
        if (
            session.committed_observations and not feedback.reused
            and session.allow_model_raw_output and feedback.status is ObservationStatus.SUCCEEDED
            and (source := session.committed_observations[-1]).observation_id == feedback.observation_id
            and any(ref.stream == "stdout" and ref.captured_bytes for ref in source.raw_output_refs)
        ):
            # A committed prefix is still a first presentation candidate. The
            # full-output digest remains the separate novelty/progress signal.
            session.observe_window_pins.append(source.observation_id)
        if feedback.status is ObservationStatus.PERMISSION_DENIED:
            self.progress.note_stall(self.read_identity(proposal), "PERMISSION_DENIED")
        else:
            self.progress.consecutive_stalls = 0
        if not defer_progress:
            self.progress.record_progress(
                outcome=(
                    f"DIAGNOSIS_CLI_{feedback.status.value}"
                    if cli
                    else f"DIAGNOSIS_READ_{feedback.evidence_status.value}"
                ),
                new_observation=fresh_raw,
                had_error=feedback.status is not ObservationStatus.SUCCEEDED,
            )
        return fresh_raw
