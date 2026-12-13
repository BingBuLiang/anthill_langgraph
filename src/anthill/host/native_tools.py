"""Shared validation and replay for provider-native function calls."""

from collections.abc import Callable
from hashlib import sha256
from json import JSONDecodeError, loads
from math import isfinite
from re import fullmatch
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError
from pydantic_core import to_json

from anthill.contracts.base import StrictModel
from anthill.contracts.cognition import (
    DEVICE_TARGETS, NEUTRAL_BASIS, ClaimUpdate, EvidenceAssessment, ProposeHypotheses,
    ProposeHypothesis, Ref, RelationKind, RelationUpdate, SubmitClaims, Text,
)
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal, SkillLoadProposal
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence_access import EvidenceAction, QueryTopologyAction
from anthill.contracts.verification import InspectEvidenceAction
from anthill.contracts.network import READ_CLI
from anthill.evidence.material_names import CaseReferences, map_material_refs, short_name
from anthill.host.exceptions import ModelCallFailed
from anthill.workbench.projection import material_ranges
from anthill.host.validation import schema_issue, validation_detail

if TYPE_CHECKING:
    from anthill.network.capabilities import CapabilityRegistry


def tool_failure(code: str, path: str, message: str, *, stage: str = "TOOL_PROTOCOL") -> ModelCallFailed:
    issue = {**schema_issue(code, path, message), "stage": stage}
    return ModelCallFailed(
        f"INVALID_MODEL_OUTPUT: {message}", code=code, stage=stage,
        retryable=True, detail=(issue,),
    )


def project_material_arguments(
    names: CaseReferences, messages: list[dict],
) -> tuple[list[dict], Callable[[dict], dict]]:
    """Bind native arguments to this wire; suggest only material in the authorized projection."""
    projected, candidates = names.shorten(messages, preview=False)
    # Prefer the latest workbench. Never look up a description outside it.

    descriptions = {}
    if projected and projected[-1].get("role") == "user":
        try:
            current = loads(projected[-1]["content"])
        except (TypeError, ValueError):
            current = None
        if isinstance(current, dict):
            for row in material_ranges(current):
                label = " · ".join(str(v) for v in (row.get("device"), row.get("command") or row.get("operation")) if v)
                for field in ("evidence_ref", "source_ref", "ref"):
                    if (ref := row.get(field)) in names.index:
                        candidates[ref] = field
                        if label:
                            descriptions[ref] = label[:120]

    def resolve(arguments: dict) -> dict:
        def expand(key, value):
            name = short_name(value)
            if not name:
                return value
            if name in names.index:
                return names.index[name]

            # Suggestions come only from this authorized request, never a Case search.
            preferred = "ref" if key in {"observation_ids", "reference_cues", "source"} else "evidence_ref"
            options = sorted(candidates, key=lambda ref: (
                ref not in descriptions, candidates[ref] != preferred, candidates[ref] != key,
            ))[:4]
            hint = " Check visible references: " + ", ".join(options) + "." if options else ""
            failure = tool_failure(
                "REFERENCE_NOT_FOUND", key, f"Unknown material reference {name[:24]}." + hint,
                stage="TOOL_ARGUMENT_VALIDATION",
            )
            failure.detail[0].update(submitted=name[:24], candidates=[
                {"ref": option, "field": candidates[option],
                 **({"description": descriptions[option]} if option in descriptions else {})}
                for option in options
            ])
            raise failure

        return map_material_refs(arguments, expand)

    return projected, resolve


def tool_calls(message: dict) -> list[dict]:
    """Validate replay-critical fields before executing any member of a batch."""
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise tool_failure("INVALID_TOOL_ENVELOPE", "role", "Return an assistant function-call message.")
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or not calls:
        raise tool_failure("TOOL_CALL_REQUIRED", "tool_calls", "Choose an exposed tool.")
    seen = set()
    for index, call in enumerate(calls):
        path = f"tool_calls[{index}]"
        if not isinstance(call, dict) or call.get("type") != "function":
            raise tool_failure("INVALID_TOOL_CALL", path, "Submit a function tool call.")
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id.strip() or call_id in seen:
            raise tool_failure("INVALID_TOOL_CALL_ID", path + ".id", "Calls require unique provider IDs.")
        seen.add(call_id)
        function = call.get("function")
        if not isinstance(function, dict) or not isinstance(name := function.get("name"), str) or not fullmatch(
            r"[A-Za-z0-9_-]{1,64}", name,
        ):
            raise tool_failure("INVALID_TOOL_NAME", path + ".function.name", "Choose an exposed function name.")
        if not isinstance(function.get("arguments"), str):
            raise tool_failure("INVALID_TOOL_CALL", path + ".function.arguments", "Supply arguments as JSON.")
    return calls


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise tool_failure("duplicate_json_key", "$", "Use each argument key only once.",
                           stage="TOOL_ARGUMENT_VALIDATION")
    return result


