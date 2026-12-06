"""Native function definitions and action conversion for Scoping orchestration.

Build a fresh availability snapshot for each model turn, from the host's current
policy, device capabilities, budgets and services.  The resulting actions must
still go through the ordinary Scoping host admission and execution path.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from anthill.contracts.enums import ObjectType
from anthill.contracts.evidence_access import InspectMaterialAction
from anthill.contracts.relations import RELATION_SPECS
from anthill.contracts.scoping import (
    ScopingDiscoveryUpdate,
    ScopingEvidenceRequest,
    ScopingInspectEvidence,
    ScopingLoadSkill,
    ScopingReadCli,
    ScopingReadNetwork,
    ScopingReturnResult,
)
from anthill.contracts.scoping_discovery import LOCAL_DISCOVERY_IDENTITIES
from anthill.diagnosis.agents.native_tools import (
    base_native_request,
    base_native_tool,
    compact_schema,
    function_tool,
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
    historical_available: bool = True
    relations_available: bool = False
    discovery_available: bool = True


type ScopingAction = (
    ScopingReadNetwork | ScopingReadCli | ScopingLoadSkill | ScopingInspectEvidence
    | ScopingReturnResult | ScopingDiscoveryUpdate
)

_TOOLS: dict[str, tuple[str, type[ScopingAction], str]] = {
    "read_network": ("READ_NETWORK", ScopingReadNetwork, "Read an authorized network capability."),
    "read_cli": ("READ_CLI", ScopingReadCli, "Run an authorized read-only CLI command."),
    "load_skill": ("LOAD_SKILL", ScopingLoadSkill, "Discover or load a relevant skill."),
    "submit_discovery_update": (
        "SUBMIT_DISCOVERY_UPDATE",
        ScopingDiscoveryUpdate,
        "Commit sourced local structure and remaining environment needs.",
    ),
    "return_result": (
        "RETURN_RESULT",
        ScopingReturnResult,
        "Finish discovery with optional summary and limits.",
    ),
}


def _enabled(availability: ScopingToolAvailability) -> set[str]:
    names = {"return_result"}
    if availability.discovery_available:
        names.add("submit_discovery_update")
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


def _discovery_schema(value: Any, *, named: bool = False) -> Any:
    """Keep the wire constraints and omit repeated descriptions and defaults."""
    if isinstance(value, dict):
        return {
            key: _discovery_schema(item, named=key in {"properties", "$defs"})
            for key, item in value.items() if named or key not in {"description", "default"}
        }
    if isinstance(value, list):
        return [_discovery_schema(item) for item in value]
    return value


def _describe_discovery_schema(parameters: dict) -> dict:
    schema = _discovery_schema(parameters)
    definitions = schema["$defs"]
    basis = definitions["BasisRefs"]
    basis["description"] = (
        "Use delivered obs: observations, normalized ev: evidence, or delivered span: IDs."
    )
    basis["items"].update(
        pattern=r"^(obs:|ev:|span:).+", **{"not": {"pattern": r"^ev:.*:raw-cli$"}},
    )
    catalog = ObjectSchemaRegistry()
    endpoint_types = {
        kind for spec in RELATION_SPECS.values() for kind in spec.source_types | spec.target_types
    }
    identity_keys = [
        f"{kind.value}: {', '.join(catalog.identity_schema(kind)['required'])}"
        for kind in sorted(endpoint_types | {ObjectType.DEVICE, *LOCAL_DISCOVERY_IDENTITIES})
    ]
    definitions["DiscoveryObject"]["properties"]["identity"]["description"] = (
        "; ".join(identity_keys) + ". One source device can fill device for "
        + ", ".join(kind.value for kind in LOCAL_DISCOVERY_IDENTITIES) + "."
    )
    for kind in ("DiscoveryNeedAnswer", "DiscoveryLead"):
        definitions[kind]["properties"]["discovery_refs"]["description"] = (
            "Use a current discovery: ID or a same-update record alias."
        )
    definitions["DiscoveryObject"]["properties"]["ref"]["description"] = (
        "Object alias for this update only. Committed object IDs start with obj:."
    )
    attribute = definitions["DiscoveryAttribute"]["properties"]
    attribute["derivation"]["description"] = (
        "EXTRACTED by default. Use INFERRED when interpreting or combining observations."
    )
    attribute["basis_refs"]["description"] = (
        "Omit to inherit this object's sources. Supply refs for a different basis."
    )
    attribute["value"]["description"] = (
        "Arrays list observed values. Coverage requires separate evidence."
    )
    relation = definitions["DiscoveryRelation"]
    relation["description"] = (
        "Endpoints are current obj: IDs or object aliases declared in this update."
    )
    relation["properties"]["relation_type"]["description"] = (
        "Endpoint types (source -> target, <-> unordered). "
        + "; ".join(f"{kind.value}: {spec.endpoint_signature()}" for kind, spec in RELATION_SPECS.items())
    )
    definitions["DiscoveryCandidate"]["properties"]["statement"]["description"] = (
        "Tentative structure with what remains uncertain."
    )
    definitions["DiscoveryLead"]["description"] = (
        "Use statement with object_refs and basis_refs, or statement with discovery_refs "
        "whose applicable records supply both. Use current obj: IDs or same-update object aliases "
        "in object_refs."
    )
    definitions["DiscoveryLead"]["properties"]["statement"]["description"] = (
        "A sourced next check or conditional local impact."
    )
    need = definitions["DiscoveryNeedProposal"]["properties"]
    need["question"]["description"] = (
        "An open question. Submit kind and question independently. Add target scope as needed."
    )
    need["purpose"]["description"] = "Optional. Include only when it adds a distinct investigation reason."
    need["related_symptom_indices"]["description"] = "Omit for one reported symptom. Select indices for multiple symptoms."
    return schema


def scoping_native_tools(availability: ScopingToolAvailability) -> list[dict[str, Any]]:
    """Return OpenAI-compatible function definitions for this host snapshot."""
    enabled = _enabled(availability)
    definitions = []
    for name, (_, model, description) in _TOOLS.items():
        if name not in enabled:
            continue
        schema = function_tool(name, model, description, "kind")["function"]["parameters"]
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
        if name == "submit_discovery_update":
            parameters = _describe_discovery_schema(parameters)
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
        definitions.append(
            base_native_tool(
                "query_topology", historical_available=availability.historical_available
            )
        )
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
    if "kind" in arguments:
        raise ValueError("kind is supplied by the host")
    if name == "query_topology":
        if not availability.historical_available and "include_historical" in arguments:
            raise ValueError("include_historical is unavailable during initial scoping")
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
    kind = _TOOLS[name][0]
    action = _TOOLS[name][1].model_validate({**arguments, "kind": kind})
    if isinstance(action, ScopingLoadSkill):
        base_native_request(name, dict(arguments))
    if isinstance(action, (ScopingReadNetwork, ScopingReadCli)):
        device = action.device
        if device not in availability.device_operations or (
            name == "read_cli" and availability.cli_devices is not None
            and device not in availability.cli_devices
        ):
            raise ValueError("Device is not currently authorized")
        if (
            isinstance(action, ScopingReadNetwork)
            and action.operation not in availability.device_operations[device]
        ):
            raise ValueError("Operation is not currently authorized or supported on device")
    return action
