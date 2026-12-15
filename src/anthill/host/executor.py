"""Bind authorised domain operations to the single instance Runtime."""

from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from time import time
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from anthill.reasoning.proposals import RecordClaims, RecordHypotheses, ReviseHypothesis
from anthill.reasoning.result_proposals import SaveDiagnosis, result_field
from anthill.evidence.references import ReferenceIssue
from anthill.agents.inspection import InspectEvidenceAction, RecallEvidenceAction
from anthill.agents.reads import CliReadProposal, DiagnosisReadProposal, ListCommands, SkillLoadProposal
from anthill.case.decision import candidate_for
from anthill.case.results import propose_result
from anthill.contracts.errors import ContractViolation, DomainError, PermissionDenied
from anthill.evidence.capture import capture_within_projection
from anthill.host.budget import reservation_key
from anthill.host.history import (
    delivered_messages, delivered_requests, material_delivered, raw_span_visible, read,
    source_only_refs, COGNITION_WRITE_EVENTS, STRUCTURED_READ_EVENTS,
)
from anthill.evidence.coverage import range_gaps
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.read_reuse import diagnosis_read_key, reusable_observation
from anthill.evidence.receipts import Receipt, _substantive_text, retained_span_id
from anthill.evidence.references import evidence_pin
from anthill.evidence.proposals import (
    CONTEXT_RECALL_ACTIONS, OBSERVATION_READ_ACTIONS, OBSERVATION_SEARCH_ACTIONS,
    ReadObservation, SearchObservations, compile_read_observation, compile_search_observations,
)
from anthill.evidence.status import ObservationStatus
from anthill.host.topology_sources import source_lookup
from anthill.host.cognition import commit_cognition
from anthill.host.decision_sources import evidence_source
from anthill.host.diagnosis_context import diagnosis_context
from anthill.host.diagnosis_read import (
    AdmittedDiagnosisRead,
    bind_read_hypotheses,
    diagnosis_read_request,
)
from anthill.host.native_tools import compact_schema, tool_failure
from anthill.host.observation_citations import observation_citation
from anthill.host.permissions import ReadPermissionPolicy
from anthill.host.scope import initialize_scope
from anthill.host.read_coordinator import commit_observation
from anthill.host.report_authority import (
    GENERAL,
    VERIFIER,
    assigned_targets,
    resolve_target,
    validate_report,
)
from anthill.host.resources import BudgetResource
from anthill.host.session import project_message
from anthill.host.evidence_access import prepare_archive_search, search_locator_current, verified_restore
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY
from anthill.network.errors import CliCommandDenied
from anthill.network.raw_outputs import MAX_WINDOW_BYTES
from anthill.network.reads import READ_CLI, ReadRequest
from anthill.reasoning.graph import EpistemicState
from anthill.topology.query import inspect_topology, recalled_structure
from anthill.topology.pool import AddEdge, Query, RetractEdge, ReviseEdge
from anthill.topology.proposals import (
    CorrectTopology, RecordTopology, compile_correct_topology, compile_record_topology,
)
from anthill.topology.versions import topology_rows, topology_version