def _finite_number(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("non-finite number")
    return number


def _remove_json_trailing_commas(raw: str) -> str:
    """Remove commas before closing delimiters outside strings, without completing JSON."""
    result: list[str] = []
    in_string = False
    escaped = False
    for index, char in enumerate(raw):
        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            result.append(char)
        elif (char == "," and next((c for c in reversed(result) if not c.isspace()), "")
              not in {"", "{", "[", ",", ":"}
              and raw[index + 1:].lstrip().startswith(("}", "]"))):
            continue
        else:
            result.append(char)
    return "".join(result)


_MAX_ARGUMENT_BYTES = 65_536


def _parse_arguments(raw: str) -> object:
    return loads(raw, object_pairs_hook=_unique_object,
                 parse_constant=_finite_number, parse_float=_finite_number)


def require_exposed(names: tuple[str, ...], exposed: set[str]) -> None:
    if any(name not in exposed for name in names):
        raise tool_failure(
            "TOOL_NOT_EXPOSED", "function.name",
            "The requested function is unavailable. Choose from available_tools for the current execution phase. "
            "If only a terminal tool is exposed, return the completed work and unresolved gaps.",
        )


def tool_arguments(
    call: dict, exposed: set[str], *, audit: Callable[[dict], None] | None = None,
    resolve_material: Callable[[dict], dict] | None = None,
    allow_trailing_comma: bool = True,
) -> tuple[str, dict]:
    function = call["function"]
    name = function["name"]
    require_exposed((name,), exposed)
    raw = function["arguments"]
    original = raw.encode(errors="surrogatepass")
    repair_attempted = False
    repaired: bytes | None = None
    outcome = "PARSED"
    try:
        if len(original) > _MAX_ARGUMENT_BYTES:
            raise tool_failure(
                "TOOL_ARGUMENTS_TOO_LARGE", "$", "Submit a smaller tool payload.",
                stage="TOOL_ARGUMENT_VALIDATION",
            )
        try:
            arguments = _parse_arguments(raw)
        except JSONDecodeError as exc:
            arguments = None
            repair_attempted = allow_trailing_comma
            candidate = _remove_json_trailing_commas(raw) if repair_attempted else raw
            if candidate != raw:
                try:
                    arguments = _parse_arguments(candidate)
                except JSONDecodeError:
                    pass
                else:
                    repaired = candidate.encode(errors="surrogatepass")
            if repaired is None:
                raise tool_failure(
                    "json_invalid", "$",
                    f"Invalid JSON at line {exc.lineno}, column {exc.colno}. "
                    "The action was not executed. Resend a complete JSON object matching the "
                    "exposed tool or choose another available action.",
                    stage="TOOL_ARGUMENT_VALIDATION",
                ) from None
        if not isinstance(arguments, dict):
            raise tool_failure("ARGUMENT_OBJECT_REQUIRED", "$", "Supply an argument object.",
                               stage="TOOL_ARGUMENT_VALIDATION")
        if resolve_material is not None:
            arguments = resolve_material(arguments)
    except ModelCallFailed as exc:
        outcome = exc.code
        raise
    except (ValueError, RecursionError):
        outcome = "json_invalid"
        raise tool_failure(
            outcome, "$", "Supply a JSON object with finite numbers and bounded nesting. "
            "The action was not executed. Correct the arguments or choose an available action.",
            stage="TOOL_ARGUMENT_VALIDATION",
        ) from None
    finally:
        if audit is not None:
            audit({
                "tool": name, "call_id": call["id"], "parse_outcome": outcome,
                "argument_bytes": len(original), "argument_sha256": sha256(original).hexdigest(),
                "repair_attempted": repair_attempted,
                "repair_kind": "TRAILING_COMMA" if repaired is not None else None,
                "repaired_argument_bytes": len(repaired) if repaired is not None else None,
                "repaired_argument_sha256": sha256(repaired).hexdigest() if repaired is not None else None,
            })
    return name, arguments


def exposed_tools(tools: list[dict]) -> set[str]:
    return {tool["function"]["name"] for tool in tools}


class Candidate(StrictModel):
    mechanism: Text
    rationale: Text
    fault_targets: tuple[Ref, ...] = Field(min_length=1, max_length=10, description=DEVICE_TARGETS)
    grounds: tuple[Ref, ...] = Field(default=(), max_length=8, description=NEUTRAL_BASIS)


class Hypothesize(StrictModel):
    """Register a tentative causal explanation for the symptoms while important conditions are still unresolved. Use the returned reference to guide investigation or request independent verification."""

    hypotheses: tuple[Candidate, ...] = Field(min_length=1, max_length=8)

    def action(self) -> ProposeHypotheses:
        return ProposeHypotheses(hypotheses=tuple(
            ProposeHypothesis(mechanism=row.mechanism, rationale=row.rationale,
                              fault_targets=row.fault_targets, basis_refs=row.grounds)
            for row in self.hypotheses
        ))


class ClaimInput(StrictModel):
    ref: Ref | None = Field(default=None, description="Delivered Claim reference. Omit to create.")
    statement: Text | None = None
    status: EvidenceAssessment | None = None
    rationale: Text | None = None
    basis_refs: tuple[Ref, ...] = Field(default=(), max_length=12, description=NEUTRAL_BASIS)


class ClaimAction(StrictModel):
    """Save or evaluate a diagnostically useful claim. A new claim needs a statement."""

    claims: tuple[ClaimInput, ...] = Field(min_length=1, max_length=8)


class RelationInput(StrictModel):
    source_ref: Ref = Field(description="Delivered Evidence or Claim. Topology is valid only for GROUNDS.")
    target_ref: Ref = Field(description="Delivered Claim or committed Hypothesis in scope.")
    relation: RelationKind
    reason: Text | None = None


class RelateAction(StrictModel):
    """Record how delivered material or a claim bears on an existing claim or hypothesis."""

    relations: tuple[RelationInput, ...] = Field(min_length=1, max_length=16)


def cognition_action(name: str, arguments: dict) -> SubmitClaims:
    if name == "relate":
        rows = validate_arguments(RelateAction, arguments).relations
        if any(row.source_ref.startswith("local:") or row.target_ref.startswith("local:") for row in rows):
            raise tool_failure("FORMAL_REF_REQUIRED", "relations", "Use delivered formal references.")
        return SubmitClaims(relations=tuple(RelationUpdate(**row.model_dump()) for row in rows))
    claims = validate_arguments(ClaimAction, arguments).claims
    for index, row in enumerate(claims):
        if row.ref is not None and not row.ref.startswith("claim:"):
            raise tool_failure("FORMAL_REF_REQUIRED", f"claims[{index}].ref",
                               "Use a delivered Claim reference or omit ref to create.")
        if any(ref.startswith("local:") for ref in row.basis_refs):
            raise tool_failure("FORMAL_REF_REQUIRED", f"claims[{index}].basis_refs",
                               "Use delivered formal references.")
    return SubmitClaims(claims=tuple(
        ClaimUpdate(ref=row.ref or f"local:c{index + 1}",
                    **row.model_dump(exclude_unset=True, exclude={"ref"}))
        for index, row in enumerate(claims)
    ))


_BATCH_READ_TOOLS = {"observe", "learn", "look", "explore"}
_BATCH_EVIDENCE_QUERIES = {"search", "restore"}
_LOOK_OPERATIONS = frozenset({"search", "restore"})
OBSERVE_BATCH_LIMIT = 5


def restrict_look_request(
    definitions: dict, request_name: str, *, allow_recall: bool = False,
) -> None:
    """look is search + restore. Topology stays on explore."""
    request = definitions[request_name]
    mapping = request["discriminator"]["mapping"]
    operations = _LOOK_OPERATIONS | {"recall"} if allow_recall else _LOOK_OPERATIONS
    keep = {op: mapping[op] for op in operations if op in mapping}
    request["discriminator"]["mapping"] = keep
    refs = set(keep.values())
    request["oneOf"] = [row for row in request["oneOf"] if row.get("$ref") in refs]


def validate_native_actions[T](
    calls: list[dict], exposed: set[str], bind: Callable[[str, dict], T], *,
    first_action: bool, role: str, audit: Callable[[dict], None] | None = None,
    case_id: str | None = None, capabilities: "CapabilityRegistry | None" = None,
    check_batch: Callable[[tuple[T, ...]], None] | None = None,
    split_hint: str = "",
    rejected: dict[str, dict] | None = None,
    resolve_material: Callable[[dict], dict] | None = None,
    preflight: Callable[[T], None] | None = None,
) -> tuple[T | None, ...]:
    """Bind the complete, protocol-valid response before any Host admission."""
    if len(calls) == 1:
        return (bind(*tool_arguments(calls[0], exposed, audit=audit, resolve_material=resolve_material)),)

    names = tuple(call["function"]["name"] for call in calls)
    terminal = bool({"respond", "report"}.intersection(names))
    if terminal and not {"look", "explore"}.intersection(names):
        raise tool_failure(
            "INVALID_VERIFICATION_BATCH" if role == "verification" else "SINGLE_ACTION_REQUIRED",
            "tool_calls", "Submit a terminal decision alone.",
        )
    rejection = f"Received {', '.join(names)}. Choose one {role} tool and wait for its result."
    if split_hint:
        rejection += " " + split_hint
    observe_only = all(name == "observe" or name not in exposed for name in names)
    read_only_batch = all(name in _BATCH_READ_TOOLS or name not in exposed for name in names)
    if observe_only:
        pass
    elif not read_only_batch and (not first_action or check_batch is None):
        raise tool_failure("SINGLE_ACTION_REQUIRED", "tool_calls", rejection)

    def bind_item(index: int, call: dict) -> T:
        name, arguments = tool_arguments(call, exposed, audit=audit, resolve_material=resolve_material)
        if terminal and name not in {"look", "explore"}:
            raise tool_failure("TERMINAL_CALL_MUST_BE_ALONE", "tool_calls",
                               "Submit the terminal decision in a separate response.")
        action = bind(name, arguments)
        if (
            name == "look"
            and arguments["request"]["operation"] not in _BATCH_EVIDENCE_QUERIES
        ):
            raise tool_failure(
                "SINGLE_ACTION_REQUIRED", f"tool_calls[{index}].function.arguments",
                f"Evidence operation {arguments['request']['operation']} must be submitted alone.",
            )
        if isinstance(getattr(action, "request", None), DiagnosisReadProposal):
            from anthill.host.diagnosis_read import diagnosis_read_request

            if capabilities is None or case_id is None:
                raise tool_failure("SINGLE_ACTION_REQUIRED", "tool_calls", rejection)
            try:
                request = diagnosis_read_request(case_id, "batch-validation", getattr(action, "request"))
                capabilities.get(request.operation).validate_request(request)
            except (ContractViolation, UnsupportedCapability, ValidationError):
                raise tool_failure(
                    "INVALID_TOOL_ARGUMENTS", f"tool_calls[{index}].function.arguments",
                    "Use a registered structured read with valid operation parameters.",
                    stage="TOOL_ARGUMENT_VALIDATION",
                ) from None
        if preflight is not None:
            preflight(action)
        return action

    actions = []
    errors = []
    for index, call in enumerate(calls):
        try:
            actions.append(bind_item(index, call))
        except ModelCallFailed as exc:
            if rejected is None:
                raise
            issue = error_result(exc, tool=call["function"]["name"])
            issue["call_id"] = call["id"]
            rejected[call["id"]] = issue
            errors.extend({**detail, "call_id": call["id"], "call_index": index} for detail in exc.detail)
            actions.append(None)
    valid = tuple(action for action in actions if action is not None)
    if not valid:
        raise ModelCallFailed("INVALID_MODEL_OUTPUT: Correct the rejected calls.",
                              code="BATCH_REJECTED", stage="TOOL_ARGUMENT_VALIDATION",
                              retryable=True, detail=tuple(errors))
    if check_batch is not None:
        check_batch(valid)
    return tuple(actions)


def skipped_native_calls(calls: list[dict]) -> list[dict]:
    return [
        {
            "call_id": call["id"], "tool": call["function"]["name"],
            "status": "SKIPPED", "executed": False, "code": "FOLLOWUP_REQUIRED",
            "next_step": "Review the first result and submit this action separately if still needed.",
        }
        for call in calls[1:]
    ]


def validate_arguments[T: BaseModel](model: type[T], arguments: dict, **bound: str) -> T:
    for field in bound.keys() & arguments.keys():
        raise tool_failure("HOST_BOUND_FIELD", field, "Omit the field supplied by the Host.",
                           stage="TOOL_ARGUMENT_VALIDATION")
    try:
        return model.model_validate({**arguments, **bound})
    except ValidationError as exc:
        raise argument_failure(exc, model.model_json_schema()) from None


def argument_failure(exc: ValidationError, schema: dict) -> ModelCallFailed:
    stage = "TOOL_ARGUMENT_VALIDATION"
    return ModelCallFailed(
        "INVALID_MODEL_OUTPUT: Correct the function arguments.",
        code="INVALID_TOOL_ARGUMENTS", stage=stage, retryable=True,
        detail=tuple({**issue, "stage": stage} for issue in validation_detail(exc, schema, redact_unknown=True)),
    )


def referenced_definitions(schema: dict, definitions: dict) -> dict:
    required: set[str] = set()

    def visit(value: object) -> None:
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                name = ref.removeprefix("#/$defs/")
                if name not in required:
                    required.add(name)
                    visit(definitions[name])
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(schema)
    return {name: definitions[name] for name in sorted(required)}


def function_tool(
    name: str, model: type[BaseModel], description: str, *bound_fields: str,
    allow_recall: bool = False,
) -> dict:
    schema = model.model_json_schema()
    if name == "look":
        definitions = schema.pop("$defs")
        restrict_look_request(definitions, "EvidenceAction", allow_recall=allow_recall)
        schema["$defs"] = referenced_definitions(schema, definitions)
    for field in bound_fields:
        schema["properties"].pop(field, None)
    schema["required"] = [field for field in schema.get("required", ()) if field not in bound_fields]
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": schema,
    }}


