"""Bind authorised domain operations to the single instance Runtime."""

from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from time import time
from uuid import uuid4

from pydantic import TypeAdapter

from anthill.reasoning.records import IndependentEvaluation, Producer
from anthill.agents.cognition import ProposeHypotheses, ReviseHypothesis, SubmitClaims
from anthill.knowledge.skill_material import KnowledgeSlice
from anthill.agents.reads import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.agents.general_diagnosis.terminal import TerminalAction
from anthill.host.resources import BudgetResource
from anthill.evidence.status import ObservationStatus
from anthill.topology.relations import TopologyProducer
from anthill.topology.updates import (
    ScopingStructuralAssertions, StructuralAssertionArguments, validate_structural_assertion,
)
from anthill.host.exceptions import BudgetExceeded
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.host.dispatch import lineage
from anthill.host.evidence_execution import EvidenceAccess
from anthill.host.scopes import ScopeExpansionProposal, ScopeExpansionRequest
from anthill.evidence.capture import capture_within_projection
from anthill.evidence.coverage import range_gaps
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.references import evidence_pin
from anthill.evidence.topology_sources import assertion_basis, topology_source_lookup
from anthill.evidence.read_reuse import diagnosis_read_key, reusable_observation
from anthill.evidence.receipts import Receipt, _substantive_text, retained_span_id
from anthill.evidence.excerpts import EvidenceSpan
from anthill.topology.requests import QueryTopologyAction
from anthill.evidence.requests import ReadEvidenceAction, SearchEvidenceAction
from anthill.agents.inspection import RecallEvidenceAction
from anthill.network.cli_topology import archived_cli_source, extract_cli_topology, scoped_public_ipv4_route
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES, MAX_WINDOW_BYTES
from anthill.network.selectors import current_network_view_status, network_view_hints, pre_policy_view_key
from anthill.host.decision_sources import evidence_source, material_delivered
from anthill.host.diagnosis_read import (
    AdmittedDiagnosisRead, bind_read_hypotheses, diagnosis_read_request,
)
from anthill.host.permissions import ReadPermissionPolicy
from anthill.host.read_coordinator import commit_observation
from anthill.host.report_authority import evaluation_delivered, record_evaluation
from anthill.host.scope import revise_scope
from anthill.host.structural_batch import apply_assertion_parts
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.observations import InMemoryObservationStore
from anthill.network.reads import READ_CLI, ReadRequest
from anthill.reasoning.cognition import stage_cognition
from anthill.reasoning.decision import candidate_for, propose_result
from anthill.reasoning.epistemic_state import EpistemicState
from anthill.reasoning.reports import evaluation_for, evaluations, formal_request, resolve_target
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillSessionState
from anthill.reasoning.versions import bind_delivered_version
from anthill.workbench.cognition import cognition_view
from anthill.topology.structural_assertions import locate_assertion_subjects, stage_structural_assertion
from anthill.topology.inspection import inspect_topology, query_path, recalled_structure
from anthill.topology.query import select_topology
from anthill.topology.versions import topology_version
from anthill.workbench.context_pack import build_context_pack
from anthill.workbench.projection import compact_schema, project_workbench
from anthill.workbench.working_set import projection_basis, select_working_set
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.infrastructure.agent_backends.structured_openai import MAX_INPUT_BYTES


def _tool(name, model, callback, *, external=False, menu_model=None):
    parser = TypeAdapter(model)
    def bind(tx, case_id, actor, args):
        return callback(tx, case_id, actor, parser.validate_python(args))
    wire = {"type": "function", "function": {
        "name": name, "parameters": compact_schema(
            TypeAdapter(menu_model).json_schema() if menu_model else parser.json_schema(),
            description_limit=200,
        ),
    }}
    return (wire, bind, "external") if external else (wire, bind)


def _authorize_observation(task, observation):
    if observation.request is None or not observation.matches_request(observation.request):
        return False
    try:
        ReadPermissionPolicy.for_task(task).check(task, observation.request)
    except DomainError:
        return False
    return True


_PROTECTED_RESERVES = {
    BudgetResource.NETWORK_READ: "reserve_network_reads",
    BudgetResource.EVIDENCE_ACCESS: "reserve_evidence_accesses",
    BudgetResource.ARCHIVE_SCAN_BYTES: "reserve_archive_scan_bytes",
    BudgetResource.MODEL_RAW_BYTES: "reserve_model_raw_bytes",
}


def _reserve(tx, case_id, actor, quotas, identity, *, settle=False):
    revision, ledger = tx.budget(case_id, "execution")
    limits = tx.instances(case_id)[actor].get("limits") or {}
    raw = BudgetResource.MODEL_RAW_BYTES
    if raw in quotas and (local_limit := limits.get("model_raw_bytes")) is not None:
        charged = sum(amounts.get(raw, 0) for charged_id, amounts in (
            ledger.completed | ledger.reservations
        ).items() if charged_id.startswith(f"archive:{actor}:"))
        if charged + quotas[raw] > local_limit:
            raise BudgetExceeded("INSTANCE_RAW_BYTES_EXHAUSTED")
    def protected(resource):
        floor = limits.get(_PROTECTED_RESERVES.get(resource), 0)
        authorized = ledger.limits.get(resource)
        return floor if authorized is None or authorized >= floor else 0

    if any(ledger.available(resource) < amount + protected(resource)
           for resource, amount in quotas.items()):
        raise BudgetExceeded("RESOURCE_RESERVE_REQUIRED")
    ledger.reserve(identity, quotas)
    if settle:
        ledger.commit(identity, quotas)
    tx.replace_budget(case_id, "execution", ledger, expected_revision=revision)


def _charge(tx, case_id, actor, resource):
    _reserve(tx, case_id, actor, {resource: 1}, uuid4().hex, settle=True)