def _tool(name, model, callback, description, *, external=False):
    parser = TypeAdapter(model)
    def bind(tx, case_id, actor, args):
        return callback(tx, case_id, actor, parser.validate_python(args))
    schema = parser.json_schema()
    schema.pop("description", None)
    wire = {"type": "function", "function": {
        "name": name, "description": description, "parameters": compact_schema(schema, description_limit=160),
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


def topology_snapshot(tx, case_id, epochs, allow_model_raw_output):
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
    _, visible_graph = source_lookup(tx, case, epochs, allow_model_raw_output)
    selection = visible_graph(topology)
    return case, ledger, topology, selection, observations


def runtime_hooks(
    *, roles, read_gateway, capabilities, epochs, allow_model_raw_output=False,
    skill_registry=None, store=None, read_seconds=None, workbench_enabled=True, command_catalog=None,
):
    """Bind one Case's frozen policy and real read gateway; SQLite owns all mutable state."""
    registered = frozenset(roles.ids())
    skills = skill_registry or DEFAULT_SKILL_REGISTRY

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
        if target := resolve_target(tx, case_id, ref):
            if target in material_delivered(tx, case_id, actor):
                return target
            # The recipient's first wire can carry an authorized INFORM or open REQUEST.
            # A queued reference alone does not authorize recall or onward disclosure.
            for _, event in tx.pending(case_id, actor):
                if "message_id" not in event:
                    continue
                message = tx.message(case_id, event["message_id"])
                if message["receiver"] != actor or target not in (
                    *message["references"], *message.get("targets", ()),
                ):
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

    def read_access(tx, case_id, actor):
        case = tx.get(case_id)
        gateway = read_gateway(case, InMemoryObservationStore(), actor) if read_gateway else None
        if gateway is None:
            return frozenset(), False, False
        allowed = case.task.allowed_operations - case.task.denied_operations
        declared = getattr(gateway, "supported_operations", None)
        if declared is not None:
            allowed &= declared
        cli = READ_CLI in allowed and getattr(
            gateway, "supports_cli", callable(getattr(gateway, "admit_cli_request", None)),
        )
        refresh = getattr(gateway, "supports_refresh", command_catalog is None)
        structured = frozenset(getattr(capabilities, "operations", ()))
        return frozenset((allowed - {READ_CLI}) & structured), cli, refresh

    def select_tools(tx, case_id, actor, available):
        names = {"read_cli", "read_network_state"} & available.keys()
        if not names:
            return available
        operations, _, refresh = read_access(tx, case_id, actor)
        scoped = tx.instances(case_id)[actor]["capability"] == "diagnosis.scoping"
        view = dict(available)
        for name in names:
            wire, *binders = available[name]
            wire = deepcopy(wire)
            fields = wire["function"]["parameters"]["properties"]
            if not refresh:
                fields.pop("refresh_reason", None)
            if scoped:
                fields.pop("hypothesis_refs", None)
            if name == "read_network_state":
                fields["operation"]["enum"] = sorted(operations)
            view[name] = (wire, *binders)
        return view

    def authorize(tx, case_id, actor, op, target):
        if op in {"menu", "dispatch"}:
            if target in {"read_network_state", "read_cli"}:
                operations, cli, _ = read_access(tx, case_id, actor)
                return cli if target == "read_cli" else bool(operations)
            if target in {"read_observation", "search_observations"}:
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
        return topology_snapshot(tx, case_id, epochs, allow_model_raw_output)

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

        visible = project_message(tx, case_id, message, pin, resolve)
        if "reviews" in visible:
            received = material_delivered(tx, case_id, actor)
            for item in visible["reviews"]:
                if indirect := source_only_refs(item["references"], received):
                    item["source_only_refs"] = indirect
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
        if event["name"] in CONTEXT_RECALL_ACTIONS and "result" in event:
            target = event["result"]["target"]
            if target["kind"] == "message":
                return target["ref"]
        return None

    def native_history(tx, case_id, actor, history, structure, resident):
        from anthill.host.native_tools import tool_result

        messages, replayed, material_refs = [], {}, set()
        # Only complete bodies emitted into this very request justify a shorter result.
        visible_bodies = {}
        visible_reports = {}
        actions = {(e["turn"], e["ordinal"]): e for _, batch in history for e in batch}
        for entry in read(tx, case_id, actor, kinds=("delivery", "response")):
            if entry["kind"] == "delivery":
                received = []
                for item in entry["received"]:
                    if "message_id" not in item:
                        received.append({"system": item})
                    elif visible := historical_message(tx, case_id, actor, item):
                        received.append({"message": visible})
                        if "reviews" in visible:
                            visible_reports[visible["message_id"]] = visible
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
                    if safe and event["name"] == "load_skill" and "result" in value:
                        value = {**value, "result": _project_skill_result(
                            value["result"], call, visible_bodies, event["turn"], ordinal,
                        )}
                    if safe and (ref := message_target(event)):
                        msg = recalled_message(tx, case_id, actor, ref)
                        if msg is None:
                            value = {"status": "HISTORICAL_SOURCE_UNAVAILABLE"}
                        elif visible_reports.get(ref) == msg:
                            value = {**value, "result": {**value["result"], "in_historical_events": True}}
                        else:
                            value = {**value, "result": {**value["result"], "messages": [msg]}}
                    if safe:
                        replayed[event["turn"], ordinal] = call["id"]
                        result = value.get("result")
                        if (event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}
                                and isinstance(result, dict)
                                and isinstance(text := result.get("text"), str)
                                and (pin := result.get("material_ref"))):
                            material_refs.add(pin)
                            if resident.get(pin) == text:
                                value = {**value, "result": {
                                    **{key: val for key, val in result.items() if key != "text"},
                                    "text_in_workbench": True,
                                }}
                messages.append(tool_result(call["id"], {
                    key: val for key, val in value.items()
                    if key not in {"actor", "kind", "ordinal", "turn"}
                }))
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
            # The transport status alone cannot distinguish CLI errors from command output.
            cli_status = {obs.observation_id: obs.payload["cli_status"] for obs in view[4]
                          if obs.operation == READ_CLI and obs.payload.get("cli_status")}
            for summary in output.get("observation_summary", ()):
                if status := cli_status.get(summary["observation_id"]):
                    summary["cli_status"] = status
        if "load_skill" in roles.get(tx.instances(case_id)[actor]["capability"]).tool_tags:
            output["skill_catalog"] = skills.catalog()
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
                elif row["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}:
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
            # Surface no-change outcomes immediately, without copying the tool payload.
            receipt = {
                "turn": event["turn"], "ordinal": event["ordinal"], "name": event["name"],
                "native_tool_call_id": call_id,
            }
            result = event.get("result")
            if isinstance(result, dict):
                status = result.get("status")
                if result.get("raw_delivery") == "ALREADY_VISIBLE":
                    status = "ALREADY_VISIBLE"
                if status in {"ALREADY_VISIBLE", "ALL_OBSERVATION_TEXT_DELIVERED",
                              "REUSED_QUERY", "UNCHANGED"}:
                    receipt["status"] = status
            if event["outcome"] == "REJECTED":
                receipt["reason_code"] = event.get("reason_code", "REJECTED")
            output["feedback"].append(receipt)
        for event in feedback:
            result = event.get("result")
            if isinstance(result, dict) and "material_ref" in result:
                refs.add(result["material_ref"])
            if event["name"] == "query_topology" and isinstance(result, dict):
                refs.update(topology_pins[key] for key in topology_rows(result) if key in topology_pins)
            if event["name"] in COGNITION_WRITE_EVENTS and isinstance(result, dict):
                refs.update(pin for key in ("claims", "hypotheses") for pin in result.get(key, ()))
        # Source citations explain provenance. Seeing one in the graph or a report
        # does not grant a new receipt for its underlying text.
        received = material_delivered(tx, case_id, actor) | refs
        for node in output.get("cognition", {}).get("nodes", ()):
            if node.get("kind") == "evidence" and node.get("ref") not in received:
                node["source_only"] = True
        output["material_refs"] = sorted(refs)
        return output

    def submit_result(tx, case_id, actor, action):
        try:
            return propose_result(
                tx, case_id, actor, action.terminal(),
                topology_basis=lambda _: snapshot(tx, case_id)[3].citation_basis(),
            )
        except ReferenceIssue as error:
            error.field = result_field(error.field, action)
            raise

    def write_cognition(tx, case_id, actor, proposal):
        _require_current_basis(tx, case_id, actor)
        return commit_cognition(tx,case_id,actor,proposal,material=material,
                                topology_basis=lambda: snapshot(tx,case_id)[3].citation_basis())

    def report(tx, case_id, actor, request, args, *, resolve):
        if "reviews" in args:
            _require_current_basis(tx, case_id, actor, topology=False)
        return validate_report(
            tx, case_id, actor, request, args, resolve=resolve,
            topology_basis=lambda: snapshot(tx, case_id)[3].citation_basis(),
        )

    def inspect(tx, case_id, actor, args):
        ref = args.ref
        if ref.startswith("obs:"):
            raise PermissionDenied("OBSERVATION_REQUIRES_OBSERVATION_TOOL")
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
        selection = snapshot(tx, case_id)[3]
        _charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
        return {**inspect_topology(selection, query),
                "_selection_version": topology_version(selection.citation_basis())}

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
                if (event["name"] not in OBSERVATION_READ_ACTIONS | {"read_cli"}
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
        operations, cli, refresh = read_access(tx, case_id, actor)
        capability = tx.instances(case_id)[actor]["capability"]
        if not refresh and "refresh_reason" in proposal.model_fields_set:
            raise tool_failure("UNSUPPORTED_FIELD", "refresh_reason",
                               "This environment is static. Omit refresh_reason and reuse its observations.")
        if capability == "diagnosis.scoping" and "hypothesis_refs" in proposal.model_fields_set:
            raise tool_failure("UNSUPPORTED_FIELD", "hypothesis_refs",
                               "Scoping reads describe the network; omit hypothesis_refs.")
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
            ReadPermissionPolicy.for_task(case.task).check(case.task, request)
            if proposal.operation not in operations:
                raise tool_failure(
                    "OPERATION_NOT_SUPPORTED", "operation",
                    "Choose a supported structured operation: " + ", ".join(sorted(operations)) + ".",
                )
            gateway.validate_request(request)
        # The request is context, never an access grant.
        ReadPermissionPolicy.for_task(case.task).check(case.task, request)
        if any(not resolve(tx, case_id, actor, ref) for ref in getattr(proposal, "evidence_refs", ())):
            raise PermissionDenied("EVIDENCE_UNAVAILABLE")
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
                    if not attribute(fresh, value.observation_id):
                        return {"observation_id": value.observation_id, "status": "READ_CONTEXT_CHANGED"}
                    return cli_stdout(fresh, case_id, actor, fresh.observation(case_id, value.observation_id), result)

                return load, commit_reuse
        admitted = AdmittedDiagnosisRead(request=request, gateway=gateway)
        reservation = reservation_key(case_id, request_id)
        _reserve(tx, case_id, {BudgetResource.NETWORK_READ: 1}, reservation)

        async def run():
            return await admitted.execute(ObservationInterpreter(capabilities), remaining_seconds=seconds)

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

    def load_skill(tx, case_id, actor, request):
        if request.skill_id is not None:
            result = skills.load(request.skill_id, request.section)
            if result.applicability_status != "PLATFORM_UNKNOWN" or read_gateway is None:
                return result.model_dump(mode="json", exclude_unset=True)

        # Only platform-specific text and discovery need deployment metadata.
        case = tx.get(case_id)
        gateway = read_gateway(case, InMemoryObservationStore(), actor) if read_gateway else None
        platforms = [platform for device, platform in getattr(gateway, "device_platforms", {}).items()
                     if case.task.can_read(device) and platform]
        versions = getattr(gateway, "platform_versions", None)
        if request.skill_id is not None:
            return skills.load(
                request.skill_id, request.section, platforms=platforms, platform_versions=versions,
            ).model_dump(mode="json", exclude_unset=True)

        query = " ".join(request.query.casefold().split())
        key = sha256(dumps([
            query, [m.model_dump(mode="json") for m in skills.all_metadata()],
            sorted(platforms), versions,
        ], sort_keys=True).encode()).hexdigest()
        turn = tx.instances(case_id)[actor]["turn"]
        batches = [actions for _, actions in tx.history(case_id, actor)]
        batches.append(tx.actions(case_id, turn))
        prior = next((
            row["result"] for actions in reversed(batches) for row in reversed(actions)
            if row["name"] == "load_skill" and row["outcome"] == "EXECUTED"
            and "_skill_search" in row["result"]
        ), None)
        if prior is not None and prior["_skill_search"] == key:
            return {**prior, "reused_result": True}
        result = skills.search(
            query, platforms=platforms, platform_versions=versions,
        ).model_dump(mode="json", exclude_unset=True)
        return {**result, "reused_result": False, "_skill_search": key}

    def read_observation(tx, case_id, actor, proposal):
        selection = compile_read_observation(proposal)
        if not allow_model_raw_output or store is None:
            raise PermissionDenied("ARCHIVE_TEXT_DISABLED")
        case = tx.get(case_id)
        observation_id = selection.observation_id
        stream = "stdout"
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
        bounds = selection.byte_range
        if bounds is None and selection.line is None:
            # Only confirmed intervals of this actor, stream and digest advance the read.
            gaps = range_gaps(
                (0, ref.captured_bytes),
                _delivered_archive_ranges(tx, case_id, actor, observation_id, stream, ref.digest),
            )
            if not gaps:
                _charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)

                async def no_unseen_text():
                    return None

                def already_delivered(fresh, value, error):
                    return {
                        "status": "ALL_OBSERVATION_TEXT_DELIVERED", "observation_id": observation_id,
                        "guidance": "Use existing material or specify the lines or byte_range to restore.",
                    }

                return no_unseen_text, already_delivered
            start, end = gaps[0]
            bounds = start, min(end, start + MAX_WINDOW_BYTES)
        if bounds is None:  # line selector, resolved by the archive reader
            bounds = (0, min(ref.captured_bytes, MAX_WINDOW_BYTES))
        if bounds[1] > ref.captured_bytes or bounds[1] - bounds[0] > MAX_WINDOW_BYTES:
            def invalid_range(fresh, value, error):
                return {"status": "ARCHIVE_RANGE_INVALID", "max_window_bytes": MAX_WINDOW_BYTES,
                        "captured_bytes": ref.captured_bytes, "errors": [{
                            "field": "byte_range", "code": "ARCHIVE_RANGE_INVALID",
                            "guidance": "Use a half-open range within the capture and window limit.",
                        }]}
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

        def public_window(result):
            projected = dict(result)
            projected["status"] = "OK"
            start, end = result["start_byte"], result["end_byte"]
            projected["byte_range"] = [start, end]
            projected.pop("continuation", None)
            projected.pop("window_truncated", None)
            projected.pop("requested_lines", None)
            projected.pop("lines_read", None)
            if proposal.lines is not None:
                first, last = proposal.lines
                body = result["text"]
                through = first + body.count("\n") - int(body.endswith("\n"))
                projected.update(requested_lines=[first, last], lines_read=[first, through])
                expected_end = result.get("_selection_end_byte")
                # Old cached line results did not record the original selection end.
                if expected_end is None and end - start == MAX_WINDOW_BYTES:
                    projected.update(window_truncated=True,
                                     continuation={"observation": observation_id})
                elif expected_end is not None and end < expected_end:
                    following = result.get("_next_window_end_byte")
                    projected.update(window_truncated=True, continuation={
                        "observation": observation_id,
                        **({"byte_range": [end, following]} if following and following > end else {}),
                    })
                elif through < last and end < ref.captured_bytes:
                    projected.update(window_truncated=True, continuation={
                        "observation": observation_id, "lines": [through + 1, last],
                    })
                elif through < last:
                    projected["guidance"] = "The capture ends before the last requested line."
            elif proposal.byte_range is None and end < ref.captured_bytes:
                projected["continuation"] = {"observation": observation_id}
            return projected

        def visible_feedback(current_tx, result):
            pin = result.get("material_ref")
            if pin and raw_span_visible(current_tx, case_id, actor, pin):
                return {
                    "status": "ALREADY_VISIBLE", "material_ref": pin,
                    "observation_id": observation_id, "stream": stream,
                    "start_byte": result["start_byte"], "end_byte": result["end_byte"],
                    "captured_bytes": ref.captured_bytes,
                    "next_byte": result["end_byte"] if result["end_byte"] < ref.captured_bytes else None,
                    **{key: result[key] for key in ("byte_range", "requested_lines", "lines_read",
                                                      "window_truncated", "continuation") if key in result},
                    "guidance": "Use the existing material. This read produced no new text.",
                }
            return None

        for _, events in reversed(tx.history(case_id, actor)):
            hit = next((
                result for event in reversed(events) if event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"}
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
                projected = public_window(value)
                return visible_feedback(fresh, projected) or {**projected, "reused": True}

            return reuse, commit_reuse
        lease = f"archive:{actor}:{uuid4().hex}"

        def new_bytes(current_tx, interval):
            # Include earlier actions of this still-open turn, even before SDK delivery.
            restored = [
                (result["start_byte"], result["end_byte"], "")
                for event in current_tx.diagnosis_events(case_id)
                if event["kind"] == "action" and event["actor"] == actor
                and event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"} and event["outcome"] == "EXECUTED"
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
            data = value.data
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                if (proposal.byte_range is None and exc.reason == "unexpected end of data"
                        and exc.start and value.end_byte < ref.captured_bytes):
                    data = data[:exc.start]
                    text = data.decode("utf-8")
                else:
                    settle(0)
                    return {"status": "FAILED", "reason_code": "ARCHIVE_INVALID_UTF8_RANGE",
                            "errors": [{"field": "byte_range" if proposal.byte_range else "observation",
                                        "code": "ARCHIVE_INVALID_UTF8_RANGE",
                                        "guidance": "Align byte endpoints to UTF-8 characters or choose another range."}]}
            feedback = {"text": text, "observation_id": observation_id, "stream": stream,
                        "start_byte": value.start_byte, "end_byte": value.start_byte + len(data),
                        "_archive_stamp": list(stamp), "_archive_selectors": selectors,
                        "_archive_digest": ref.digest, "_selection_end_byte": value.selection_end_byte,
                        "_next_window_end_byte": value.next_window_end_byte}
            if len(data) <= MAX_WINDOW_BYTES and text.encode() == data and _substantive_text(text):
                raw_digest = sha256(data).hexdigest()
                receipt = Receipt(
                    case_id, observation_id, stream, value.start_byte,
                    value.start_byte + len(data), ref.digest, raw_digest, ref, "CURRENT",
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
            projected = public_window(feedback)
            return visible_feedback(fresh, projected) or projected
        return run, commit

    def apply_topology(tx, case_id, actor, action, compile_proposal):
        _require_current_basis(tx, case_id, actor, topology_chain=True)
        case = tx.get(case_id)
        authority = material_delivered(tx, case_id, actor)
        delivered_ids = {pin.partition("@")[0] for pin in authority}
        original = tx.topology(case_id)
        graph = original.model_copy(update={"nodes": original.nodes.copy(), "edges": original.edges.copy()})
        lookup, visible_graph = source_lookup(
            tx, case, epochs, allow_model_raw_output,
            lambda size: _reserve(tx, case_id, {BudgetResource.ARCHIVE_SCAN_BYTES: size},
                                  f"structural:{uuid4().hex}", settle=True),
        )

        refs = []
        for i, ref in enumerate(action.sources):
            if ref == "task:question":
                if action.basis != "unresolved" or not (action.note or "").strip():
                    return {"status": "FAILED", "errors": [{
                        "path": "basis" if action.basis != "unresolved" else "note",
                        "code": "INVALID_TASK_SOURCE",
                        "guidance": "Use basis unresolved and describe the specific unknown in note when citing task:question.",
                    }]}
            else:
                if ref.startswith("obs:"):
                    pin = observation_citation(tx, case_id, ref, authority, lookup)
                else:
                    pin = lookup(ref) if ref.partition("@")[0] in delivered_ids else None
                if not pin or pin not in authority:
                    return {"status": "FAILED", "errors": [{
                        "path": f"sources[{i}]", "code": "SOURCE_UNAVAILABLE",
                        "guidance": "Use a delivered material reference or restore the required observation span.",
                    }]}
                ref = pin.partition("@")[0]
            refs.append(ref)

        errors, results = [], []
        changed = {"nodes": set(), "relations": set()}
        disclosed = False
        for item in compile_proposal(action, sources=list(dict.fromkeys(refs))):
            if item.error:
                error = item.error
                errors.append(error)
                results.append({"ok": False, **error})
                continue
            op = item.operation
            path = item.path
            try:
                result = graph.apply(op, visible=visible_graph(graph))
            except ValueError:
                result = {"ok": False, "code": "TARGET_UNAVAILABLE"}
            results.append({"path": path, **result})
            if result["ok"]:
                if result.get("changed"):
                    group = ("relations" if isinstance(op, (AddEdge, ReviseEdge, RetractEdge))
                             else "nodes")
                    changed[group].add(result["id"])
                continue
            code = result["code"]
            error = {"path": path, "code": code}
            if code == "MISSING_ENDPOINT":
                for field in ("source", "target"):
                    endpoint = getattr(op, field)
                    if endpoint in result["missing"]:
                        errors.append({
                            **error, "path": f"{path}.{field}",
                            "detail": f"{endpoint[:160]} is not recorded or available.",
                            "guidance": "Record the missing endpoint using supporting observations, "
                                        "or use an existing visible node ID. Retry only the failed relation.",
                        })
                continue
            if code == "NODE_TYPE_CONFLICT":
                disclosed = True
                error.update(path=f"{path}.type",
                             detail=f"{result['id'][:160]} already has type {result['existing_type'][:160]}.",
                             guidance="Reuse the existing type. Describe its role in properties, "
                                      "or use a distinct ID for a different object.")
            elif code == "ACTIVE_EDGES":
                disclosed = True
                error.update(relations=result["edges"],
                             guidance="Review the attached relations. Explicitly retract incorrect "
                                      "relations before retracting the node.")
            elif code == "DUPLICATE_EDGE":
                error["guidance"] = "Use the existing matching relation, or explicitly retract the incorrect one."
            else:
                if path.startswith("replace_properties") or path.startswith("retract_properties"):
                    error["path"] = f"{path}.property"
                error["guidance"] = "Query current topology and use an available target and property. Retry only this item."
            errors.append(error)

        nodes, relations = len(changed["nodes"]), len(changed["relations"])
        if nodes or relations:
            tx.replace_topology(original, graph)
        if errors:
            status = "PARTIAL" if any(row["ok"] for row in results) else "FAILED"
        else:
            status = "UPDATED" if nodes or relations else "UNCHANGED"
        feedback = {"status": status, "nodes_changed": nodes, "relations_changed": relations,
                    "_operations": results}
        if nodes or relations:
            feedback["_topology_transition"] = [
                topology_version(original.model_dump(mode="json")),
                topology_version(graph.model_dump(mode="json")),
            ]
        if errors:
            feedback["errors"] = errors
        elif status == "UNCHANGED":
            feedback["guidance"] = ("These discoveries are already recorded. Continue investigating "
                                    "unresolved structure or hand off when ready.")
        if disclosed:
            feedback["_selection_version"] = topology_version(visible_graph(graph).citation_basis())
        return feedback

    def search_archive(tx, case_id, actor, proposal):
        return prepare_archive_search(
            tx, case_id, actor, compile_search_observations(proposal), store=store, allow_text=allow_model_raw_output,
            epochs=epochs, reserve=_reserve,
        )

    def recall(tx, case_id, actor, selection):
        from anthill.host.recall import actor_recall
        _charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
        graph = snapshot(tx, case_id)[3] if selection.ref.startswith("topology:") else None
        result = actor_recall(
            tx, case_id, actor, selection, epochs=epochs,
            message=lambda ref: recalled_message(tx, case_id, actor, ref),
            structure=lambda ref: recalled_structure(graph, ref),
        )
        if graph is not None:
            result["_selection_version"] = topology_version(graph.citation_basis())
        return result

    tools = dict([
        ("inspect_evidence", _tool(
            "inspect_evidence", InspectEvidenceAction, inspect,
            "Inspect a recorded evidence fact by reference.",
        )),
        ("list_commands", _tool(
            "list_commands", ListCommands, list_commands,
            "List allowed replay commands for one device.",
        )),
        ("query_topology", _tool(
            "query_topology", Query, query_structure,
            "Find previously recorded network objects and relationships using filters. No match does not prove absence.",
        )),
        ("record_hypotheses", _tool(
            "record_hypotheses", RecordHypotheses, write_cognition,
            "Record plausible fault mechanisms for further investigation. "
            "A hypothesis is a working explanation, not a final diagnosis.",
        )),
        ("revise_hypothesis", _tool(
            "revise_hypothesis", ReviseHypothesis, write_cognition,
            "Revise an existing hypothesis when your understanding changes. Omit unchanged fields.",
        )),
        ("record_claims", _tool(
            "record_claims", RecordClaims, write_cognition,
            "Record grounded findings and their relationships to existing claims or hypotheses. "
            "Use supporting material references. Explicitly identify supporting or refuting relationships when relevant.",
        )),
        ("save_diagnosis", _tool(
            "save_diagnosis", SaveDiagnosis, submit_result,
            "Save one confirmed root cause with its fault locations, supporting sources and symptom contributions. "
            "You may save multiple diagnoses separately and continue investigating before finishing. "
            "Use PARTIAL or ABSTAIN when a complete diagnosis cannot be established.",
        )),
        ("record_topology", _tool(
            "record_topology", RecordTopology,
            lambda tx, case_id, actor, action: apply_topology(tx, case_id, actor, action, compile_record_topology),
            "Record discovered network objects, their properties, and relationships using supporting observations. "
            "Record useful discoveries incrementally. Existing objects and matching relationships are merged automatically.",
        )),
        ("correct_topology", _tool(
            "correct_topology", CorrectTopology,
            lambda tx, case_id, actor, action: apply_topology(tx, case_id, actor, action, compile_correct_topology),
            "Correct previously recorded topology knowledge. Explicitly replace incorrect properties "
            "or retract incorrect objects and relationships.",
        )),
        ("load_skill", _tool(
            "load_skill", SkillLoadProposal, load_skill,
            "Find guidance by query or read a skill and optional section.",
        )),
        ("read_network_state", _tool(
            "read_network_state", DiagnosisReadProposal, prepare_read,
            "Read an authorized structured operation. Use read_cli for commands.", external=True,
        )),
        ("recall_context", _tool(
            "recall_context", RecallEvidenceAction, recall,
            "Recall an authorized historical message, interaction, observation metadata, topology or judgment by reference.",
        )),
        ("search_observations", _tool(
            "search_observations", SearchObservations, search_archive,
            "Locate literal text in archived observations. Each page covers one observation at most. "
            "For further pages pass next_cursor as cursor with the same observations and query. "
            "Use visible text directly. Matches are not evidence citations.",
            external=True,
        )),
        ("read_observation", _tool(
            "read_observation", ReadObservation, read_observation,
            "Read missing network output by observation reference and optional line range. "
            "working_set_spans points to text already in evidence_working_set. Reuse its exact "
            "evidence_ref when present. ALREADY_VISIBLE returns no additional text. "
            "Omit the range to continue reading unseen text.", external=True,
        )),
        ("read_cli", _tool(
            "read_cli", CliReadProposal, prepare_read,
            "Read authorized CLI output. Command errors and empty responses leave state unknown.", external=True,
        )),
    ])
    return {"validate_report": report, "tools": tools, "authorize": authorize, "resolve": resolve,
            "project": project, "select_tools": select_tools}


def _feedback_current(event, material, tx, case_id, structure):
    result = event.get("result")
    if not isinstance(result, dict):
        return True
    if event["name"] == "query_topology" or "_selection_version" in result:
        return result.get("_selection_version") == topology_version(structure)
    if event["name"] == "assert_structure":
        for operation_result in result["operations"]:
            old = operation_result.get("old", [])
            groups = old if isinstance(old, list) else list(old["supports"])
            if isinstance(old, dict) and "type" in old:
                groups.extend(v for values in old.get("properties", {}).values() for v in values)
            for group in groups:
                for ref in group["sources"]:
                    if ref == "task:question":
                        continue
                    if not material(tx, case_id, ref):
                        return False
    if event["name"] in OBSERVATION_SEARCH_ACTIONS:
        return search_locator_current(tx, case_id, result)
    if event["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"} and "text" in result:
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
        pending = dict(tx.pending(case_id, actor))
        for item in context["events"]:
            if item["sequence"] not in pending:
                raise PermissionDenied("MODEL_INPUT_CHANGED")
            if message := item.get("message"):
                stored = tx.message(case_id, pending[item["sequence"]]["message_id"])
                expected = project_message(
                    tx, case_id, stored, lambda ref: resolve(tx, case_id, actor, ref), resolve,
                )
                if expected != message:
                    raise PermissionDenied("MODEL_INPUT_REPORT_CHANGED" if "reviews" in stored
                                           else "MODEL_INPUT_REFERENCE_CHANGED")
                if not authorize(tx, case_id, actor, "receive", message["sender"]):
                    raise PermissionDenied("MODEL_INPUT_POLICY_CHANGED")
        if context["owner"] != owner or any(
            not authorize(tx, case_id, actor, "discover", role) for role in context["capabilities"]
        ):
            raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
        searches = [row for row in context["workbench"].get("feedback", ())
                    if row["name"] in OBSERVATION_SEARCH_ACTIONS and "result" in row]
        pins = context["workbench"].get("material_refs", ())
        topology_pins = {pin for pin in pins if pin.startswith("topology:")}
        catalogs = [row for row in context["workbench"].get("feedback", ())
                    if row["name"] == "list_commands" and "result" in row]
        history = context["workbench"].get("native_history")
        queries = [row for row in context["workbench"].get("feedback", ())
                   if row["name"] == "query_topology" and "result" in row]
        windows = context["workbench"].get("evidence_working_set", ())
        restored = [row for row in context["workbench"].get("feedback", ())
                    if row["name"] in OBSERVATION_READ_ACTIONS | {"read_cli"} and "text" in row.get("result", {})]
        diagnostic_keys = {"diagnostic_hypotheses", "current_result_ref", "diagnostic_coverage", "submitted_results"}
        diagnostic = {key: context["workbench"][key] for key in diagnostic_keys if key in context["workbench"]}
        if topology_pins or catalogs or history or queries or searches or restored or windows or diagnostic:
            current = project(tx, case_id, actor, tx.history(case_id, actor)) if project else {}
            if (windows and current.get("evidence_working_set") != windows
                    or any(row not in current.get("feedback", ()) for row in restored)):
                raise PermissionDenied("MODEL_INPUT_ARCHIVE_CHANGED")
            if diagnostic != {key: current[key] for key in diagnostic_keys if key in current}:
                raise PermissionDenied("MODEL_INPUT_DIAGNOSIS_CONTEXT_CHANGED")
            if history and current.get("native_history") != history:
                raise PermissionDenied("MODEL_INPUT_HISTORY_CHANGED")
            if any(row not in current.get("feedback", ()) for row in searches):
                raise PermissionDenied("MODEL_INPUT_SEARCH_SOURCE_CHANGED")
            if any(row not in current.get("feedback", ()) for row in queries):
                raise PermissionDenied("MODEL_INPUT_TOPOLOGY_CHANGED")
            if any(row not in current.get("feedback", ()) for row in catalogs):
                raise PermissionDenied("REPLAY_CATALOG_AUTHORITY_CHANGED")
            if not topology_pins <= set(current.get("material_refs", ())):
                raise PermissionDenied("MODEL_INPUT_TOPOLOGY_CHANGED")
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


def _require_current_basis(tx, case_id, actor, *, topology=True, topology_chain=False):
    turn = tx.instances(case_id)[actor]["turn"]
    basis = tx.turn_basis(case_id, turn)
    current = _source_revision(tx, case_id)
    if not basis or basis.get("case") != current["case"]:
        raise ContractViolation("MODEL_CASE_CONTEXT_CHANGED")
    if not topology:
        return
    expected = basis.get("topology")
    if topology_chain:
        for action in tx.actions(case_id, turn):
            if action["name"] not in {"record_topology", "correct_topology"} or action["outcome"] != "EXECUTED":
                continue
            transition = action.get("result", {}).get("_topology_transition")
            if transition:
                before, after = transition
                if before != expected:
                    raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")
                expected = after
    if expected != current["topology"]:
        raise ContractViolation("TOPOLOGY_CONTEXT_CHANGED")


def _project_skill_result(result, call, visible, turn, ordinal):
    """Project the recorded action only. Never substitute a newer library resource."""
    if not isinstance(result, dict) or result.get("status") not in {"LOADED", "REUSED"}:
        return result
    unavailable = {
        "status": "HISTORICAL_SOURCE_UNAVAILABLE",
        "skill_id": result.get("skill_id"), "section_id": result.get("section_id"),
        "message": "Original skill text is incomplete or unverifiable. A new load reads the current version.",
    }
    try:
        request = SkillLoadProposal.model_validate_json(call["function"]["arguments"])
    except ValidationError:
        return unavailable
    if (request.skill_id != result.get("skill_id")
            or (request.section or "SKILL") != result.get("section_id")):
        return unavailable
    # Older tool actions can contain multiple resources. Only their requested text
    # is eligible for historical display. A prose-only reuse cannot prove identity.
    if "knowledge_slices" in result:
        rows = result["knowledge_slices"]
        if not isinstance(rows, list):
            return unavailable
        matches = [
            row for row in rows if isinstance(row, dict)
            and row.get("skill_id") == request.skill_id
            and row.get("section_id") == result["section_id"]
        ]
        if len(matches) != 1:
            return unavailable
        result = {"status": "LOADED", **matches[0]}
    body = result.get("content")
    digest = result.get("content_digest")
    if (result.get("truncated") or not isinstance(body, str) or not body
            or sha256(body.encode()).hexdigest() != digest
            or not result.get("skill_version") or not result.get("source_ref")):
        return unavailable
    projected = {key: result[key] for key in (
        "status", "skill_id", "skill_version", "section_id", "reference_version", "references",
        "applicability_status", "version_verified", "source_ref", "content_digest",
    ) if key in result}
    if digest in visible:
        return {**projected, "status": "ALREADY_VISIBLE", "content_in": visible[digest],
                "guidance": "Use the currently available skill content."}
    visible[digest] = {"turn": turn, "ordinal": ordinal}
    return {**projected, "content": body}


def _project_feedback(event):
    if event.get("reused") and event["name"] == "request":
        return {**event, "status": "UNCHANGED"}
    if event["outcome"] == "REJECTED" and not event.get("detail"):
        stage = "REFERENCE_VALIDATION" if event["reason_code"] == "REFERENCE_DENIED" else "HOST_ADMISSION"
        return {**event, "stage": stage}
    result = event.get("result")
    if not isinstance(result, dict):
        return event
    hidden = {"blob_digest", "archive_revision", "adapter_calls", "usage_uncertain"}
    if event["name"] in STRUCTURED_READ_EVENTS | {"read_cli"}:
        hidden.add("request")
    value = {
        key: item for key, item in result.items()
        if not key.startswith("_") and key not in hidden and item is not None
    }
    for key in ("hypotheses", "claims"):
        if value.get(key) == []:
            del value[key]
    if event["name"] == "read_cli" and result.get("raw_delivery") == "ALREADY_VISIBLE":
        value["guidance"] = "This command returned the same snapshot. Use the existing observation."
    if event["name"] == "search_observations" and "match_locations" in result:
        observation = result["observation_id"]
        value = {
            "status": result["status"], "observation": observation,
            "matches": [{
                "line": row["restore"]["line"],
                "read": {"observation": observation,
                         "lines": [max(1, row["restore"]["line"] - row["restore"]["before"]),
                                   row["restore"]["line"] + row["restore"]["after"]]},
            } for row in result["match_locations"]],
            "next_cursor": result["next_cursor"], "meaning": result["meaning"],
        }
        if result["status"] == "REUSED_QUERY":
            value["new_material"] = False
            value["guidance"] = (
                "Same page. Pass next_cursor as cursor with the same observations and query."
                if result["next_cursor"] else
                "Same page. No next page in this search. Use existing matches or change the query."
            )
    if event["name"] == "assert_structure":
        value["operations"] = [
            {key: item for key, item in row.items() if key != "old"}
            for row in result["operations"]
        ]
    return {**event, "result": value}
