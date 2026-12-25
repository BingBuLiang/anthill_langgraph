"""Bind authorised domain operations to the Case runtime."""

from copy import deepcopy
from functools import partial
from time import time

from anthill.case.ledger import LedgerCapability, LedgerTool, UpdateLedger
from anthill.case.tools import submit_result
from anthill.context.cognition import diagnosis_feedback
from anthill.context.history import history_hooks
from anthill.context.observation import deliver_stdout
from anthill.context.projection import project_context, validate_projection
from anthill.context.tools import RecallContext, recall
from anthill.context.topology import topology_snapshot
from anthill.contracts.errors import PermissionDenied
from anthill.evidence.sources import material as resolve_material
from anthill.evidence.sources import validation_sources
from anthill.evidence.tools import (
    InspectEvidenceAction,
    ReadObservation,
    RecordEvidence,
    SearchEvidence,
    SearchObservations,
    inspect,
    prepare_archive_search,
    read_observation,
    search_evidence,
)
from anthill.host import policy
from anthill.host.coverage import orphan_devices
from anthill.host.inference import current_attempt
from anthill.host.report_authority import admit_report
from anthill.host.results import propose_result
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY, SkillService
from anthill.knowledge.tools import LoadSkillTool
from anthill.tools import ToolContext
from anthill.tools.registry import (
    ToolRegistry,
    register_feedback_tool,
    register_tool as _tool,
)
from anthill.network.tools import (
    STATIC_CLI_DESCRIPTION,
    AttributedRead,
    ListCommands,
    commands,
    prepare_read,
)
from anthill.network.tools import catalog as command_catalog_for
from anthill.reasoning.investigation import associate_read
from anthill.reasoning.proposals import RecordClaims, RecordHypotheses, RetractRelation, ReviseHypothesis
from anthill.reasoning.result_proposals import SaveDiagnosis
from anthill.reasoning.tools import retract_relation, write_cognition
from anthill.topology.query import QueryTopologyTool
from anthill.topology.tools import (
    CorrectTopologyTool, RecordTopologyTool, query_structure, update_topology,
)


