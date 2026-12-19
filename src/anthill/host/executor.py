"""Bind authorised domain operations to the Case runtime."""

from copy import deepcopy
from functools import partial
from time import time

from anthill.case.ledger import UpdateLedger, update_ledger
from anthill.case.tools import submit_result
from anthill.context.cognition import diagnosis_feedback
from anthill.context.history import history_hooks
from anthill.context.observation import deliver_stdout
from anthill.context.projection import project_context, validate_projection
from anthill.context.tools import RecallContext, recall
from anthill.context.topology import topology_snapshot
from anthill.contracts.errors import PermissionDenied
from anthill.evidence.sources import material as resolve_material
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
from anthill.host.history import GENERAL
from anthill.host.report_authority import admit_report
from anthill.host.results import propose_result
from anthill.host.tools import register_tool as _tool
from anthill.knowledge.skills import DEFAULT_SKILL_REGISTRY
from anthill.knowledge.tools import SkillLoadProposal, load_skill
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
from anthill.topology.pool import Query
from anthill.topology.proposals import (
    CorrectTopology,
    RecordTopology,
)
from anthill.topology.tools import LIMITED_SOURCES, limited_topology, query_structure, update_topology


def runtime_hooks(
    *, roles, read_gateway, epochs, allow_model_raw_output=False,
    skill_registry=None, store=None, read_seconds=None, command_catalog=None, check_output=None,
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
        if ("record_claims" in available
                and tx.instances(case_id)[actor]["capability"] == GENERAL):
            wire, bind = available["record_claims"]
            wire = deepcopy(wire)
            fn = wire["function"]
            fn["description"] = (
                "Record source-grounded findings or revise only your own claims. "
                "This cannot replace independent HVA verification. A rejected batch saves nothing."
            )
            schema = fn["parameters"]
            schema["required"] = ["claims"]
            del schema["properties"]["relations"]
            claims = schema["properties"]["claims"]
            claims.update(minItems=1, description="New findings or edits with current sources.")
            entry = schema["$defs"]["ClaimProposal"]
            schema["$defs"] = {"ClaimProposal": entry}
            for key in ("supports", "refutes"):
                del entry["properties"][key]
            entry["required"].append("sources")
            entry["properties"]["sources"]["minItems"] = 1
            available = {**available, "record_claims": (wire, bind)}
        if "record_evidence" not in available:
            available = available.copy()
            for name in {"record_topology", "correct_topology"} & available.keys():
                wire, bind = available[name]
                wire = deepcopy(wire)
                prefix = "Required for replacements. " if name == "correct_topology" else ""
                wire["function"]["parameters"]["properties"]["sources"]["description"] = (
                    prefix + LIMITED_SOURCES
                )
                available[name] = (wire, partial(limited_topology, bind))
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
        if tx.instances(case_id)[actor]["capability"] == "diagnosis.scoping":
            fields.pop("hypothesis_refs", None)
        return {**available, "read_cli": (wire, *binders)}

    project_history, recalled_message, interaction = history_hooks(
        authorize=authorize, resolve=resolve, material=material, catalog=catalog,
        allow_text=allow_model_raw_output,
    )
    project = partial(
        project_context, snapshot=snapshot, project_history=project_history,
        material=material, skills=skills, roles=roles, epochs=epochs,
    )

    archive = dict(
        store=store, epochs=epochs, allow_model_raw_output=allow_model_raw_output,
    )
    network_read = partial(
        prepare_read, associate=associate_read, read_gateway=read_gateway, read_access=read_access,
        read_seconds=read_seconds, epochs=epochs,
        deliver_stdout=partial(deliver_stdout, material=material, **archive),
    )
    cognition = partial(write_cognition, material=material, snapshot=snapshot)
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

    tools = dict([
        _tool("search_evidence", SearchEvidence, partial(search_evidence, material=material)),
        _tool("record_evidence", RecordEvidence, evidence),
        _tool("inspect_evidence", InspectEvidenceAction, evidence),
        _tool("list_commands", ListCommands, partial(commands, catalog=catalog)),
        _tool("query_topology", Query, partial(query_structure, snapshot=snapshot)),
        _tool("update_ledger", UpdateLedger, partial(
            update_ledger, snapshot=snapshot, material=material,
        )),
        _tool("record_hypotheses", RecordHypotheses, cognition),
        _tool("revise_hypothesis", ReviseHypothesis, cognition),
        _tool("retract_relation", RetractRelation, retract_relation),
        _tool("record_claims", RecordClaims, cognition),
        _tool("save_diagnosis", SaveDiagnosis, save),
        _tool("record_topology", RecordTopology, topology),
        _tool("correct_topology", CorrectTopology, topology),
        _tool("load_skill", SkillLoadProposal, partial(
            load_skill, skills=skills, read_gateway=read_gateway,
        )),
        _tool("recall_context", RecallContext, partial(
            recall, snapshot=snapshot, recalled_message=recalled_message,
            interaction=interaction,
        )),
        _tool("search_observations", SearchObservations, partial(
            prepare_archive_search, store=store, allow_text=allow_model_raw_output, epochs=epochs,
        ), external=True),
        _tool("read_observation", ReadObservation, partial(
            read_observation, **archive,
        ), external=True),
        _tool("read_cli", AttributedRead, network_read, external=True),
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
        if (actor not in rows or rows[actor]["status"] != "RUNNING" or rows[owner]["status"] == "DONE"
                or context["capability"] != rows[actor]["capability"]
                or time() >= limits["deadline"]
                or not authorize(tx, case_id, actor, "invoke", rows[actor]["capability"])):
            raise PermissionDenied("MODEL_INPUT_INACTIVE")
        validate_projection(tx, case_id, actor, owner, context, resolve, authorize, project)
