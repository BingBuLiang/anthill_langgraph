"""Native function definitions and action conversion for Scoping orchestration.

Build a fresh availability snapshot for each model turn, from the host's current
policy, device capabilities, budgets and services.  The resulting actions must
still go through the ordinary Scoping host admission and execution path.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import ObjectType
from anthill.contracts.evidence_access import QueryTopologyAction
from anthill.contracts.relations import RELATION_SPECS
from anthill.contracts.scoping import (
    ScopingEvidenceRequest,
    ScopingInspectEvidence,
    ScopingLoadSkill,
    ScopingReadCli,
    ScopingReadNetwork,
    ScopingReturnResult,
    InitialScopingHandoff,
    DirectedScopingReturn,
    ScopingTopologyUpdate,
)
from anthill.contracts.topology_update import (
    TOPOLOGY_BASIS,
    MaterialRefs,
    ScopingStructuralAssertions,
    StructuralAssertionArguments,
    TopologyObjectUpdate,
    TopologyRelationUpdate,
    TopologyRemoval,
)
from anthill.diagnosis.agents.native_tools import (
    base_native_request,
    base_native_tool,
    compact_schema,
    function_tool,
    referenced_definitions,
    restrict_look_request,
    tool_failure,
)
from anthill.network.objects import ObjectSchemaRegistry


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


type ScopingAction = (
    ScopingReadNetwork | ScopingReadCli | ScopingLoadSkill | ScopingInspectEvidence
    | ScopingReturnResult | InitialScopingHandoff | DirectedScopingReturn | ScopingTopologyUpdate | ScopingStructuralAssertions
)

class _GraphUpdate(StrictModel):
    basis_refs: MaterialRefs = Field(default=(), description="Default for objects and relations. " + TOPOLOGY_BASIS)
    objects: tuple[TopologyObjectUpdate, ...] = Field(default=(), max_length=12)
    relations: tuple[TopologyRelationUpdate, ...] = Field(default=(), max_length=12)
    removals: tuple[TopologyRemoval, ...] = Field(default=(), max_length=8)


_TOOLS: dict[str, tuple[str, type[StrictModel], str]] = {
    "read_network": ("READ_NETWORK", ScopingReadNetwork, "Read an authorized network capability."),
    "read_cli": ("READ_CLI", ScopingReadCli, "Run an authorized read-only CLI command."),
    "learn": ("LOAD_SKILL", ScopingLoadSkill, "Discover or load a relevant skill."),
    "structure_update": (
        "SUBMIT_TOPOLOGY_UPDATE",
        _GraphUpdate,
        "Supplement or correct committed topology. Reuse known structural references from the Workbench or explore.",
    ),
    "handoff": (
        "RETURN_RESULT",
        ScopingReturnResult,
        "Hand off observations and investigation leads in summary, open questions in unresolved, "
        "and investigation limits in limitations. A graph update is optional. If a paired update "
        "fails, a PARTIAL return with use_committed_only=true and no summary can still hand off.",
    ),
}


def _enabled(availability: ScopingToolAvailability) -> set[str]:
    names = {"handoff"}
    if availability.topology_update_available:
        names.add("structure_update")
    if availability.network_reads_available and availability.device_operations:
        if any(availability.device_operations.values()):
            names.add("read_network")
        if availability.cli_available:
            names.add("read_cli")
    if availability.evidence_available:
        names.add("look")
        if availability.relations_available:
            names.add("explore")
    if availability.skills_available:
        names.add("learn")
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
        f"{kind.value}: {', '.join(cast(list[str], catalog.identity_schema(kind)['required']))}"
        for kind in sorted({ObjectType.DEVICE, *(item for rule in RELATION_SPECS.values()
                                              for item in rule.source_types | rule.target_types)})
    )
    relation = definitions["TopologyRelationUpdate"]
    relation["description"] = (
        "Endpoints use topology:node IDs or same-update object aliases. Match the ordered types. "
        + "; ".join(f"{kind.value}: {spec.endpoint_signature()}" for kind, spec in RELATION_SPECS.items())
    )
    return schema


def scoping_native_tools(
    availability: ScopingToolAvailability, *, initial_assertions: bool = False, initial_handoff: bool = False, directed_report: bool = False,
) -> list[dict[str, Any]]:
    """Return OpenAI-compatible function definitions for this host snapshot."""
    enabled = _enabled(availability)
    definitions = []
    observations = []
    read_definitions = {}
    for name, (_, model, description) in _TOOLS.items():
        if directed_report and name == "handoff":
            definitions.append(function_tool(
                "report", DirectedScopingReturn,
                "Answer the assigned structural question with delivered sources and limitations.",
                "kind",
            ))
            continue
        if name not in enabled:
            continue
        if initial_assertions and name == "structure_update":
            model = StructuralAssertionArguments
            description = (
                "Submit independently supported network structure assertions. Host processes each item "
                "in order; each item's own changes are atomic. Cite material already delivered. "
                "Review the ordered results for what was actually accepted."
            )
        elif initial_handoff and name == "handoff":
            model = InitialScopingHandoff
            description = (
                "Submit structured context and dependencies with already delivered sources. "
                "Distinguish observations, inferences and candidates, and state unresolved "
                "premises, diagnostic impact, limitations and readiness. For source_refs, use "
                "delivered normalized ev: facts, delivered span: sources, or authorized versioned "
                "topology references; not obs: or receipt: locators. For PARTIAL, omit unsupported "
                "statements and record the open questions in unresolved_premises."
            )
        bound_fields = () if name == "structure_update" else ("kind",)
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
        if name in {"read_cli", "read_network"}:
            read_definitions.update(parameters.pop("$defs", {}))
            parameters.pop("description", None)
            observations.append(parameters)
            continue
        if name == "structure_update" and not initial_assertions:
            parameters = _describe_topology_schema(parameters)
        definitions.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": parameters,
        }})
    if observations:
        parameters = observations[0] if len(observations) == 1 else {"type": "object", "oneOf": observations}
        if read_definitions:
            parameters["$defs"] = read_definitions
        definitions.insert(0, {"type": "function", "function": {
            "name": "observe", "parameters": parameters,
            "description": "Acquire a read-only observation using an authorized CLI command or structured operation.",
        }})
    if "look" in enabled:
        schema = ScopingInspectEvidence.model_json_schema()
        schema_definitions = schema.pop("$defs")
        schema["properties"].pop("kind")
        schema["required"] = ["request"]
        request = schema_definitions["ScopingEvidenceRequest"]
        restrict_look_request(schema_definitions, "ScopingEvidenceRequest")
        schema["$defs"] = referenced_definitions(schema, schema_definitions)
        for variant in request["oneOf"]:
            parameters = schema["$defs"][variant["$ref"].rsplit("/", 1)[-1]]
            parameters["required"] = ["operation", *parameters.get("required", [])]
        definitions_tool = {"type": "function", "function": {
            "name": "look",
            "description": "Search archived material or restore missing text. Omit range selectors to restore a capture.",
            "parameters": compact_schema(schema),
        }}
        definitions.append(definitions_tool)
    if "explore" in enabled:
        tool = base_native_tool("explore")
        tool["function"]["description"] += (
            " Queries cover currently accessible, applicable topology knowledge under supplied"
            " filters, not the full authorized network. LIST_DEVICES lists established devices;"
            " LIST_COMMANDS finds exact static replay commands for an authorized device;"
            " FIND_ADDRESS finds known matching address attributes; GET_NODE, GET_RELATIONS and"
            " GET_NEIGHBORS retrieve authorized relationships and unresolved references. FIND_PATH separates"
            " structure and scoped RIB candidates from actual data-plane behavior. Empty results do not prove absence."
            " Address results may have multiple candidates; routing context and filters matter."
        )
        definitions.append(tool)
    return definitions


def scoping_native_action(
    name: str, arguments: Mapping[str, Any], availability: ScopingToolAvailability,
    *, initial_assertions: bool = False, initial_handoff: bool = False, directed_report: bool = False,
) -> ScopingAction:
    """Validate a function call and convert it to the existing host action.

    Rebuild availability immediately before this call to reject stale exposure.
    The returned action is a proposal, not an authorization or execution result.
    """
    if name == "observe":
        name = "read_cli" if "command" in arguments else "read_network"
    elif name in {"read_cli", "read_network"}:
        raise ValueError("Use observe for network observations")
    if directed_report and name == "report":
        if "kind" in arguments:
            raise ValueError("kind is supplied by the host")
        return DirectedScopingReturn.model_validate({**arguments, "kind": "RETURN_RESULT"})
    if directed_report and name == "handoff":
        raise ValueError("Use report for directed discovery")
    if name not in _enabled(availability):
        raise ValueError(f"Scoping tool unavailable: {name}")
    if initial_assertions and name == "structure_update":
        return ScopingStructuralAssertions.model_validate(arguments)
    if "kind" in arguments:
        raise ValueError("kind is supplied by the host")
    if initial_handoff and name == "handoff":
        return InitialScopingHandoff.model_validate({**arguments, "kind": "RETURN_RESULT"})
    if name == "explore":
        query = base_native_request(name, dict(arguments)).root
        assert isinstance(query, QueryTopologyAction)
        return ScopingInspectEvidence(
            kind="INSPECT_EVIDENCE",
            request=ScopingEvidenceRequest(query),
        )
    if name == "look":
        action = ScopingInspectEvidence.model_validate({**arguments, "kind": "INSPECT_EVIDENCE"})
        if action.request.operation == "query_topology":
            raise ValueError("Use explore for topology")
        if action.request.operation not in {"search", "restore"}:
            raise ValueError("look only searches or restores archived capture windows")
        return action
    kind, model, _ = _TOOLS[name]
    if name == "structure_update":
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
    return cast(ScopingAction, action)
