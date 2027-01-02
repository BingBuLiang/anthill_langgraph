"""Assemble the existing Host execution interfaces for this Case."""

from functools import partial
from time import time

from anthill.case.records import CaseRecord, CaseStatus, UserTaskConstraints
from anthill.context.topology import topology_snapshot
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.host.budget import CASE_MODEL_CALL_LIMIT, BudgetResource, diagnosis_budget
from anthill.host.dispatch import start
from anthill.host.executor import runtime_hooks, validate_runtime_input
from anthill.host.policy import ReadPermissionPolicy, default_read_policy, resolve_policy
from anthill.case.results import admit_finish
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.inventory import AttestedInventory
from anthill.reasoning.tools import recover_cognition


def persist_initial(
    store: SQLiteDomainStore,
    case: CaseRecord,
    inventory: AttestedInventory,
    events: list[dict],
    *, initialize=None,
) -> None:
    with store.transaction() as tx:
        tx.create(case)
        tx.append_inventory(case.case_id, inventory)
        for event in events:
            tx.record(case.case_id, **event)
        if initialize is not None:
            initialize(tx)


async def run_diagnosis(
    store, case_id, *, check_output, network, epochs, roles, model, root, limits, quotas,
    trace, read_seconds, budget=None, recover=False, allow_model_raw_output=False, initial=None,
    max_concurrent_model_calls: int = 1, diagnosis_brief=None,
):
    # Keep the legacy diagnosis_brief keyword, but only the stored question defines the task.
    native = getattr(model, "runtime_id", None) in ("dsh-mock", "dsh")
    if native:
        if recover or not limits.get("workspace", {}).get("bash_enabled"):
            raise ContractViolation("DSH_REQUIRES_FRESH_WORKSPACE")
        limits["runtime"] = model.runtime_id
    elif not callable(getattr(model, "measure", None)):
        raise ContractViolation("INPUT_COUNT_UNAVAILABLE")
    decision_source = None
    if not native:
        from anthill.context.decision_source import decision_inputs
        from anthill.host.loop import run_case
        decision_source = partial(
            decision_inputs, allow_absent_content=getattr(model, "allows_absent_content", False),
        )
    from anthill.host.workspace import case_workspace
    async with case_workspace(store, case_id, network, limits, initial, getattr(model, "workspace_dir", None)) as workspace:
        hooks = runtime_hooks(check_output=check_output, workspace=workspace,
            options=limits.get("workspace", {}),
            command_catalog=getattr(network, "command_catalog", None),
            store=store, roles=roles,
            read_seconds=read_seconds, topology_mode=limits.get("topology_mode", "disabled"),
            decision_source=decision_source, native=native,
            allow_model_raw_output=allow_model_raw_output,
            read_gateway=lambda active_case, observations, initiator: network.gateway(
                case_id=active_case.case_id, observations=observations,
                authorize=partial(ReadPermissionPolicy.for_task(active_case.task).check, active_case.task),
                initiator=initiator,
            ),
        )
        def validate(wire):
            validate_runtime_input(
                store, case_id, wire, hooks["resolve"], hooks["authorize"], project=hooks["project"],
            )
            if workspace and limits["workspace"]["bash_enabled"]:
                from json import dumps
                agent = workspace.agent(wire["instance_handle"])
                topology = wire["projection"].get("topology", {})
                (agent.topology / "current.json").write_text(dumps(topology, ensure_ascii=False))

        if not native:
            model.validate_input = validate
        if initial is not None:
            if allow_model_raw_output:
                limits["allow_model_raw_output"] = True
            persist_initial(
                store, *initial, initialize=lambda tx: start(
                    tx, case_id, root, roles, hooks["authorize"], limits, quotas, budget=budget,
                ),
            )
            trace.store = store
            trace.events.clear()
        finish = partial(admit_finish, check_output=check_output, topology_basis=lambda tx: topology_snapshot(
                tx, case_id, allow_model_raw_output,
            )[1].citation_basis())
        if native:
            from anthill.host.harness import run_harness_case
            return await run_harness_case(store, case_id, roles, hooks, model, limits, finish)
        return await run_case(
            store, case_id, root=root, roles=roles, invoke=model.invoke,
            measure=model.measure, limits=limits, quotas=quotas,
            budget=budget, recover=recover, max_concurrent_model_calls=max_concurrent_model_calls,
            admit_finish=finish,
            recover_context=(
                (lambda tx, case: tx.record(case, kind="runtime_epochs", **epochs.model_dump()))
                if recover else None
            ),
            workspace=workspace, **hooks,
        )


def execution_limits(model, seconds, inbox_capacity, quotas):
    bound = getattr(model, "token_bound", None)
    if type(bound) is not int or bound <= 0:
        raise ContractViolation("COST_BOUND_UNAVAILABLE")
    limits = {"deadline": time() + seconds, "token_bound": bound}
    if inbox_capacity is not None:
        limits["inbox_capacity"] = inbox_capacity
    budget = diagnosis_budget(
        {BudgetResource.LLM_TOKEN: None, **quotas}, model_calls=CASE_MODEL_CALL_LIMIT,
    )
    return limits, budget


def recovery_state(store, case_id, execute):
    """Terminal cleanup needs neither a Provider nor an attached network."""
    with store.transaction(write=False) as tx:
        recover_cognition(tx, case_id)
        if not execute:
            return None
        owner, limits = tx.execution(case_id)
        if owner is None:
            raise ContractViolation("CASE_EXECUTION_NOT_INITIALIZED")
        case = tx.get(case_id)
        deadline = limits.get("deadline")
        if case.status == CaseStatus.RUNNING and (deadline is None or time() < deadline):
            return case.task, tuple(tx.inventories(case_id)), limits
    from anthill.host.loop import recover_terminal
    recover_terminal(store, case_id, external_reason="CASE_DEADLINE_REACHED")
    return None


def check_recovery(task, policy, model, limits, devices):
    if limits.get("runtime") in ("dsh-mock", "dsh"):
        raise ContractViolation("DSH_REQUIRES_FRESH_WORKSPACE")

    try:
        current = resolve_policy(
            deployed_devices=devices,
            host_policy=policy or default_read_policy(deployed_devices=devices),
            user_constraints=UserTaskConstraints(),
        )
    except PermissionDenied as exc:
        raise ContractViolation("RECOVERY_POLICY_CHANGED") from exc
    if (not task.readable_devices <= current.readable_devices
            or not task.allowed_operations <= current.allowed_operations
            or not task.allowed_config_sections <= current.allowed_config_sections
            or not current.excluded_fault_targets <= task.excluded_fault_targets):
        raise ContractViolation("RECOVERY_POLICY_CHANGED")
    bound = getattr(model, "token_bound", None)
    if type(bound) is not int or not 0 < bound <= limits["token_bound"]:
        raise ContractViolation("RECOVERY_PROVIDER_BOUND_CHANGED")
