"""Exercise native tools against committed observations, including a pause across external I/O."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from time import time
from uuid import uuid4

from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.errors import DomainError
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.evidence.observations import ContextEpochs
from anthill.evidence.observations import ObservationRecord, RawOutputRef
from anthill.host.budget import ACCESS_LIMITS
from anthill.host.dispatch import complete_external, dispatch, start
from anthill.host.executor import runtime_hooks
from anthill.host.history import confirm_delivery, record_reply
from anthill.context.projection import load_context

from anthill.network.reads import ReadRequest


def add_replay_purpose(calls):
    # The recorded SDK replies predate the required purpose field.
    for call in calls:
        fn = call["function"]
        if fn["name"] in {"read_observation", "search_observations", "search_evidence",
                          "query_topology", "recall_context"}:
            args = json.loads(fn["arguments"])
            args.setdefault("purpose", "Verify output.")
            fn["arguments"] = json.dumps(args)


def archive_case(store, case_id="case:access", *, allow=True, quotas=None,
                 existing=None, epochs=None):
    case = existing or CaseRecord(case_id=case_id, task=TaskContract(
        question="Where is the route?", goal=DiagnosisGoal.single_symptom("route missing"),
        readable_devices={"CE"}, allowed_operations={"READ_CLI"}, allowed_config_sections={"bgp"},
    ))
    roles = AgentRoleRegistry.from_package()
    hooks = runtime_hooks(roles=roles, read_gateway=None, store=store, allow_model_raw_output=allow,
                          epochs=epochs or ContextEpochs(config_epoch="cfg", state_epoch="state"),
                          )
    with store.transaction() as tx:
        if not existing:
            tx.create(case)
        tx.record(case_id, kind="runtime_epochs", **(epochs or ContextEpochs(config_epoch="cfg", state_epoch="state")).model_dump())
        actor = start(tx, case_id, "diagnosis.general", roles, hooks["authorize"],
                      {"deadline": time() + 120, "token_bound": 1000}, dict(ACCESS_LIMITS) | (quotas or {}))

    def record(oid="O1", data=b"alpha beta gamma", *, stderr=None, truncated=False, device="CE",
               epoch="cfg", command="show running-config bgpd", committed=True):
        archive = store.raw_outputs(case_id)
        refs = [RawOutputRef(stream="stdout", digest=archive.put(data), captured_bytes=len(data),
                             truncated=truncated, capture_complete=not truncated)]
        if stderr:
            refs.append(RawOutputRef(stream="stderr", digest=archive.put(stderr),
                                     captured_bytes=len(stderr), capture_complete=True))
        request = ReadRequest(case_id=case_id, request_id=oid, device=device, command="show running-config bgpd")
        row = ObservationRecord(
            case_id=case_id, observation_id=oid, request_id=oid, device=device, request=request,
            operation="READ_CLI", status="SUCCEEDED", collected_at=datetime.now(UTC),
            payload={"config_epoch": epoch, "state_epoch": "state", "executed_command": command},
            raw_archive_status="AVAILABLE", raw_output_refs=tuple(refs), truncated=truncated,
        )
        if committed:
            with store.transaction() as tx:
                tx.append_observation(row)
        return row

    async def call(name="read_observation", *, pause=None, presented=None, **args):
        turn = uuid4().hex
        if name == "read_observation":
            args.setdefault("observation", "O1")
            args.setdefault("purpose", "Verify captured output.")
        elif name == "search_observations":
            args.setdefault("observations", ["O1"])
        if name in {"search_observations", "search_evidence", "query_topology", "recall_context"}:
            args.setdefault("purpose", "Check the missing route.")
        with store.transaction() as tx:
            tx.claim_turn(case_id, actor, turn)
            # A tool-only fixture round has no model-visible bytes unless the caller
            # submitted a projection. Pair exactly that input with the recorded reply.
            basis = presented["projection"]["source_revision"] if presented else {
                "presentation": {"resident": [], "ws_protected_before": []}
            }
            tx.record(case_id, kind="invoked", turn=turn, actor=actor, selected=[], visible=[],
                      basis=basis)
            wire = json.dumps(presented, sort_keys=True).encode()
            attempt = dict(actor=actor, turn=turn, attempt=1, wire_sha256=sha256(wire).hexdigest())
            tx.record(case_id, kind="provider_request",
                      payload=dict(attempt, presentation=basis["presentation"]))
            feedback = presented["projection"]["feedback"] if presented else []
            tx.record(case_id, kind="provider_response", payload=dict(
                attempt, acknowledged_feedback=[[f["turn"], f["ordinal"]] for f in feedback],
            ))
            if presented is not None:
                assert confirm_delivery(tx, case_id, actor, turn, presented, (), presented["projection"]["material_refs"])
            record_reply(tx, case_id, actor, turn, {"role": "assistant", "tool_calls": [{
                "type": "function", "id": f"call_{turn}", "function": {"name": name, "arguments": json.dumps(args)},
            }]})
            event = dispatch(tx, case_id, turn, 0, roles=roles, authorize=hooks["authorize"],
                             resolve=hooks["resolve"], tools=hooks["tools"])
        if isinstance(event, tuple):
            run, commit = event
            value = error = None
            try:
                value = await run()
            except (ValueError, RuntimeError, OSError, DomainError):
                error = "TOOL_ERROR"
            if pause:
                pause()
            with store.transaction() as tx:
                event = complete_external(tx, case_id, turn, 0, commit, value, error)
        with store.transaction() as tx:
            tx.end_turn(case_id, turn)
        return event

    def context():
        with store.transaction(write=False) as tx:
            return load_context(tx, case_id, actor, roles, hooks["authorize"], hooks["resolve"], hooks["project"])

    return record, call, context, actor, hooks


def capacity_candidate(tx, case, actor, project, view, omitted, *, events=(), state=None):
    """Exercise a specific capacity cut against the projection's real frozen choice."""
    from anthill.context.capacity import Measurement
    from anthill.context.checkpoint import checkpoint
    from anthill.context.material_ranges import Ranges, Span
    from anthill.context.working_set import capacity_ranges
    from anthill.context.working_set_projection import Reduction, deferrable

    request = view["source_revision"].request
    choice, access = request.choice, request.access
    sources = {s.source.observation_id: s.source for s in choice.selected_ranges.spans}
    missing = Ranges(Span(sources[oid], a, b) for oid, a, b in omitted)
    assert choice.selected_ranges.covers(missing)
    steps = (*capacity_ranges(choice, access), deferrable(choice, access))
    before = Measurement(1200, len(json.dumps(view)), 1000, 1000, 100000, "test")
    cuts = tuple(Reduction(i, eligible & missing, before)
                 for i, eligible in enumerate(steps, 5) if eligible & missing)
    boundary = state or checkpoint(tx, case, actor)
    return project(tx, case, actor, tx.history(case, actor), events=events,
                   state={**boundary, "_request": request, "_reductions": cuts})
