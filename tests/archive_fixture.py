"""Exercise native tools against committed observations, including a pause across external I/O."""

import json
from datetime import UTC, datetime
from time import time
from uuid import uuid4

from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.errors import DomainError
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.evidence.epochs import ContextEpochs
from anthill.evidence.observation_records import ObservationRecord, RawOutputRef
from anthill.evidence.records import Coverage, EvidenceRecord, VersionAnchor
from anthill.host.budget import ACCESS_LIMITS
from anthill.host.dispatch import complete_external, dispatch, start
from anthill.host.executor import runtime_hooks
from anthill.host.history import confirm_delivery, record_reply
from anthill.host.session import load_context
from anthill.network.capabilities import containerlab_capabilities
from anthill.network.reads import ReadRequest


def archive_case(store, case_id="case:access", *, allow=True, quotas=None, enabled=True,
                 existing=None, epochs=None):
    case = existing or CaseRecord(case_id=case_id, task=TaskContract(
        question="Where is the route?", goal=DiagnosisGoal.single_symptom("route missing"),
        readable_devices={"CE"}, allowed_operations={"READ_DEVICE_CONFIG"}, allowed_config_sections={"bgp"},
    ))
    roles = AgentRoleRegistry.from_package()
    hooks = runtime_hooks(roles=roles, read_gateway=None, store=store, allow_model_raw_output=allow,
                          epochs=epochs or ContextEpochs(config_epoch="cfg", state_epoch="state"),
                          capabilities=containerlab_capabilities(), workbench_enabled=enabled)
    with store.transaction() as tx:
        if not existing:
            tx.create(case)
        actor = start(tx, case_id, "diagnosis.general", roles, hooks["authorize"],
                      {"deadline": time() + 120, "token_bound": 1000}, dict(ACCESS_LIMITS) | (quotas or {}))

    def record(oid="obs:1", data=b"alpha beta gamma", *, stderr=None, truncated=False, device="CE",
               epoch="cfg", command="show running-config bgp", committed=True):
        archive = store.raw_outputs(case_id)
        refs = [RawOutputRef(stream="stdout", digest=archive.put(data), captured_bytes=len(data),
                             truncated=truncated, capture_complete=not truncated)]
        if stderr:
            refs.append(RawOutputRef(stream="stderr", digest=archive.put(stderr),
                                     captured_bytes=len(stderr), capture_complete=True))
        request = ReadRequest(case_id=case_id, request_id=oid, device=device, operation="READ_DEVICE_CONFIG",
                              args={"section": "bgp"})
        row = ObservationRecord(
            case_id=case_id, observation_id=oid, request_id=oid, device=device, request=request,
            operation=request.operation, status="SUCCEEDED", collected_at=datetime.now(UTC),
            payload={"config_epoch": epoch, "state_epoch": "state", "command": command},
            raw_archive_status="AVAILABLE", raw_output_refs=tuple(refs), truncated=truncated,
        )
        if committed:
            with store.transaction() as tx:
                tx.append_observation(row)
                tx.append_evidence(EvidenceRecord(
                    case_id=case_id, observation_id=oid, evidence_id=f"ev:{oid}:raw-cli",
                    subject_key=oid, fact={"kind": "raw_cli", "archive_digest": refs[0].digest},
                    coverage=Coverage(domain="bgp", completeness="PARTIAL", negative_proof="OPEN_WORLD"),
                    origin="OBSERVED_STATE", parser_version="fixture",
                    version=VersionAnchor(observed_at=row.collected_at, config_epoch=epoch, state_epoch="state"),
                ))
        return row

    async def call(name="restore_evidence", *, pause=None, presented=None, **args):
        turn = uuid4().hex
        if name == "restore_evidence":
            args.setdefault("observation_id", "obs:1")
        else:
            args.setdefault("observation_ids", ["obs:1"])
        with store.transaction() as tx:
            tx.claim_turn(case_id, actor, turn)
            if presented is not None:
                assert confirm_delivery(tx, case_id, actor, turn, presented, (), presented["workbench"]["material_refs"])
            tx.record(case_id, kind="invoked", turn=turn, actor=actor, selected=[], visible=[])
            record_reply(tx, case_id, actor, turn, {"role": "assistant", "tool_calls": [{
                "type": "function", "id": turn, "function": {"name": name, "arguments": json.dumps(args)},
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