def runtime_hooks(
    *, roles, read_gateway, capabilities, epochs, allow_model_raw_output=False,
    skill_registry=None, store=None, read_seconds=None,
):
    """Bind one Case's frozen policy and real read gateway; SQLite owns all mutable state."""
    registered = frozenset(roles.ids())

    def material(tx, case_id, ref):
        if ref.startswith("span:") and not allow_model_raw_output:
            return None
        try:
            row, source, span = evidence_source(tx, case_id, ref, epochs=epochs)
        except (DomainError, KeyError):
            return None
        if not _authorize_observation(tx.get(case_id).task, source):
            return None
        return span.span_id if span else f"{row.evidence_id}@{evidence_pin(row)}"

    def resolve(tx, case_id, actor, ref):
        if candidate := candidate_for(tx, case_id, ref):
            return ref if candidate["actor"] == actor else None
        if evaluation := evaluation_for(tx, case_id, ref):
            if evaluation["actor"] == actor or evaluation_delivered(tx, case_id, actor, ref):
                return ref
            # While composing the first wire, admit only an evaluation already
            # attached to an actual REPORT addressed to this instance.
            for _, event in tx.pending(case_id, actor):
                if "message_id" not in event:
                    continue
                message = tx.message(case_id, event["message_id"])
                if (message["primitive"] == "REPORT" and ref in message["references"]
                        and message["sender"] == evaluation["actor"]
                        and message["request_id"] == evaluation["request_id"]):
                    return ref
            return None
        if target := resolve_target(tx, case_id, ref):
            if target in material_delivered(tx, case_id, actor):
                return target
            for parent, (_, callee) in tx.relations(case_id).items():
                if actor == callee and target in tx.message(case_id, parent)["references"]:
                    return target
            return None
        pin = material(tx, case_id, ref)
        if pin is not None and any(
            "message_id" in event and pin in tx.message(case_id, event["message_id"])["references"]
            for _, event in tx.pending(case_id, actor)
        ):
            return pin
        return pin if pin in material_delivered(tx, case_id, actor) else None

    def authorize(tx, case_id, actor, op, target):
        if op in {"start", "discover", "invoke", "request", "handoff"}:
            return target in registered
        if op == "disclose":
            ref = target[1]
            if evaluation := evaluation_for(tx, case_id, ref):
                return (evaluation["actor"] == actor
                        or evaluation_delivered(tx, case_id, actor, ref))
            if ref.startswith(("ev:", "span:")):
                return ref in material_delivered(tx, case_id, actor) and material(tx, case_id, ref) == ref
            return not ref.startswith("result:") and resolve(tx, case_id, actor, ref) == ref
        if op in {"receive", "discover_instance", "describe_task", "inform", "report",
                  "accept_handoff"}:
            return target in tx.instances(case_id)
        return op in {"dispatch", "inherit_request", "inherit_event", "cancel", "finish"}

    def snapshot(tx, case_id):
        ledger = InMemoryEvidenceLedger()
        case = tx.get(case_id)
        observations = tuple(
            row for row in tx.observations(case_id) if _authorize_observation(case.task, row)
        )
        visible = {row.observation_id for row in observations}
        for row in tx.evidence(case_id):
            if row.observation_id in visible:
                ledger.append_once(row)
        topology = tx.topology(case_id)
        raw_lookup = None
        if store:
            _, budget = tx.budget(case_id, "execution")
            raw_lookup = topology_source_lookup(
                store, case, DiagnosisTrace(case_id, store), epochs,
                allow_text=allow_model_raw_output,
                scan_limit=budget.available(BudgetResource.ARCHIVE_SCAN_BYTES),
                permits_observation=lambda row: _authorize_observation(case.task, row),
            )
        selection = select_topology(
            topology=topology, observations=observations, ledger=ledger, capabilities=capabilities,
            epochs=epochs, inventories=tx.inventories(case_id),
            devices=case.task.readable_devices, known_devices=case.task.readable_devices,
            raw_material=raw_lookup,
        )
        return case, ledger, topology, selection, observations

    def project_archive_windows(tx, case_id, actor, history, budget, output):
        if not allow_model_raw_output or store is None:
            return []
        authorized = material_delivered(tx, case_id, actor)
        case = tx.get(case_id)
        row = tx.instances(case_id)[actor]
        access = EvidenceAccess(
            store=store, case=lambda: case, actor=actor, allow_text=True, budget=budget,
            trace=DiagnosisTrace(case_id, store), epochs=epochs,
            remaining_seconds=lambda: row["deadline"] - time(),
            persist_budget=lambda _: None,
            raw_turn_bytes=(row.get("limits") or {}).get("model_raw_bytes"),
        )
        quoted = {}
        for turn, (_, entries) in enumerate(history, 1):
            for action in entries:
                result = action.get("result")
                if action["name"] != "restore_evidence" or not isinstance(result, dict):
                    continue
                pin = result.get("material_ref")
                if not pin or (turn != len(history) and pin not in authorized):
                    continue
                if material(tx, case_id, pin) != pin:
                    continue
                span = tx.span(case_id, pin)
                source = tx.observation(case_id, span.observation_id)
                raw = next(item for item in source.raw_output_refs if item.stream == span.stream)
                receipt = Receipt(
                    case_id, source.observation_id, span.stream, span.start_byte, span.end_byte,
                    span.blob_digest, span.slice_digest, raw, access.epoch_match(source),
                    access.epoch_snapshot(source)[1], case.task.revision,
                )
                # The tool has already reserved/settled transmission and verified this range.
                # This temporary projection cache cannot be used as independent delivery authority.
                access.receipts[span.receipt_id] = receipt
                access.working_set.access_recency[receipt.locator] = turn
                if pin in authorized:
                    access.working_set.recent_exploration[receipt.locator] = turn
                window = {
                    **receipt.audit(span.receipt_id), "text": result["text"],
                    "device": source.device, "operation": source.operation,
                    "epoch_match": receipt.epoch_match, "evidence_ref": pin,
                    "captured_bytes": raw.captured_bytes, "truncated": raw.truncated,
                    "capture_complete": raw.capture_complete,
                    "projection_source": "TOOL_RESULT" if turn == len(history) else "REPROJECT",
                }
                quoted[pin] = {"operation": "restore", "status": "OK", "windows": [window]}
        if not quoted:
            return []
        access.working_set.sequence = len(history)
        decision_refs, associated_refs = projection_basis(output)
        windows = select_working_set(
            access, list(quoted.values()), decision_refs=decision_refs,
            associated_refs=associated_refs, current_stdout_only=True,
            fits=lambda items: len(dumps([output, items], ensure_ascii=False).encode()) <= MAX_INPUT_BYTES,
        )
        for item in windows:
            item.pop("receipt_id", None)
            item.pop("source_ref", None)
            if item.get("evidence_ref") not in quoted:
                item.pop("evidence_ref", None)
        return windows

    def project(tx, case_id, actor, history):
        case, ledger, topology, selection, observations = snapshot(tx, case_id)
        _, budget = tx.budget(case_id, "execution")
        pack = build_context_pack(
            case=case, scope=tx.scope(case_id), network_view=topology, ledger=ledger,
            capabilities=capabilities, budget=budget, budget_stage="VERIFICATION",
            epochs=epochs, observations=observations, relation_projection=selection,
        )
        state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
        graph = cognition_view(state, lambda ref, _: _pin_version(material(tx, case_id, ref)))
        output = project_workbench(pack.model_dump(mode="json", exclude_none=True))
        output["source_revision"] = _source_revision(tx, case_id)
        if supported_views := network_view_hints(observations, epochs):
            output.setdefault("authorized_investigation", {})["network_view_capabilities"] = supported_views
        output["cognition"] = graph
        _, limits = tx.execution(case_id)
        pending = tx.pending(case_id, actor)[:limits.get("inbox_capacity")]
        current_reports = {
            (ref, message["sender"], message["request_id"])
            for _, event in pending if "message_id" in event
            for message in (tx.message(case_id, event["message_id"]),)
            if message["primitive"] == "REPORT"
            and authorize(tx, case_id, actor, "receive", message["sender"])
            for ref in message["references"] if ref.startswith("v:")
        }
        visible_claims = {row["version_ref"] for row in graph.get("nodes", ())
                          if row.get("kind") == "claim"}
        output["evaluations"] = []
        for row in evaluations(tx, case_id):
            ref = row["ref"]
            linked = (ref, row["actor"], row["request_id"]) in current_reports
            if (row["actor"] != actor and not linked
                    and not evaluation_delivered(tx, case_id, actor, ref)):
                continue
            evaluation = row["evaluation"]
            references = [pin for pin in evaluation["references"]
                          if pin in visible_claims or material(tx, case_id, pin) == pin]
            output["evaluations"].append({
                "ref": ref, **evaluation, "references": references,
                **({"references_withheld": True} if references != evaluation["references"] else {}),
            })
        feedback = [_project_feedback(row) for _, events in history[-1:] for row in events
                    if _feedback_current(row, material, tx, case_id)]
        output["feedback"] = feedback
        refs = set()
        topology_pins = {ref: f"{ref}@{topology_version(basis)}"
                         for ref, basis in selection.citation_basis().items()}
        for row in (*output["topology"]["nodes"], *output["topology"]["edges"]):
            if pin := topology_pins.get(row["id"]):
                row["version_ref"] = pin
                refs.add(pin)
        for item in output["evidence_summary"]:
            if item.get("fact") and (pin := material(tx, case_id, item["evidence_id"])):
                item["version_ref"] = pin
                refs.add(pin)
        for item in graph.get("nodes", ()):
            if "version_ref" in item:
                refs.add(item["version_ref"])
            elif "statement" in item:
                refs.add(f"{item['ref']}@{item['version']}")
        for item in graph.get("hypotheses", ()):
            refs.add(item["version_ref"])
        for event in feedback:
            result = event.get("result")
            if isinstance(result, dict) and "material_ref" in result:
                refs.add(result["material_ref"])
            if event["name"] == "query_topology" and isinstance(result, dict):
                for group in ("nodes", "edges", "references"):
                    refs.update(row["version_ref"] for row in result.get(group, ())
                                if row.get("version_ref") == topology_pins.get(row["id"])
                                and "version_ref" in row)
        windows = project_archive_windows(tx, case_id, actor, history, budget, output)
        if windows:
            output["evidence_working_set"] = windows
            refs.update(row["evidence_ref"] for row in windows if "evidence_ref" in row)
        output["material_refs"] = sorted(refs)
        return output

    def write_cognition(tx, case_id, actor, proposal):
        _require_current_basis(tx, case_id, actor)
        capability = tx.instances(case_id)[actor]["capability"]
        inbound = next((ref for ref, (_, callee) in tx.relations(case_id).items() if callee == actor),
                       None)
        producer = Producer(role=capability, instance_handle=actor)
        state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
        delivered = material_delivered(tx, case_id, actor)
        targets = {}
        inbound_sequences = {
            str(sequence) for sequence, event in tx.confirmed(case_id, actor)
            if event.get("message_id") == inbound
        }
        pins = {pin for event in tx.diagnosis_events(case_id)
                if event["kind"] == "delivery" and event["actor"] == actor
                for sequence, pins in event.get("references", {}).items()
                if sequence in inbound_sequences for pin in pins}
        delivered.update(pin for pin in pins if pin.startswith(("hyp:", "claim:")))
        targets.update({root: int(version) for pin in pins
                        for root, _, version in (pin.rpartition("@"),)
                        if root.startswith("hyp:") and version.isdecimal()})
        versions = {}
        for pin in delivered:
            ref, sep, version = pin.rpartition("@")
            if sep and version.isdecimal():
                versions.setdefault(ref, set()).add(int(version))
        def version(ref, field, expected, kind):
            return bind_delivered_version(
                ref, field, current=expected, delivered=versions, request={}, kind=kind,
            )
        def current(ref, field):
            pin = material(tx, case_id, ref)
            return pin.rsplit("@", 1)[-1] if pin else None
        def bound(ref, field):
            pin = material(tx, case_id, ref)
            if pin is None or pin not in delivered:
                raise ContractViolation("COGNITION_MATERIAL_NOT_DELIVERED")
            return _pin_version(pin)
        turn = tx.instances(case_id)[actor]["turn"]
        _, reply, _ = tx.turn(case_id, turn)
        index = len(tx.actions(case_id, turn))
        call_identity = reply["tool_calls"][index]["id"]
        commit, new = stage_cognition(
            state, proposal, producer=producer, tool_call=(turn, call_identity),
            revision=tx.get(case_id).revision, task=tx.get(case_id).task,
            devices=tx.get(case_id).task.readable_devices, resolve_material=bound,
            current_material=current, bind_version=version,
            assigned_hypotheses=targets if capability == "diagnosis.verifier" else None,
        )
        tx.record(case_id, kind="cognition_committed", payload=commit.model_dump(mode="json"))
        return {"hypotheses": [f"{h.ref}@{new.hypothesis(h.ref).snapshot_version}"
                               for h in commit.hypotheses],
                "claims": [f"{claim.ref}@{claim.version}" for claim in commit.claims]}

    def inspect(tx, case_id, actor, args):
        ref = args["ref"]
        if not (pin := material(tx, case_id, ref)):
            raise PermissionDenied("EVIDENCE_UNAVAILABLE")
        row, _, span = evidence_source(tx, case_id, pin, epochs=epochs)
        if span:
            raise PermissionDenied("EXCERPT_REQUIRES_AUTHORIZED_ARCHIVE")
        _charge(tx, case_id, actor, BudgetResource.EVIDENCE_ACCESS)
        return {"material_ref": pin, "evidence": row.model_dump(mode="json")}

    def query_structure(tx, case_id, actor, query):
        case, ledger, _, selection, _ = snapshot(tx, case_id)
        devices = case.task.readable_devices
        device = query.device.upper() if query.device else None
        if device and device not in devices:
            raise PermissionDenied("TOPOLOGY_DEVICE_OUTSIDE_SCOPE")
        _charge(tx, case_id, actor, BudgetResource.EVIDENCE_ACCESS)
        if query.mode == "LIST_COMMANDS":
            gateway = read_gateway(case, InMemoryObservationStore(), actor)
            commands = gateway.replay_commands(
                device, case_id=case_id, authorized=case.task.can_read(device), permits=None,
            )
            return {"mode": query.mode, "commands": list(commands) if commands is not None else None}
        stamp = topology_version([
            case.case_id, actor, query.model_dump(mode="json", exclude={"cursor"}),
            selection.citation_basis(),
        ])
        offset = 0
        if query.cursor:
            previous, _, position = query.cursor.partition(":")
            if previous != stamp or not position.isdecimal() or len(position) > 8:
                raise PermissionDenied("TOPOLOGY_CURSOR_STALE")
            offset = int(position)
        delivered = {}
        for pin in material_delivered(tx, case_id, actor):
            ref, _, version = pin.rpartition("@")
            if ref.startswith("topology:"):
                delivered.setdefault(ref, set()).add(version)
        return inspect_topology(
            query, offset=offset, device=device, devices=devices, relations=lambda: selection,
            path_query=lambda requested: query_path(
                requested, relations=lambda: selection, ledger=ledger,
                seconds=tx.instances(case_id)[actor]["deadline"] - time(),
                case_revision=case.revision,
            ),
            delivered=delivered, cursor=lambda position: f"{stamp}:{position}",
        )

    def change_scope(tx, case_id, actor, proposal):
        _require_current_basis(tx, case_id, actor)
        before = tx.scope(case_id)
        case = tx.get(case_id)
        request = ScopeExpansionRequest(
            **proposal.model_dump(), request_id=uuid4().hex, goal_id=case_id,
            case_id=case_id, current_scope_ref=before.scope_id, base_revision=before.revision,
        )
        if any(not resolve(tx, case_id, actor, ref) for ref in request.supporting_evidence_refs):
            raise PermissionDenied("SCOPE_EVIDENCE_UNAVAILABLE")
        after = revise_scope(before, request, task=case.task)
        if after == before:
            return {"scope_revision": before.revision}
        _charge(tx, case_id, actor, BudgetResource.SCOPE_PIVOT)
        tx.replace_scope(after, expected_revision=before.revision)
        return {"scope_revision": after.revision}

    def prepare_read(tx, case_id, actor, proposal):
        _require_current_basis(tx, case_id, actor, topology=False)
        case = tx.get(case_id)
        request_id = f"read:{uuid4().hex}"
        observations = InMemoryObservationStore()
        gateway = read_gateway(case, observations, actor)
        binding = next((ref for ref, (_, callee) in tx.relations(case_id).items() if callee == actor),
                       None)
        if isinstance(proposal, CliReadProposal):
            request, _ = gateway.admit_cli_request(ReadRequest(
                case_id=case_id, request_id=request_id, device=proposal.device, operation=READ_CLI,
                args={"command": proposal.command}, task_ref=binding,
            ))
        else:
            if proposal.operation == READ_CLI:
                raise PermissionDenied("USE_READ_CLI")
            request = diagnosis_read_request(case_id, request_id, proposal, task_ref=binding)
            gateway.validate_request(request)
        if key := pre_policy_view_key(request):
            visible = [row for row in tx.observations(case_id)
                       if _authorize_observation(case.task, row)]
            if current_network_view_status(visible, epochs).get(key) == "UNSUPPORTED":
                raise ContractViolation("BGP_PRE_POLICY_VIEW_UNAVAILABLE")
        permitted = tx.scope(case_id)
        if request.device not in permitted.observation_targets | permitted.frontier_targets:
            raise PermissionDenied("OUTSIDE_CURRENT_SCOPE")
        if any(not resolve(tx, case_id, actor, ref) for ref in getattr(proposal, "evidence_refs", ())):
            raise PermissionDenied("EVIDENCE_UNAVAILABLE")
        state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
        delivered = material_delivered(tx, case_id, actor)
        formal = formal_request(tx, case_id, binding)
        hypotheses = {
            ref: f"{ref}@{state.hypothesis(ref).snapshot_version}" for ref in state.hypothesis_refs
        }
        current_refs = {key: pin for key, pin in hypotheses.items()
                        if pin in delivered and (formal is None or pin in formal[1])}

        def bind(ref, _field):
            if ref not in current_refs.values():
                raise ContractViolation("READ_HYPOTHESIS_VERSION_UNAVAILABLE")
            return ref

        bound = bind_read_hypotheses(proposal.hypothesis_refs, current_refs, bind)
        bound = tuple(current_refs.get(ref, ref) for ref in bound)
        seconds = max(0, tx.instances(case_id)[actor]["deadline"] - time())
        if read_seconds is not None:
            seconds = min(seconds, read_seconds)
        if not proposal.refresh_reason:
            _, ledger, _, _, prior = snapshot(tx, case_id)
            reused = reusable_observation(
                diagnosis_read_key(request, epochs), None, case_id=case_id, epochs=epochs,
                observations=prior, ledger=ledger, evaluated_at=datetime.now(UTC),
            )
            if reused is not None:
                previous, _ = reused

                async def load():
                    return previous

                def commit_reuse(fresh, value, error):
                    if error or value is None:
                        return {"status": error}
                    _, ledger, _, _, current = snapshot(fresh, case_id)
                    if reusable_observation(
                        diagnosis_read_key(request, epochs), value, case_id=case_id, epochs=epochs,
                        observations=current, ledger=ledger, evaluated_at=datetime.now(UTC),
                    ) is None:
                        raise ContractViolation("READ_REUSE_INVALIDATED")
                    return value.model_copy(update={
                        "request": request, "adapter_calls": 0, "physical_reads": 0, "reused": True,
                    }).model_dump(mode="json")

                return load, commit_reuse
        admitted = AdmittedDiagnosisRead(request=request, gateway=gateway, observations=observations)
        _reserve(tx, case_id, actor, {BudgetResource.NETWORK_READ: 1}, admitted.lease)
        async def run():
            result = await admitted.execute(ObservationInterpreter(capabilities), remaining_seconds=seconds)
            (observation,) = observations.all_for_case(case_id)
            parsed = extract_cli_topology(observation, store.raw_outputs(case_id)) if store else ()
            return (*result, parsed)
        def commit(fresh, value, error):
            if value is None:
                if gateway.was_dispatched(request_id):
                    return {"status": error, "usage_uncertain": True}
                count = 0
            else:
                feedback, result, parsed = value
                count = feedback.physical_reads
                if count is None:
                    count = feedback.adapter_calls
                (observation,) = observations.all_for_case(case_id)
            revision, ledger = fresh.budget(case_id, "execution")
            ledger.commit(admitted.lease, {BudgetResource.NETWORK_READ: count})
            fresh.replace_budget(case_id, "execution", ledger, expected_revision=revision)
            if fresh.scope(case_id) != permitted:
                fresh.record(case_id, kind="read_scope_rejected", actor=actor,
                             observation_id=observation.observation_id if value is not None else None,
                             reason_code="DIAGNOSIS_READ_SCOPE_CHANGED")
                return {"status": "DIAGNOSIS_READ_SCOPE_CHANGED"}
            if value is not None:
                commit_observation(
                    fresh, observation, result, devices=case.task.readable_devices,
                    cli_attributes=parsed,
                )
            if error:
                return {"status": error}
            latest = EpistemicState.from_events(case_id, fresh.diagnosis_events(case_id))
            current = all(
                latest.hypothesis(ref.partition("@")[0]) is not None
                and latest.hypothesis(ref.partition("@")[0]).snapshot_version == int(ref.rpartition("@")[2])
                for ref in bound
            )
            if bound:
                fresh.record(case_id, kind="read_attribution", actor=actor,
                             observation_id=feedback.observation_id,
                             hypothesis_refs=list(bound) if current else [],
                             source_context_changed=not current)
            result = feedback.model_dump(mode="json")
            if not current:
                return {"observation_id": result["observation_id"], "status": "READ_CONTEXT_CHANGED"}
            return result
        return run, commit

    def load_skill(tx, case_id, actor, request):
        case = tx.get(case_id)
        gateway = read_gateway(
            case, InMemoryObservationStore(), actor,
        )
        state = SkillSessionState(
            registry=skill_registry or DEFAULT_SKILL_REGISTRY,
            platforms=frozenset(gateway.device_platforms.values()),
            protocol_domains=frozenset(tx.scope(case_id).protocol_domains),
            capabilities=capabilities,
            allowed_operations=case.task.allowed_operations - case.task.denied_operations,
        )
        history = [actions for _, actions in tx.history(case_id, actor)]
        history.append(tx.actions(case_id, tx.instances(case_id)[actor]["turn"]))
        for actions in reversed(history):
            snapshots = [event["result"]["knowledge_slices"] for event in actions
                         if event["name"] == "load_skill" and isinstance(event.get("result"), dict)
                         and "knowledge_slices" in event["result"]]
            if not snapshots:
                continue
            for raw_slice in snapshots[-1]:
                item = KnowledgeSlice.model_validate(raw_slice)
                if state.disclosure_is_current(
                    item.skill_id, item.section_id, item.skill_version, item.content_digest,
                ):
                    state._activate(item)
            break
        if request.skill_id is None:
            active, _ = state.slices()
            key = sha256(dumps([
                " ".join(request.query.casefold().split()),
                [row.model_dump(mode="json") for row in state.registry.all_metadata()],
                sorted(state.platforms), state.platform_versions, sorted(state.protocol_domains),
                sorted(state.allowed_operations), sorted(capabilities.operations),
                state.max_catalog_entries,
                [state.canonical_ref(row) for row in active],
            ], sort_keys=True).encode()).hexdigest()
            prior = next((
                row["result"] for actions in reversed(history) for row in reversed(actions)
                if row["name"] == "load_skill" and row["outcome"] == "EXECUTED"
                and "_skill_search" in row["result"]
            ), None)
            if prior is not None and prior["_skill_search"] == key:
                return {**prior, "reused_result": True}
            return {**state.search(request.query).model_dump(mode="json"), "_skill_search": key}
        loaded = sum(e["kind"] == "skill_loaded" for e in tx.diagnosis_events(case_id))
        feedback = state.load(
            request.skill_id, request.section, remaining_case_loads=state.max_load_calls - loaded,
        )
        if feedback.status == "LOADED":
            tx.record(case_id, kind="skill_loaded", actor=actor, skill_id=request.skill_id)
        result = feedback.model_dump(mode="json")
        if feedback.status == "LOADED":
            slices, _ = state.slices()
            result["knowledge_slices"] = [item.model_dump(mode="json") for item in slices]
        return result

    def restore(tx, case_id, actor, selection):
        if not allow_model_raw_output or store is None:
            raise PermissionDenied("ARCHIVE_TEXT_DISABLED")
        case = tx.get(case_id)
        observation_id = selection.observation_ids[0]
        row = tx.observation(case_id, observation_id)
        if not row or not _authorize_observation(case.task, row) or not capture_within_projection(row):
            raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
        stream = selection.stream or "stdout"
        ref = next((item for item in row.raw_output_refs if item.stream == stream), None)
        if ref is None or stream != "stdout" or not ref.captured_bytes:
            raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
        if tx.invalidations(case_id, f"ev:{observation_id}:raw-cli") or any(
            value is not None and row.payload.get(name) != value
            for name, value in epochs.model_dump().items()
        ):
            raise PermissionDenied("ARCHIVE_SOURCE_STALE")
        bounds = selection.byte_range or (0, min(ref.captured_bytes, 2048))
        if selection.line is not None:
            selectors = dict(line=selection.line, before=selection.before, after=selection.after)
        else:
            selectors = dict(byte_range=bounds)
        archive = store.raw_outputs(case_id)
        stamp = tuple(archive.archive_stamp(ref.digest, ref.captured_bytes))
        delivered = material_delivered(tx, case_id, actor)
        for _, events in reversed(tx.history(case_id, actor)):
            hit = next((
                result for event in reversed(events) if event["name"] == "restore_evidence"
                and isinstance(result := event.get("result"), dict)
                and result.get("observation_id") == observation_id
                and result.get("stream") == stream
                and (
                    (selection.line is None and (result.get("start_byte"), result.get("end_byte")) == bounds)
                    or (selection.line is not None and result.get("_archive_selectors") == selectors)
                )
                and result.get("material_ref") in delivered
                and tuple(result.get("_archive_stamp", ())) == stamp
            ), None)
            if hit is None:
                continue
            span = tx.span(case_id, hit["material_ref"])
            if (span is None or span.blob_digest != ref.digest
                    or sha256(hit["text"].encode()).hexdigest() != span.slice_digest):
                raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
            _charge(tx, case_id, actor, BudgetResource.EVIDENCE_ACCESS)

            async def reuse(result=hit):
                return result

            def commit_reuse(fresh, value, error):
                if error:
                    return {"status": error}
                if (fresh.invalidations(case_id, f"ev:{observation_id}:raw-cli")
                        or archive.archive_stamp(ref.digest, ref.captured_bytes) != stamp):
                    raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
                return {**value, "reused": True}

            return reuse, commit_reuse
        lease = f"archive:{actor}:{uuid4().hex}"
        quotas = {
            BudgetResource.EVIDENCE_ACCESS: 1, BudgetResource.ARCHIVE_SCAN_BYTES: ref.captured_bytes,
            BudgetResource.MODEL_RAW_BYTES: min(MAX_WINDOW_BYTES, ref.captured_bytes),
        }
        _reserve(tx, case_id, actor, quotas, lease)
        scanned = 0

        def account(count):
            nonlocal scanned
            if scanned + count > ref.captured_bytes:
                raise PermissionDenied("ARCHIVE_SCAN_BUDGET")
            scanned += count

        async def run():
            value = store.read_raw_output(case, observation_id, stream, account=account, **selectors)
            if archive.archive_stamp(ref.digest, ref.captured_bytes) != stamp:
                raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
            return value

        def commit(fresh, value, error):
            allowed = value is not None and error is None and not fresh.invalidations(
                case_id, f"ev:{observation_id}:raw-cli",
            )
            revision, ledger = fresh.budget(case_id, "execution")
            presented = 0
            if allowed:
                prior_windows = _delivered_archive_ranges(fresh, case_id, actor, observation_id, stream, ref.digest)
                bounds = value.start_byte, value.start_byte + len(value.data)
                presented = sum(right - left for left, right in range_gaps(bounds, prior_windows))
            ledger.commit(lease, {
                BudgetResource.EVIDENCE_ACCESS: 1, BudgetResource.ARCHIVE_SCAN_BYTES: scanned,
                BudgetResource.MODEL_RAW_BYTES: presented,
            })
            fresh.replace_budget(case_id, "execution", ledger, expected_revision=revision)
            if not allowed:
                return {"status": error or "ARCHIVE_SOURCE_STALE"}
            text = value.data.decode("utf-8", errors="replace")
            feedback = {"text": text, "observation_id": observation_id, "stream": stream,
                        "start_byte": value.start_byte, "end_byte": value.start_byte + len(value.data),
                        "_archive_stamp": list(stamp), "_archive_selectors": selectors}
            if len(value.data) <= 2048 and text.encode() == value.data and _substantive_text(text):
                raw_digest = sha256(value.data).hexdigest()
                receipt = Receipt(
                    case_id, observation_id, stream, value.start_byte,
                    value.start_byte + len(value.data), ref.digest, raw_digest, ref, "CURRENT",
                    tuple(epochs.model_dump().values()), case.task.revision,
                )
                span = EvidenceSpan(
                    span_id=retained_span_id(receipt), observation_id=observation_id,
                    stream=stream, start_byte=receipt.start, end_byte=receipt.end,
                    blob_digest=ref.digest, slice_digest=raw_digest, retained_by=actor,
                    receipt_id=lease,
                )
                try:
                    fresh.retain_span(case_id, span)
                except DomainError:
                    feedback["retention"] = "SPAN_RETENTION_LIMIT"
                else:
                    feedback["material_ref"] = span.span_id
            return feedback
        return run, commit

    def assert_structure(tx, case_id, actor, action):
        _require_current_basis(tx, case_id, actor)
        case = tx.get(case_id)
        devices = frozenset(case.task.readable_devices)
        roots = {row.observation_id: row for row in tx.observations(case_id)}
        active = {row.evidence_id: row for row in tx.evidence(case_id)}
        delivered_evidence = {
            pin.partition("@")[0] for pin in material_delivered(tx, case_id, actor)
            if pin.startswith("ev:") and material(tx, case_id, pin) == pin
        }
        authority = material_delivered(tx, case_id, actor)
        context = tx.instances(case_id)[actor]
        invocation = context["turn"]
        _, reply, _ = tx.turn(case_id, invocation)
        call_id = reply["tool_calls"][len(tx.actions(case_id, invocation))]["id"]
        parents = tx.relations(case_id)
        request = next((ref for ref, (_, callee) in parents.items() if callee == actor), None)
        captures = {}

        def current(row):
            return (
                row is not None and row.case_id == case_id and row.device.upper() in devices
                and row.status is ObservationStatus.SUCCEEDED and row.error_code is None
                and _authorize_observation(case.task, row)
                and bool(epochs.config_epoch and epochs.state_epoch)
                and (row.payload.get("config_epoch"), row.payload.get("state_epoch"))
                == (epochs.config_epoch, epochs.state_epoch)
            )

        def evaluate(item, index, *, component=None, interface_owner=None):
            original = tx.topology(case_id)
            graph = original.model_copy(deep=True)
            _, _, _, selection, _ = snapshot(tx, case_id)
            visible = {ref for ref, basis in selection.citation_basis().items()
                       if ref in original.nodes and f"{ref}@{topology_version(basis)}" in authority}
            subjects = locate_assertion_subjects(
                original, item, visible_refs=visible, known=devices, devices=devices,
                can_read=case.task.can_read,
                bind_visible_version=lambda ref: ref.partition("@")[0] if ref in authority else "",
                component=component, interface_owner=interface_owner,
            )
            if isinstance(subjects, dict):
                return _assertion_feedback(subjects)
            left, right, route_parts = subjects
            refs = tuple(ref.partition("@")[0] for ref in item.basis_refs
                         if (ref in authority and allow_model_raw_output if ref.startswith("span:")
                             else resolve(tx, case_id, actor, ref)))
            if len(refs) != len(item.basis_refs):
                return {"outcome": "SOURCE_NOT_AUTHORIZED", "code": "STRUCTURAL_SOURCE_UNAVAILABLE"}
            item = item.model_copy(update={"basis_refs": refs})
            fact_refs = tuple(ref for ref in refs if not ref.startswith("span:"))
            basis = assertion_basis(
                fact_refs, access=None, material_cache={}, delivered_evidence=delivered_evidence,
                roots=roots, active=active, before_epochs=epochs, current=current,
            )
            if isinstance(basis, dict):
                return _assertion_feedback(basis)
            snapshots, windows = basis
            for span_ref in (ref for ref in refs if ref.startswith("span:")):
                if span_ref not in authority:
                    return {"outcome": "SOURCE_NOT_AUTHORIZED", "code": "STRUCTURAL_SOURCE_UNAVAILABLE"}
                span = tx.span(case_id, span_ref)
                source = tx.observation(case_id, span.observation_id) if span else None
                if not current(source):
                    return {"outcome": "SOURCE_NOT_AUTHORIZED", "code": "STRUCTURAL_SOURCE_STALE"}
                raw = next((row for row in source.raw_output_refs if row.stream == span.stream), None)
                if (raw is None or raw.digest != span.blob_digest or span.stream != "stdout"
                        or tx.invalidations(case_id, f"ev:{source.observation_id}:raw-cli")):
                    return {"outcome": "SOURCE_NOT_AUTHORIZED", "code": "STRUCTURAL_SOURCE_UNAVAILABLE"}
                capture_key = source.observation_id, raw.digest
                if capture_key not in captures:
                    if raw.captured_bytes > MAX_CAPTURE_BYTES - sum(map(len, captures.values())):
                        raise BudgetExceeded("ARCHIVE_SCAN_BYTES_EXHAUSTED")
                    scan = BudgetResource.ARCHIVE_SCAN_BYTES
                    lease = f"structural:{uuid4().hex}"
                    _reserve(tx, case_id, actor, {scan: raw.captured_bytes}, lease, settle=True)
                    captures[capture_key] = tx.raw_outputs(case_id).read_capture(
                        raw.digest, raw.captured_bytes, account=lambda _: None,
                    )
                data = captures[capture_key][span.start_byte:span.end_byte]
                if sha256(data).hexdigest() != span.slice_digest:
                    return {"outcome": "SOURCE_NOT_AUTHORIZED", "code": "STRUCTURAL_SOURCE_CHANGED"}
                snapshots[span_ref] = (source.observation_id,)
                windows[span_ref] = ((source, raw, span.start_byte, span.end_byte, data),)
            def route_support(route, device):
                grouped = {}
                for rows in windows.values():
                    for source, raw, start, end, _ in rows:
                        if source.device.upper() != device.upper():
                            raise PermissionDenied("TOPOLOGY_SOURCE_SCOPE_MISMATCH")
                        cited = grouped.setdefault(
                            (source.observation_id, raw.digest), (source, raw, []),
                        )
                        cited[-1].append((start, end))
                if len(grouped) != 1:
                    raise ContractViolation("TOPOLOGY_ROUTE_SUPPORT_MISMATCH")
                [key] = grouped.keys()
                source, raw, cited = grouped[key]
                ranges = scoped_public_ipv4_route(source, raw, captures[key], cited, route)
                if not ranges or any(end <= ranges[0][0] or start >= ranges[-1][1]
                                     for start, end in cited):
                    raise ContractViolation("TOPOLOGY_ROUTE_SUPPORT_MISMATCH")
                return archived_cli_source(source.observation_id, raw.digest, ranges).refs

            result = stage_structural_assertion(
                original, graph, item, left=left, right=right, route_parts=route_parts,
                producer=TopologyProducer(
                    actor=actor, delegation_id=request or actor,
                    invocation=invocation, tool_call_id=call_id, index=index,
                ),
                visible_refs=visible, roots=roots, active=active,
                snapshots=snapshots, windows=windows, current=current,
                confirmed_receipt=None, route_support=route_support,
            )
            if graph != original and result["status"] in {"COMMITTED", "PARTIAL"}:
                tx.replace_topology(original, type(graph).model_validate(graph.model_dump()))
            return _assertion_feedback(result)

        results = []
        for index, proposal in enumerate(action.assertions):
            try:
                item = validate_structural_assertion(proposal)
            except ValueError:
                results.append({"outcome": "INVALID_ARGUMENTS", "code": "STRUCTURAL_SCHEMA"})
            else:
                results.append(apply_assertion_parts(item, index, evaluate=evaluate))
        return {"assertions": results}

    def search_archive(tx, case_id, actor, selection):
        from anthill.evidence.access import prepare_archive_search
        return prepare_archive_search(
            tx, case_id, actor, selection, store=store, allow_text=allow_model_raw_output,
            epochs=epochs, reserve=_reserve,
        )

    def recall(tx, case_id, actor, selection):
        from anthill.workbench.recall import actor_recall
        _charge(tx, case_id, actor, BudgetResource.EVIDENCE_ACCESS)
        return actor_recall(
            tx, case_id, actor, selection, resolve=resolve, epochs=epochs,
            structure=lambda ref: recalled_structure(snapshot(tx, case_id)[3], ref),
        )

    tools = dict([
        _named("inspect_evidence", {"type": "object", "properties": {"ref": {"type": "string"}},
                                   "required": ["ref"], "additionalProperties": False}, inspect),
        ("query_topology", _tool("query_topology", QueryTopologyAction, query_structure)),
        ("propose_hypotheses", _tool("propose_hypotheses", ProposeHypotheses, write_cognition)),
        ("revise_hypothesis", _tool("revise_hypothesis", ReviseHypothesis, write_cognition)),
        ("submit_claims", _tool("submit_claims", SubmitClaims, write_cognition)),
        ("evaluate_independently", _tool(
            "evaluate_independently", IndependentEvaluation,
            lambda tx, case, actor, proposal: {
                "evaluation_ref": record_evaluation(tx, case, actor, proposal, resolve=resolve),
            },
        )),
        ("propose_result", _tool("propose_result", TerminalAction, propose_result)),
        ("assert_structure", _tool(
            "assert_structure", ScopingStructuralAssertions, assert_structure,
            menu_model=StructuralAssertionArguments,
        )),
        ("load_skill", _tool("load_skill", SkillLoadProposal, load_skill)),
        ("revise_scope", _tool("revise_scope", ScopeExpansionProposal, change_scope)),
        ("read_network", _tool("read_network", DiagnosisReadProposal, prepare_read, external=True)),
        ("recall", _tool("recall", RecallEvidenceAction, recall)),
        ("search_evidence", _tool("search_evidence", SearchEvidenceAction, search_archive, external=True)),
        ("restore_evidence", _tool(
            "restore_evidence", ReadEvidenceAction, restore, external=True,
        )),
        ("read_cli", _tool("read_cli", CliReadProposal, prepare_read, external=True)),
    ])
    return {"tools": tools, "authorize": authorize, "resolve": resolve, "project": project}


