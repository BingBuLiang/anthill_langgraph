"""Native function definitions and action conversion for Scoping orchestration.

Build a fresh availability snapshot for each model turn, from the host's current
policy, device capabilities, budgets and services.  The resulting actions must
still go through the ordinary Scoping host admission and execution path.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from anthill.contracts.evidence_access import (
    GetRelationAction, ListRelationsAction, ReconstructPathAction,
)
from anthill.contracts.scoping import (
    ScopingInspectEvidence,
    ScopingLoadSkill,
    ScopingReadCli,
    ScopingReadNetwork,
    ScopingReturnResult,
)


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
    path_available: bool = False


_STRUCTURAL_TOOLS = {
    "list_relations": (ListRelationsAction, "List available structural relations, optionally filtered by device or type."),
    "get_relation": (GetRelationAction, "Inspect a structural relation and its sources."),
    "reconstruct_path": (ReconstructPathAction, "Reconstruct a bounded structural path; this does not prove operational reachability."),
}


_TOOLS: dict[str, tuple[str, type[BaseModel], str]] = {
    "read_network": ("READ_NETWORK", ScopingReadNetwork, "Read an authorized network capability."),
    "read_cli": ("READ_CLI", ScopingReadCli, "Run an authorized read-only CLI command."),
    "load_skill": ("LOAD_SKILL", ScopingLoadSkill, "Discover or load a relevant skill."),
    "inspect_evidence": (
        "INSPECT_EVIDENCE", ScopingInspectEvidence, "Inspect evidence using the host service."
    ),
    "return_result": ("RETURN_RESULT", ScopingReturnResult, "Return the investigation result; summary should be 500–800 characters and no more than 1200."),
}


def _enabled(availability: ScopingToolAvailability) -> set[str]:
    names = {"return_result"}
    if availability.network_reads_available and availability.device_operations:
        if any(availability.device_operations.values()):
            names.add("read_network")
        if availability.cli_available:
            names.add("read_cli")
    if availability.evidence_available:
        names.add("inspect_evidence")
        if availability.relations_available:
            names.update({"list_relations", "get_relation"})
        if availability.path_available:
            names.add("reconstruct_path")
    if availability.skills_available:
        names.add("load_skill")
    return names


def _compact_schema(value: Any, *, named_members: bool = False) -> Any:
    """Remove presentation-only metadata while preserving all schema constraints."""
    if isinstance(value, list):
        return [_compact_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: (
            item if not named_members and key in {"default", "const", "enum", "examples"}
            else _compact_schema(item, named_members=not named_members and key in {
                "properties", "patternProperties", "$defs", "definitions", "dependentSchemas",
            })
        )
        for key, item in value.items()
        if named_members or key not in {"title", "examples"}
    }


def scoping_native_tools(availability: ScopingToolAvailability) -> list[dict[str, Any]]:
    """Return OpenAI-compatible function definitions for this host snapshot."""
    enabled = _enabled(availability)
    definitions = []
    for name, (_, model, description) in _TOOLS.items():
        if name not in enabled:
            continue
        schema = model.model_json_schema()
        schema["properties"].pop("kind", None)
        schema["required"] = [key for key in schema.get("required", []) if key != "kind"]
        if name in {"read_network", "read_cli"}:
            devices = availability.device_operations
            if name == "read_network":
                devices = {device: ops for device, ops in devices.items() if ops}
                schema["properties"]["operation"]["enum"] = sorted(set().union(*devices.values()))
            if name == "read_cli" and availability.cli_devices is not None:
                devices = {device: ops for device, ops in devices.items()
                           if device in availability.cli_devices}
            schema["properties"]["device"]["enum"] = sorted(devices)
        definitions.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": _compact_schema(schema),
        }})
    for name, (model, description) in _STRUCTURAL_TOOLS.items():
        if name not in enabled:
            continue
        schema = model.model_json_schema()
        schema["properties"].pop("operation", None)
        schema["required"] = [key for key in schema.get("required", []) if key != "operation"]
        definitions.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": _compact_schema(schema),
        }})
    return definitions


def scoping_native_action(
    name: str, arguments: Mapping[str, Any], availability: ScopingToolAvailability,
) -> ScopingReadNetwork | ScopingReadCli | ScopingLoadSkill | ScopingInspectEvidence | ScopingReturnResult:
    """Validate a function call and convert it to the existing host action.

    Rebuild availability immediately before this call to reject stale exposure.
    The returned action is a proposal, not an authorization or execution result.
    """
    if name not in _enabled(availability):
        raise ValueError(f"Scoping tool unavailable: {name}")
    if "kind" in arguments:
        raise ValueError("kind is supplied by the host")
    if name in _STRUCTURAL_TOOLS:
        if "operation" in arguments:
            raise ValueError("operation is supplied by the host")
        request = _STRUCTURAL_TOOLS[name][0].model_validate({**arguments, "operation": name})
        return ScopingInspectEvidence.model_validate({
            "kind": "INSPECT_EVIDENCE", "request": request.model_dump(),
        })
    kind = _TOOLS[name][0]
    action = _TOOLS[name][1].model_validate({**arguments, "kind": kind})
    if name in {"read_network", "read_cli"}:
        device = action.device
        if device not in availability.device_operations or (
            name == "read_cli" and availability.cli_devices is not None
            and device not in availability.cli_devices
        ):
            raise ValueError("Device is not currently authorized")
        if (
            name == "read_network"
            and action.operation not in availability.device_operations[device]
        ):
            raise ValueError("Operation is not currently authorized or supported on device")
    return action
