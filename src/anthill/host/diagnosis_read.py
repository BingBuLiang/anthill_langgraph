"""Authorize, attribute and settle network reads across the external I/O boundary."""

from collections.abc import Callable, Collection
from datetime import UTC, datetime
from time import time
from uuid import uuid4

from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.read_reuse import diagnosis_read_key, reusable_observation
from anthill.evidence.references import ReferenceIssue, canonical_ref
from anthill.host.budget import reservation_key
from anthill.host.history import (
    delivered_requests,
    material_delivered,
)
from anthill.host.native_tools import tool_failure
from anthill.host.permissions import ReadPermissionPolicy
from anthill.host.read_coordinator import commit_observation
from anthill.host.report_authority import (
    VERIFIER,
    assigned_targets,
)
from anthill.host.resources import BudgetResource
from anthill.host.tool_history import require_current_basis
from anthill.network.tools import CliReadProposal, DiagnosisReadProposal, admit_read, execute_read
from anthill.reasoning.graph import EpistemicState


def bind_read_hypotheses(
    refs: tuple[str, ...],
    authorized: Collection[str],
    bind_version: Callable[[str, str], str] | None,
) -> tuple[str, ...]:
    """Validate each association without changing the native proposal."""
    accepted = []
    for i, ref in enumerate(refs):
        field = f"hypothesis_refs[{i}]"
        identity = canonical_ref(ref)
        if identity not in authorized:
            raise ReferenceIssue(
                "DIAGNOSIS_READ_UNKNOWN", "HYPOTHESIS", field, "",
                guidance="Use a hypothesis available to this role or omit the association.",
            )
        if ref != identity:
            stamp = ref.rpartition("@")[2]
            if not stamp.isascii() or not stamp.isdecimal() or stamp.startswith("0"):
                raise ReferenceIssue(
                    "HYPOTHESIS", "WRONG_TYPE", field, "",
                    guidance="Use the exact delivered version_ref with a positive snapshot version.",
                )
            if bind_version is None:
                raise ReferenceIssue(
                    "DIAGNOSIS_READ_UNKNOWN", "HYPOTHESIS", field, "",
                    guidance="This read has no authority to associate a versioned hypothesis.",
                )
            identity = bind_version(ref, field)
        accepted.append(identity)
    return tuple(dict.fromkeys(accepted))


def _associate(tx, case_id, actor, proposal, capability, binding):
    state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
    delivered = material_delivered(tx, case_id, actor)
    assigned = assigned_targets(tx, case_id, actor)
    hypotheses = {
        ref: f"{ref}@{hyp.version}" for ref in state.hypothesis_refs
        if (hyp := state.hypothesis(ref)) is not None
    }
    current_refs = {key: pin for key, pin in hypotheses.items()
                    if pin in delivered and (actor != VERIFIER or pin in assigned)}

    def bind(ref, _field):
        if ref not in current_refs.values():
            raise ContractViolation("READ_HYPOTHESIS_VERSION_UNAVAILABLE")
        return ref

    bound = bind_read_hypotheses(proposal.hypothesis_refs, current_refs, bind)
    bound = tuple(current_refs.get(ref, ref) for ref in bound)
    if capability == VERIFIER and not bound and binding:
        targets = tx.message(case_id, binding).get("targets", ())
        if len(targets) == 1 and targets[0] in current_refs.values():
            bound = (targets[0],)  # Association only; this creates no support or verification.

    def attribute(fresh, observation_id):
        latest = EpistemicState.from_events(case_id, fresh.diagnosis_events(case_id))
        current = all(
            (hyp := latest.hypothesis(ref.partition("@")[0])) is not None
            and hyp.version == int(ref.rpartition("@")[2])
            for ref in bound
        )
        if bound:
            fresh.record(case_id, kind="read_attribution", actor=actor,
                         observation_id=observation_id,
                         hypothesis_refs=list(bound) if current else [],
                         source_context_changed=not current)
        return current
    return attribute