def compact_schema(
    value: object, *, named_members: bool = False, description_limit: int | None = None,
) -> Any:
    """Trim presentation text while preserving schema constraints and field names."""
    if isinstance(value, list):
        return [compact_schema(item, description_limit=description_limit) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: (
            item if not named_members and key in {"default", "const", "enum"}
            else compact_schema(
                item, description_limit=description_limit,
                named_members=not named_members and key in {
                    "properties", "patternProperties", "$defs", "definitions", "dependentSchemas",
                },
            )
        )
        for key, item in value.items()
        if named_members or (
            key not in {"title", "examples"}
            and not (key == "description" and description_limit is not None
                     and isinstance(item, str) and len(item) > description_limit)
        )
    }


def project_workbench(context: dict) -> dict:
    """Separate projected facts from locators on all three model views."""
    context.pop("evidence_lineage", None)
    observations = {row["observation_id"]: row for row in context.get("observation_summary", ())}
    for row in observations.values():
        row.pop("epochs", None)
    facts = []
    for row in context.get("evidence_summary", ()):
        fact = row.get("fact")
        if fact and fact.get("kind") != "raw_cli":
            facts.append(row)
            continue
        ref = row["observation_id"]
        capture = observations.setdefault(ref, {"observation_id": ref})
        if fact:
            capture.update(evidence_id=row["evidence_id"], active=row.get("active", True),
                           epoch_match=row.get("epoch_match"))
        else:
            capture.setdefault("fact_locators", []).append({
                k: row[k] for k in ("evidence_id", "subject_key", "origin", "active", "epoch_match")
                if k in row
            })
    if "evidence_summary" in context:
        context["evidence_summary"] = facts
    if observations:
        context["observation_summary"] = list(observations.values())
    hypotheses = {
        row["ref"]: row for row in context.get("epistemic_state", {}).get("hypotheses", ())
    }
    for ref, row in hypotheses.items():
        version = row.setdefault("snapshot_version", 1)
        row["version_ref"] = f"{ref}@{version}"
    for node in (context.get("cognition_graph") or {}).get("nodes", ()):
        if node.get("kind") == "hypothesis" and (summary := hypotheses.get(node["ref"])):
            for key in ("mechanism", "rationale"):
                if key in summary and node.get(key) == summary[key]:
                    node.pop(key, None)
    constraints = context.get("task_constraints", {})
    if not {"READ_DEVICE_CONFIG", "READ_CLI"}.intersection(
        constraints.get("allowed_operations", ())
    ):
        constraints.pop("allowed_config_sections", None)
        constraints.pop("denied_config_sections", None)
    feedback = context.get("read_feedback") or {}
    observation = next((row for row in context.get("observation_summary", ())
                        if row.get("observation_id") == feedback.get("observation_id")), None)
    if observation:
        hint = feedback.get("archived_stdout") or {}
        raw = next((row for row in observation.get("raw_output_refs", ())
                    if row.get("stream") == "stdout"), None)
        if raw and hint.get("observation_ids") == [observation["observation_id"]] and all(
            raw.get(key, False) == hint.get(key, False)
            for key in ("captured_bytes", "capture_complete", "truncated")
        ):
            feedback.pop("archived_stdout", None)
    for row in context.get("evidence_summary", ()):
        if row.get("semantic_model_version") is None:
            row.pop("semantic_model_version", None)
    project_topology_material(context.get("topology") or {})
    if (context.get("evidence_access_feedback") or {}).get("operation") == "query_topology":
        project_topology_material(context["evidence_access_feedback"])
    if constraints.get("allowed_operations") and (
        transparency := context.get("capability_transparency")
    ):
        transparency.pop("policy_allowed_operations", None)

    if isinstance(capabilities := context.get("available_capabilities"), list):
        context["available_capabilities"] = [
            {**item, "parameters": compact_schema(item["parameters"], description_limit=200)}
            if isinstance(item, dict) and "parameters" in item else item
            for item in capabilities
        ]
    return context


