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

from anthill.contracts.scoping import (
    ScopingInspectEvidence,
    ScopingLoadSkill,
    ScopingReadCli,
    ScopingReadNetwork,
    ScopingReturnResult,
)

from anthill.diagnosis.agents.native_tools import (
    base_native_request, base_native_tool, compact_schema, function_tool,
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
    hypothesis_refs: frozenset[str] | None = None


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
            names.add("query_topology")
    if availability.skills_available:
        names.add("load_skill")
    return names


def _bound_hypotheses(properties: dict, refs: frozenset[str] | None) -> None:
    if refs is None or "hypothesis_refs" not in properties:
        return
    field = properties["hypothesis_refs"]
    if refs:
        field.setdefault("items", {})["enum"] = sorted(refs)
    else:
        field["maxItems"] = 0
    field["description"] = "Use only visible hypothesis references; leave empty when none exist."


def scoping_native_tools(availability: ScopingToolAvailability) -> list[dict[str, Any]]:
    """Return OpenAI-compatible function definitions for this host snapshot."""
    enabled = _enabled(availability)
    definitions = []
    for name, (_, model, description) in _TOOLS.items():
        if name not in enabled:
            continue
        if name in {"read_network", "load_skill", "inspect_evidence"}:
            tool = base_native_tool(name)
            if name == "read_network":
                properties = tool["function"]["parameters"]["properties"]
                devices = {device: ops for device, ops in availability.device_operations.items() if ops}
                properties["operation"]["enum"] = sorted(set().union(*devices.values()))
                properties["device"]["enum"] = sorted(devices)
                _bound_hypotheses(properties, availability.hypothesis_refs)
            definitions.append(tool)
            continue
        schema = function_tool(name, model, description, "kind")["function"]["parameters"]
        if name == "read_cli":
            devices = availability.device_operations
            if name == "read_cli" and availability.cli_devices is not None:
                devices = {device: ops for device, ops in devices.items()
                           if device in availability.cli_devices}
            schema["properties"]["device"]["enum"] = sorted(devices)
            _bound_hypotheses(schema["properties"], availability.hypothesis_refs)
        definitions.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": compact_schema(schema),
        }})
    if "query_topology" in enabled:
        definitions.append(base_native_tool("query_topology"))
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
    if name in {"query_topology", "inspect_evidence"}:
        return ScopingInspectEvidence(
            kind="INSPECT_EVIDENCE", request=base_native_request(name, dict(arguments)),
        )
    kind = _TOOLS[name][0]
    if name in {"read_network", "load_skill"}:
        arguments = base_native_request(name, dict(arguments)).model_dump()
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