def prepare_read(tx, case_id, actor, proposal: CliReadProposal | DiagnosisReadProposal, *,
                 read_gateway, read_access, resolve, read_seconds, snapshot, epochs,
                 capabilities, reserve, cli_stdout):
    """Return the external operation and its transactional completion callback."""
    require_current_basis(tx, case_id, actor, topology=False)
    case = tx.get(case_id)
    request_id = f"read:{uuid4().hex}"
    observations = InMemoryObservationStore()
    gateway = read_gateway(case, observations, actor)
    operations, _, refresh = read_access(tx, case_id, actor, gateway=gateway)
    capability = tx.instances(case_id)[actor]["capability"]
    if not refresh and "refresh_reason" in proposal.model_fields_set:
        raise tool_failure("UNSUPPORTED_FIELD", "refresh_reason",
                           "This environment is static. Omit refresh_reason and reuse its observations.")
    if capability == "diagnosis.scoping" and "hypothesis_refs" in proposal.model_fields_set:
        raise tool_failure("UNSUPPORTED_FIELD", "hypothesis_refs",
                           "Scoping reads describe the network; omit hypothesis_refs.")
    requests = delivered_requests(tx, case_id, actor) & tx.relations(case_id).keys()
    binding = next(iter(requests)) if len(requests) == 1 else None
    request = admit_read(
        case, request_id, proposal, binding=binding, gateway=gateway, operations=operations,
        check=ReadPermissionPolicy.for_task(case.task).check, tool_failure=tool_failure,
    )
    if any(not resolve(tx, case_id, actor, ref) for ref in getattr(proposal, "evidence_refs", ())):
        raise PermissionDenied("EVIDENCE_UNAVAILABLE")
    attribute = _associate(tx, case_id, actor, proposal, capability, binding)
    seconds = max(0, tx.execution(case_id)[1]["deadline"] - time())
    if read_seconds is not None:
        seconds = min(seconds, read_seconds)

    def reusable(current, feedback=None):
        _, ledger, _, _, observations = snapshot(current, case_id)
        return reusable_observation(
            diagnosis_read_key(request, epochs), feedback, case_id=case_id, epochs=epochs,
            observations=observations, ledger=ledger, evaluated_at=datetime.now(UTC),
        )

    if not proposal.refresh_reason and (reused := reusable(tx)) is not None:
        previous, _ = reused

        async def load():
            return previous

        def commit_reuse(fresh, value, error):
            if error or value is None:
                return {"status": error}
            if reusable(fresh, value) is None:
                raise ContractViolation("READ_REUSE_INVALIDATED")
            result = value.model_copy(update={
                "request": request, "adapter_calls": 0, "physical_reads": 0, "reused": True,
            }).model_dump(mode="json")
            if not attribute(fresh, value.observation_id):
                return {"observation_id": value.observation_id, "status": "READ_CONTEXT_CHANGED"}
            return cli_stdout(fresh, case_id, actor, fresh.observation(case_id, value.observation_id), result)

        return load, commit_reuse

    reservation = reservation_key(case_id, request_id)
    reserve(tx, case_id, {BudgetResource.NETWORK_READ: 1}, reservation)

    async def run():
        return await execute_read(gateway, request, ObservationInterpreter(capabilities), remaining_seconds=seconds)

    def commit(fresh, value, error):
        if value is None:
            if gateway.was_dispatched(request_id):
                return {"status": error, "usage_uncertain": True}
            count, observation = 0, None
        else:
            feedback = value[0]
            count = feedback.physical_reads
            if count is None:
                count = feedback.adapter_calls
            (observation,) = observations.all_for_case(case_id)
        revision, ledger = fresh.budget(case_id)
        ledger.commit(reservation, {BudgetResource.NETWORK_READ: count})
        fresh.replace_budget(case_id, ledger, expected_revision=revision)
        current_case = fresh.get(case_id)
        if current_case.revision != case.revision or current_case.task != case.task:
            fresh.record(case_id, kind="read_context_changed", actor=actor,
                         observation_id=observation.observation_id if value is not None else None,
                         reason_code="MODEL_CASE_CONTEXT_CHANGED")
            return {"status": "MODEL_CASE_CONTEXT_CHANGED"}
        if value is None or observation is None:
            return {"status": error or "READ_FAILED"}
        feedback, result = value
        commit_observation(fresh, observation, result)
        if error:
            return {"status": error}
        result = feedback.model_dump(mode="json")
        if not attribute(fresh, feedback.observation_id):
            return {"observation_id": result["observation_id"], "status": "READ_CONTEXT_CHANGED"}
        return cli_stdout(fresh, case_id, actor, observation, result)
    return run, commit