def project_topology_material(view: dict, *, compact: bool = True) -> None:
    """Expose delivered topology versions and capture locators, without source fact IDs."""
    def bounded_support(source: dict, *, keep_refs: bool = False) -> dict:
        result = {"origin": source["origin"]}
        if keep_refs and "refs" in source:
            result["refs"] = source["refs"]
        if scoped := source.get("validation"):
            result["validation"] = {"rule": scoped["rule"], "fields": scoped["fields"]}
        return result

    rows = (*view.get("nodes", ()), *view.get("edges", ()), view.get("node"))
    for row in rows:
        if not isinstance(row, dict):
            continue
        sources = row.pop("sources", ()) if compact else row.get("sources", ())
        if row.get("open_semantics") is not None:
            row["direction"] = "DIRECTED"
            row["relationship_guarantee"] = "OPEN_ASSOCIATION"
        else:
            row.pop("open_semantics", None)
        # Detailed query projection keeps the established ref fields. The new
        # private producer and exact validation locators never leave the Host.
        keep_refs = not compact or view.get("mode") == "FIND_ADDRESS"
        attributes = (row.get("attribute_sources", {}) if keep_refs
                      else row.pop("attribute_sources", {}))
        if keep_refs:
            for name, entries in attributes.items():
                attributes[name] = [bounded_support(source, keep_refs=True) for source in entries]
        if not compact and "sources" in row:
            row["sources"] = [
                (bounded_support(source, keep_refs=True) if "refs" in source else {
                    **source, "material_refs": [ref for ref in source["material_refs"]
                                                 if not ref.startswith("cli-topology-v1:")],
                }) if source.get("validation") or source.get("producer") or source.get("validation_rule")
                else source
                for source in sources
            ]
        open_support = {
            name: [bounded_support(source) for source in entries]
            for name, entries in attributes.items() if name.startswith("open:")
        }
        if open_support:
            row["open_attribute_support"] = open_support
        if compact or row.get("open_semantics") is not None or open_support:
            proposed = sorted(name for name, entries in attributes.items()
                              if any(source.get("origin") == "AGENT_PROPOSED" for source in entries))
            if proposed:
                row["agent_proposed_attributes"] = proposed
            origins = sorted({source["origin"] for source in sources if "origin" in source})
            if origins:
                row["source_origins"] = origins
            captures = sorted({ref for source in sources for ref in source.get("observation_refs", ())})
            if captures:
                row["source_captures"] = captures
        scoped = [
            {"origin": source["origin"], "rule": source["validation_rule"],
             "fields": source["validated_fields"]}
            for source in sources if source.get("validation_rule")
        ]
        if scoped:
            row["source_validation"] = scoped
        if any("UNQUALIFIED_IDENTITY_CONFLICT" in source.get("reasons", ()) for source in sources):
            row["source_limits"] = ["UNQUALIFIED_IDENTITY_CONFLICT"]


