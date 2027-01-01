"""Initialize an authorized Case and run its single persisted execution path."""

from asyncio import timeout, to_thread
from time import time

from anthill.agents.registry import AgentRoleRegistry
from anthill.agents.workspace import WorkspaceConfig
from anthill.case.records import CaseRecord
from anthill.context.topology import topology_snapshot
from anthill.contracts.errors import ContractViolation
from anthill.ctbench.case import diagnosis_brief
from anthill.ctbench.output import validate_outputs
from anthill.entrypoints import task_admission
from anthill.entrypoints.input import StartDiagnosisCommand, freeze_task
from anthill.entrypoints.interpretation import draft_interpretation
from anthill.entrypoints.presentation import (
    CaseRunResult,
    present_case,
)
from anthill.evidence.observations import ContextEpochs
from anthill.host import budget as resources
from anthill.host.budget import CASE_MODEL_SECONDS
from anthill.case.results import valid_saved_results
from anthill.host.runtime import check_recovery, execution_limits, recovery_state, run_diagnosis
from anthill.infrastructure.diagnosis_trace import (
    DiagnosisTrace,
    diagnosis_snapshot,
    runtime_source_identity,
)
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.environment import deployment_inventory


def _deployment(network, inventory=None):
    snapshot = network.snapshot
    epochs = ContextEpochs(
        config_epoch=snapshot.config_epoch, state_epoch=snapshot.state_epoch,
    ) if snapshot else ContextEpochs()
    return epochs, deployment_inventory(network, inventory)


class VerificationCaseApplication:
    def __init__(
        self, *, environment, host_policy=None, quotas=resources.DEFAULT_QUOTAS,
        wall_time_seconds=600, case_timeout_seconds=None, finalization_reserve_seconds=0, domain_store=None,
        allow_model_raw_output=False, model_factory=None, roles=None,
        root="diagnosis.scoping", inbox_capacity=None, max_concurrent_model_calls: int = 1,
        pos_wink: str = "off", topology_mode: str = "adaptive", workspace=None,
    ):
        if topology_mode not in ("disabled", "passive", "adaptive"):
            raise ContractViolation("Invalid topology_mode")
        self._topology_mode = topology_mode
        self._environment = environment
        self._host_policy = host_policy
        self._quotas = dict(quotas)
        self._store = domain_store
        self._model_factory = model_factory
        from os import environ
        self._workspace = workspace or WorkspaceConfig.load(environ)
        if self._workspace.workspace_enabled and not allow_model_raw_output:
            raise ValueError("Workspace requires permission to disclose raw observations")
        self._roles = roles
        if model_factory is not None and roles is None:
            self._roles = AgentRoleRegistry.from_package(workspace=self._workspace)
        self._root = root
        self._allow_raw = allow_model_raw_output
        self._read_seconds = wall_time_seconds
        if inbox_capacity is not None and (type(inbox_capacity) is not int or inbox_capacity < 1):
            raise ContractViolation("INVALID_LIMITS")
        self._inbox_capacity = inbox_capacity
        if type(max_concurrent_model_calls) is not int or max_concurrent_model_calls < 1:
            raise ContractViolation("max_concurrent_model_calls must be a positive integer")
        self._max_concurrent_model_calls = max_concurrent_model_calls
        if not isinstance(pos_wink, str) or pos_wink not in {"off", "shadow", "assist"}:
            raise ContractViolation("ANTHILL_POS_WINK must be off, shadow, or assist")
        self._pos_wink = pos_wink
        if type(wall_time_seconds) is not int or wall_time_seconds <= 0:
            raise ContractViolation("wall_time_seconds must be a positive integer")
        self._case_seconds = (
            min(wall_time_seconds, CASE_MODEL_SECONDS) if case_timeout_seconds is None
            else case_timeout_seconds
        )
        if type(self._case_seconds) is not int or self._case_seconds <= 0:
            raise ContractViolation("case_timeout_seconds must be a positive integer")
        if type(finalization_reserve_seconds) is not int or not 0 <= finalization_reserve_seconds < self._case_seconds:
            raise ContractViolation("finalization_reserve_seconds must be in [0, case_timeout_seconds)")
        self._reserve_seconds = finalization_reserve_seconds
        if model_factory is not None and (domain_store is None or domain_store.read_only):
            raise ContractViolation("model-backed diagnosis requires a SQLite domain store")

    async def start(self, command: StartDiagnosisCommand) -> CaseRunResult:
        if self._store is None:
            raise ContractViolation("CASE_STORE_REQUIRED")
        raw_outputs = self._store.raw_outputs(command.case_id)
        case_id = command.case_id
        store = self._store
        draft = draft_interpretation(command.question)
        trace = DiagnosisTrace(case_id, None)
        if self._model_factory is None:
            raise ContractViolation("ACTIVE_DIAGNOSIS_REQUIRES_PROVIDER")
        model = self._model_factory(trace, self._roles)
        limits, budget = execution_limits(model, self._case_seconds, self._inbox_capacity, self._quotas)
        if self._workspace != WorkspaceConfig():
            limits["workspace"] = self._workspace.model_dump()
        limits["topology_mode"] = self._topology_mode
        if self._reserve_seconds:
            limits["finalization_reserve_seconds"] = self._reserve_seconds
        if self._pos_wink != "off":
            # The case retains its original mode on recovery.
            limits["pos_wink"] = self._pos_wink
        deadline = limits["deadline"]
        async with timeout(max(0, deadline - time())):
            network = (await self._environment.connect()).with_raw_outputs(raw_outputs)
        policy, interpretation, _, seed_hints = await task_admission.interpret_request(
            command, draft=draft, session=network,
            model=model, trace=trace, host_policy=self._host_policy, budget=budget,
            deadline=deadline - self._reserve_seconds,
        )
        task = freeze_task(
            command=command, interpretation=interpretation, policy=policy, seed_hints=seed_hints,
        )
        case = CaseRecord(case_id=case_id, task=task)
        epochs, inventory = _deployment(network)
        trace.events.append({
            "kind": "initialized",
            "runtime": runtime_source_identity(), **epochs.model_dump(mode="json"),
        })
        await run_diagnosis(
            store, case_id, network=network, check_output=validate_outputs,
            max_concurrent_model_calls=self._max_concurrent_model_calls,
            epochs=epochs, roles=self._roles, model=model, root=self._root,
            limits=limits, quotas=self._quotas, budget=budget,
            initial=(case, inventory, trace.events),
            diagnosis_brief=(
                diagnosis_brief(task.question)
                if task.output_spec and task.output_spec.adapter_options else None
            ),
            trace=trace, allow_model_raw_output=self._allow_raw,
            read_seconds=self._read_seconds,
        )
        return await to_thread(finalize_diagnosis, store, case_id, allow_model_raw_output=self._allow_raw)

    async def recover_diagnosis(self, case_id: str, *, execute: bool = True) -> dict:
        store = self._store
        if store is None:
            raise ContractViolation("diagnosis recovery requires a SQLite domain store")
        recovery = await to_thread(recovery_state, store, case_id, execute)
        if recovery is None:
            return await to_thread(recover_diagnosis_trace, store, case_id, allow_model_raw_output=self._allow_raw)
        task, inventory, limits = recovery
        if self._model_factory is None:
            raise ContractViolation("ACTIVE_RECOVERY_REQUIRES_PROVIDER")

        trace = DiagnosisTrace(case_id, store)
        model = self._model_factory(trace, self._roles)
        deadline = limits.get("deadline")
        remaining = self._case_seconds if deadline is None else max(0, deadline - time())
        try:
            async with timeout(remaining):
                connected = await self._environment.connect()
        except TimeoutError:
            if deadline is None or time() < deadline:
                raise
            from anthill.host.loop import recover_terminal
            await to_thread(recover_terminal, store, case_id, external_reason="CASE_DEADLINE_REACHED")
            return await to_thread(recover_diagnosis_trace, store, case_id, allow_model_raw_output=self._allow_raw)
        network = connected.with_raw_outputs(store.raw_outputs(case_id))
        epochs, _ = _deployment(network, inventory)
        if WorkspaceConfig.model_validate(limits.get("workspace", {})) != self._workspace:
            raise ContractViolation("WORKSPACE_CONFIGURATION_CHANGED")
        check_recovery(task, self._host_policy, model, limits, network.directory.devices)
        await run_diagnosis(
            store, case_id, network=network, check_output=validate_outputs,
            max_concurrent_model_calls=self._max_concurrent_model_calls,
            epochs=epochs, roles=self._roles, model=model, root=self._root, limits=limits,
            quotas=self._quotas, recover=True, trace=trace, read_seconds=self._read_seconds,
            allow_model_raw_output=self._allow_raw,
        )
        return await to_thread(recover_diagnosis_trace, store, case_id, allow_model_raw_output=self._allow_raw)


