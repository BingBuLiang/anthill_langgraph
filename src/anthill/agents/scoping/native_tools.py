"""Native function definitions and action conversion for Scoping orchestration.

Build a fresh availability snapshot for each model turn, from the host's current
policy, device capabilities, budgets and services.  The resulting actions must
still go through the ordinary Scoping host admission and execution path.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, cast

from pydantic import JsonValue, ValidationError

from anthill.contracts.base import StrictModel
from anthill.topology.requests import QueryTopologyAction
from anthill.agents.scoping.actions import (
    DirectedScopingReturn,
    InitialScopingHandoff,
    ScopingEvidenceRequest,
    ScopingInspectEvidence,
    ScopingLoadSkill,
    ScopingReadCli,
    ScopingReadNetwork,
    ScopingRemoval,
)
from anthill.host.scoping_records import ScopingReturnTrigger
from anthill.topology.updates import (
    DirectedRemovals,
    MAX_STRUCTURAL_ITEM_BYTES,
    StructuralAssertionOutcome,
    ScopingStructuralAssertions,
    StructuralAssertionArguments,
)
from anthill.host.native_tools import (
    argument_failure,
    base_native_request,
    base_native_tool,
    function_tool,
    referenced_definitions,
    restrict_look_request,
    tool_failure,
)
from anthill.workbench.projection import compact_schema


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

    @classmethod
    def from_authorized_operations(
        cls, operations: Mapping[str, Collection[str]], *,
        topology_update_available: bool, evidence_available: bool, relations_available: bool,
    ) -> ScopingToolAvailability:
        cli_devices = frozenset(name for name, ops in operations.items() if "READ_CLI" in ops)
        return cls(
            device_operations={
                name: frozenset(op for op in ops if op != "READ_CLI")
                for name, ops in operations.items() if ops
            },
            topology_update_available=topology_update_available,
            cli_available=bool(cli_devices), cli_devices=cli_devices,
            evidence_available=evidence_available, skills_available=True,
            relations_available=evidence_available and relations_available,
        )


type ScopingAction = (
    ScopingReadNetwork | ScopingReadCli | ScopingLoadSkill | ScopingInspectEvidence
    | InitialScopingHandoff | DirectedScopingReturn | ScopingRemoval | ScopingStructuralAssertions
)

_TOOLS: dict[str, tuple[str, type[StrictModel], str]] = {
    "read_network": ("READ_NETWORK", ScopingReadNetwork, "Read an authorized network capability."),
    "read_cli": ("READ_CLI", ScopingReadCli, "Run an authorized read-only CLI command."),
    "learn": ("LOAD_SKILL", ScopingLoadSkill, "Discover or load a relevant skill."),
    "structure_update": (
        "SUBMIT_STRUCTURAL_ASSERTIONS",
        StructuralAssertionArguments,
        "Share only missing structure from delivered sources. Name a device, a visible node, "
        "or a network object (device interface name, device interface-name VRRP group number, "
        "or device type name). For unmapped observations use the sourced handoff or report.",
    ),
    "handoff": (
        "HANDOFF", InitialScopingHandoff, "Submit sourced context and readiness.",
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


def scoping_native_tools(
    availability: ScopingToolAvailability, *, directed_report: bool = False,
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
        if name == "handoff":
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
            parameters["properties"]["purpose"]["description"] = (
                "State what you intend to learn or clarify through this action and why it matters "
                "to the current investigation. Do not merely describe the operation being performed."
            )
            read_definitions.update(parameters.pop("$defs", {}))
            parameters.pop("description", None)
            observations.append(parameters)
            continue
        if name == "structure_update" and directed_report:
            removal = compact_schema(DirectedRemovals.model_json_schema())
            definitions_by_name = {**parameters.pop("$defs", {}), **removal.pop("$defs", {})}
            parameters = {"type": "object", "oneOf": [parameters, removal], "$defs": definitions_by_name}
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
    *, directed_report: bool = False,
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
        return DirectedScopingReturn.model_validate({**arguments, "kind": "REPORT"})
    if directed_report and name == "handoff":
        raise ValueError("Use report for directed discovery")
    if name not in _enabled(availability):
        raise ValueError(f"Scoping tool unavailable: {name}")
    if name == "structure_update":
        if directed_report and "removals" in arguments:
            return ScopingRemoval(kind="REMOVE_TOPOLOGY", **DirectedRemovals.model_validate(arguments).model_dump())
        return ScopingStructuralAssertions.model_validate(arguments)
    if "kind" in arguments:
        raise ValueError("kind is supplied by the host")
    if name == "handoff":
        return InitialScopingHandoff.model_validate({**arguments, "kind": "HANDOFF"})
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


_ASSERTION_SCHEMA = StructuralAssertionArguments.model_json_schema()
_ASSERTION_ITEM_SCHEMA = {
    **_ASSERTION_SCHEMA["properties"]["assertions"]["items"], "$defs": _ASSERTION_SCHEMA["$defs"],
}


def assertion_rejection(index: int, code: str) -> StructuralAssertionOutcome:
    # Raw exception details can contain private input, a hidden identity or a
    # filesystem path. Map only a small host-owned vocabulary to the native result.
    if "ENDPOINT" in code or code.startswith("INVALID_RELATION"):
        outcome, detail = "INVALID_RELATION", "The supplied material does not establish this relation and its endpoints."
    elif any(part in code for part in ("AUTHORIZ", "PERMISSION", "SCOPE_MISMATCH", "SOURCE_UNAVAILABLE")):
        outcome, detail = "SOURCE_NOT_AUTHORIZED", "Use current, delivered material permitted for this subject."
    elif any(part in code for part in ("AMBIGU", "IDENTITY", "UNKNOWN_DEVICE", "REF_UNAVAILABLE", "SUBJECT")):
        outcome, detail = "AMBIGUOUS_SUBJECT", "The subject or its scope cannot be uniquely located from the supplied material."
    elif any(part in code for part in ("UNSUPPORTED", "RESERVED")):
        outcome, detail = "UNSUPPORTED_REPRESENTATION", "This representation cannot be used for the supplied assertion."
    else:
        outcome, detail = "INSUFFICIENT_BASIS", "The cited range does not establish the submitted assertion."
    return StructuralAssertionOutcome(index=index, outcome=outcome, code=outcome, detail=detail)


def invalid_assertion(index: int, error: ValueError) -> StructuralAssertionOutcome:
    """Use the existing redacted validation vocabulary, never Pydantic input/exception text."""
    path = f"assertions[{index}]"
    detail = f"Use valid UTF-8 JSON and keep each assertion within {MAX_STRUCTURAL_ITEM_BYTES} bytes."
    if isinstance(error, ValidationError):
        locations = error.errors(include_input=False, include_url=False, include_context=False)
        if any(
            len(issue["loc"]) == 3 and issue["loc"][-1:] == ("[key]",)
            and "attributes" in issue["loc"][:2]
            for issue in locations
        ):
            path += ".attributes.<key>"
            detail = (
                "Attribute key: use 1–64 characters, starting with an ASCII letter, followed by "
                "letters, digits, spaces or underscores. Put addresses "
                "or prefixes in an attribute value, not in a key."
            )
        elif any(issue["loc"] for issue in locations):
            issues = argument_failure(error, _ASSERTION_ITEM_SCHEMA).detail
            if issues:
                field = str(issues[0]["field_path"])
                if field != "$":
                    path += f".{field}"
                detail = issues[0]["message"]
        elif any(issue["type"] == "value_error" for issue in locations):
            detail = "Pair each relation with its target. List each attribute and source once."
    return StructuralAssertionOutcome(
        index=index, outcome="INVALID_ARGUMENTS", code="INVALID_TOOL_ARGUMENTS",
        field_path=path[:128], detail=detail.encode()[:512].decode(errors="ignore"),
    )


_FINAL_INTERACTION = (
    "Investigation has ended. Call handoff once using committed, currently visible knowledge. "
    "Report gaps and limitations."
)

_RETURN_REASONS = {
    "MODEL_BUDGET": "The last available Scoping model call is reserved for handoff.",
}


def return_only_input(trigger: ScopingReturnTrigger, *, directed: bool = False) -> dict:
    return {
        "phase": "RETURN_ONLY",
        "termination": {"trigger": trigger, "reason": _RETURN_REASONS[trigger]},
        "allowed_actions": ["report" if directed else "handoff"],
        "remaining_resources_basis": "BEFORE_THIS_REQUEST_CHARGE",
        "final_instruction": (
            _FINAL_INTERACTION.replace("handoff", "report") if directed else _FINAL_INTERACTION
            + " If you cannot cite a supported source, leave that statement out. "
            "A PARTIAL handoff may report unresolved premises and limitations without sources."
        ),
    }


def removal_rejected(feedback: dict) -> None:
    feedback.update(status="REJECTED", knowledge_committed=False,
                    next_actions="Use current delivered material for a visible item, or report the remaining gap.")


def assertion_outcome(receipt: dict[str, JsonValue]) -> dict[str, JsonValue]:
    if isinstance(items := receipt.get("topology_refs"), list):
        # The wire returns a bounded subject/endpoint set, not the delta.
        refs = [ref for ref in items if isinstance(ref, str) and ref.startswith("topology:")]
    else:
        refs = []
    status = receipt["status"]
    if status == "PARTIAL":
        return {"outcome": status, "refs": refs[:3], "parts": receipt["parts"]}
    if status not in ("COMMITTED", "NO_CHANGE"):
        return {"outcome": status, **{
            name: receipt[name] for name in ("code", "field_path", "detail") if name in receipt
        }}
    outcome = "WRITTEN" if status == "COMMITTED" else "ALREADY_EXISTS"
    result: dict[str, JsonValue] = {"outcome": outcome}
    if refs:
        result["refs"] = refs[:3]
    if outcome == "WRITTEN":
        result["changes"] = receipt["changes"]
    if assurance := receipt.get("assurance"):
        result["assurance"] = assurance
    if indices := receipt.get("basis_indices"):
        result["basis_indices"] = indices
    return result
