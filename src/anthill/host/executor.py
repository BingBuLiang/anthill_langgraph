"""Bind authorised domain operations to the single instance Runtime."""

from collections.abc import Callable
from copy import deepcopy
from functools import partial
from time import time
from uuid import uuid4

from pydantic import BaseModel, TypeAdapter

from anthill.case.decision import candidate_for
from anthill.case.results import propose_result
from anthill.contracts.errors import DomainError, PermissionDenied
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.evidence.proposals import (
    OBSERVATION_READ_ACTIONS,
    OBSERVATION_SEARCH_ACTIONS,
    InspectEvidenceAction,
    ReadObservation,
    RecallEvidenceAction,
    SearchObservations,
)
from anthill.evidence.references import ReferenceIssue, evidence_pin
from anthill.evidence.tools import cli_stdout, inspect, prepare_archive_search, read_observation
from anthill.host.cognition import commit_cognition
from anthill.host.decision_sources import evidence_source
from anthill.host.diagnosis_read import prepare_read
from anthill.host.evidence_access import (
    authorize_observation,
    delivered_archive_ranges,
    search_locator_current,
)
from anthill.host.history import (
    delivered_messages,
    material_delivered,
    raw_span_visible,
)
from anthill.host.native_tools import compact_schema
from anthill.host.observation_citations import observation_citation
from anthill.host.permissions import ReadPermissionPolicy
from anthill.host.report_authority import (
    resolve_target,
    validate_report,
)
from anthill.host.resources import BudgetResource
from anthill.host.session import project_message
from anthill.host.tool_history import history_hooks, require_current_basis
from anthill.host.topology_sources import source_lookup
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY
from anthill.knowledge.tools import SkillLoadProposal, load_skill
from anthill.network.reads import READ_CLI
from anthill.network.tools import (
    CliReadProposal,
    DiagnosisReadProposal,
    ListCommands,
    list_commands,
)
from anthill.reasoning.proposals import Proposal, RecordClaims, RecordHypotheses, ReviseHypothesis
from anthill.reasoning.result_proposals import SaveDiagnosis, result_field
from anthill.topology.pool import Query
from anthill.topology.proposals import (
    CorrectTopology,
    RecordTopology,
)
from anthill.topology.query import inspect_topology, recalled_structure
from anthill.topology.tools import apply_topology
from anthill.topology.versions import topology_version