def _snapshot(tx, case_id, allow_model_raw_output):
    """Expose individually verified saved faults separately from a formal decision."""
    snapshot = diagnosis_snapshot(tx, case_id)
    investigation = snapshot["investigation_snapshot"]
    if investigation and investigation.get("saved_results"):
        case = tx.get(case_id)
        owner, _ = tx.execution(case_id)
        rows = (row for row in snapshot["events"] if row["kind"] == "result_proposed"
                and row["proposal"]["kind"] == "CONCLUDE")
        valid = valid_saved_results(
            tx, case, owner, rows, check_output=validate_outputs,
            topology_basis=lambda tx: topology_snapshot(
                tx, case_id, allow_model_raw_output,
            )[1].citation_basis(),
        )
        investigation["verified_unselected_results"] = [
            result.model_dump(mode="json") for result in valid
        ]
    return snapshot


def recover_diagnosis_trace(store: SQLiteDomainStore, case_id: str, *, allow_model_raw_output=False) -> dict:
    with store.transaction(write=False) as tx:
        try:
            snapshot = _snapshot(tx, case_id, allow_model_raw_output)
        except KeyError as exc:
            raise ContractViolation("DIAGNOSIS_CHECKPOINT_NOT_FOUND") from exc
        case = tx.get(case_id)
    snapshot["rendered_answer"], error = present_case(case, snapshot["termination"])
    if error:
        snapshot["presentation_error"] = error
    return snapshot


def finalize_diagnosis(store, case_id: str, *, allow_model_raw_output=False) -> CaseRunResult:
    with store.transaction(write=False) as tx:
        case = tx.get(case_id)
        snapshot = _snapshot(tx, case_id, allow_model_raw_output)
    result = case.diagnosis_result
    terminal = snapshot["termination"]
    rendered, error = present_case(case, terminal)
    return CaseRunResult(
        case_id=case_id, status=case.status,
        diagnosis_ref=f"diagnosis-{'result' if result else 'trace'}:{case_id}",
        diagnosis_result=result,
        presentation_error=error,
        termination=terminal,
        investigation_snapshot=snapshot["investigation_snapshot"],
        rendered_answer=rendered, diagnosis_trace=tuple(snapshot["events"]),
    )