def suppress_delivered_fact_duplicates(view: dict, *feedbacks: object) -> dict:
    """Prefer explicit, active inspection content when its fact also occurs in the view."""
    inspected = {
        row["evidence_id"]: row["fact"]
        for feedback in feedbacks
        if isinstance(feedback, dict) and feedback.get("active")
        and feedback.get("epoch_match") != "HISTORICAL"
        and isinstance(row := feedback.get("normalized_evidence"), dict) and row.get("fact")
    }
    if not inspected:
        return view
    filtered = [
        row for row in view.get("evidence_summary", ())
        if not (
            row.get("active", True) and row.get("epoch_match") != "MISMATCH"
            and (explicit := inspected.get(row["evidence_id"]))
            and all(explicit.get(key) == value for key, value in row["fact"].items())
        )
    ]
    return {**view, "evidence_summary": filtered}


_BASE_TOOLS = {
    "learn": (SkillLoadProposal, "Discover or load a relevant skill."),
    "look": (InspectEvidenceAction,
             "Search archived material for literal text or restore an archived range. Zero matches "
             "apply only to the searched text and range. To evaluate applicable prefixes, ranges, "
             "defaults, rule order or context, inspect the source or use available structured queries."),
    "explore": (QueryTopologyAction, QueryTopologyAction.__doc__ or ""),
}


