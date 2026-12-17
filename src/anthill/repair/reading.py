"""Acquire repair observations through the existing Case read gateway."""

from asyncio import timeout
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from uuid import uuid4

from anthill.case.application import DiagnosisSession
from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.verification_admission import read_option_key
from anthill.case.policies.permissions import ReadPermissionPolicy
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import DomainError, ObservationProcessingError
from anthill.contracts.evidence import EvidenceRecord
from anthill.contracts.network import READ_CLI, ReadRequest, ReadScope
from anthill.contracts.observations import ObservationRecord
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.capabilities import READ_DEVICE_CONFIG, CapabilityRegistry, containerlab_capabilities
from anthill.repair.contracts import DeviceReadRequest, StructuredDeviceRead
from anthill.repair.handoff import DiagnosisHandoff


@dataclass(frozen=True)
class RepairRead:
    code: str
    observation: ObservationRecord | None = None
    records: tuple[EvidenceRecord, ...] = ()
    existing_refs: tuple[str, ...] = ()

    def persist(self, tx: DomainTransaction) -> None:
        if self.observation is not None:
            tx.append_observation(self.observation)
        for record in self.records:
            tx.append_evidence(record)


class RepairReader:
    def __init__(
        self, handoff: DiagnosisHandoff, connect: Callable[[], Awaitable[DiagnosisSession]],
        budget: BudgetLedger, deadline: float, run_id: str,
    ) -> None:
        self.handoff = handoff
        self.connect = connect
        self.budget = budget
        self.deadline = deadline
        self.run_id = run_id
        self.session: DiagnosisSession | None = None
        self.attempted: dict[str, tuple[str, ...]] = {}
        case = handoff.case
        self.permissions = ReadPermissionPolicy(
            set(case.task.allowed_operations), set(case.task.denied_operations),
            allowed_config_sections={"bgp"},
        )
        self.capabilities = (
            containerlab_capabilities()
            if (handoff.result.config_epoch or "").startswith("clab:")
            else CapabilityRegistry(())
        )
        self.interpreter = ObservationInterpreter(self.capabilities)

    @property
    def operations(self) -> frozenset[str]:
        return (
            self.handoff.case.task.allowed_operations & (self.capabilities.operations | {READ_CLI})
        ) - self.handoff.case.task.denied_operations

    @property
    def config_sections(self) -> frozenset[str]:
        if READ_DEVICE_CONFIG not in self.operations:
            return frozenset()
        task = self.handoff.case.task
        return (
            task.allowed_config_sections & self.permissions.allowed_config_sections
        ) - task.denied_config_sections - self.permissions.denied_config_sections

    async def read(
        self, proposal: DeviceReadRequest | StructuredDeviceRead, role: str,
    ) -> RepairRead:
        case = self.handoff.case
        cli = isinstance(proposal, DeviceReadRequest)
        operation = READ_CLI if cli else proposal.operation
        if operation not in self.operations or (not cli and operation == READ_CLI):
            return RepairRead("REPAIR_READ_PERMISSION_DENIED")
        request = ReadRequest(
            request_id=f"{self.run_id}:read:{uuid4().hex}", case_id=case.case_id,
            device=proposal.device.upper(), operation=operation,
            scope=ReadScope() if cli else proposal.scope,
            args={"command": proposal.command} if cli else proposal.args,
            task_ref=self.run_id,
        )
        try:
            self.permissions.check(case.task, request)
        except DomainError:
            return RepairRead("REPAIR_READ_PERMISSION_DENIED")

        if cli and (self.handoff.result.config_epoch or "").startswith("ctbench-static:"):
            replay_key = read_option_key(request).casefold()
            existing = tuple(
                ref for ref, (_, observation) in self.handoff.materials.items()
                if ref in self.handoff.delivered_refs and observation.request is not None
                and read_option_key(observation.request).casefold() == replay_key
            )
            if existing:
                return RepairRead("REPAIR_READ_ALREADY_REQUESTED", existing_refs=existing)

        try:
            if self.session is None:
                async with timeout(max(0, self.deadline - monotonic())):
                    session = await self.connect()
                baseline = self.handoff.result.config_epoch or ""
                snapshot = session.snapshot
                lab_name = session.topology.lab_name
                replay_prefix = f"ctbench-static:{lab_name.removeprefix('ctbench-')}:"
                if snapshot is None or (
                    snapshot.config_epoch != baseline
                    and not (
                        lab_name.startswith("ctbench-q")
                        and baseline.startswith(replay_prefix)
                        and snapshot.config_epoch.startswith(replay_prefix)
                    )
                ):
                    return RepairRead("REPAIR_READ_BASELINE_MISMATCH")
                self.session = session.with_raw_outputs(
                    self.handoff.store.raw_outputs(case.case_id)
                )
        except (DomainError, OSError, ValueError):
            return RepairRead("REPAIR_READ_BACKEND_UNAVAILABLE")

        observations = InMemoryObservationStore()
        gateway = self.session.gateway(
            case=case, capabilities=self.capabilities, observations=observations,
            permissions=self.permissions, initiator=role,
        )
        try:
            if cli:
                request, _ = gateway.admit_cli_request(request)
            else:
                gateway.validate_request(request)
        except DomainError:
            return RepairRead("REPAIR_READ_COMMAND_DENIED")
        key = read_option_key(request)
        if key in self.attempted:
            return RepairRead("REPAIR_READ_ALREADY_REQUESTED", existing_refs=self.attempted[key])
        if self.budget.available(BudgetResource.NETWORK_READ) <= 0:
            return RepairRead("REPAIR_READ_BUDGET_EXHAUSTED")
        self.attempted[key] = ()
        quota = {BudgetResource.NETWORK_READ: 1}
        self.budget.reserve(request.request_id, quota)
        self.budget.commit(request.request_id, quota)
        observation = await gateway.read(request, timeout_seconds=self.deadline - monotonic())
        try:
            result = self.interpreter.interpret_result(request, observation)
        except ObservationProcessingError:
            return RepairRead("OBSERVATION_PROCESSING_ERROR", observation)
        self.attempted[key] = tuple(record.evidence_id for record in result.records[:8])
        return RepairRead(
            observation.error_code or result.status.value, observation, result.records,
        )
