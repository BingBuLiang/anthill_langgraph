"""Native function definitions and action conversion for Scoping orchestration.

Build a fresh availability snapshot for each model turn, from the host's current
policy, device capabilities, budgets and services.  The resulting actions must
still go through the ordinary Scoping host admission and execution path.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import ObjectType
from anthill.contracts.goals import ProposalText
from anthill.contracts.scopes import ContextNeedKind, NeedAnswerTarget
from anthill.contracts.evidence_access import InspectMaterialAction
from anthill.contracts.relations import RELATION_SPECS
from anthill.contracts.scoping import (
    ScopingTopologyUpdate,
    ScopingEvidenceRequest,
    ScopingInspectEvidence,
    ScopingLoadSkill,
    ScopingReadCli,
    ScopingReadNetwork,
    ScopingReturnResult,
)
from anthill.contracts.topology_update import (
    CaseLeadProposal,
    MaterialRefs,
    TopologyNeedAnswer,
    TopologyNeedProposal,
    TopologyObjectUpdate,
    TopologyRelationUpdate,
    TopologyRemoval,
)
from anthill.diagnosis.agents.native_tools import (
    base_native_request,
    base_native_tool,
    compact_schema,
    function_tool,
    tool_failure,
    referenced_definitions,
)
from anthill.verification.objects import ObjectSchemaRegistry


@dataclass(frozen=True)
class ScopingToolAvailability:
    """Host-authorized devices and their currently supported read operations.

    ``device_operations`` must already be intersected with policy and the
    delegation boundary. Empty operation sets are allowed for CLI-only devices.
    The booleans include service availability, authorization and remaining budget.
    """

    device_operations: Mapping[str, frozenset[str]]
    network_reads_available: bool = True
    cli_available: bool = False
    evidence_available: bool = False
    skills_available: bool = False
    cli_devices: frozenset[str] | None = None
    relations_available: bool = False
    topology_update_available: bool = True
    delegated: bool = False


type ScopingAction = (
    ScopingReadNetwork | ScopingReadCli | ScopingLoadSkill | ScopingInspectEvidence
    | ScopingReturnResult | ScopingTopologyUpdate
)

class _GraphUpdate(StrictModel):
    basis_refs: MaterialRefs = ()
    objects: tuple[TopologyObjectUpdate, ...] = Field(default=(), max_length=12)
    relations: tuple[TopologyRelationUpdate, ...] = Field(default=(), max_length=12)
    removals: tuple[TopologyRemoval, ...] = Field(default=(), max_length=8)
    close_leads: MaterialRefs = ()
    context_need_updates: tuple[TopologyNeedAnswer, ...] = Field(default=(), max_length=8)


class _RecordLead(StrictModel):
    statement: ProposalText = Field(max_length=600)
    basis_refs: MaterialRefs = Field(min_length=1)
    object_refs: MaterialRefs = ()


class _RecordUnknown(StrictModel):
    kind: ContextNeedKind
    question: ProposalText
    object_refs: MaterialRefs = ()
    related_symptom_indices: tuple[int, ...] = ()
    answer_target: NeedAnswerTarget | None = None


SCOPING_WRITE_TOOLS = frozenset({"submit_topology_update", "record_lead", "record_unknown"})

_TOOLS: dict[str, tuple[str, type[StrictModel], str]] = {
    "read_network": ("READ_NETWORK", ScopingReadNetwork, "Read an authorized network capability."),
    "read_cli": ("READ_CLI", ScopingReadCli, "Run an authorized read-only CLI command."),
    "load_skill": ("LOAD_SKILL", ScopingLoadSkill, "Discover or load a relevant skill."),
    "submit_topology_update": (
        "SUBMIT_TOPOLOGY_UPDATE",
        _GraphUpdate,
        "Update graph objects or relations atomically, close existing Leads, or answer existing Needs. "
        "Use topology IDs in Need answers, and delivered fact IDs or source_ref values as evidence bases.",
    ),
    "record_lead": (
        "SUBMIT_TOPOLOGY_UPDATE", _RecordLead,
        "Record one sourced investigation lead. Cite delivered fact IDs or source_ref values, not graph provenance.",
    ),
    "record_unknown": (
        "SUBMIT_TOPOLOGY_UPDATE", _RecordUnknown,
        "Record one open environmental question. Optionally anchor it to existing topology nodes.",
    ),
    "return_result": (
        "RETURN_RESULT",
        ScopingReturnResult,
        "Hand off observations and investigation leads in summary, open questions in unresolved, "
        "and investigation limits in limitations. A graph update is optional. If a paired update "
        "fails, a PARTIAL return with use_committed_only=true and no summary can still hand off.",
    ),
}


def _enabled(availability: ScopingToolAvailability) -> set[str]:
    names = {"return_result"}
    if availability.topology_update_available:
        names.add("submit_topology_update")
        if availability.delegated:
            names.update(SCOPING_WRITE_TOOLS)
    if availability.network_reads_available and availability.device_operations:
        if any(availability.device_operations.values()):
            names.add("read_network")
        if availability.cli_available:
            names.add("read_cli")
    if availability.evidence_available:
        names.add("inspect_evidence")
        if availability.relations_available:
            names.add("query_topology")
    if availability.skills_available:
        names.add("load_skill")
    return names


def _describe_topology_schema(schema: dict[str, Any]) -> dict[str, Any]:
    definitions = schema["$defs"]
    for name in ("NetworkRelationType", "ObjectType"):
        definitions[name].pop("description", None)
    catalog = ObjectSchemaRegistry()
    definitions["TopologyObjectUpdate"]["description"] = (
        "Identify a new object by type and identity, or update an existing object using node_ref."
    )
    properties = definitions["TopologyObjectUpdate"]["properties"]
    properties["identity"]["description"] = "; ".join(
        f"{kind.value}: {', '.join(catalog.identity_schema(kind)['required'])}"
        for kind in sorted({ObjectType.DEVICE, *(item for rule in RELATION_SPECS.values()
                                              for item in rule.source_types | rule.target_types)})
    )
    relation = definitions["TopologyRelationUpdate"]
    relation["description"] = (
        "Use an existing topology:node ID or the alias of an object in this batch. "
        + "; ".join(f"{kind.value}: {spec.endpoint_signature()}" for kind, spec in RELATION_SPECS.items())
    )
    return schema


def scoping_native_tools(availability: ScopingToolAvailability) -> list[dict[str, Any]]:
    """Return OpenAI-compatible function definitions for this host snapshot."""
    enabled = _enabled(availability)
    definitions = []
    for name, (_, model, description) in _TOOLS.items():
        if name not in enabled:
            continue
        bound_fields = () if name in SCOPING_WRITE_TOOLS else ("kind",)
        schema = function_tool(name, model, description, *bound_fields)["function"]["parameters"]
        if name == "read_cli":
            devices = availability.device_operations
            if availability.cli_devices is not None:
                devices = {device: ops for device, ops in devices.items()
                           if device in availability.cli_devices}
            schema["properties"]["device"]["enum"] = sorted(devices)
        if name == "read_network":
            devices = {name: ops for name, ops in availability.device_operations.items() if ops}
            schema["properties"]["operation"]["enum"] = sorted(set().union(*devices.values()))
            schema["properties"]["device"]["enum"] = sorted(devices)
        parameters = compact_schema(schema)
        if name == "submit_topology_update":
            parameters = _describe_topology_schema(parameters)
        definitions.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": parameters,
        }})
    if "inspect_evidence" in enabled:
        schema = ScopingInspectEvidence.model_json_schema()
        schema_definitions = schema.pop("$defs")
        schema["properties"].pop("kind")
        schema["required"] = ["request"]
        request = schema_definitions["ScopingEvidenceRequest"]
        variant = request["discriminator"]["mapping"].pop("query_topology")
        request["oneOf"] = [row for row in request["oneOf"] if row.get("$ref") != variant]
        schema["$defs"] = referenced_definitions(schema, schema_definitions)
        for variant in request["oneOf"]:
            parameters = schema["$defs"][variant["$ref"].rsplit("/", 1)[-1]]
            parameters["required"] = ["operation", *parameters.get("required", [])]
        schema["$defs"]["InspectMaterialAction"]["properties"]["ref"]["description"] = (
            "Evidence, Observation or Span reference."
        )
        definitions_tool = {"type": "function", "function": {
            "name": "inspect_evidence",
            "description": "Inspect authorized archived network materials.",
            "parameters": compact_schema(schema),
        }}
        definitions.append(definitions_tool)
    if "query_topology" in enabled:
        definitions.append(base_native_tool("query_topology"))
    return definitions


def scoping_native_action(
    name: str, arguments: Mapping[str, Any], availability: ScopingToolAvailability,
) -> ScopingAction:
    """Validate a function call and convert it to the existing host action.

    Rebuild availability immediately before this call to reject stale exposure.
    The returned action is a proposal, not an authorization or execution result.
    """
    if name not in _enabled(availability):
        raise ValueError(f"Scoping tool unavailable: {name}")
    if name != "record_unknown" and "kind" in arguments:
        raise ValueError("kind is supplied by the host")
    if name == "query_topology":
        return ScopingInspectEvidence(
            kind="INSPECT_EVIDENCE",
            request=ScopingEvidenceRequest(base_native_request(name, dict(arguments)).root),
        )
    if name == "inspect_evidence":
        action = ScopingInspectEvidence.model_validate({**arguments, "kind": "INSPECT_EVIDENCE"})
        if action.request.operation == "query_topology":
            raise ValueError("Call query_topology directly")
        if isinstance(action.request.root, InspectMaterialAction) and action.request.root.ref.startswith("assess:"):
            raise ValueError("Inspect authorized network evidence")
        return action
    kind, model, _ = _TOOLS[name]
    if name == "record_lead":
        lead = _RecordLead.model_validate(arguments)
        return ScopingTopologyUpdate(kind="SUBMIT_TOPOLOGY_UPDATE", leads=(
            CaseLeadProposal(**lead.model_dump(exclude_unset=True)),
        ))
    if name == "record_unknown":
        need = _RecordUnknown.model_validate(arguments)
        return ScopingTopologyUpdate(kind="SUBMIT_TOPOLOGY_UPDATE", context_need_updates=(
            TopologyNeedProposal(**need.model_dump(exclude_unset=True)),
        ))
    if name == "submit_topology_update":
        update = _GraphUpdate.model_validate(arguments)
        return ScopingTopologyUpdate(kind="SUBMIT_TOPOLOGY_UPDATE", **update.model_dump(exclude_unset=True))
    action = model.model_validate({**arguments, "kind": kind})
    if isinstance(action, ScopingLoadSkill):
        base_native_request(name, dict(arguments))
    if isinstance(action, (ScopingReadNetwork, ScopingReadCli)):
        device = action.device
        if device not in availability.device_operations or (
            name == "read_cli" and availability.cli_devices is not None
            and device not in availability.cli_devices
        ):
            raise tool_failure(
                "DISCOVER_DEVICE_NOT_AUTHORIZED", "device",
                "Choose a currently authorized device.", stage="HOST_ADMISSION",
            )
        if (
            isinstance(action, ScopingReadNetwork)
            and action.operation not in availability.device_operations[device]
        ):
            raise tool_failure(
                "DISCOVER_OPERATION_NOT_AUTHORIZED", "operation",
                "Choose an authorized operation supported on this device.", stage="HOST_ADMISSION",
            )
    return action