# Allowed native selectors, including optional filters, and required selectors by mode.
_TOPOLOGY_SELECTORS = {
    "LIST_DEVICES": (("device", "cursor"), ()),
    "LIST_COMMANDS": (("device", "cursor"), ("device",)),
    "GET_RELATIONS": (("device", "relation_type", "cursor"), ()),
    "GET_DEPENDENCIES": (("device", "relation_type", "cursor"), ()),
    "GET_NEIGHBORS": (("device", "relation_type", "cursor"), ("device",)),
    "GET_RELATION_DETAIL": (("relation_ref", "cursor"), ("relation_ref",)),
    "FIND_PATH": (("path_query",), ("path_query",)),
    "GET_NODE": (("node_ref",), ("node_ref",)),
    "FIND_ADDRESS": (("address", "routing_context", "device", "cursor"), ("address",)),
}


def base_native_tool(
    name: str, *, diagnosis: bool = False, allow_recall: bool = False,
) -> dict:
    model, description = _BASE_TOOLS[name]
    bound = {"explore": ("operation",), "look": ("kind",)}.get(name, ())
    if name == "look" and allow_recall:
        description += " Use recall alone to revisit a known current or historical reference."
    tool = function_tool(name, model, description, *bound, allow_recall=allow_recall)
    schema = compact_schema(tool["function"]["parameters"])
    if diagnosis:
        # The function description is the only top-level tool explanation.
        schema.pop("description", None)
        if name == "explore":
            tool["function"]["description"] = (
                "Query current structure in scope; a candidate path does not establish forwarding. "
                "LIST_COMMANDS finds exact static replay commands for an authorized device."
            )
    if name == "explore":
        schema["$defs"]["ObjectRef"]["description"] = "Network object type and its identifying keys."
        schema["oneOf"] = [
            {
                "properties": {"mode": {"const": mode}},
                "propertyNames": {
                    "enum": ["mode", *(key for key in allowed if key in schema["properties"])]
                },
                "required": ["mode", *required],
            }
            for mode, (allowed, required) in _TOPOLOGY_SELECTORS.items()
        ]
    tool["function"]["parameters"] = schema
    return tool


