"""Bind authorised domain operations to the single instance Runtime."""

from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from time import time
from uuid import uuid4

from pydantic import TypeAdapter

from anthill.agents.cognition import ProposeHypotheses, ReviseHypothesis, SubmitClaims
from anthill.agents.general_diagnosis.terminal import TerminalAction
from anthill.agents.inspection import RecallEvidenceAction
from anthill.agents.reads import CliReadProposal, DiagnosisReadProposal, ListCommands, SkillLoadProposal
from anthill.case.decision import candidate_for
from anthill.case.results import propose_result
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.capture import capture_within_projection
from anthill.host.budget import reservation_key
from anthill.host.history import (
    delivered_messages, delivered_requests, material_delivered, raw_span_visible, read,
    source_only_refs, visible_message,
)
from anthill.evidence.coverage import range_gaps
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.read_reuse import diagnosis_read_key, reusable_observation
from anthill.evidence.receipts import Receipt, _substantive_text, retained_span_id
from anthill.evidence.references import evidence_pin
from anthill.evidence.requests import ReadEvidenceAction, SearchEvidenceAction
from anthill.evidence.status import ObservationStatus
from anthill.host.topology_sources import assertion_basis, topology_source_lookup
from anthill.host.cognition import commit_cognition
from anthill.host.decision_sources import evidence_source
from anthill.host.diagnosis_context import diagnosis_context
from anthill.host.diagnosis_read import (
    AdmittedDiagnosisRead,
    bind_read_hypotheses,
    diagnosis_read_request,
)
from anthill.host.native_tools import compact_schema
from anthill.host.exceptions import BudgetExceeded
from anthill.host.permissions import ReadPermissionPolicy
from anthill.host.scope import initialize_scope, task_protocol_domains
from anthill.host.read_coordinator import commit_observation
from anthill.host.report_authority import (
    GENERAL,
    EvaluateIndependently,
    evaluation_delivered,
    evaluation_for,
    evaluations,
    formal_request,
    record_evaluation,
    resolve_target,
)
from anthill.host.resources import BudgetResource
from anthill.host.evidence_access import prepare_archive_search, search_locator_current, verified_restore
from anthill.infrastructure.diagnosis_trace import DiagnosisTrace
from anthill.knowledge.skill_material import KnowledgeSlice
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillSessionState
from anthill.network.cli_topology import extract_cli_topology
from anthill.network.errors import CliCommandDenied
from anthill.network.raw_outputs import MAX_CAPTURE_BYTES, MAX_WINDOW_BYTES
from anthill.network.reads import READ_CLI, ReadRequest
from anthill.reasoning.graph import EpistemicState
from anthill.topology.inspection import inspect_topology, query_path, recalled_structure
from anthill.topology.query import select_topology
from anthill.topology.relations import TopologyProducer
from anthill.topology.requests import QueryTopologyAction
from anthill.topology.structural_assertions import (
    locate_assertion_subjects,
    stage_structural_assertion,
)
from anthill.topology.removals import stage_topology_removals
from anthill.topology.updates import (
    DirectedRemovals, MAX_STRUCTURAL_RESULT_BYTES,
    StructuralChange,
    StructuralAssertionArguments,
    structural_schema_feedback, validate_structural_assertion,
)
from anthill.topology.versions import topology_rows, topology_version


