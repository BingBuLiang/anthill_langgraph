"""Assemble the existing Host execution interfaces for this Case."""

from anthill.case.results import admit_finish
from anthill.host.dispatch import start
from functools import partial
from anthill.host.executor import runtime_hooks, validate_runtime_input, topology_snapshot
from anthill.host.loop import run_case
from anthill.host.permissions import ReadPermissionPolicy
from anthill.host.report_authority import validate_report
from anthill.infrastructure.storage.diagnosis import persist_initial


async def run_diagnosis(
    store, case_id, *, network, capabilities, epochs, roles, model, root, limits, quotas,
    trace, read_seconds, budget=None, recover=False, allow_model_raw_output=False, initial=None, workbench_enabled=True,
):
    hooks = runtime_hooks(
        command_catalog=getattr(network, "command_catalog", None),
        workbench_enabled=workbench_enabled, store=store, roles=roles, capabilities=capabilities, epochs=epochs,
        read_seconds=read_seconds,
        allow_model_raw_output=allow_model_raw_output,
        read_gateway=lambda active_case, observations, initiator: network.gateway(
            case=active_case, capabilities=capabilities, observations=observations,
            permissions=ReadPermissionPolicy.for_task(active_case.task), initiator=initiator,
        ),
    )
    model.validate_input = lambda wire: validate_runtime_input(
        store, case_id, wire, hooks["resolve"], hooks["authorize"], project=hooks["project"],
    )
    if initial is not None:
        persist_initial(
            store, *initial, initialize=lambda tx: start(
                tx, case_id, root, roles, hooks["authorize"], limits, quotas, budget=budget,
            ),
        )
        trace.store = store
        trace.events.clear()
    return await run_case(
        store, case_id, root=root, roles=roles, invoke=model.invoke, limits=limits, quotas=quotas,
        budget=budget, recover=recover, validate_report=validate_report,
        admit_finish=partial(admit_finish, topology_basis=lambda tx: topology_snapshot(
            tx, case_id, store, epochs, capabilities, allow_model_raw_output,
        )[3].citation_basis()),
        recover_context=(
            (lambda tx, case: tx.record(case, kind="runtime_epochs", **epochs.model_dump()))
            if recover else None
        ),
        **hooks,
    )