def base_native_request(name: str, arguments: dict, *, allow_recall: bool = False):
    model, _ = _BASE_TOOLS[name]
    if name == "explore":
        query = validate_arguments(QueryTopologyAction, arguments, operation="query_topology")
        allowed, _ = _TOPOLOGY_SELECTORS[query.mode]
        for key in arguments:
            if key != "mode" and key not in allowed:
                raise tool_failure(
                    "TOPOLOGY_FILTER_UNAVAILABLE", key, "Omit this filter for the selected mode."
                )
        return EvidenceAction(query)
    if name == "look":
        action = validate_arguments(InspectEvidenceAction, arguments, kind="INSPECT_EVIDENCE")
        if action.request.operation == "query_topology":
            raise tool_failure("USE_TOPOLOGY_TOOL", "request.operation", "Use explore for topology.")
        if action.request.operation == "recall" and allow_recall:
            return action.request
        if action.request.operation not in _LOOK_OPERATIONS:
            raise tool_failure(
                "LOOK_OPERATION_UNAVAILABLE", "request.operation",
                "look only searches or restores archived capture windows.",
            )
        return action.request
    return validate_arguments(model, arguments)


def observe_tool(*, cli: bool, structured: bool) -> dict:
    description = "Collect a read-only observation. Supply a CLI command or a registered structured operation."
    models = [model for available, model in (
        (cli, CliReadProposal), (structured, DiagnosisReadProposal),
    ) if available]
    branches = [function_tool("observe", model, description)["function"]["parameters"] for model in models]
    definitions = {}
    for branch in branches:
        definitions.update(branch.pop("$defs", {}))
        branch.pop("description", None)
    parameters = branches[0] if len(branches) == 1 else {"type": "object", "oneOf": branches}
    if definitions:
        parameters["$defs"] = definitions
    return {"type": "function", "function": {
        "name": "observe", "description": description, "parameters": compact_schema(parameters),
    }}


