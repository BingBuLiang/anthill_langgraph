"""Initialize an authorized Case and run its single persisted execution path."""

from asyncio import timeout, to_thread
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

from anthill.agents.registry import AgentRoleRegistry
from anthill.case.finalizer import finalize_diagnosis
from anthill.case.lifecycle import run_diagnosis
from anthill.case.records import CaseRecord
from anthill.case.commands import CaseRunResult, StartDiagnosisCommand
from anthill.evidence.epochs import ContextEpochs
from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.contracts.errors import ContractViolation
from anthill.network.reads import READ_CLI
from anthill.entrypoints.input import freeze_task
from anthill.entrypoints.interpretation import draft_interpretation
from anthill.entrypoints.presentation import render_task_initialization
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.host import budget as resources
from anthill.host import task_admission
from anthill.host.loop import recover_terminal
from anthill.host.scope import initialize_scope
from anthill.host.structured import CASE_MODEL_CALL_LIMIT, CASE_MODEL_SECONDS
from anthill.infrastructure.diagnosis_trace import (
    DiagnosisTrace,
    recover_diagnosis_trace,
    runtime_source_identity,
)
from anthill.infrastructure.storage.diagnosis import persist_initial
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.inventory import attested_inventory
from anthill.network.raw_outputs import RawOutputStore
from anthill.topology.pool import Node, Support, TopologyPool


def _deployment(network):
    snapshot = network.snapshot
    epochs = ContextEpochs(
        config_epoch=snapshot.config_epoch, state_epoch=snapshot.state_epoch,
    ) if snapshot else ContextEpochs()
    inventory = attested_inventory(
        lab_name=network.topology.lab_name, devices=network.topology.devices,
        source_ref=network.inventory_source_ref, config_epoch=epochs.config_epoch,
        device_capabilities=network.topology.device_capabilities,
    )
    return epochs, inventory


