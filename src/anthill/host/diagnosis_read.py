"""Authorize, attribute and settle network reads across the external I/O boundary."""

from collections.abc import Callable, Collection
from datetime import UTC, datetime
from time import time
from typing import Annotated
from uuid import uuid4

from pydantic import Field

from anthill.contracts.errors import ContractViolation, DomainError
from anthill.contracts.references import ReferenceIssue, canonical_ref
from anthill.evidence.anchors import substantive_text, verified_restore
from anthill.evidence.coverage import range_gaps
from anthill.evidence.observations import InMemoryObservationStore, ObservationRecord
from anthill.evidence.pool import register_span
from anthill.evidence.raw_outputs import MAX_WINDOW_BYTES
from anthill.evidence.read_reuse import reusable_observation
from anthill.evidence.tools import OBSERVATION_READ_ACTIONS
from anthill.host.budget import reservation_key
from anthill.host.epochs import current_epochs
from anthill.host.evidence_access import (
    authorize_observation,
    authorized_stdout,
    delivered_archive_ranges,
)
from anthill.host.history import (
    delivered_requests,
    material_delivered,
    raw_span_visible,
    require_current_basis,
)
from anthill.host.native_tools import tool_failure
from anthill.host.report_authority import (
    VERIFIER,
    assigned_targets,
)
from anthill.host.resources import BudgetResource
from anthill.network.errors import CliCommandDenied
from anthill.network.reads import ReadRequest
from anthill.network.tools import CliReadProposal, read_feedback
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.records import Text

_HypothesisRefs = Annotated[
    tuple[Text, ...],
    Field(max_length=4, description="Current delivered hyp: references. For verification use assigned versions only."),
]


class AttributedRead(CliReadProposal):
    """Read authorized CLI output. Failed or incomplete output cannot establish absence."""

    hypothesis_refs: _HypothesisRefs = ()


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


def prepare_read(tx, case_id, actor, proposal: AttributedRead, *,
                 read_gateway, read_access, read_seconds, epochs, reserve, deliver_stdout):
    """Return the external operation and its transactional completion callback."""
    require_current_basis(tx, case_id, actor, topology=False)
    case = tx.get(case_id)
    request_id = f"read:{uuid4().hex}"
    observations = InMemoryObservationStore()
    gateway = read_gateway(case, observations, actor)
    _, refresh = read_access(tx, case_id, actor, gateway=gateway)
    capability = tx.instances(case_id)[actor]["capability"]
    if not refresh and "refresh_reason" in proposal.model_fields_set:
        raise tool_failure("UNSUPPORTED_FIELD", "refresh_reason",
                           "This environment is static. Omit refresh_reason and reuse its observations.")
    if capability == "diagnosis.scoping" and "hypothesis_refs" in proposal.model_fields_set:
        raise tool_failure("UNSUPPORTED_FIELD", "hypothesis_refs",
                           "Scoping reads describe the network; omit hypothesis_refs.")
    requests = delivered_requests(tx, case_id, actor) & tx.relations(case_id).keys()
    binding = next(iter(requests)) if len(requests) == 1 else None
    try:
        request, _ = gateway.admit_cli_request(ReadRequest(
            case_id=case_id, request_id=request_id, device=proposal.device,
            command=proposal.command, task_ref=binding,
        ))
    except CliCommandDenied as exc:
        if exc.code == "COMMAND_FAMILY_DENIED":
            exc.allowed_commands = gateway.replay_commands(
                proposal.device, case_id=case_id,
                authorized=(proposal.device in case.task.readable_devices), permits=None,
            ) or ()
        raise
    attribute = _associate(tx, case_id, actor, proposal, capability, binding)
    seconds = max(0, tx.execution(case_id)[1]["deadline"] - time())
    if read_seconds is not None:
        seconds = min(seconds, read_seconds)

    def reusable(current):
        task = current.get(case_id).task
        rows = [row for row in current.observations(case_id) if authorize_observation(task, row)]
        return reusable_observation(request, rows, epochs, datetime.now(UTC))

    if not proposal.refresh_reason and (previous := reusable(tx)) is not None:
        async def load():
            return previous

        def commit_reuse(fresh, value, error):
            if error or value is None:
                return {"status": error}
            if reusable(fresh) != previous:
                raise ContractViolation("READ_REUSE_INVALIDATED")
            if not attribute(fresh, previous.observation_id):
                return {"observation_id": previous.observation_id, "status": "READ_CONTEXT_CHANGED"}
            result = read_feedback(previous, request, reused=True).model_dump(mode="json")
            return deliver_stdout(fresh, case_id, actor, previous, result)

        return load, commit_reuse

    reservation = reservation_key(case_id, request_id)
    reserve(tx, case_id, {BudgetResource.NETWORK_READ: 1}, reservation)

    async def run():
        return await gateway.read(request, timeout_seconds=seconds)

    def commit(fresh, value, error):
        if value is None:
            if gateway.was_dispatched(request_id):
                return {"status": error, "usage_uncertain": True}
            count, observation = 0, None
        else:
            if not value.matches_request(request):
                raise ContractViolation("OBSERVATION_REQUEST_MISMATCH")
            feedback = read_feedback(value, request)
            count = feedback.physical_reads
            if count is None:
                count = feedback.adapter_calls
            (observation,) = observations.all_for_case(case_id)
            if observation != value:
                raise ContractViolation("OBSERVATION_REQUEST_MISMATCH")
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
        observation = fresh.register_observation(observation)
        if error:
            return {"status": error}
        result = read_feedback(observation, request).model_dump(mode="json")
        if not attribute(fresh, observation.observation_id):
            return {"observation_id": result["observation_id"], "status": "READ_CONTEXT_CHANGED"}
        return deliver_stdout(fresh, case_id, actor, observation, result)
    return run, commit