def _named(name, schema, callback):
    return name, ({"type": "function", "function": {"name": name, "parameters": schema}}, callback)


def _pin_version(pin):
    return pin.rsplit("@", 1)[-1] if pin else None


def _assertion_feedback(receipt):
    status = receipt["status"]
    result = {"outcome": {"COMMITTED": "WRITTEN", "NO_CHANGE": "ALREADY_EXISTS"}.get(status, status)}
    result.update({key: receipt[key] for key in
                   ("code", "field_path", "detail", "changes", "parts", "assurance", "basis_indices")
                   if key in receipt})
    if refs := receipt.get("topology_refs"):
        result["refs"] = refs[:3]
    return result


def _feedback_current(event, material, tx, case_id):
    result = event.get("result")
    if not isinstance(result, dict):
        return True
    if event["name"] == "search_evidence":
        from anthill.evidence.access import search_locator_current
        return search_locator_current(tx, case_id, result)
    if pin := result.get("material_ref"):
        return material(tx, case_id, pin) == pin
    if "text" in result and "observation_id" in result:
        # Text with no substantive durable source cannot be republished after a later turn.
        return False
    return True


def validate_runtime_input(store, case_id, context, resolve, authorize, *, project=None):
    """Check the exact transport projection again; do not add newly arrived events to it."""
    actor = context["instance_handle"]
    with store.transaction(write=False) as tx:
        owner, limits = tx.execution(case_id)
        rows = tx.instances(case_id)
        if (lineage(owner, rows, tx.relations(case_id), actor) is None
                or time() >= min(rows[actor]["deadline"], limits["deadline"])
                or not authorize(tx, case_id, actor, "invoke", rows[actor]["capability"])):
            raise PermissionDenied("MODEL_INPUT_INACTIVE")
        pending = {sequence for sequence, _ in tx.pending(case_id, actor)}
        for item in context["events"]:
            if item["sequence"] not in pending:
                raise PermissionDenied("MODEL_INPUT_CHANGED")
            if message := item.get("message"):
                if not authorize(tx, case_id, actor, "receive", message["sender"]):
                    raise PermissionDenied("MODEL_INPUT_POLICY_CHANGED")
                if any(resolve(tx, case_id, actor, ref) != ref for ref in message["references"]):
                    raise PermissionDenied("MODEL_INPUT_REFERENCE_CHANGED")
        for item in context["active"]:
            key = item["instance_handle"]
            if (key not in rows or rows[key]["capability"] != item["capability"]
                    or not authorize(tx, case_id, actor, "discover_instance", key)
                    or "task" in item and not authorize(tx, case_id, actor, "describe_task", key)):
                raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
        for event in context["workbench"].get("feedback", ()):
            if event["name"] == "search_evidence" and isinstance(result := event.get("result"), dict):
                from anthill.evidence.access import search_locator_current
                if not search_locator_current(tx, case_id, result):
                    raise PermissionDenied("MODEL_INPUT_SEARCH_SOURCE_CHANGED")
        pins = context["workbench"].get("material_refs", ())
        topology_pins = {pin for pin in pins if pin.startswith("topology:")}
        sent_evaluations = context["workbench"].get("evaluations", ())
        if topology_pins or sent_evaluations:
            current = project(tx, case_id, actor, tx.history(case_id, actor)) if project else {}
            if not topology_pins <= set(current.get("material_refs", ())):
                raise PermissionDenied("MODEL_INPUT_TOPOLOGY_CHANGED")
            indexed = {row["ref"]: row for row in current.get("evaluations", ())}
            if any(indexed.get(row["ref"]) != row for row in sent_evaluations):
                raise PermissionDenied("MODEL_INPUT_EVALUATION_AUTHORITY_CHANGED")
        for pin in pins:
            if pin.startswith(("ev:", "span:")):
                evidence_source(tx, case_id, pin)
            elif pin.startswith(("hyp:", "claim:")) and resolve_target(tx, case_id, pin) != pin:
                raise PermissionDenied("MODEL_INPUT_TARGET_UNAVAILABLE")