class VerificationCaseApplication:
    def __init__(
        self, *, environment, host_policy=None, quotas=resources.DEFAULT_QUOTAS,
        wall_time_seconds=600, case_timeout_seconds=None, capabilities=None, domain_store=None,
        allow_model_raw_output=False, model_factory=None, roles=None,
        root="diagnosis.scoping", inbox_capacity=None, workbench_enabled=False,
    ):
        self._environment = environment
        self._host_policy = host_policy
        self._capabilities = containerlab_capabilities() if capabilities is None else capabilities
        self._quotas = dict(quotas)
        self._store = domain_store
        self._model_factory = model_factory
        self._roles = roles
        if model_factory is not None and roles is None:
            self._roles = AgentRoleRegistry.from_package()
        self._root = root
        self._workbench_enabled = workbench_enabled
        self._allow_raw = allow_model_raw_output
        self._read_seconds = wall_time_seconds
        if inbox_capacity is not None and (type(inbox_capacity) is not int or inbox_capacity < 1):
            raise ContractViolation("INVALID_LIMITS")
        self._inbox_capacity = inbox_capacity
        self._case_seconds = (
            min(wall_time_seconds, CASE_MODEL_SECONDS) if case_timeout_seconds is None
            else case_timeout_seconds
        )
        if type(self._case_seconds) is not int or self._case_seconds <= 0:
            raise ContractViolation("case_timeout_seconds must be a positive integer")
        if type(wall_time_seconds) is not int or wall_time_seconds <= 0:
            raise ContractViolation("wall_time_seconds must be a positive integer")
        if model_factory is not None and (domain_store is None or domain_store.read_only):
            raise ContractViolation("model-backed diagnosis requires a SQLite domain store")

    async def start(self, command: StartDiagnosisCommand) -> CaseRunResult:
        if self._store is not None:
            return await self._start(command, self._store.raw_outputs(command.case_id))
        with TemporaryDirectory(prefix="anthill-raw-") as directory:
            return await self._start(command, RawOutputStore(
                Path(directory) / "raw_outputs", command.case_id, persistent=False,
            ))

    async def _start(self, command, raw_outputs):
        case_id = command.case_id
        store = self._store
        draft = draft_interpretation(command.question)
        deadline = time() + self._case_seconds
        trace = DiagnosisTrace(case_id, None)
        factory = self._model_factory
        model = factory(trace, self._roles) if factory is not None else None
        limits = {"deadline": deadline}
        if self._inbox_capacity is not None:
            limits["inbox_capacity"] = self._inbox_capacity
        budget = resources.diagnosis_budget(
            {BudgetResource.LLM_TOKEN: None, **self._quotas}, model_calls=CASE_MODEL_CALL_LIMIT,
        )
        if model is not None:
            bound = model.token_bound
            if type(bound) is not int or bound <= 0:
                raise ContractViolation("COST_BOUND_UNAVAILABLE")
            limits["token_bound"] = bound

        async with timeout(max(0, deadline - time())):
            network = (await self._environment.connect()).with_raw_outputs(raw_outputs)
        policy, interpretation, notes, seed_hints = await task_admission.interpret_request(
            command, draft=draft, session=network, capabilities=self._capabilities,
            model=model, trace=trace, host_policy=self._host_policy, budget=budget,
            deadline=deadline,
        )
        task = freeze_task(
            command=command, interpretation=interpretation, policy=policy, seed_hints=seed_hints,
        )
        case = CaseRecord(case_id=case_id, task=task)
        topology = TopologyPool(case_id=case_id)
        epochs, inventory = _deployment(network)
        if network.inventory_source_ref and inventory.config_epoch:
            for device in sorted(inventory.devices):
                if task.can_read(device):
                    topology.nodes[device] = Node(
                        id=device, type="device", supports=[Support(
                            sources=[inventory.source_ref], basis="observed", note="Inventory membership only",
                        )],
                    )
        trace.events.append({
            "kind": "initialized", "scenario_id": command.scenario_id,
            "runtime": runtime_source_identity(), **epochs.model_dump(mode="json"),
        })
        if model is not None:
            await run_diagnosis(
                store, case_id, network=network, capabilities=self._capabilities,
                epochs=epochs, roles=self._roles, model=model, root=self._root,
                limits=limits, quotas=self._quotas, budget=budget,
                initial=(case, topology, inventory, trace.events),
                trace=trace, allow_model_raw_output=self._allow_raw, workbench_enabled=self._workbench_enabled,
                read_seconds=self._read_seconds,
            )
            return await to_thread(finalize_diagnosis, store, case_id)
        budget = resources.BudgetLedger({BudgetResource.NETWORK_READ: 0})
        if store is not None:
            await to_thread(
                persist_initial, store, case, topology, inventory, trace.events,
                initialization_budget=budget,
            )
        scope = initialize_scope(task=task, case_id=case_id, known_topology=network.topology.devices)
        if self._workbench_enabled:
            from anthill.workbench.context_pack import build_context_pack, initial_context
        return CaseRunResult(
            case_id=case_id, status=CaseStatus.CREATED,
            rendered_answer=render_task_initialization(
                task=task, scope=scope,
                context=initial_context(lab=inventory.lab_name, task=task, epochs=epochs)
                if self._workbench_enabled else None,
                notes=notes, network_context=topology,
                capabilities=self._capabilities,
            ),
            context_pack=build_context_pack(
                case=case, scope=scope, network_view=topology, ledger=InMemoryEvidenceLedger(),
                capabilities=self._capabilities, budget=budget, budget_stage="INITIALIZATION",
                epochs=epochs,
            ) if self._workbench_enabled else None,
        )

    async def recover_diagnosis(self, case_id: str, *, execute: bool = True) -> dict:
        store = self._store
        if store is None:
            raise ContractViolation("diagnosis recovery requires a SQLite domain store")
        from anthill.host.cognition import recover_cognition

        with store.transaction(write=False) as tx:
            recover_cognition(tx, case_id)
        if not execute:
            return await to_thread(recover_diagnosis_trace, store, case_id)
        with store.transaction(write=False) as tx:
            owner, limits = tx.execution(case_id)
            if owner is None:
                raise ContractViolation("CASE_EXECUTION_NOT_INITIALIZED")
            inventory = tuple(tx.inventories(case_id))
            saved_case = tx.get(case_id)
        if saved_case.status is not CaseStatus.RUNNING:
            await to_thread(recover_terminal, store, case_id)
            return await to_thread(recover_diagnosis_trace, store, case_id)
        if self._model_factory is None:
            raise ContractViolation("ACTIVE_RECOVERY_REQUIRES_PROVIDER")

        trace = DiagnosisTrace(case_id, store)
        model = self._model_factory(trace, self._roles)
        async with timeout(self._case_seconds):
            connected = await self._environment.connect()
        network = connected.with_raw_outputs(store.raw_outputs(case_id))
        epochs, attached_inventory = _deployment(network)
        if attached_inventory not in inventory:
            raise ContractViolation("RECOVERY_DEPLOYMENT_CHANGED")
        policy = self._host_policy
        task = saved_case.task
        available = self._capabilities.operations | (
            {READ_CLI} if policy is not None and READ_CLI in policy.allowed_operations else set()
        )
        if not task.allowed_operations <= available or (
            policy is not None and (
                not task.readable_devices <= policy.readable_devices - policy.denied_read_devices
                or not task.allowed_operations <= (
                    policy.allowed_operations - policy.denied_operations
                )
                or not task.allowed_config_sections <= policy.allowed_config_sections
                or not policy.excluded_fault_targets <= task.excluded_fault_targets
            )
        ):
            raise ContractViolation("RECOVERY_POLICY_CHANGED")
        if type(model.token_bound) is not int or not 0 < model.token_bound <= limits["token_bound"]:
            raise ContractViolation("RECOVERY_PROVIDER_BOUND_CHANGED")
        await run_diagnosis(
            store, case_id, network=network, capabilities=self._capabilities,
            epochs=epochs, roles=self._roles, model=model, root=self._root, limits=limits,
            quotas=self._quotas, recover=True, trace=trace, read_seconds=self._read_seconds,
            allow_model_raw_output=self._allow_raw, workbench_enabled=self._workbench_enabled,
        )
        return await to_thread(recover_diagnosis_trace, store, case_id)
