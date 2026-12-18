"""Expose and validate native GDA functions as concrete domain actions."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.cognition import ProposeHypotheses, ReviseHypothesis, SubmitClaims
from anthill.contracts.diagnosis import CliReadProposal, SymptomExplanation, Text
from anthill.contracts.evidence_access import QueryTopologyAction
from anthill.contracts.goals import ProposalText, VerificationPurpose
from anthill.contracts.network import READ_CLI
from anthill.contracts.scopes import InvestigationTarget
from anthill.diagnosis.agents.native_tools import (
    Hypothesize,
    RelateAction,
    base_native_request,
    base_native_tool,
    cognition_action,
    compact_schema,
    exposed_tools,
    function_tool,
    observe_request,
    observe_tool,
    referenced_definitions,
    tool_calls,
    tool_failure,
    validate_arguments,
    validate_native_actions,
)
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DelegateScopingAction,
    DiagnosisAction,
    FullMechanism,
    InspectEvidenceDiagnosisAction,
    LoadSkillDiagnosisAction,
    PartialAction,
    ReadCliDiagnosisAction,
    ReadNetworkDiagnosisAction,
    ReviseScopeAction,
    VerificationPremise,
    VerifyOpenAction,
)

if TYPE_CHECKING:
    from anthill.network.capabilities import CapabilityRegistry

POOL_BATCH_LIMIT = 5
PROPOSAL_CALL_ORDER = "Use returned hypothesis references in a later call to verify, revise or relate."
_POOL_EVIDENCE_OPERATIONS = {"search", "restore"}
_POOL_TOPOLOGY_MODES = {
    "LIST_DEVICES", "GET_RELATIONS", "GET_NEIGHBORS", "GET_DEPENDENCIES", "GET_RELATION_DETAIL", "FIND_ADDRESS",
}


def independent_pool_query(action: DiagnosisAction) -> bool:
    if not isinstance(action, InspectEvidenceDiagnosisAction):
        return False
    request = action.request.root
    if isinstance(request, QueryTopologyAction):
        return request.mode in _POOL_TOPOLOGY_MODES
    return request.operation in _POOL_EVIDENCE_OPERATIONS


def independent_lookup(action: DiagnosisAction) -> bool:
    return isinstance(action, LoadSkillDiagnosisAction) or independent_pool_query(action)


def independent_investigation(action: DiagnosisAction) -> bool:
    """Pool lookup or a physical observe. Does not change FIRST_ACTION_ONLY naming."""
    return independent_lookup(action) or isinstance(
        action, (ReadCliDiagnosisAction, ReadNetworkDiagnosisAction),
    )


class Verify(StrictModel):
    """Delegate a decision-relevant question about a registered candidate, including an unresolved condition of an unassessed mechanism. The verifier chooses its own authorized reads and archive material."""

    question: ProposalText = Field(max_length=600, description="Proposition to evaluate.")
    rationale: ProposalText = Field(max_length=600, description="How the answer would change your assessment.")
    coverage: Literal["premise", "full_mechanism"] = Field(
        default="premise", description="A local condition, or one candidate's entire mechanism.",
    )
    purpose: Literal["confirm", "challenge", "distinguish"] = Field(
        default="confirm", description="Use distinguish with two or more candidates and premise coverage.",
    )
    target_hypotheses: tuple[ProposalText, ...] = Field(
        min_length=1, max_length=4, description="Use current Hypothesis version_ref values from the Workbench.",
    )
    focus_devices: tuple[ProposalText | InvestigationTarget, ...] = Field(
        default=(), max_length=4, description="Optional authorized starting points for the investigation.",
    )
    reference_cues: tuple[ProposalText, ...] = Field(
        default=(), max_length=12, description="Optional capture_ref leads. The verifier receives its own material.",
    )

    @model_validator(mode="after")
    def check_coverage(self):
        count = len(set(self.target_hypotheses))
        if count != len(self.target_hypotheses):
            raise ValueError("Use distinct hypothesis references.")
        if self.coverage == "full_mechanism" and count != 1:
            raise ValueError("Full mechanism coverage requires exactly one hypothesis reference.")
        if self.purpose == "distinguish" and count < 2:
            raise ValueError("Distinguishing requires at least two hypothesis references.")
        return self

    def action(self) -> VerifyOpenAction:
        purpose = {
            "confirm": VerificationPurpose.CONFIRM_MECHANISM,
            "challenge": VerificationPurpose.FALSIFY_MECHANISM,
            "distinguish": VerificationPurpose.DISTINGUISH_HYPOTHESES,
        }[self.purpose]
        if self.coverage == "full_mechanism":
            goal = FullMechanism(mode="full_mechanism", hypothesis=self.target_hypotheses[0],
                                 investigation_focus=self.question, purpose=purpose)
        else:
            goal = VerificationPremise(mode="premise", question=self.question,
                                       related_hypotheses=self.target_hypotheses,
                                       purpose=purpose)
        return VerifyOpenAction(
            goal=goal, targets=tuple(InvestigationTarget(device=row) if isinstance(row, str) else row for row in self.focus_devices),
            expected_decision_impact=self.rationale,
            reference_cues=self.reference_cues,
        )


_ACTIONS = {
    "hypothesize": Hypothesize,
    "revise": ReviseHypothesis,
    "relate": RelateAction,
    "look": InspectEvidenceDiagnosisAction,
    "learn": LoadSkillDiagnosisAction,
    "request_discovery": DelegateScopingAction,
    "request_scope": ReviseScopeAction,
    "verify": Verify,
}
_GRAPH_TOOLS = {"hypothesize", "revise", "relate"}


class AbstainResponse(StrictModel):
    summary: Text
    limitations: tuple[Text, ...] = Field(default=(), max_length=16)
    unresolved: tuple[Text, ...] = Field(default=(), max_length=8)
    follow_up: Text | None = None


_DECISIONS = {"complete": ConcludeAction, "partial": PartialAction, "abstain": AbstainResponse}


class SingleSymptomConclusion(ConcludeAction):
    explained_symptoms: tuple[Text, ...] = Field(
        min_length=1, max_length=1,
        description="One causal explanation of the Task symptom. Explain how each selected mechanism contributes.",
    )


class MultipleSymptomConclusion(ConcludeAction):
    explained_symptoms: tuple[SymptomExplanation, ...] = Field(
        min_length=1, max_length=32, description="Identify each Task symptom and explain its selected causes.",
    )


def diagnosis_native_tools(payload: dict) -> list[dict]:
    """Build an exposure snapshot; Host admission remains authoritative."""
    view = payload.get("context_pack") or {}
    availability = view.get("action_availability") or {}
    names = set(_ACTIONS)
    if payload.get("final_turn"):
        names.clear()
    if availability.get("verify", {}).get("available") is False:
        names.discard("verify")
    operations = view.get("task_constraints", {}).get("allowed_operations", ())
    pool = view.get("evidence_access_options", {})
    pool_exhausted = (pool.get("remaining") or {}).get("EVIDENCE_ACCESS") == 0
    raw_authorized = pool.get("raw_text_authorized") is not False
    recall_authorized = pool.get("recall") is True
    if pool_exhausted or not (raw_authorized or recall_authorized):
        names.discard("look")
    result = []
    if payload.get("final_turn") and payload.get("settlement_restore_available") and raw_authorized:
        restore = base_native_tool("look", diagnosis=True)
        restore["function"]["description"] = (
            "Restore one previously delivered stdout byte range to cite its evidence_ref in respond."
        )
        parameters = restore["function"]["parameters"]
        request = parameters["$defs"]["ReadEvidenceAction"]
        parameters["properties"]["request"] = request
        parameters.pop("$defs")
        request.pop("not", None)
        request.pop("description", None)
        fields = ("operation", "observation_ids", "stream", "byte_range")
        properties = {key: request["properties"][key] for key in fields}
        bounds = next(branch for branch in properties["byte_range"]["anyOf"] if branch["type"] == "array")
        properties["byte_range"] = {
            **bounds, "description": "Half-open stdout byte interval of at most 4096 bytes.",
        }
        properties["stream"] = {"type": "string", "const": "stdout"}
        request["properties"] = properties
        request["required"] = list(fields)
        result.append(restore)
    if not payload.get("final_turn"):
        authorized = availability.get("authorized_network_operations", operations)
        if not availability.get("network_read_unavailable_reason") and authorized:
            cli = READ_CLI in operations and READ_CLI in authorized
            structured = bool(set(authorized) - {READ_CLI})
            if cli or structured:
                tool = observe_tool(cli=cli, structured=structured)
                replay = (view.get("authorized_investigation") or {}).get("static_replay") or {}
                if cli and not raw_authorized and replay.get("projection_by_device"):
                    tool["function"]["description"] += (
                        " If a needed fact is missing, choose a relevant authorized command "
                        "marked NORMALIZED_FACTS_POSSIBLE in the static replay catalog. "
                        "STRUCTURE_ONLY_POSSIBLE describes navigation; ARCHIVE_ONLY does not "
                        "deliver a fact under this policy. Parser eligibility does not assure a result."
                    )
                result.append(tool)
        if pool.get("available") and not pool_exhausted:
            result.append(base_native_tool("explore", diagnosis=True))
    for name, model in _ACTIONS.items():
        if name not in names:
            continue
        if name in {"learn", "look"}:
            result.append(base_native_tool(
                name, diagnosis=True,
                allow_recall=name == "look" and recall_authorized,
                allow_raw=raw_authorized,
            ))
            continue
        description = model.__doc__ or f"Submit {name.replace('_', ' ')} for Host review."
        bound = ("kind",) if "kind" in model.model_fields else ()
        action_schema = function_tool(name, model, description, *bound)["function"]["parameters"]
        if name in {"hypothesize", "verify"}:
            action_schema.pop("description", None)
        definitions = action_schema.pop("$defs", {})
        action_schema["$defs"] = referenced_definitions(action_schema, definitions)
        parameters = compact_schema(
            action_schema, description_limit=None
            if name in {*_GRAPH_TOOLS, "verify"} else 0,
        )
        result.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": parameters,
        }})
    branches, definitions = [], {}
    for decision, model in _DECISIONS.items():
        wire_model = model
        if decision == "complete":
            symptoms = (view.get("diagnosis_goal") or {}).get("symptoms", ())
            wire_model = SingleSymptomConclusion if len(symptoms) == 1 else MultipleSymptomConclusion
        bound = ("kind",) if "kind" in wire_model.model_fields else ()
        schema = function_tool("respond", wire_model, "", *bound)["function"]["parameters"]
        definitions.update(schema.pop("$defs", {}))
        schema.pop("description", None)
        schema["properties"]["decision"] = {"const": decision}
        schema["required"].insert(0, "decision")
        branches.append(schema)
    locators = (view.get("output_spec") or {}).get("fault_reasons_by_locator") or {}
    if locators:
        fields = definitions["ResponseAnchor"]["properties"]
        fields["fault_reason"] = {
            "type": "string", "enum": list(dict.fromkeys(label for labels in locators.values() for label in labels)),
            "description": "Choose the most specific category for the diagnosed mechanism. Use Workbench fault_reasons_by_locator to select its output locator.",
        }
        definitions["ResponseAnchor"]["required"].append("fault_reason")
        fields["fault_port"]["description"] = (
            "For a port category, omit when the configuration source uniquely identifies the anchored interface. "
            "Otherwise give the exact fault port. For categories in both groups choose one locator."
        )
        fields["destination"]["description"] = (
            "For a route category, give the affected destination IP from the Task or evidence. "
            "An IP configured on the faulting object does not by itself identify an affected destination."
        )
    result.append({"type": "function", "function": {
        "name": "respond",
        "description": "Submit a complete diagnosis, a grounded partial diagnosis, or abstain. Call alone.",
        "parameters": compact_schema({"type": "object", "oneOf": branches, "$defs": definitions}),
    }})
    return result


NativeDiagnosisCall = DiagnosisAction | ProposeHypotheses | ReviseHypothesis | SubmitClaims


def _check_reasoning_batch(
    actions: tuple[NativeDiagnosisCall, ...], *, allow_pool_queries: bool,
    names: tuple[str, ...], split_hint: str,
) -> None:
    if len(actions) == 1:
        return
    cognition = [
        action for action in actions
        if isinstance(action, (ProposeHypotheses, ReviseHypothesis, SubmitClaims))
    ]
    companions = [action for action in actions if not isinstance(action, (ProposeHypotheses, ReviseHypothesis, SubmitClaims))]
    if not cognition and allow_pool_queries and all(independent_investigation(action) for action in companions):
        return
    if len(cognition) == 1:
        if allow_pool_queries and 1 <= len(companions) <= POOL_BATCH_LIMIT and all(
            independent_lookup(action) for action in companions
        ):
            for action in companions:
                if isinstance(action, LoadSkillDiagnosisAction):
                    continue
                request = action.request.root
                selectors = (
                    *getattr(request, "observation_ids", ()), *getattr(request, "refs", ()),
                    getattr(request, "cursor", None), getattr(request, "relation_ref", None),
                    getattr(request, "ref", None),
                )
                if any(ref and ref.startswith("local:") for ref in selectors):
                    raise tool_failure(
                        "POOL_BATCH_LOCAL_REFERENCE", "tool_calls",
                        "Pool queries must use selectors available before the response.",
                    )
            return
    raise tool_failure(
        "SINGLE_ACTION_REQUIRED", "tool_calls",
        f"{', '.join(names)} cannot share this response. "
        "Use one reasoning update with independent Pool queries. Submit a terminal decision alone. " + split_hint,
    )


def diagnosis_native_actions(
    calls: list[dict], tools: list[dict], *, audit: Callable[[dict], None] | None = None,
    first_action: bool = False, case_id: str | None = None,
    capabilities: CapabilityRegistry | None = None, allow_pool_queries: bool = False,
    rejected: dict[str, dict] | None = None,
) -> tuple[NativeDiagnosisCall | None, ...]:
    special = {"respond", *_GRAPH_TOOLS}
    names = tuple(call["function"]["name"] for call in calls)
    split_hint = PROPOSAL_CALL_ORDER if "hypothesize" in names else ""
    look_operations = next((
        tool["function"]["parameters"].get("$defs", {}).get("EvidenceAction", {})
        .get("discriminator", {}).get("mapping", {})
        for tool in tools if tool["function"]["name"] == "look"
    ), {})
    # Terminal look uses an inline raw-restore schema, not the investigation union.
    raw_exposed = not look_operations or bool({"search", "restore"} & look_operations.keys())
    return validate_native_actions(
        calls, exposed_tools(tools),
        lambda name, args: bind_diagnosis_action(
            name, args, allow_recall="recall" in look_operations, allow_raw=raw_exposed,
        ),
        first_action=first_action, role="diagnosis", audit=audit,
        case_id=case_id, capabilities=capabilities,
        check_batch=(
            lambda actions: _check_reasoning_batch(
                actions, allow_pool_queries=allow_pool_queries, names=names, split_hint=split_hint,
            )
        ) if special.intersection(names) else None,
        split_hint=split_hint,
        rejected=rejected,
    )


def diagnosis_native_action(
    message: dict, tools: list[dict], *, audit: Callable[[dict], None] | None = None,
) -> NativeDiagnosisCall:
    """Bind a single GDA function."""
    action = diagnosis_native_actions(tool_calls(message), tools, audit=audit)[0]
    assert action is not None
    return action


def bind_diagnosis_action(
    name: str, args: dict, *, allow_recall: bool = False, allow_raw: bool = True,
) -> NativeDiagnosisCall:
    if name == "respond":
        decision = args.get("decision")
        if not isinstance(decision, str) or decision not in _DECISIONS:
            raise tool_failure("INVALID_DECISION", "decision", "Use complete, partial, or abstain.")
        model = _DECISIONS[decision]
        fields = {key: value for key, value in args.items() if key != "decision"}
        if model is AbstainResponse:
            response = validate_arguments(AbstainResponse, fields)
            return AbstainAction(
                reason=response.summary, limitations=response.limitations,
                unresolved=response.unresolved, follow_up=response.follow_up,
            )
        return validate_arguments(model, fields,
                                  kind=model.model_fields["kind"].default)
    if name == "observe":
        request = observe_request(args)
        if isinstance(request, CliReadProposal):
            return ReadCliDiagnosisAction(request=request)
        return ReadNetworkDiagnosisAction(request=request)
    if name == "explore":
        return InspectEvidenceDiagnosisAction(request=base_native_request(name, args))
    if name in {"learn", "look"}:
        return _ACTIONS[name](
            request=base_native_request(name, args, allow_recall=allow_recall, allow_raw=allow_raw),
        )
    if name == "relate":
        return cognition_action(name, args)
    model = _ACTIONS[name]
    if name in {"hypothesize", "verify"}:
        return validate_arguments(model, args).action()
    if name == "revise":
        return validate_arguments(model, args)
    return validate_arguments(model, args, kind=model.model_fields["kind"].default)