def _delivered_archive_ranges(tx, case_id, actor, observation_id, stream, blob_digest):
    return [
        (span.start_byte, span.end_byte, span.slice_digest)
        for pin in material_delivered(tx, case_id, actor) if pin.startswith("span:")
        for span in (tx.span(case_id, pin),)
        if (span and span.observation_id == observation_id and span.stream == stream
            and span.blob_digest == blob_digest)
    ]


def _source_revision(tx, case_id):
    return {
        "case": tx.get(case_id).revision,
        "scope": tx.scope(case_id).revision,
        "topology": topology_version(tx.topology(case_id).model_dump(mode="json")),
    }


def _require_current_basis(tx, case_id, actor, *, topology=True):
    turn = tx.instances(case_id)[actor]["turn"]
    basis = tx.turn_basis(case_id, turn)
    current = _source_revision(tx, case_id)
    if not basis or basis.get("case") != current["case"]:
        raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
    if basis.get("scope") != current["scope"]:
        raise ContractViolation("DIAGNOSIS_READ_SCOPE_CHANGED")
    if topology and basis.get("topology") != current["topology"]:
        raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")


def _project_feedback(event):
    result = event.get("result")
    if isinstance(result, dict) and {"_archive_stamp", "_skill_search"} & result.keys():
        return {**event, "result": {key: value for key, value in result.items()
                                     if not key.startswith(("_archive_", "_skill_"))}}
    return event