def _tool(name: str, model: type[BaseModel], callback: Callable, *, external: bool = False) -> tuple:
    """Build one explicit registration from the same model used to parse calls."""
    parser = TypeAdapter(model)

    def bind(tx, case_id, actor, args):
        return callback(tx, case_id, actor, parser.validate_python(args))

    schema = parser.json_schema()
    wire = {"type": "function", "function": {
        "name": name, "description": schema.pop("description"), "parameters": compact_schema(schema),
    }}
    entry = (wire, bind, "external") if external else (wire, bind)
    return name, entry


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
        row for row in tx.observations(case_id) if authorize_observation(case.task, row)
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

    def read_access(tx, case_id, actor, *, gateway=None):
        case = tx.get(case_id)
        if gateway is None and read_gateway:
            gateway = read_gateway(case, InMemoryObservationStore(), actor)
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

    def catalog(tx, case_id, actor, device):
        case = tx.get(case_id)
        if not case.task.can_read(device):
            raise PermissionDenied("DEVICE_OUTSIDE_SCOPE")
        gateway = read_gateway(case, InMemoryObservationStore(), actor)
        return list_commands(case, device, gateway)

    project, recalled_message = history_hooks(
        authorize=authorize, resolve=resolve, material=material, snapshot=snapshot,
        workbench_enabled=workbench_enabled, capabilities=capabilities, epochs=epochs,
        store=store, allow_model_raw_output=allow_model_raw_output, skills=skills, roles=roles, catalog=catalog,
    )

    def submit_result(tx, case_id, actor, action: SaveDiagnosis):
        try:
            return propose_result(
                tx, case_id, actor, action.terminal(),
                topology_basis=lambda _: snapshot(tx, case_id)[3].citation_basis(),
            )
        except ReferenceIssue as error:
            error.field = result_field(error.field, action)
            raise

    def write_cognition(tx, case_id, actor, proposal: Proposal):
        require_current_basis(tx, case_id, actor)
        return commit_cognition(
            tx, case_id, actor, proposal, material=material,
            topology_basis=lambda: snapshot(tx, case_id)[3].citation_basis(),
        )

    def report(tx, case_id, actor, request, args, *, resolve):
        if "reviews" in args:
            require_current_basis(tx, case_id, actor, topology=False)
        return validate_report(
            tx, case_id, actor, request, args, resolve=resolve,
            topology_basis=lambda: snapshot(tx, case_id)[3].citation_basis(),
        )

    def commands(tx, case_id, actor, query: ListCommands):
        device = query.device.upper()
        commands = catalog(tx, case_id, actor, device)
        _charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
        return {"device": device, "commands": commands, "coverage": "AUTHORIZED_STATIC_REPLAY_CATALOG"}

    def query_structure(tx, case_id, actor, query: Query):
        selection = snapshot(tx, case_id)[3]
        _charge(tx, case_id, BudgetResource.EVIDENCE_ACCESS)
        return {**inspect_topology(selection, query),
                "_selection_version": topology_version(selection.citation_basis())}

    def update_topology(tx, case_id, actor, action: RecordTopology | CorrectTopology):
        require_current_basis(tx, case_id, actor, topology_chain=True)
        case = tx.get(case_id)
        authority = material_delivered(tx, case_id, actor)
        delivered_ids = {pin.partition("@")[0] for pin in authority}
        original = tx.topology(case_id)
        lookup, visible_graph = source_lookup(
            tx, case, epochs, allow_model_raw_output,
            lambda size: _reserve(tx, case_id, {BudgetResource.ARCHIVE_SCAN_BYTES: size},
                                  f"structural:{uuid4().hex}", settle=True),
        )

        def source(ref):
            if ref.startswith("obs:"):
                pin = observation_citation(tx, case_id, ref, authority, lookup)
            else:
                pin = lookup(ref) if ref.partition("@")[0] in delivered_ids else None
            return pin if pin in authority else None

        graph, feedback = apply_topology(original, action, visible_graph=visible_graph, source=source)
        if graph is not None:
            tx.replace_topology(original, graph)
        return feedback

    def recall(tx, case_id, actor, selection: RecallEvidenceAction):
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

    archive = dict(
        store=store, epochs=epochs, allow_model_raw_output=allow_model_raw_output,
        authorize_observation=authorize_observation, delivered_ranges=delivered_archive_ranges,
        raw_span_visible=raw_span_visible,
    )
    network_read = partial(
        prepare_read, read_gateway=read_gateway, read_access=read_access, resolve=resolve,
        read_seconds=read_seconds, snapshot=snapshot, epochs=epochs, capabilities=capabilities,
        reserve=_reserve,
        cli_stdout=partial(cli_stdout, material=material, **archive),
    )
    tools = dict([
        _tool("inspect_evidence", InspectEvidenceAction, partial(
            inspect, material=material, evidence_source=evidence_source, epochs=epochs, charge=_charge,
        )),
        _tool("list_commands", ListCommands, commands),
        _tool("query_topology", Query, query_structure),
        _tool("record_hypotheses", RecordHypotheses, write_cognition),
        _tool("revise_hypothesis", ReviseHypothesis, write_cognition),
        _tool("record_claims", RecordClaims, write_cognition),
        _tool("save_diagnosis", SaveDiagnosis, submit_result),
        _tool("record_topology", RecordTopology, update_topology),
        _tool("correct_topology", CorrectTopology, update_topology),
        _tool("load_skill", SkillLoadProposal, partial(
            load_skill, skills=skills, read_gateway=read_gateway,
        )),
        _tool("read_network_state", DiagnosisReadProposal, network_read, external=True),
        _tool("recall_context", RecallEvidenceAction, recall),
        _tool("search_observations", SearchObservations, partial(
            prepare_archive_search, store=store, allow_text=allow_model_raw_output, epochs=epochs,
            reserve=_reserve, check=lambda task, req: ReadPermissionPolicy.for_task(task).check(task, req),
            search_locator_current=search_locator_current,
        ), external=True),
        _tool("read_observation", ReadObservation, partial(
            read_observation, reserve=_reserve, charge=_charge, **archive,
        ), external=True),
        _tool("read_cli", CliReadProposal, network_read, external=True),
    ])
    return {"validate_report": report, "tools": tools, "authorize": authorize, "resolve": resolve,
            "project": project, "select_tools": select_tools}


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