def _tool(name, model, callback, description, *, external=False, menu_model=None):
    parser = TypeAdapter(model)
    def bind(tx, case_id, actor, args):
        return callback(tx, case_id, actor, parser.validate_python(args))
    wire = {"type": "function", "function": {
        "name": name, "description": description, "parameters": compact_schema(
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


def _reserve(tx, case_id, quotas, identity, *, settle=False):
    revision, ledger = tx.budget(case_id)
    ledger.reserve(identity, quotas)
    if settle:
        ledger.commit(identity, quotas)
    tx.replace_budget(case_id, ledger, expected_revision=revision)


def _charge(tx, case_id, resource):
    _reserve(tx, case_id, {resource: 1}, uuid4().hex, settle=True)


def topology_snapshot(tx, case_id, store, epochs, capabilities, allow_model_raw_output):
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
        _, budget = tx.budget(case_id)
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
        raw_material=raw_lookup, invalidations=lambda ref: tx.invalidations(case_id, ref),
    )
    return case, ledger, topology, selection, observations


def runtime_hooks(
    *, roles, read_gateway, capabilities, epochs, allow_model_raw_output=False,
    skill_registry=None, store=None, read_seconds=None, workbench_enabled=True, command_catalog=None,
):
    """Bind one Case's frozen policy and real read gateway; SQLite owns all mutable state."""
    registered = frozenset(roles.ids())

    def material(tx, case_id, ref):
        if ref.startswith("span:") and not allow_model_raw_output:
            return None
        try:
            row, _, span = evidence_source(tx, case_id, ref, epochs=epochs)
        except (DomainError, KeyError):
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
            # The recipient's first wire can carry an authorized INFORM or open REQUEST.
            # A queued reference alone does not authorize recall or onward disclosure.
            for _, event in tx.pending(case_id, actor):
                if "message_id" not in event:
                    continue
                message = tx.message(case_id, event["message_id"])
                if message["receiver"] != actor or target not in message["references"]:
                    continue
                if message["primitive"] == "INFORM" or event["message_id"] in tx.relations(case_id):
                    return target
            return None
        if ref.startswith("topology:"):
            key, _, version = ref.rpartition("@")
            basis = snapshot(tx, case_id)[3].citation_basis().get(key)
            if not basis or topology_version(basis) != version:
                return None
            pin = ref
        else:
            pin = material(tx, case_id, ref)
        if pin is not None and any(
            "message_id" in event and pin in tx.message(case_id, event["message_id"])["references"]
            for _, event in tx.pending(case_id, actor)
        ):
            return pin
        return pin if pin in material_delivered(tx, case_id, actor) else None

    def authorize(tx, case_id, actor, op, target):
        if op in {"menu", "dispatch"}:
            if target in {"read_network", "read_cli"}:
                task = tx.get(case_id).task
                allowed = task.allowed_operations - task.denied_operations
                return READ_CLI in allowed if target == "read_cli" else bool(allowed - {READ_CLI})
            if target in {"restore_evidence", "search_evidence"}:
                if not allow_model_raw_output or store is None:
                    if op == "dispatch":
                        raise PermissionDenied("ARCHIVE_TEXT_DISABLED")
                    return False
            if target != "list_commands" or op == "dispatch":
                return True
            task = tx.get(case_id).task
            if (not command_catalog or not read_gateway or READ_CLI not in task.allowed_operations
                    or READ_CLI in task.denied_operations):
                return False
            gateway = read_gateway(tx.get(case_id), InMemoryObservationStore(), actor)
            return any(gateway.replay_commands(
                device, case_id=case_id, authorized=task.can_read(device), permits=None,
            ) for device in task.readable_devices if device in command_catalog)
        if op in {"start", "discover", "invoke", "request", "handoff", "inform", "report", "cancel"}:
            return target in registered
        if op == "disclose":
            ref = target[1]
            if evaluation := evaluation_for(tx, case_id, ref):
                return (evaluation["actor"] == actor
                        or evaluation_delivered(tx, case_id, actor, ref))
            if ref.startswith(("ev:", "span:")):
                return ref in material_delivered(tx, case_id, actor) and material(tx, case_id, ref) == ref
            if ref.startswith("topology:"):
                return ref in material_delivered(tx, case_id, actor) and resolve(tx, case_id, actor, ref) == ref
            # Resolution can expose the next inbox item; disclosure needs a receipt, not a queue entry.
            if ref.startswith(("hyp:", "claim:")):
                return ref in material_delivered(tx, case_id, actor) or any(
                    ref in pins for _, pins in delivered_messages(tx, case_id, actor)
                )
            return False
        if op in {"receive", "accept_handoff"}:
            return target in tx.instances(case_id)
        return op == "finish"

    def snapshot(tx, case_id):
        return topology_snapshot(tx, case_id, store, epochs, capabilities, allow_model_raw_output)

    def cli_denial(event):
        if event["name"] == "read_cli":
            return next((detail for detail in event.get("detail", ())
                         if isinstance(detail, dict) and detail.get("stage") == "HOST_ADMISSION"
                         and "allowed_commands" in detail), None)
        return None

    def historical_message(tx, case_id, actor, message):
        if message["receiver"] == actor:
            if not authorize(tx, case_id, actor, "receive", message["sender"]):
                return None
        elif message["sender"] != actor:
            return None

        def pin(ref):
            # A citation can remain visible without delivery of the underlying evidence.
            if ref.startswith(("ev:", "span:")):
                return material(tx, case_id, ref)
            return resolve(tx, case_id, actor, ref)

        visible = visible_message(message, pin)
        if any(ref.startswith(("ev:", "span:")) for ref in visible["references"]):
            received = material_delivered(tx, case_id, actor)
            if indirect := source_only_refs(visible["references"], received):
                visible["source_only_refs"] = indirect
        return visible

    def recalled_message(tx, case_id, actor, ref):
        for event in read(tx, case_id, actor, kinds=("sent", "closed", "delivery")):
            for message in event.get("received", ()):
                if message.get("message_id") == ref:
                    return historical_message(tx, case_id, actor, message)
            if event.get("message_id") == ref and event["message"]["sender"] == actor:
                return historical_message(tx, case_id, actor, event["message"])
        return None

    def message_target(event):
        if event["name"] == "recall" and "result" in event:
            target = event["result"]["target"]
            if target["kind"] == "message":
                return target["ref"]
        return None

    def native_history(tx, case_id, actor, history, structure, resident):
        from anthill.host.native_tools import tool_result

        messages, replayed, material_refs = [], {}, set()
        actions = {(e["turn"], e["ordinal"]): e for _, batch in history for e in batch}
        for entry in read(tx, case_id, actor, kinds=("delivery", "response")):
            if entry["kind"] == "delivery":
                received = []
                for item in entry["received"]:
                    if "message_id" not in item:
                        received.append({"system": item})
                    elif visible := historical_message(tx, case_id, actor, item):
                        received.append({"message": visible})
                if received:
                    content = dumps({"historical_events": received}, ensure_ascii=False)
                    messages.append({"role": "user", "content": content})
                continue
            if not entry["finished"]:
                continue
            reply = entry["message"]
            calls = reply.get("tool_calls", ())
            if not calls and not reply.get("content"):
                continue
            messages.append(reply)
            for ordinal, call in enumerate(calls):
                event = actions.get((entry["turn"], ordinal))
                if event is None:
                    value = {"status": "HISTORICAL_OUTCOME_UNAVAILABLE"}
                else:
                    safe = _feedback_current(event, material, tx, case_id, structure)
                    if event["name"] == "list_commands" and "result" in event:
                        row = event["result"]
                        try:
                            safe = set(row["commands"]) <= set(catalog(tx, case_id, actor, row["device"]))
                        except DomainError:
                            safe = False
                    if issue := cli_denial(event):
                        task = tx.get(case_id).task
                        device = issue["device"]
                        safe = safe and task.can_read(device) and (
                            READ_CLI in task.allowed_operations and READ_CLI not in task.denied_operations
                        )
                        if safe and issue["allowed_commands"]:
                            try:
                                safe = set(issue["allowed_commands"]) <= set(catalog(tx, case_id, actor, device))
                            except DomainError:
                                safe = False
                    value = _project_feedback(event) if safe else {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}
                    if safe and (ref := message_target(event)):
                        msg = recalled_message(tx, case_id, actor, ref)
                        if msg is None:
                            value = {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}
                        else:
                            value = {**value, "result": {**value["result"], "messages": [msg]}}
                    if safe:
                        replayed[event["turn"], ordinal] = call["id"]
                        result = value.get("result")
                        if (event["name"] in {"restore_evidence", "read_cli"}
                                and isinstance(result, dict)
                                and isinstance(text := result.get("text"), str)
                                and (pin := result.get("material_ref"))):
                            material_refs.add(pin)
                            if resident.get(pin) == text:
                                value = {**value, "result": {
                                    **{key: val for key, val in result.items() if key != "text"},
                                    "text_in_workbench": True,
                                }}
                messages.append(tool_result(call["id"], value))
        return messages, replayed, material_refs

    def project(tx, case_id, actor, history):
        view = snapshot(tx, case_id)
        structure = view[3].citation_basis()
        topology_pins = {ref: f"{ref}@{topology_version(basis)}" for ref, basis in structure.items()}
        output, refs = {}, set()
        if workbench_enabled:
            from anthill.workbench.projection import project_case
            _, budget = tx.budget(case_id)
            output, refs = project_case(
                tx, case_id, actor, history, view, budget,
                task_hints=initialize_scope(task=view[0].task, case_id=case_id, known_topology=view[0].task.readable_devices),
                capabilities=capabilities, epochs=epochs,
                store=store, material=material, allow_raw=allow_model_raw_output,
            )
        resident = {
            window["evidence_ref"]: window["text"]
            for window in output.get("evidence_working_set", ())
            if "evidence_ref" in window and "text" in window
        }
        output["native_history"], replayed, history_refs = native_history(
            tx, case_id, actor, history, structure, resident,
        )
        refs.update(history_refs)
        output["source_revision"] = _source_revision(tx, case_id)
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
        visible_claims = {row["version_ref"] for row in output.get("cognition", {}).get("nodes", ())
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
        if tx.instances(case_id)[actor]["capability"] == GENERAL:
            graph_pins = {node["version_ref"] for node in output.get("cognition", {}).get("nodes", ())
                          if node.get("kind") == "hypothesis"}
            diagnostic = diagnosis_context(
                tx, view[0], actor, structure, graph_pins=graph_pins,
            )
            output.update(diagnostic)
            refs.update(row["version_ref"] for row in diagnostic["diagnostic_hypotheses"])
            # The existing wire receipt prevents repeating an acknowledged advisory
            # when a truncated response leaves the previous action history unchanged.
            refs.update(row["result_ref"] for row in diagnostic.get("diagnostic_coverage", ()))
        feedback = []
        for _, events in history[-1:]:
            for row in events:
                if cli_denial(row) and (row["turn"], row["ordinal"]) not in replayed:
                    continue  # Its historical command catalog is no longer authorized.
                if _feedback_current(row, material, tx, case_id, structure):
                    feedback.append(_project_feedback(row))
                elif row["name"] in {"restore_evidence", "read_cli"}:
                    feedback.append({**row, "result": {"status": "ARCHIVE_SOURCE_UNAVAILABLE",
                        "guidance": "The previous result cannot be safely delivered; obtain current evidence."}})
        for event in feedback:
            if event["name"] == "list_commands" and isinstance(result := event.get("result"), dict):
                allowed = catalog(tx, case_id, actor, result["device"])
                if not set(result["commands"]).issubset(allowed):
                    raise PermissionDenied("REPLAY_CATALOG_AUTHORITY_CHANGED")
        output["feedback"] = []
        for event in feedback:
            call_id = replayed.get((event["turn"], event["ordinal"]))
            if call_id is None:
                output["feedback"].append(event)
                continue
            if not workbench_enabled or cli_denial(event) or message_target(event):
                entry = {key: value for key, value in event.items() if key not in {"result", "detail"}}
            else:
                entry = dict(event)
                if (event["name"] in {"read_cli", "restore_evidence"}
                        and isinstance(result := entry.get("result"), dict) and "text" in result):
                    entry["result"] = {key: value for key, value in result.items() if key != "text"}
            output["feedback"].append({**entry, "native_tool_call_id": call_id})
        for event in feedback:
            result = event.get("result")
            if isinstance(result, dict) and "material_ref" in result:
                refs.add(result["material_ref"])
            if event["name"] == "query_topology" and isinstance(result, dict):
                refs.update(row["version_ref"] for row in topology_rows(result)
                            if "version_ref" in row and row["version_ref"] == topology_pins.get(row.get("id")))
            if event["name"] in {"propose_hypotheses", "revise_hypothesis", "submit_claims"} and isinstance(result, dict):
                refs.update(pin for key in ("claims", "hypotheses") for pin in result.get(key, ()))
        # Source citations explain provenance. Seeing one in the graph or an evaluation
        # does not grant a new receipt for its underlying text.
        received = material_delivered(tx, case_id, actor) | refs
        for evaluation in output["evaluations"]:
            indirect = source_only_refs(evaluation["references"], received)
            if indirect:
                evaluation["source_only_refs"] = indirect
        for node in output.get("cognition", {}).get("nodes", ()):
            if node.get("kind") == "evidence" and node.get("ref") not in received:
                node["source_only"] = True
        output["material_refs"] = sorted(refs)
        return output

    def submit_result(tx, case_id, actor, action):
        return propose_result(
            tx, case_id, actor, action, topology_basis=lambda _: snapshot(tx, case_id)[3].citation_basis(),
        )

    def write_cognition(tx, case_id, actor, proposal):
        _require_current_basis(tx, case_id, actor)
        return commit_cognition(tx,case_id,actor,proposal,material=material,
                                topology_basis=lambda: snapshot(tx,case_id)[3].citation_basis())

    def evaluate_independently(tx, case_id, actor, call):
        _require_current_basis(tx, case_id, actor, topology=False)
        return {"evaluation_ref": record_evaluation(
            tx, case_id, actor, call.request_id, call.evaluation, resolve=resolve,
            topology_basis=lambda: snapshot(tx, case_id)[3].citation_basis(),
        )}

    def inspect(tx, case_id, actor, args):
        ref = args["ref"]
        if ref.startswith("span:"):
            # This is a type error, regardless of whether the supplied Span exists.
            raise PermissionDenied("EXCERPT_REQUIRES_AUTHORIZED_ARCHIVE")
        if not (pin := material(tx, case_id, ref)):
            raise PermissionDenied("EVIDENCE_UNAVAILABLE")
        row, _, span = evidence_source(tx, case_id, pin, epochs=epochs)
        if span:
            raise PermissionDenied("EXCERPT_REQUIRES_AUTHORIZED_ARCHIVE")
        _charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
        return {"material_ref": pin, "evidence": row.model_dump(mode="json")}

    def catalog(tx, case_id, actor, device):
        case = tx.get(case_id)
        if not case.task.can_read(device):
            raise PermissionDenied("DEVICE_OUTSIDE_SCOPE")
        gateway = read_gateway(case, InMemoryObservationStore(), actor)
        commands = gateway.replay_commands(
            device, case_id=case_id, authorized=case.task.can_read(device), permits=None,
        )
        if commands is None:
            raise ContractViolation("STATIC_REPLAY_CATALOG_UNAVAILABLE")
        return commands

    def list_commands(tx, case_id, actor, query):
        device = query.device.upper()
        commands = catalog(tx, case_id, actor, device)
        _charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
        return {"device": device, "commands": list(commands), "coverage": "AUTHORIZED_STATIC_REPLAY_CATALOG"}

    def query_structure(tx, case_id, actor, query):
        case, _, _, selection, _ = snapshot(tx, case_id)
        devices = case.task.readable_devices
        device = query.device.upper() if query.device else None
        if device and device not in devices:
            raise PermissionDenied("TOPOLOGY_DEVICE_OUTSIDE_SCOPE")
        _charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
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
        result = inspect_topology(
            query, offset=offset, device=device, devices=devices, relations=lambda: selection,
            path_query=lambda requested: query_path(
                requested, relations=lambda: selection,
                seconds=tx.execution(case_id)[1]["deadline"] - time(),
                case_revision=case.revision,
            ),
            delivered=delivered, cursor=lambda position: f"{stamp}:{position}",
        )

        return {**result, "_selection_version": topology_version(selection.citation_basis())}
    def cli_stdout(tx, case_id, actor, observation, result):
        """Publish an authorized first stdout window using the existing span contract."""
        if observation.operation != READ_CLI:
            return result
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
        if (observation.status != ObservationStatus.SUCCEEDED
                or observation.raw_archive_status != "AVAILABLE"
                or not _authorize_observation(case.task, observation)
                or not capture_within_projection(observation)
                or tx.invalidations(case_id, f"ev:{oid}:raw-cli")
                or any(value is not None and observation.payload.get(key) != value
                       for key, value in epochs.model_dump().items())
                or raw is None):
            return unavailable("ARCHIVE_SOURCE_UNAVAILABLE")
        if not raw.captured_bytes:
            return unavailable("EMPTY_STDOUT")
        end = min(raw.captured_bytes, MAX_WINDOW_BYTES)
        # Reuse verified prior windows without charging new raw bytes or rereading the archive.
        for _, events in reversed(tx.history(case_id, actor)):
            for event in reversed(events):
                old = event.get("result")
                if (event["name"] not in {"read_cli", "restore_evidence"}
                        or not isinstance(old, dict) or old.get("observation_id") != oid
                        or old.get("start_byte") != 0 or old.get("end_byte") != end
                        or not old.get("material_ref")):
                    continue
                if "text" in old and verified_restore(tx, case_id, old, material) is not None:
                    visible = raw_span_visible(tx, case_id, actor, old["material_ref"])
                    fields = ("stream", "start_byte", "end_byte", "material_ref")
                    if not visible:
                        fields += ("text", "_archive_digest", "_archive_stamp")
                    return {**result, **{key: old[key] for key in fields},
                            "raw_delivery": "ALREADY_VISIBLE" if visible else "ATTACHED",
                            "captured_bytes": raw.captured_bytes,
                            "next_byte": end if end < raw.captured_bytes else None}
        revision, budget = tx.budget(case_id)
        prior = _delivered_archive_ranges(tx, case_id, actor, oid, "stdout", raw.digest)
        required = sum(b-a for a, b in range_gaps((0, end), prior))
        if (budget.available(BudgetResource.ARCHIVE_SCAN_BYTES) < raw.captured_bytes
                or budget.available(BudgetResource.MODEL_RAW_BYTES) < required):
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
                    data = data[:exc.start]
                    text = data.decode("utf-8")
                    end = len(data)
                else:
                    return unavailable("ARCHIVE_INVALID_UTF8_RANGE")
            if not _substantive_text(text):
                return unavailable("ARCHIVE_NO_SUBSTANTIVE_TEXT")
            digest = sha256(data).hexdigest()
            receipt = Receipt(case_id, oid, "stdout", 0, end, raw.digest, digest, raw,
                              "CURRENT", tuple(epochs.model_dump().values()), case.task.revision)
            span = EvidenceSpan(span_id=retained_span_id(receipt), observation_id=oid,
                                stream="stdout", start_byte=0, end_byte=end, blob_digest=raw.digest,
                                slice_digest=digest, retained_by=actor, receipt_id=lease)
            tx.retain_span(case_id, span)
            if material(tx, case_id, span.span_id) != span.span_id:
                return unavailable("ARCHIVE_SOURCE_UNAVAILABLE")
            delivered = sum(b-a for a, b in range_gaps((0, end), prior))
            return {**result, "text": text, "stream": "stdout", "start_byte": 0,
                    "end_byte": end, "material_ref": span.span_id, "_archive_digest": raw.digest,
                    "_archive_stamp": list(stamp), "raw_delivery": "ATTACHED", "captured_bytes": raw.captured_bytes,
                    "next_byte": end if end < raw.captured_bytes else None}
        except DomainError:
            return unavailable("ARCHIVE_DELIVERY_UNAVAILABLE")
        finally:
            budget.commit(lease, {BudgetResource.ARCHIVE_SCAN_BYTES: scanned,
                                  **({BudgetResource.MODEL_RAW_BYTES: delivered} if delivered else {})})
            tx.replace_budget(case_id, budget, expected_revision=revision)

    def prepare_read(tx, case_id, actor, proposal):
        _require_current_basis(tx, case_id, actor, topology=False)
        case = tx.get(case_id)
        request_id = f"read:{uuid4().hex}"
        observations = InMemoryObservationStore()
        gateway = read_gateway(case, observations, actor)
        requests = delivered_requests(tx, case_id, actor) & tx.relations(case_id).keys()
        binding = next(iter(requests)) if len(requests) == 1 else None
        if isinstance(proposal, CliReadProposal):
            request = ReadRequest(
                case_id=case_id, request_id=request_id, device=proposal.device, operation=READ_CLI,
                args={"command": proposal.command}, task_ref=binding,
            )
            ReadPermissionPolicy.for_task(case.task).check(case.task, request)
            try:
                request, _ = gateway.admit_cli_request(request)
            except CliCommandDenied as error:
                if error.code != "COMMAND_FAMILY_DENIED":
                    raise
                commands = gateway.replay_commands(
                    error.device, case_id=case_id, authorized=case.task.can_read(error.device), permits=None,
                ) or ()
                # The underlying reason may quote the raw catalog; never leak filtered choices through it.
                if commands != error.allowed_commands:
                    raise CliCommandDenied(
                        code=error.code, device=error.device, allowed_commands=commands,
                        reason="The command is not supported by this device's current read-only CLI policy.",
                    ) from error
                raise
        else:
            if proposal.operation == READ_CLI:
                raise PermissionDenied("USE_READ_CLI")
            request = diagnosis_read_request(case_id, request_id, proposal, task_ref=binding)
            gateway.validate_request(request)
        # The request is context, never an access grant.
        ReadPermissionPolicy.for_task(case.task).check(case.task, request)
        if any(not resolve(tx, case_id, actor, ref) for ref in getattr(proposal, "evidence_refs", ())):
            raise PermissionDenied("EVIDENCE_UNAVAILABLE")
        state = EpistemicState.from_events(case_id, tx.diagnosis_events(case_id))
        delivered = material_delivered(tx, case_id, actor)
        assigned = {pin for ref in requests if (formal := formal_request(tx, case_id, ref))
                    for pin in formal[1]}
        hypotheses = {
            ref: f"{ref}@{hyp.version}" for ref in state.hypothesis_refs
            if (hyp := state.hypothesis(ref)) is not None
        }
        current_refs = {key: pin for key, pin in hypotheses.items()
                        if pin in delivered and (not assigned or pin in assigned)}

        def bind(ref, _field):
            if ref not in current_refs.values():
                raise ContractViolation("READ_HYPOTHESIS_VERSION_UNAVAILABLE")
            return ref

        bound = bind_read_hypotheses(proposal.hypothesis_refs, current_refs, bind)
        bound = tuple(current_refs.get(ref, ref) for ref in bound)
        seconds = max(0, tx.execution(case_id)[1]["deadline"] - time())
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
                    result = value.model_copy(update={
                        "request": request, "adapter_calls": 0, "physical_reads": 0, "reused": True,
                    }).model_dump(mode="json")
                    return cli_stdout(fresh, case_id, actor, fresh.observation(case_id, value.observation_id), result)

                return load, commit_reuse
        admitted = AdmittedDiagnosisRead(request=request, gateway=gateway)
        reservation = reservation_key(case_id, request_id)
        _reserve(tx, case_id, {BudgetResource.NETWORK_READ: 1}, reservation)
        async def run():
            result = await admitted.execute(ObservationInterpreter(capabilities), remaining_seconds=seconds)
            (observation,) = observations.all_for_case(case_id)
            parsed = extract_cli_topology(observation, store.raw_outputs(case_id)) if store else ()
            return (*result, parsed)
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
            if value is not None:
                feedback, result, parsed = value
                commit_observation(
                    fresh, observation, result, devices=case.task.readable_devices,
                    cli_attributes=parsed,
                )
            if error:
                return {"status": error}
            latest = EpistemicState.from_events(case_id, fresh.diagnosis_events(case_id))
            current = all(
                (hyp := latest.hypothesis(ref.partition("@")[0])) is not None
                and hyp.version == int(ref.rpartition("@")[2])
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
            return cli_stdout(fresh, case_id, actor, observation, result)
        return run, commit

    def load_skill(tx, case_id, actor, request):
        case = tx.get(case_id)
        gateway = read_gateway(
            case, InMemoryObservationStore(), actor,
        )
        state = SkillSessionState(
            registry=skill_registry or DEFAULT_SKILL_REGISTRY,
            platforms=frozenset(gateway.device_platforms.values()),
            protocol_domains=task_protocol_domains(case.task),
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
        stream = selection.stream or "stdout"
        row = tx.observation(case_id, observation_id)
        if not row or not _authorize_observation(case.task, row) or not capture_within_projection(row):
            raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
        ref = next((item for item in row.raw_output_refs if item.stream == stream), None)
        if (ref is None or stream != "stdout" or not ref.captured_bytes
                or row.status != "SUCCEEDED"):
            raise PermissionDenied("ARCHIVE_SOURCE_UNAVAILABLE")
        if tx.invalidations(case_id, f"ev:{observation_id}:raw-cli") or any(
            value is not None and row.payload.get(name) != value
            for name, value in epochs.model_dump().items()
        ):
            raise PermissionDenied("ARCHIVE_SOURCE_STALE")
        bounds = selection.byte_range or (0, min(ref.captured_bytes, MAX_WINDOW_BYTES))
        if bounds[1] > ref.captured_bytes or bounds[1] - bounds[0] > MAX_WINDOW_BYTES:
            def invalid_range(fresh, value, error):
                return {"status": "ARCHIVE_RANGE_INVALID", "max_window_bytes": MAX_WINDOW_BYTES,
                        "captured_bytes": ref.captured_bytes,
                        "guidance": "Use a half-open range within the capture and window limit."}
            async def no_read():
                return None
            return no_read, invalid_range
        if selection.line is not None:
            selectors = dict(line=selection.line, before=selection.before, after=selection.after)
        else:
            selectors = dict(byte_range=bounds)
        read_raw_output = store.read_raw_output
        archive = store.raw_outputs(case_id)
        stamp = tuple(archive.archive_stamp(ref.digest, ref.captured_bytes))

        def current(fresh):
            source = fresh.observation(case_id, observation_id)
            try:
                unchanged = archive.archive_stamp(ref.digest, ref.captured_bytes) == stamp
            except ContractViolation:
                return False
            return (
                source == row and fresh.get(case_id).task == case.task
                and _authorize_observation(fresh.get(case_id).task, row)
                and not fresh.invalidations(case_id, f"ev:{observation_id}:raw-cli")
                and unchanged
            )

        def visible_feedback(current_tx, result):
            pin = result.get("material_ref")
            if pin and raw_span_visible(current_tx, case_id, actor, pin):
                return {
                    "status": "ALREADY_VISIBLE", "material_ref": pin,
                    "observation_id": observation_id, "stream": stream,
                    "start_byte": result["start_byte"], "end_byte": result["end_byte"],
                    "captured_bytes": ref.captured_bytes,
                    "next_byte": result["end_byte"] if result["end_byte"] < ref.captured_bytes else None,
                    "detail": "The exact archived text is already visible. No new evidence.",
                }
            return None

        for _, events in reversed(tx.history(case_id, actor)):
            hit = next((
                result for event in reversed(events) if event["name"] in {"restore_evidence", "read_cli"}
                and isinstance(result := event.get("result"), dict)
                and "text" in result
                and result.get("observation_id") == observation_id
                and result.get("stream") == stream
                and (
                    (selection.line is None and (result.get("start_byte"), result.get("end_byte")) == bounds)
                    or (selection.line is not None and result.get("_archive_selectors") == selectors)
                )
                and result.get("material_ref") and result.get("_archive_digest") == ref.digest
                and tuple(result.get("_archive_stamp", ())) == stamp
            ), None)
            if hit is None:
                continue
            span = tx.span(case_id, hit["material_ref"])
            if (span is None or span.blob_digest != ref.digest
                    or sha256(hit["text"].encode()).hexdigest() != span.slice_digest):
                raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
            _charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)

            async def reuse(result=hit):
                return result

            def commit_reuse(fresh, value, error):
                if error:
                    return {"status": error}
                if not current(fresh):
                    raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
                return visible_feedback(fresh, value) or {**value, "reused": True}

            return reuse, commit_reuse
        lease = f"archive:{actor}:{uuid4().hex}"

        def new_bytes(current_tx, interval):
            # Include earlier actions of this still-open turn, even before SDK delivery.
            restored = [
                (result["start_byte"], result["end_byte"], "")
                for event in current_tx.diagnosis_events(case_id)
                if event["kind"] == "action" and event["actor"] == actor
                and event["name"] in {"restore_evidence", "read_cli"} and event["outcome"] == "EXECUTED"
                and isinstance(result := event.get("result"), dict)
                and result.get("_archive_digest") == ref.digest
                and result.get("observation_id") == observation_id and result.get("stream") == stream
            ]
            return sum(b - a for a, b in range_gaps(interval, restored))

        upper = (0, ref.captured_bytes) if selection.line is not None else bounds
        quotas = {
            BudgetResource.EVIDENCE_ACCESS: 1, BudgetResource.ARCHIVE_SCAN_BYTES: ref.captured_bytes,
        }
        if required := min(MAX_WINDOW_BYTES, new_bytes(tx, upper)):
            quotas[BudgetResource.MODEL_RAW_BYTES] = required
        _reserve(tx, case_id, quotas, lease)
        scanned = 0

        def account(count):
            nonlocal scanned
            if scanned + count > ref.captured_bytes:
                raise PermissionDenied("ARCHIVE_SCAN_BUDGET")
            scanned += count

        async def run():
            value = read_raw_output(case, observation_id, stream, account=account, **selectors)
            if archive.archive_stamp(ref.digest, ref.captured_bytes) != stamp:
                raise ContractViolation("ARCHIVE_SOURCE_CHANGED")
            return value

        def commit(fresh, value, error):
            revision, ledger = fresh.budget(case_id)

            def settle(raw_bytes):
                ledger.commit(lease, {
                    BudgetResource.EVIDENCE_ACCESS: 1, BudgetResource.ARCHIVE_SCAN_BYTES: scanned,
                    **({BudgetResource.MODEL_RAW_BYTES: raw_bytes} if raw_bytes else {}),
                })
                fresh.replace_budget(case_id, ledger, expected_revision=revision)

            if value is None or error or not current(fresh):
                settle(0)
                return {"status": error or "ARCHIVE_SOURCE_STALE"}
            try:
                text = value.data.decode("utf-8")
            except UnicodeDecodeError:
                settle(0)
                return {"status": "FAILED", "reason_code": "ARCHIVE_INVALID_UTF8_RANGE"}
            feedback = {"text": text, "observation_id": observation_id, "stream": stream,
                        "start_byte": value.start_byte, "end_byte": value.start_byte + len(value.data),
                        "_archive_stamp": list(stamp), "_archive_selectors": selectors,
                        "_archive_digest": ref.digest}
            if len(value.data) <= MAX_WINDOW_BYTES and text.encode() == value.data and _substantive_text(text):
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
                except ContractViolation as exc:
                    if str(exc).startswith("conflicting span ID:"):
                        settle(0)
                        return {"status": "FAILED", "reason_code": "SPAN_CONTENT_CONFLICT"}
                    if str(exc) != "SPAN_RETENTION_LIMIT":
                        raise
                    settle(0)
                    return {"status": "SPAN_RETENTION_LIMIT",
                            "guidance": "Use an already delivered span or another observation."}
                else:
                    feedback["material_ref"] = span.span_id
            if "material_ref" not in feedback:
                settle(0)
                return {"status": "ARCHIVE_NO_SUBSTANTIVE_TEXT"}
            feedback.update(captured_bytes=ref.captured_bytes,
                            next_byte=feedback["end_byte"] if feedback["end_byte"] < ref.captured_bytes else None)
            settle(new_bytes(fresh, (feedback["start_byte"], feedback["end_byte"])))
            return visible_feedback(fresh, feedback) or feedback
        return run, commit

    def assert_structure(tx, case_id, actor, action):
        _require_current_basis(tx, case_id, actor)
        case = tx.get(case_id)
        devices = frozenset(case.task.readable_devices)
        roots = {row.observation_id: row for row in tx.observations(case_id)}
        active = {row.evidence_id: row for row in tx.evidence(case_id)}
        authority = material_delivered(tx, case_id, actor)
        delivered_evidence = {
            pin.partition("@")[0] for pin in authority
            if pin.startswith("ev:") and material(tx, case_id, pin) == pin
        }
        context = tx.instances(case_id)[actor]
        invocation = context["turn"]
        _, reply, _ = tx.turn(case_id, invocation)
        current_actions = tx.actions(case_id, invocation)
        call_id = reply["tool_calls"][len(current_actions)]["id"]
        requests = delivered_requests(tx, case_id, actor) & tx.relations(case_id).keys()
        request = next(iter(requests)) if len(requests) == 1 else None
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

        def bind_sources(basis_refs):
            refs = tuple(ref.partition("@")[0] for ref in basis_refs
                         if (ref in authority and allow_model_raw_output if ref.startswith("span:")
                             else resolve(tx, case_id, actor, ref)))
            if len(refs) != len(basis_refs):
                return {"outcome": "SOURCE_NOT_AUTHORIZED", "code": "STRUCTURAL_SOURCE_UNAVAILABLE"}
            fact_refs = tuple(ref for ref in refs if not ref.startswith("span:"))
            basis = assertion_basis(
                fact_refs, delivered_evidence=delivered_evidence,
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
                if source is None or not current(source):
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
                    reservation = f"structural:{uuid4().hex}"
                    _reserve(tx, case_id, {scan: raw.captured_bytes}, reservation, settle=True)
                    captures[capture_key] = tx.raw_outputs(case_id).read_capture(
                        raw.digest, raw.captured_bytes, account=lambda _: None,
                    )
                data = captures[capture_key][span.start_byte:span.end_byte]
                if sha256(data).hexdigest() != span.slice_digest:
                    return {"outcome": "SOURCE_NOT_AUTHORIZED", "code": "STRUCTURAL_SOURCE_CHANGED"}
                snapshots[span_ref] = (source.observation_id,)
                windows[span_ref] = ((source, raw, span.start_byte, span.end_byte, data),)

            return refs, snapshots, windows

        if isinstance(action, DirectedRemovals):
            _, _, original, selection, _ = snapshot(tx, case_id)
            graph = original.model_copy(deep=True)
            pins = {f"{ref}@{topology_version(basis)}": ref
                    for ref, basis in selection.citation_basis().items()}
            visible = {pins[pin] for pin in authority if pin in pins}
            items = []
            for removal in action.removals:
                if removal.ref not in pins or removal.ref not in authority:
                    raise PermissionDenied("TOPOLOGY_REF_UNAVAILABLE")
                items.append(removal.model_copy(update={"ref": pins[removal.ref]}))

            def stdout_coverage(root, expected_digest):
                data = captures.get((root, expected_digest))
                if data is None:
                    return None
                from anthill.network.config_scope import captured_config_view, configuration_coverage

                if view := captured_config_view(roots[root]):
                    try:
                        configuration_coverage(data, view[1] or "global", view)
                    except ValueError:
                        return None
                delivered = _delivered_archive_ranges(tx, case_id, actor, root, "stdout", expected_digest)
                verified = [(a, b, digest) for a, b, digest in delivered
                            if 0 <= a < b <= len(data) and sha256(data[a:b]).hexdigest() == digest]
                return {"unread_ranges": range_gaps((0, len(data)), verified)}

            def removal_sources(refs, field):
                bound = bind_sources(refs)
                if isinstance(bound, dict):
                    raise PermissionDenied(f"TOPOLOGY_SOURCE_UNAVAILABLE at {field}")
                _, sources, _ = bound
                return sources

            _, budget = tx.budget(case_id)
            previous_root = topology_source_lookup(
                store, case, DiagnosisTrace(case_id, store), epochs, allow_text=allow_model_raw_output,
                scan_limit=budget.available(BudgetResource.ARCHIVE_SCAN_BYTES),
                permits_observation=lambda row: _authorize_observation(case.task, row),
            ) if store else None
            receipt, removals, _ = stage_topology_removals(
                original, graph, action.model_copy(update={"removals": tuple(items)}),
                visible_refs=visible, devices=devices, known_devices=devices | case.task.denied_read_devices,
                evidence=active, observed=roots, resolve=removal_sources, topology_sources=previous_root,
                stdout_coverage=stdout_coverage,
            )
            if receipt["status"] == "COMMITTED":
                tx.replace_topology(original, type(graph).model_validate(graph.model_dump()))
                tx.record(case_id, kind="topology_retracted", actor=actor, turn=invocation,
                          tool_call_id=call_id, removals=removals,
                          pins=[pin for pin, ref in pins.items() if ref in
                                set(receipt["removed_refs"]) | set(receipt["topology_refs"])])
            return receipt

        def evaluate(item, index):
            original = tx.topology(case_id)
            graph = original.model_copy(deep=True)
            _, _, _, selection, _ = snapshot(tx, case_id)
            visible = {ref for ref, basis in selection.citation_basis().items()
                       if f"{ref}@{topology_version(basis)}" in authority}
            subjects = locate_assertion_subjects(
                original, item, visible_refs=visible, known=devices, devices=devices,
                can_read=case.task.can_read,
                bind_visible_version=lambda ref: ref.partition("@")[0] if ref in authority else "",
            )
            if isinstance(subjects, dict):
                return _assertion_feedback(subjects)
            left, right = subjects
            bound = bind_sources(item.basis_refs)
            if isinstance(bound, dict):
                return bound
            refs, snapshots, windows = bound
            item = item.model_copy(update={"basis_refs": refs})
            result = stage_structural_assertion(
                original, graph, item, left=left, right=right,
                producer=TopologyProducer(
                    actor=actor, delegation_id=request or actor,
                    invocation=invocation, tool_call_id=call_id, index=index,
                ),
                visible_refs=visible, roots=roots, active=active,
                snapshots=snapshots, windows=windows, current=current,
            )
            if graph != original and result["status"] == "COMMITTED":
                tx.replace_topology(original, type(graph).model_validate(graph.model_dump()))
            return _assertion_feedback(result)

        results = []
        for index, proposal in enumerate(action.assertions):
            try:
                item = validate_structural_assertion(proposal)
            except ValueError as exc:
                results.append(structural_schema_feedback(exc, proposal))
            else:
                results.append(evaluate(item, index))
            row = results[-1]
            if field := row.get("field_path"):
                row["field_path"] = f"assertions[{index}]" + ("" if field == "assertion" else f".{field}")
        written = sum(row["outcome"] in {"WRITTEN", "ALREADY_EXISTS"} for row in results)
        status = "COMPLETED" if written == len(results) else "PARTIAL" if written else "REJECTED"
        result = {"status": status, "assertions": results}
        if len(dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) > MAX_STRUCTURAL_RESULT_BYTES:
            raise ContractViolation("STRUCTURAL_RESULT_LIMIT")
        return result

    def search_archive(tx, case_id, actor, selection):
        return prepare_archive_search(
            tx, case_id, actor, selection, store=store, allow_text=allow_model_raw_output,
            epochs=epochs, reserve=_reserve,
        )

    def recall(tx, case_id, actor, selection):
        from anthill.host.recall import actor_recall
        _charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
        return actor_recall(
            tx, case_id, actor, selection, epochs=epochs,
            message=lambda ref: recalled_message(tx, case_id, actor, ref),
            structure=lambda ref: recalled_structure(snapshot(tx, case_id)[3], ref),
        )

    tools = dict([
        _named("inspect_evidence", {
            "type": "object", "properties": {"ref": {
                "type": "string", "description": "Known normalized evidence ID, not a span or observation ID.",
            }}, "required": ["ref"], "additionalProperties": False,
        }, inspect, "Inspect a normalized fact. For missing span text use restore_evidence with its observation ID."),
        ("list_commands", _tool(
            "list_commands", ListCommands, list_commands,
            "List exact static replay commands for one authorized device without reading it.",
        )),
        ("query_topology", _tool(
            "query_topology", QueryTopologyAction, query_structure,
            "Query current accessible topology knowledge, not the network itself. Empty results do not prove "
            "absence. FIND_PATH returns candidates, not proof of forwarding.",
        )),
        ("propose_hypotheses", _tool(
            "propose_hypotheses", ProposeHypotheses, write_cognition,
            "Record candidate causal mechanisms and their available supporting references.",
        )),
        ("revise_hypothesis", _tool(
            "revise_hypothesis", ReviseHypothesis, write_cognition,
            "Revise a committed hypothesis by its Host-issued hyp: ID.",
        )),
        ("submit_claims", _tool(
            "submit_claims", SubmitClaims, write_cognition,
            "Record claims or relations and the delivered sources that support them.",
        )),
        ("evaluate_independently", _tool(
            "evaluate_independently", EvaluateIndependently, evaluate_independently,
            "Evaluate one exact Hypothesis or Claim version from a delivered verification REQUEST. "
            "Bind it to request_id and cite the returned evaluation_ref in the REPORT for that request.",
        )),
        ("propose_result", _tool(
            "propose_result", TerminalAction, submit_result,
            "Submit one supported RCA per CONCLUDE or an explicit PARTIAL or ABSTAIN. Cite delivered sources. Saving returns a Result ID and does not close the Case. "
            "Review coverage feedback on the next model input before calling FINISH on a new decision.",
        )),
        ("assert_structure", _tool(
            "assert_structure", StructuralChange, assert_structure,
            "Add missing structure supported by delivered sources. Name a device, visible node or network "
            "object and cite its basis_refs. For a link use lowercase relation and an explicit target. "
            "Use the exact name from readable_devices. For an interface append the word interface and its observed name. "
            "For a VRRP instance also append vrrp, the observed group number and address family, separated by spaces. "
            "Submit up to four assertions or use removals alone to retract supported items.",
            menu_model=StructuralAssertionArguments,
        )),
        ("load_skill", _tool(
            "load_skill", SkillLoadProposal, load_skill,
            "Discover a relevant skill or load a skill by ID and optional section.",
        )),
        ("read_network", _tool(
            "read_network", DiagnosisReadProposal, prepare_read,
            "Read an authorized structured network operation. For a CLI command use read_cli.", external=True,
        )),
        ("recall", _tool(
            "recall", RecallEvidenceAction, recall,
            "Use message with a sent or received message_id (including request_id), "
            "or interaction with your own turn ID.",
        )),
        ("search_evidence", _tool(
            "search_evidence", SearchEvidenceAction, search_archive,
            "Find literal text in known archives. Matches locate text but do not deliver it.", external=True,
        )),
        ("restore_evidence", _tool(
            "restore_evidence", ReadEvidenceAction, restore,
            "Restore only missing text from one known archived observation. Supply its observation ID, not "
            "a span ID. ALREADY_VISIBLE refers to existing text and adds no evidence.", external=True,
        )),
        ("read_cli", _tool(
            "read_cli", CliReadProposal, prepare_read,
            "Read authorized CLI output. status describes collection. cli_status COMMAND_ERROR or EMPTY_OUTPUT leaves the requested state unknown. OUTPUT_PRESENT only means text is available.", external=True,
        )),
    ])
    return {"tools": tools, "authorize": authorize, "resolve": resolve, "project": project}


def _named(name, schema, callback, description):
    return name, ({"type": "function", "function": {
        "name": name, "description": description, "parameters": schema,
    }}, callback)


def _assertion_feedback(receipt):
    status = receipt["status"]
    result = {"outcome": {"COMMITTED": "WRITTEN", "NO_CHANGE": "ALREADY_EXISTS"}.get(status, status)}
    result.update({key: receipt[key] for key in
                   ("code", "field_path", "detail", "changes", "basis_indices")
                   if key in receipt})
    if refs := receipt.get("topology_refs"):
        result["refs"] = refs[:3]
    return result


def _feedback_current(event, material, tx, case_id, structure):
    result = event.get("result")
    if not isinstance(result, dict):
        return True
    if event["name"] == "query_topology":
        return result.get("_selection_version") == topology_version(structure)
    if event["name"] == "search_evidence":
        return search_locator_current(tx, case_id, result)
    if event["name"] in {"restore_evidence", "read_cli"} and "text" in result:
        return verified_restore(tx, case_id, result, material) is not None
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
        if (actor not in rows or rows[actor]["status"] != "RUNNING" or rows[owner]["status"] == "DONE"
                or time() >= limits["deadline"]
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
        if context["owner"] != owner or any(
            not authorize(tx, case_id, actor, "discover", role) for role in context["capabilities"]
        ):
            raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
        for event in context["workbench"].get("feedback", ()):
            if event["name"] == "search_evidence" and isinstance(result := event.get("result"), dict):
                if not search_locator_current(tx, case_id, result):
                    raise PermissionDenied("MODEL_INPUT_SEARCH_SOURCE_CHANGED")
        pins = context["workbench"].get("material_refs", ())
        topology_pins = {pin for pin in pins if pin.startswith("topology:")}
        sent_evaluations = context["workbench"].get("evaluations", ())
        catalogs = [row for row in context["workbench"].get("feedback", ())
                    if row["name"] == "list_commands" and "result" in row]
        history = context["workbench"].get("native_history")
        queries = [row for row in context["workbench"].get("feedback", ())
                   if row["name"] == "query_topology" and "result" in row]
        windows = context["workbench"].get("evidence_working_set", ())
        restored = [row for row in context["workbench"].get("feedback", ())
                    if row["name"] in {"restore_evidence", "read_cli"} and "text" in row.get("result", {})]
        diagnostic_keys = {"diagnostic_hypotheses", "current_result_ref", "diagnostic_coverage", "submitted_results"}
        diagnostic = {key: context["workbench"][key] for key in diagnostic_keys if key in context["workbench"]}
        if topology_pins or sent_evaluations or catalogs or history or queries or restored or windows or diagnostic:
            current = project(tx, case_id, actor, tx.history(case_id, actor)) if project else {}
            if (windows and current.get("evidence_working_set") != windows
                    or any(row not in current.get("feedback", ()) for row in restored)):
                raise PermissionDenied("MODEL_INPUT_ARCHIVE_CHANGED")
            if diagnostic != {key: current[key] for key in diagnostic_keys if key in current}:
                raise PermissionDenied("MODEL_INPUT_DIAGNOSIS_CONTEXT_CHANGED")
            if history and current.get("native_history") != history:
                raise PermissionDenied("MODEL_INPUT_HISTORY_CHANGED")
            if any(row not in current.get("feedback", ()) for row in queries):
                raise PermissionDenied("MODEL_INPUT_TOPOLOGY_CHANGED")
            if any(row not in current.get("feedback", ()) for row in catalogs):
                raise PermissionDenied("REPLAY_CATALOG_AUTHORITY_CHANGED")
            if not topology_pins <= set(current.get("material_refs", ())):
                raise PermissionDenied("MODEL_INPUT_TOPOLOGY_CHANGED")
            indexed = {row["ref"]: row for row in current.get("evaluations", ())}
            if any(indexed.get(row["ref"]) != row for row in sent_evaluations):
                raise PermissionDenied("MODEL_INPUT_EVALUATION_AUTHORITY_CHANGED")
        for pin in pins:
            if pin.startswith(("ev:", "span:")):
                try:
                    evidence_source(tx, case_id, pin)
                except DomainError as exc:
                    raise PermissionDenied("MODEL_INPUT_EVIDENCE_CHANGED") from exc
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
        "topology": topology_version(tx.topology(case_id).model_dump(mode="json")),
    }


def _require_current_basis(tx, case_id, actor, *, topology=True):
    turn = tx.instances(case_id)[actor]["turn"]
    basis = tx.turn_basis(case_id, turn)
    current = _source_revision(tx, case_id)
    if not basis or basis.get("case") != current["case"]:
        raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
    if topology and basis.get("topology") != current["topology"]:
        raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")


def _project_feedback(event):
    result = event.get("result")
    if isinstance(result, dict) and {"_archive_digest", "_archive_stamp", "_skill_search", "_selection_version"} & result.keys():
        return {**event, "result": {key: value for key, value in result.items()
                                     if not key.startswith(("_archive_", "_skill_", "_selection_version"))}}
    return event