def deliver_stdout(
    tx,
    case_id,
    actor,
    observation: ObservationRecord,
    result: dict,
    *,
    allow_model_raw_output,
    store,
    epochs,
    material,
) -> dict:
    """Publish an authorized first stdout window using the existing span contract."""
    if cli_status := observation.payload.get("cli_status"):
        result = {**result, "cli_status": cli_status}
    if not allow_model_raw_output or store is None:
        return result
    result = {key: value for key, value in result.items() if key != "archived_stdout"}
    case = tx.get(case_id)
    oid = observation.observation_id
    raw = next((item for item in observation.raw_output_refs if item.stream == "stdout"), None)

    def unavailable(code):
        return {**result, "raw_delivery": code}

    if (
        not authorized_stdout(case, observation)
        or not observation.matches_epochs(epochs)
        or not observation.matches_epochs(current_epochs(tx, case_id))
        or raw is None
    ):
        return unavailable("ARCHIVE_SOURCE_UNAVAILABLE")
    end = min(raw.captured_bytes, MAX_WINDOW_BYTES)
    # Reuse verified prior windows without charging new raw bytes or rereading the archive.
    for _, events in reversed(tx.history(case_id, actor)):
        for event in reversed(events):
            old = event.get("result")
            if (
                event["name"] not in OBSERVATION_READ_ACTIONS | {"read_cli"}
                or not isinstance(old, dict)
                or old.get("observation_id") != oid
                or old.get("start_byte") != 0
                or old.get("end_byte") != end
                or not old.get("material_ref")
            ):
                continue
            if "text" in old and verified_restore(tx, case_id, old, material) is not None:
                visible = raw_span_visible(tx, case_id, actor, old["material_ref"])
                fields = ("stream", "start_byte", "end_byte", "material_ref")
                if not visible:
                    fields += ("text", "_archive_digest", "_archive_stamp")
                return {
                    **result,
                    **{key: old[key] for key in fields},
                    "raw_delivery": "ALREADY_VISIBLE" if visible else "ATTACHED",
                    "captured_bytes": raw.captured_bytes,
                    "next_byte": end if end < raw.captured_bytes else None,
                }
    revision, budget = tx.budget(case_id)
    prior = delivered_archive_ranges(tx, case_id, actor, oid, "stdout", raw.digest)
    required = sum(b - a for a, b in range_gaps((0, end), prior))
    if (
        budget.available(BudgetResource.ARCHIVE_SCAN_BYTES) < raw.captured_bytes
        or budget.available(BudgetResource.MODEL_RAW_BYTES) < required
    ):
        return unavailable("ARCHIVE_DELIVERY_BUDGET")
    archive = store.raw_outputs(case_id)
    scanned = 0

    def account(count):
        nonlocal scanned
        scanned += count

    lease = f"read-stdout:{actor}:{uuid4().hex}"
    quotas = {BudgetResource.ARCHIVE_SCAN_BYTES: raw.captured_bytes}
    if required:
        quotas[BudgetResource.MODEL_RAW_BYTES] = required
    budget.reserve(lease, quotas)
    delivered = 0
    try:
        stamp = archive.archive_stamp(raw.digest, raw.captured_bytes)
        data = archive.read_range(raw.digest, raw.captured_bytes, 0, end, account=account).data
        if archive.archive_stamp(raw.digest, raw.captured_bytes) != stamp:
            return unavailable("ARCHIVE_SOURCE_UNAVAILABLE")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            if end < raw.captured_bytes and exc.reason == "unexpected end of data":
                data = data[: exc.start]
                text = data.decode("utf-8")
                end = len(data)
            else:
                return unavailable("ARCHIVE_INVALID_UTF8_RANGE")
        if not substantive_text(text):
            return unavailable("ARCHIVE_NO_SUBSTANTIVE_TEXT")
        span = register_span(tx, case_id, oid, raw, 0, data)
        if material(tx, case_id, span.span_id) != span.span_id:
            return unavailable("ARCHIVE_SOURCE_UNAVAILABLE")
        delivered = sum(b - a for a, b in range_gaps((0, end), prior))
        return {
            **result,
            "text": text,
            "stream": "stdout",
            "start_byte": 0,
            "end_byte": end,
            "material_ref": span.span_id,
            "_archive_digest": raw.digest,
            "_archive_stamp": list(stamp),
            "raw_delivery": "ATTACHED",
            "captured_bytes": raw.captured_bytes,
            "next_byte": end if end < raw.captured_bytes else None,
        }
    except DomainError:
        return unavailable("ARCHIVE_DELIVERY_UNAVAILABLE")
    finally:
        budget.commit(
            lease,
            {
                BudgetResource.ARCHIVE_SCAN_BYTES: scanned,
                **({BudgetResource.MODEL_RAW_BYTES: delivered} if delivered else {}),
            },
        )
        tx.replace_budget(case_id, budget, expected_revision=revision)