def runtime_hooks(
    *, roles, read_gateway, epochs, allow_model_raw_output=False,
    skill_registry=None, store=None, read_seconds=None, command_catalog=None, check_output=None,
    decision_source=None,
):
    """Bind one Case's frozen policy and real read gateway; SQLite owns all mutable state."""
    registered = frozenset(roles.ids())
    skills = skill_registry or DEFAULT_SKILL_REGISTRY

    snapshot = partial(topology_snapshot, epochs=epochs, allow_model_raw_output=allow_model_raw_output)
    material = partial(resolve_material, epochs=epochs, allow_model_raw_output=allow_model_raw_output)
    resolve = partial(policy.resolve, snapshot=snapshot, material=material)
    read_access = partial(policy.read_access, read_gateway=read_gateway, command_catalog=command_catalog)
    authorize = partial(
        policy.authorize, read_access=read_access, registered=registered,
        allow_model_raw_output=allow_model_raw_output, store=store, command_catalog=command_catalog,
        read_gateway=read_gateway, material=material, resolve=resolve,
    )
    catalog = partial(command_catalog_for, read_gateway=read_gateway)

    def select_tools(tx, case_id, actor, available):
        if "read_cli" not in available:
            return available
        _, refresh = read_access(tx, case_id, actor)
        wire, *binders = available["read_cli"]
        wire = deepcopy(wire)
        fields = wire["function"]["parameters"]["properties"]
        if not refresh:
            if command_catalog is not None:
                wire["function"]["description"] = STATIC_CLI_DESCRIPTION
            fields.pop("refresh_reason", None)
        if "read_observation" not in available:
            wire["function"]["description"] = (
                "Read authorized CLI status and observation metadata. Raw output is disabled. "
                "No output or a failed read cannot establish absence."
            )
        if tx.instances(case_id)[actor]["task_id"] is None:
            fields.pop("hypothesis_refs", None)
        return {**available, "read_cli": (wire, *binders)}

    project_history, recalled_message, interaction = history_hooks(
        authorize=authorize, resolve=resolve, material=material, catalog=catalog,
        allow_text=allow_model_raw_output, decision_source=decision_source,
    )
    project = partial(
        project_context, snapshot=snapshot, project_history=project_history, authorize=authorize,
        material=material, skills=skills, roles=roles, epochs=epochs,
        decision_source=decision_source,
    )

    archive = dict(
        store=store, epochs=epochs, allow_model_raw_output=allow_model_raw_output,
    )
    network_read = partial(
        prepare_read, associate=associate_read, read_gateway=read_gateway, read_access=read_access,
        read_seconds=read_seconds, epochs=epochs,
        deliver_stdout=partial(deliver_stdout, material=material, **archive),
    )

    def cognition(tx, case_id, actor, proposal):
        _, read_capture = validation_sources(tx, case_id, epochs)
        return write_cognition(
            tx, case_id, actor, proposal, snapshot=snapshot,
            material=partial(material, read_capture=read_capture),
        )

    topology = partial(update_topology, epochs=epochs, allow_model_raw_output=allow_model_raw_output)
    evidence = partial(inspect, material=material, allow_text=allow_model_raw_output, epochs=epochs)

    def save(tx, case_id, actor, action):
        before = tx.changes
        ref = submit_result(tx, case_id, actor, action, snapshot=snapshot,
                            check_output=check_output, propose_result=propose_result)
        status = "SAVED" if tx.changes != before else "UNCHANGED"
        return {"status": status, **diagnosis_feedback(
            tx, case_id, actor, ref, snapshot, check_output,
        )}

    def ledger_context(tx, case_id, actor):
        return ToolContext(
            case_id=case_id,
            agent_id=actor,
            role=tx.instances(case_id)[actor]["capability"],
            ledger=LedgerCapability(
                tx, case_id, actor, snapshot=snapshot, material=material,
                allow_text=allow_model_raw_output,
            ),
        )

    def skill_context(tx, case_id, actor):
        return ToolContext(
            case_id=case_id,
            agent_id=actor,
            role=tx.instances(case_id)[actor]["capability"],
            skills=SkillService.for_case(
                tx, case_id, actor, registry=skills, read_gateway=read_gateway,
            ),
        )

    class QueryProvider:
        def __init__(self, tx, case_id, actor):
            self.tx, self.case_id, self.actor = tx, case_id, actor

        def query(self, query):
            return query_structure(self.tx, self.case_id, self.actor, query, snapshot=snapshot)

        def update(self, action, feedback_factory):
            return topology(self.tx, self.case_id, self.actor, action,
                            feedback_factory=feedback_factory)

    def query_context(tx, case_id, actor):
        return ToolContext(case_id=case_id, agent_id=actor,
                           role=tx.instances(case_id)[actor]["capability"],
                           topology=QueryProvider(tx, case_id, actor))

    tools = ToolRegistry([
        _tool("search_evidence", SearchEvidence, partial(search_evidence, material=material),
              foldable=True),
        _tool("record_evidence", RecordEvidence, evidence, foldable=True),
        _tool("inspect_evidence", InspectEvidenceAction, evidence, foldable=True),
        _tool("list_commands", ListCommands, partial(commands, catalog=catalog), foldable=True),
        register_feedback_tool(QueryTopologyTool(), query_context),
        register_feedback_tool(LedgerTool(), ledger_context),
        _tool("record_hypotheses", RecordHypotheses, cognition, foldable=True),
        _tool("revise_hypothesis", ReviseHypothesis, cognition, foldable=True),
        _tool("retract_relation", RetractRelation, retract_relation),
        _tool("record_claims", RecordClaims, cognition, foldable=True),
        _tool("save_diagnosis", SaveDiagnosis, save, foldable=True),
        register_feedback_tool(RecordTopologyTool(), query_context),
        register_feedback_tool(CorrectTopologyTool(), query_context),
        register_feedback_tool(LoadSkillTool(), skill_context),
        _tool("recall_context", RecallContext, partial(
            recall, snapshot=snapshot, recalled_message=recalled_message,
            interaction=interaction,
        ), foldable=True),
        _tool("search_observations", SearchObservations, partial(
            prepare_archive_search, store=store, allow_text=allow_model_raw_output, epochs=epochs,
        ), external=True, foldable=True),
        _tool("read_observation", ReadObservation, partial(
            read_observation, **archive,
        ), external=True, foldable=True),
        _tool("read_cli", AttributedRead, network_read, external=True, foldable=True),
    ])
    return {
        "validate_report": partial(admit_report, snapshot=snapshot),
        "tools": tools, "authorize": authorize, "resolve": resolve,
        "project": project, "select_tools": select_tools,
    }


def validate_runtime_input(store, case_id, context, resolve, authorize, *, project=None):
    """Check the exact transport projection again; do not add newly arrived events to it."""
    actor = context["instance_handle"]
    with store.transaction(write=False) as tx:
        owner, limits = tx.execution(case_id)
        rows = tx.instances(case_id)
        attempt = current_attempt.get()
        if attempt and (rows.get(actor, {}).get("turn") != attempt.turn
                        or attempt.reservation not in tx.budget(case_id)[1].reservations):
            raise PermissionDenied("MODEL_INPUT_INACTIVE")
        if (actor not in rows or rows[actor]["status"] != "RUNNING" or rows[owner]["status"] == "DONE"
                or context["capability"] != rows[actor]["capability"]
                or time() >= limits["deadline"]
                or not authorize(tx, case_id, actor, "invoke", rows[actor]["capability"])):
            raise PermissionDenied("MODEL_INPUT_INACTIVE")
        if project and orphan_devices(tx, case_id, rows[actor]["task_id"]):
            raise PermissionDenied("MODEL_INPUT_VIEW_CHANGED")
        validate_projection(tx, case_id, actor, owner, context, resolve, authorize, project)