def observe_request(arguments: dict) -> CliReadProposal | DiagnosisReadProposal:
    if "command" in arguments:
        return validate_arguments(CliReadProposal, arguments)
    proposal = validate_arguments(DiagnosisReadProposal, arguments)
    if proposal.operation == READ_CLI:
        raise tool_failure("USE_CLI_VARIANT", "operation", "Supply command directly for a CLI observation.")
    return proposal


def tool_result(call_id: str, result: dict) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": to_json(result).decode()}


def error_result(exc: ModelCallFailed, *, tool: str | None = None) -> dict:
    return {"status": "REJECTED", "code": exc.code, "stage": exc.stage,
            "retryable": exc.retryable, "detail": list(exc.detail),
            **({"tool": tool, "executed": False} if tool is not None else {})}


def rejected_exchange(label: str, message: dict, calls: list[dict], exc: ModelCallFailed) -> list[dict]:
    """Keep legal IDs while avoiding a replay of rejected, oversized content."""
    replay = []
    remaining = _MAX_ARGUMENT_BYTES
    for call in calls:
        function = call["function"]
        size = len(function["arguments"].encode(errors="surrogatepass"))
        if size > remaining:
            function = {**function, "arguments": "{}"}
        else:
            remaining -= size
        replay.append({**call, "function": function})
    return [
        {"role": "user", "content": label},
        {"role": message["role"], "tool_calls": replay},
        *(tool_result(call["id"], error_result(exc, tool=call["function"]["name"])) for call in calls),
    ]


def validate_tool_history(messages: list[dict]) -> None:
    """Check pairing before a request reaches the provider."""
    pending = set()
    for message in messages:
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if isinstance(call_id, str) and call_id in pending:
                pending.remove(call_id)
                continue
            break
        if pending:
            break
        if role == "assistant" and message.get("tool_calls"):
            pending = {call["id"] for call in tool_calls(message)}
    else:
        if not pending:
            return
    raise ModelCallFailed(
        "TOOL_RESULT_CORRELATION_INVALID", code="TOOL_RESULT_CORRELATION_INVALID",
        stage="HOST_DISPATCH",
    )
