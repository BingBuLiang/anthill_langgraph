"""Bounded diagnosis supervisor. Its tools return Host-reviewed data."""

from asyncio import CancelledError
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from json import dumps, loads
from re import sub
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator
from pydantic_core import PydanticCustomError, to_json

from anthill.case.orchestration.report_admission import report_matches_delivery, report_wire
from anthill.contracts.scoping import ScopingResult
from anthill.contracts.base import StrictModel
from anthill.contracts.cognition import ProposeHypotheses, ReviseHypothesis, SubmitClaims
from anthill.contracts.context_pack import ContextPack
from anthill.contracts.diagnosis import (
    AlternativeJudgment,
    CliReadProposal,
    ContradictionJudgment,
    DiagnosisDecisionProposal,
    DiagnosisReadProposal,
    DirectBasisRef,
    HypothesisRef,
    ReportRef,
    SelectedMechanism,
    SkillLoadProposal,
    SymptomExplanation,
    Text,
)
from anthill.contracts.enums import DiagnosisDecision, NextAction
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.evidence_access import EvidenceAction
from anthill.contracts.goals import (
    CausalScope,
    ProposalText,
    ScopingProposal,
    VerificationGoalProposal,
    VerificationPurpose,
    VerificationReport,
)
from anthill.contracts.scopes import (
    InvestigationTarget,
    ScopeExpansionRequest,
)
from anthill.diagnosis.agents.exceptions import ModelCallFailed
from anthill.diagnosis.agents.native_tools import error_result, project_workbench, tool_result
from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.diagnosis.agents.structured import (
    ModelDelivery, NativeHistoryBatch, StructuredModel, invoke_with_delivery,
)
from anthill.network.capabilities import CapabilityRegistry

TERMINAL_TOOL_GUIDANCE = (
    "Call respond alone. Cite a delivered raw window's evidence_ref or other current substantive "
    "basis for partial. Use complete for an independently supported diagnosis. Use abstain to explain "
    "what remains unresolved when you cannot establish a substantive finding; abstain needs no fault evidence."
)


def _expose_native_actions(
    current: dict,
    delivery: ModelDelivery,
    tools: list[dict],
    *,
    replanning_paths: dict[str, str] | None = None,
    settle_delivery: bool,
) -> None:
    """Publish one action menu for initial dispatch, retry and final preparation."""
    from anthill.diagnosis.general_diagnosis.native_tools import PROPOSAL_CALL_ORDER, diagnosis_native_tools

    tools[:] = diagnosis_native_tools(current)
    current["available_tools"] = [tool["function"]["name"] for tool in tools]
    if "observe" not in current["available_tools"]:
        for capability in current["context_pack"].get("available_capabilities", ()):
            capability.pop("parameters", None)
    terminal = current["final_turn"]
    current["execution_phase"] = "TERMINAL_ONLY" if terminal else "INVESTIGATION"
    if terminal:
        policy = current.get("settlement", {})
        current.pop("replanning", None)
        delivery.allow_pool_batch = False
        current.pop("call_combinations", None)
        decision = current["context_pack"]
        decision.pop("action_availability", None)
        decision.pop("stalled_investigations", None)
        progress = decision.get("investigation_progress", {})
        progress.pop("conditional_paths", None)
        progress.pop("guidance", None)
        for key in (
            "available_capabilities", "capability_transparency", "skill_catalog",
            "evidence_access_options", "authorized_investigation",
        ):
            current["context_pack"].pop(key, None)
        readiness = decision.get("conclusion_readiness", {})
        no_support = not any(row.get("eligible_hva_report_refs") for row in readiness.values())
        # An incoming REPORT may first be confirmed by this very request.
        pending = any(row.get("delivery_status") == "UNCONFIRMED"
                      for row in decision.get("verification_reports", ()))
        incoming = current.get("feedback")
        potential_support = (
            isinstance(incoming, dict) and incoming.get("report_ref")
            and incoming.get("coverage") == "FULL_MECHANISM" and incoming.get("status") == "SUPPORTED"
        )
        unavailable = no_support and not pending and not potential_support
        current["required_next_action"] = (
            "No independent support is available for complete. Call respond alone with a grounded "
            "partial diagnosis, or abstain and explain the limits if no substantive finding is possible."
            if unavailable else TERMINAL_TOOL_GUIDANCE
        )
        if policy.get("correction_turn"):
            current["required_next_action"] += " This is the one allowed response correction."
        elif policy.get("response_correction_available"):
            current["required_next_action"] += " One correction is reserved if the response is rejected."
        if "look" in current["available_tools"]:
            current["required_next_action"] += (
                " If you need an exact excerpt, call look alone to restore a confirmed stdout byte range "
                "shown in the Workbench, then cite its evidence_ref."
            )
        if isinstance(issue := current.get("admission_feedback"), dict):
            current["admission_feedback"] = {
                **{key: value for key, value in issue.items()
                   if key not in {"next_step", "resubmission", "next_step_guidance"}},
                "available_responses": ["partial", "abstain"] if unavailable else ["complete", "partial", "abstain"],
                "resubmission": current["required_next_action"],
            }
        return
    current["call_combinations"] = (
        "Up to five independent observe calls may share one response. "
        "Up to five independent look or explore calls and one learn call may accompany one cognition update. "
        "Send respond separately and wait for new references before using them."
        if delivery.allow_pool_batch else
        "Up to five independent observe calls may share one response. Other tools stay one per response."
    )
    current["call_combinations"] += " " + PROPOSAL_CALL_ORDER
    if replanning_paths:
        progress = current["context_pack"].setdefault("investigation_progress", {})
        progress["conditional_paths"] = [
            replanning_paths[name] for name in replanning_paths if name in current["available_tools"]
        ] or ["Use respond if you can offer a grounded partial diagnosis or describe what remains unknown."]
        current["required_next_action"] = (
            "The previous rounds made no observable progress. Choose an applicable investigation path "
            "or use respond to submit the diagnosis or remaining uncertainty the evidence supports."
        )
    if settle_delivery:
        current["required_next_action"] = (
            "The prior action is awaiting confirmed delivery. Continue if this "
            "request supplies new material. Otherwise use a terminal tool."
        )


def _compact_verification_feedback(
    feedback: object,
) -> object:
    if not isinstance(feedback, VerificationReport):
        return feedback
    if feedback.report_ref is not None:
        return report_wire(feedback)
    result = feedback.model_dump(mode="json", exclude_defaults=True, include={
        "goal_id", "assignment_ref", "goal_question", "status", "stop_reason",
        "closing_reason", "interaction_error",
        "unresolved_conditions", "limitations",
        "decision_impact", "agent_reported",
        "reason_codes",
    })
    result["execution_outcome"] = feedback.execution_outcome
    for issue in feedback.reference_issues:
        if issue.code == "STALE_VERIFICATION_HYPOTHESIS":
            result["reference_issue"] = {"field_path": issue.field, "code": issue.code,
                                         "next_step": issue.reference_source}
    return result


def _compact_topology_view(topology: dict) -> None:
    nodes = topology.get("nodes", ())
    node_ids = {to_json(node["object"]): node["id"] for node in nodes}
    edges = topology.get("edges", ())
    for edge in edges:
        for endpoint in ("source", "target"):
            key = f"{endpoint}_object"
            if node_ref := node_ids.get(to_json(edge.get(key))):
                ref_key = f"{endpoint}_node_ref"
                if len(to_json({ref_key: node_ref})) < len(to_json({key: edge[key]})):
                    edge[ref_key] = node_ref
                    edge.pop(key)


class ReadNetworkDiagnosisAction(StrictModel):
    kind: Literal["READ_NETWORK"] = "READ_NETWORK"
    request: DiagnosisReadProposal


class ReadCliDiagnosisAction(StrictModel):
    kind: Literal["READ_CLI"] = "READ_CLI"
    request: CliReadProposal


class InspectEvidenceDiagnosisAction(StrictModel):
    kind: Literal["INSPECT_EVIDENCE"] = "INSPECT_EVIDENCE"
    request: EvidenceAction


class LoadSkillDiagnosisAction(StrictModel):
    kind: Literal["LOAD_SKILL"] = "LOAD_SKILL"
    request: SkillLoadProposal


class DelegateScopingAction(StrictModel):
    """Delegate unresolved structural knowledge needed for a diagnostic decision to Scoping."""

    kind: Literal["DELEGATE_SCOPING"] = "DELEGATE_SCOPING"
    goal: ScopingProposal

class VerificationPremise(StrictModel):
    mode: Literal["premise"]
    question: ProposalText = Field(description="One observable condition whose answer could change the diagnosis.")
    related_hypotheses: tuple[ProposalText, ...] = Field(
        default=(), max_length=4, description="Optional committed hyp: IDs from earlier submissions.",
    )
    purpose: VerificationPurpose = VerificationPurpose.DISCOVER_DEPENDENCY
    causal_scope: CausalScope | None = None


class FullMechanism(StrictModel):
    mode: Literal["full_mechanism"]
    hypothesis: ProposalText = Field(description="One committed hyp: ID returned by the Host.")
    investigation_focus: ProposalText | None = Field(default=None, max_length=600)
    purpose: VerificationPurpose = VerificationPurpose.CONFIRM_MECHANISM


class _VerificationRequest(StrictModel):
    goal: Annotated[VerificationPremise | FullMechanism, Field(discriminator="mode")]
    targets: tuple[InvestigationTarget, ...] = Field(default=(), max_length=4)
    parent_goal_ref: ProposalText | None = Field(
        default=None, max_length=64, description="ID of a previously issued goal in this Case.",
    )
    conclusion_scope: ProposalText | None = None


class VerifyOpenAction(_VerificationRequest):
    """Call alone for independent in-depth investigation. Use premise to check a specific unresolved condition; related_hypotheses is optional. Use full_mechanism to evaluate one whole mechanism by its committed Host-issued hypothesis reference."""

    kind: Literal["VERIFY_OPEN"] = "VERIFY_OPEN"
    expected_decision_impact: ProposalText = Field(
        default="Determine how this result affects the current diagnosis.", max_length=600,
    )
    reference_cues: tuple[ProposalText, ...] = Field(
        default=(), max_length=12,
        description="Optional capture_ref values from the Workbench or Evidence Pool inventory. "
        "An authorized archived capture can be selected before you read it.",
    )
    object_refs: tuple[ProposalText, ...] = Field(
        default=(), max_length=8, description="Investigation selectors from the subject_key of applicable Evidence.",
    )


class ReviseScopeAction(StrictModel):
    kind: Literal["REVISE_SCOPE"] = "REVISE_SCOPE"
    proposed_targets: tuple[InvestigationTarget, ...] = ()
    rationale: ProposalText
    supporting_evidence_refs: tuple[ProposalText, ...] = ()

    @model_validator(mode="after")
    def has_something_to_revise(self) -> Self:
        if not self.proposed_targets:
            raise PydanticCustomError(
                "diagnosis_scope_revision_empty",
                "Supply at least one proposed_targets entry for REVISE_SCOPE.",
                {"field": "proposed_targets"},
            )
        return self

    def to_scope_expansion_request(
        self,
        *,
        request_id: str,
        goal_id: str,
        case_id: str,
        current_scope_ref: str,
        base_revision: int,
    ) -> ScopeExpansionRequest:
        return ScopeExpansionRequest(
            request_id=request_id,
            goal_id=goal_id,
            case_id=case_id,
            current_scope_ref=current_scope_ref,
            base_revision=base_revision,
            proposed_targets=self.proposed_targets,
            rationale=self.rationale,
            supporting_evidence_refs=self.supporting_evidence_refs,
        )


class ConcludeAction(StrictModel):
    """Select the independently supported mechanisms and explain the task symptoms."""

    kind: Literal["CONCLUDE"] = "CONCLUDE"
    summary: Text
    selected: tuple[SelectedMechanism, ...] = Field(min_length=1, max_length=16)
    basis: tuple[DirectBasisRef, ...] = Field(
        min_length=1, max_length=32,
        description="Cite a delivered evidence_ref, substantive evidence_id or Claim ID. Adopt REPORT: IDs in selected[].reports.",
    )
    explained_symptoms: tuple[Text | SymptomExplanation, ...] = Field(
        min_length=1, max_length=32,
        description="For one symptom explain it in text. For multiple symptoms give each Task ID and explanation.",
    )
    alternatives: tuple[AlternativeJudgment, ...] = Field(
        default=(), description="Optional dispositions of committed, unselected hypotheses.",
    )
    contradictions: tuple[ContradictionJudgment, ...] = ()
    limitations: tuple[Text, ...] = Field(default=(), max_length=16)
    unresolved: tuple[Text, ...] = Field(
        default=(), max_length=16,
        description="Remaining conditions that do not prevent explaining the Task symptoms.",
    )


class PartialAction(StrictModel):
    """State an evidence-grounded diagnosis with remaining causal or localization limits."""

    kind: Literal["PARTIAL"] = "PARTIAL"
    summary: Text
    basis: tuple[DirectBasisRef, ...] = Field(
        default=(), max_length=32, description="Cite a delivered evidence_ref, substantive evidence_id or Claim ID.",
    )
    hypotheses: tuple[HypothesisRef, ...] = Field(default=(), max_length=16)
    reports: tuple[ReportRef, ...] = Field(
        default=(), max_length=16, description="Delivered independent reports explicitly adopted as partial findings.",
    )
    unresolved: tuple[Text, ...] = Field(min_length=1, max_length=16)
    limitations: tuple[Text, ...] = Field(default=(), max_length=16)
    follow_up: Text | None = None


class AbstainAction(StrictModel):
    """Stop with an explicit reason and optional material limits."""

    kind: Literal["ABSTAIN"] = "ABSTAIN"
    reason: Text
    limitations: tuple[Text, ...] = Field(default=(), max_length=16)
    unresolved: tuple[Text, ...] = Field(default=(), max_length=8)
    follow_up: Text | None = None


TerminalAction = ConcludeAction | PartialAction | AbstainAction


class CognitionRecorded:
    """Internal marker for a completed cognition tool call."""

    kind = "COGNITION_COMMITTED"


DiagnosisAction = Annotated[
    ReadNetworkDiagnosisAction
    | ReadCliDiagnosisAction
    | InspectEvidenceDiagnosisAction
    | LoadSkillDiagnosisAction
    | DelegateScopingAction
    | ReviseScopeAction
    | VerifyOpenAction
    | TerminalAction,
    Field(discriminator="kind"),
]

_NEXT_ACTION_BY_KIND = {
    "VERIFY_OPEN": NextAction.VERIFY,
    "REVISE_SCOPE": NextAction.REVISE_SCOPE,
    "READ_NETWORK": NextAction.READ_NETWORK,
    "READ_CLI": NextAction.READ_CLI,
    "LOAD_SKILL": NextAction.LOAD_SKILL,
    "INSPECT_EVIDENCE": NextAction.INSPECT_EVIDENCE,
    "DELEGATE_SCOPING": NextAction.DELEGATE_SCOPING,
    "CONCLUDE": NextAction.NONE,
    "PARTIAL": NextAction.NONE,
    "ABSTAIN": NextAction.NONE,
}


class _DiagnosisTurnBase(StrictModel):
    action: DiagnosisAction

    @property
    def next_action(self) -> NextAction:
        return _NEXT_ACTION_BY_KIND[self.action.kind]

    @property
    def decision(self) -> DiagnosisDecision:
        if isinstance(self.action, ConcludeAction):
            return DiagnosisDecision.CONCLUDE
        if isinstance(self.action, PartialAction):
            return DiagnosisDecision.PARTIAL
        if isinstance(self.action, AbstainAction):
            return DiagnosisDecision.ABSTAIN
        return DiagnosisDecision.CONTINUE

    @property
    def stop_reason(self) -> str | None:
        return self.action.reason if isinstance(self.action, AbstainAction) else None


class DiagnosisTurn(_DiagnosisTurnBase):
    """Host-resolved diagnosis turn after binding hypothesis updates."""

    decision_proposal: DiagnosisDecisionProposal | None = None
    verification_goal: VerificationGoalProposal | None = None


class DiagnosisProposal(_DiagnosisTurnBase):
    """Structured proposals used by the Host and deterministic model fixtures."""


VerifyHypothesis = Callable[[VerifyOpenAction], Awaitable[VerificationReport]]
ReviewScope = Callable[[ScopeExpansionRequest], Awaitable[str]]
ReviewTurn = Callable[[DiagnosisAction | DiagnosisProposal, int, str | None], JsonValue | None]


@dataclass(frozen=True, slots=True)
class DiagnosisStop:
    code: str
    reason: str
    decision: DiagnosisDecision | None = None
    failure_stage: str | None = None
    interaction_error: str | None = None
    trigger: str | None = None
    terminal_response: Literal["rejected", "unavailable", "not_attempted"] = "not_attempted"
    secondary_causes: tuple[str, ...] = ()
    terminal_action: str | None = None


MAX_CONSECUTIVE_REJECTIONS = 6


class GeneralDiagnosisAgent:
    def __init__(
        self, model: StructuredModel, *, max_turns: int | None = None,
        first_action_batch: bool = True,
        capabilities: CapabilityRegistry | None = None,
    ) -> None:
        self._model = model
        definition = AgentRoleRegistry.from_package().get("diagnosis.general")
        self._instructions = definition.instructions
        self._max_turns = definition.max_turns if max_turns is None else max_turns
        self._first_action_batch = first_action_batch
        self._capabilities = capabilities

    async def run(
        self,
        *,
        context_pack: Callable[[], ContextPack],
        verify_hypothesis: Callable[[object], Awaitable[object]] | None = None,
        can_disclose_report: Callable[[VerificationReport], bool] = lambda _: True,
        revise_scope: ReviewScope,
        review_turn: ReviewTurn,
        required_stop: Callable[[], str | None],
        settlement_calls: Callable[[], int] = lambda: 0,
        begin_settlement: Callable[[], None] = lambda: None,
        replanning_paths: Callable[[ContextPack], dict[str, str]] = lambda _: {},
        awaiting_progress_delivery: Callable[[], bool] = lambda: False,
        read_network: Callable[[DiagnosisReadProposal], Awaitable[None]] | None = None,
        read_cli: Callable[[CliReadProposal], Awaitable[None]] | None = None,
        load_skill: Callable[[SkillLoadProposal], str | None] | None = None,
        inspect_evidence: Callable[[EvidenceAction], None] | None = None,
        delegate_scoping: Callable[[ScopingProposal], Awaitable[ScopingResult]] | None = None,
        evidence_input: Callable[[], dict[str, JsonValue] | None] = lambda: None,
        evidence_delivered: Callable[[dict, str, tuple[dict, ...]], None] = lambda *_: None,
        evidence_prepare: Callable[[dict, str, Callable[[dict], bool], list[dict]], dict] | None = None,
        evidence_dispatch: Callable[[dict, str, tuple[dict, ...]], None] = lambda *_: None,
        evidence_release: Callable[[], None] | None = None,
        evidence_transport_rejected: Callable[[str], None] | None = None,
        execute_pool_batch: Callable[
            [tuple[tuple[str, str, InspectEvidenceDiagnosisAction | LoadSkillDiagnosisAction], ...],
             int, str, Callable[[dict, dict | None], None]], list[dict]
        ] | None = None,
        execute_observe_batch: Callable[
            [tuple[tuple[str, str, ReadNetworkDiagnosisAction | ReadCliDiagnosisAction], ...],
             int, str, Callable[[dict, dict | None], None]], Awaitable[list[dict]]
        ] | None = None,
        finish_action_batch: Callable[[str, list[dict]], None] = lambda *_: None,
        review_reasoning: Callable[
            [ProposeHypotheses | ReviseHypothesis | SubmitClaims,
             int, str | None, tuple[str, str], bool],
            tuple[dict[str, str], JsonValue | None],
        ] | None = None,
        review_native_decision: Callable[
            [TerminalAction, int, str | None, tuple[str, str]],
            JsonValue | None,
        ] | None = None,
        review_native_action: Callable[
            [DiagnosisAction, int, str | None, tuple[str, str]], JsonValue | None
        ] | None = None,
        reasoning_receipt: Callable[[], dict[str, JsonValue]] = dict,
        action_receipt: Callable[[DiagnosisAction], dict[str, JsonValue]] = lambda _: {},
        committed_hypothesis_refs: Callable[[], list[str]] = list,
        model_input: Callable[[ContextPack], dict] | None = None,
        record_correction: Callable[[dict[str, JsonValue]], None] = lambda _: None,
        record_tool_arguments: Callable[[dict[str, JsonValue]], None] = lambda _: None,
        record_tool_batch: Callable[[dict[str, JsonValue]], None] = lambda _: None,
        authorize_wire: Callable[[], None] | None = None,
        annotate_wire: Callable[[dict, tuple[dict, ...]], None] | None = None,
        authorize_wire_material: Callable[[dict, tuple[dict, ...]], None] | None = None,
        delivery_actor: str | None = None,
        bind_history: Callable[[dict, tuple[dict, ...]], Callable[[], None]] | None = None,
        bind_recall_history: Callable[[Callable[[], tuple[NativeHistoryBatch, ...]]], None] | None = None,
        record_interaction: Callable[[str, dict], None] = lambda *_: None,
    ) -> DiagnosisStop:
        native = getattr(self._model, "supports_native_tools", None)
        if native is None:
            native = callable(getattr(self._model, "propose_tools", None))
        native_exchange: list[dict] = []
        history: list[NativeHistoryBatch] = []
        if bind_recall_history is not None:
            bind_recall_history(lambda: tuple(history))
        history_dependencies: dict[str, dict[tuple[str, str], Callable[[], None]]] = {}
        producing_invocation: str | None = None
        proposal_dependencies: dict[tuple[str, str], Callable[[], None]] = {}
        archive = getattr(self._model, "grouped_interaction_archive", lambda *_: None)(
            "diagnosis.general", delivery_actor,
        ) if native and delivery_actor else None

        def archive_frame(kind: str, invocation: str, message: dict, **extra) -> dict:
            if archive is None:
                return {}
            binding = {"invocation": invocation, "role": "diagnosis.general", "actor": delivery_actor, **extra}
            record = archive.append(kind, binding, message)
            record_interaction("diagnosis_interaction_" + kind, {**binding, "record": record})
            if record.get("status") not in {"SAVED", "SAVED_WITH_OMISSION"}:
                raise ModelCallFailed(
                    "DIAGNOSIS_INTERACTION_ARCHIVE_FAILED", stage="HOST_EXECUTION",
                )
            return record

        def verify_dependencies(dependencies: dict[tuple[str, str], Callable[[], None]]) -> None:
            for check in dependencies.values():
                check()
        feedback: str | None = None
        admission_feedback: JsonValue | None = None
        correction: dict[str, JsonValue] | None = None
        repeat_counts: Counter[tuple[str | None, frozenset[str]]] = Counter()
        consecutive_rejections = 0
        last_admission_error = None
        rejected_terminal_action = None
        settlement_trigger: str | None = None
        settlement_restore_attempted = False
        settlement_response_attempts = 0
        case_calls = getattr(self._model, "remaining_calls", lambda: None)
        role_call_limit = getattr(self._model, "role_call_limit", lambda _: None)

        def remaining_calls(at_revision: int) -> int:
            local, limit = case_calls(), role_call_limit("diagnosis.general")
            bounds = [self._max_turns - at_revision]
            if local is not None:
                bounds.append(local + settlement_calls())
            if limit is not None:
                bounds.append(limit)
            return max(0, min(bounds))

        def settlement_policy(payload: dict, at_revision: int) -> None:
            if not payload["final_turn"]:
                return
            left = min(remaining_calls(at_revision), payload["remaining_llm_calls"])
            if remaining_seconds() == 0:
                left = 0
            payload["settlement"] = {
                "response_correction_available": left >= 2 and settlement_response_attempts == 0,
                "correction_turn": settlement_response_attempts == 1,
                "may_restore_missing_range": (
                    left >= 3 and not settlement_restore_attempted and settlement_response_attempts == 0
                ),
            }

        remaining_seconds = getattr(self._model, "remaining_seconds", lambda: None)
        replanning = False
        settle_delivery = False

        def reject(
            revision: int, details: tuple[dict[str, JsonValue], ...], reason: str,
            stop_code: str | None, *, action_kind: str | None = None,
            candidate_key: str | None = None,
        ) -> DiagnosisStop | None:
            nonlocal consecutive_rejections, correction, admission_feedback, settlement_trigger
            nonlocal last_admission_error, rejected_terminal_action
            remaining = remaining_calls(revision + 1)
            responding = action_kind in {"RESPOND", "CONCLUDE", "PARTIAL", "ABSTAIN"}
            interaction_error = str(
                details[0].get("code") or details[0].get("error_type") or "TERMINAL_ACTION_REJECTED"
            )
            last_admission_error = interaction_error
            if stop_code is not None:
                if responding:
                    rejected_terminal_action = action_kind
                settlement_trigger = stop_code
                retryable = (
                    remaining > 0 and remaining_seconds() != 0
                    and all(item.get("retryable") is not False for item in details)
                    and (responding and settlement_response_attempts == 1
                         or action_kind == "INSPECT_EVIDENCE" and settlement_restore_attempted
                         and settlement_response_attempts == 0)
                )
                correction = {
                    "diagnosis_revision": revision, "phase": "TERMINAL",
                    "retryable": retryable, "remaining_llm_calls": remaining,
                    "detail": list(details),
                    "next_action": "respond" if retryable else None,
                    "remaining_corrections": int(retryable and responding),
                }
                record_correction(correction)
                if retryable:
                    return None
                if responding and settlement_response_attempts > 1:
                    code = "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"
                elif stop_code == "LLM_LAST_CALL" and remaining == 0:
                    code = exhausted_calls()
                else:
                    code = stop_code
                return DiagnosisStop(
                    code, reason, trigger=stop_code,
                    terminal_response="rejected" if responding else "not_attempted",
                    interaction_error=interaction_error, terminal_action=rejected_terminal_action,
                )
            mechanical = tuple(item for item in details if item.get("responsibility", "AGENT") == "AGENT")
            if not mechanical:
                # A non-native abstention has no alternate tool or arguments to repair.
                if not native and action_kind == "ABSTAIN" and all(
                    item.get("responsibility") == "HOST" and item.get("retryable") is False
                    for item in details
                ):
                    record_correction({
                        "diagnosis_revision": revision, "detail": list(details),
                        "consecutive_rejections": consecutive_rejections,
                        "remaining_corrections": 0, "retryable": False,
                    })
                    return DiagnosisStop("DIAGNOSIS_HOST_ADMISSION_FAILED", reason)
                # Preserve the existing correction budget and ordinary investigation menu.
                correction = {
                    "diagnosis_revision": revision, "detail": list(details),
                    "consecutive_rejections": consecutive_rejections,
                    "remaining_corrections": MAX_CONSECUTIVE_REJECTIONS - consecutive_rejections,
                    "remaining_llm_calls": remaining, "retryable": False,
                    "next_action": "Choose an available investigation or a supported response.",
                }
                record_correction(correction)
                return None
            consecutive_rejections += 1
            signature = frozenset(
                dumps([action_kind, candidate_key, *(item.get(key) for key in (
                    "stage", "error_type", "constraint",
                    "hypothesis_ref", "value",
                )), item.get("signature_path", item.get("field_path")), [
                    (entry.get("field_path"), entry.get("invalid_refs"))
                    for entry in (item.get("invalid_fields") or []) if isinstance(entry, dict)
                ]], sort_keys=True)
                for item in mechanical
            )
            failure = (action_kind, signature)
            prior_repeats = repeat_counts[failure]
            repeat_counts[failure] += 1
            # Recoverable HOST_ADMISSION action rejections (except ABSTAIN, which has no
            # pivot target) allow a 2nd attempt / explicit action-switch warning before aborting.
            max_repeats = (
                2
                if action_kind is not None
                and action_kind != "ABSTAIN"
                and all(item.get("stage") == "HOST_ADMISSION" for item in details)
                else 1
            )
            repeated = prior_repeats >= max_repeats
            reference_retry = action_kind == CognitionRecorded.kind and any(
                item.get("invalid_refs") and item.get("stage") == "HOST_ADMISSION" for item in details
            )
            exhausted = (repeated and not reference_retry
                         or consecutive_rejections >= MAX_CONSECUTIVE_REJECTIONS)
            recovery_call = replanning or settle_delivery
            closing = (
                stop_code is None and native and (exhausted or recovery_call)
                and remaining is not None
                and remaining > 0 and revision + 1 < self._max_turns
            )
            retryable = (
                not recovery_call and (not repeated or reference_retry)
                and consecutive_rejections < MAX_CONSECUTIVE_REJECTIONS
                and remaining != 0
                and all(item.get("retryable", True) is not False for item in details)
            )
            action_blocked = retryable and max_repeats > 1 and prior_repeats >= 1
            correction = {
                "diagnosis_revision": revision,
                "consecutive_rejections": consecutive_rejections,
                "repeated": repeated,
                **({"same_reference_attempts": prior_repeats + 1} if reference_retry else {}),
                "retryable": retryable,
                "remaining_corrections": max(
                    0, MAX_CONSECUTIVE_REJECTIONS - consecutive_rejections,
                ) if retryable else 0,
                "remaining_llm_calls": remaining,
                **({"closing_reason": "NO_PROGRESS" if recovery_call else
                    "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"} if closing else {}),
                "detail": list(details),
            }
            if action_blocked and action_kind is not None and not responding:
                outcome_label = "ACTION_BLOCKED_ON_CURRENT_STATE"
                correction["action_outcome"] = outcome_label
                correction["blocked_action"] = action_kind
                if isinstance(admission_feedback, dict):
                    code = str(admission_feedback.get("code", "REJECTED"))
                    admission_feedback = {
                        **admission_feedback,
                        "action_outcome": outcome_label,
                        "blocked_action": action_kind,
                        "next_step_guidance": (
                            f"The submitted {action_kind} failed repeatedly ({code}). "
                            "Change the candidate or obtain the missing support. "
                            "Choose another available action or ABSTAIN if needed."
                        ),
                    }
            record_correction(correction)
            if retryable:
                return None
            if closing:
                settlement_trigger = str(correction["closing_reason"])
                return None
            if exhausted:
                return DiagnosisStop("DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED", reason,
                                     trigger=stop_code,
                                     terminal_response="rejected" if responding else "not_attempted",
                                     interaction_error=interaction_error)
            if remaining == 0:
                return DiagnosisStop(exhausted_calls(), reason,
                                     trigger=stop_code, terminal_response="rejected" if responding else "unavailable")
            return DiagnosisStop("DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED", reason)

        def exhausted_calls() -> str:
            local = case_calls()
            if role_call_limit("diagnosis.general") == 0 and (local is None or local + settlement_calls() > 0):
                return "GDA_ROLE_CALL_LIMIT"
            return "LLM_CALL_BUDGET_EXHAUSTED"

        for revision in range(self._max_turns):
            if native and delivery_actor and (
                archive is None or not all(archive.room())
            ):
                return DiagnosisStop(
                    "DIAGNOSIS_INTERACTION_ARCHIVE_UNAVAILABLE",
                    "The private interaction record is unavailable.",
                    failure_stage="HOST_DISPATCH",
                )
            pack = context_pack()
            stop_code = settlement_trigger or required_stop()
            if stop_code is None and revision == self._max_turns - 1:
                stop_code = "SUPERVISOR_TURN_LIMIT"
            remaining = remaining_calls(revision)
            if remaining == 0:
                return DiagnosisStop(exhausted_calls(), "No GDA model calls remain.",
                                     trigger=stop_code, terminal_response="unavailable")
            seconds = remaining_seconds()
            if seconds == 0:
                return DiagnosisStop("LLM_CASE_DEADLINE", "Diagnosis deadline reached.",
                                     trigger=stop_code, terminal_response="unavailable")
            if (remaining == 1 or case_calls() == 0) and stop_code is None:
                stop_code = "LLM_LAST_CALL"
            awaiting_material = awaiting_progress_delivery()
            settle_delivery = (
                settlement_trigger is None and stop_code == "NO_PROGRESS"
                and remaining is not None and remaining >= 2 and revision + 1 < self._max_turns
                and awaiting_material
            )
            replanning_slot = (
                settlement_trigger is None
                and remaining is not None and remaining >= 2 and revision + 1 < self._max_turns
            )
            paths = (
                replanning_paths(pack)
                if replanning_slot and stop_code == "NO_PROGRESS" and not settle_delivery else {}
            )
            replanning = bool(paths)
            if replanning or settle_delivery:
                stop_code = None
            if stop_code is not None:
                begin_settlement()
                settlement_trigger = stop_code
            invocation = f"diagnosis:{revision}"
            evidence_feedback = evidence_input()
            recalled_invocations = {
                row["invocation"] for row in (evidence_feedback or {}).get("interactions", ())
            } if (evidence_feedback or {}).get("operation") == "recall" else set()
            if evidence_feedback is not None:
                pack = pack.model_copy(update={"evidence_access_feedback": evidence_feedback})
            received: dict | None = None
            calls: list[dict] = []
            terminal_native_tool = None
            try:
                hidden_report = (
                    isinstance(feedback, VerificationReport) and feedback.report_ref is not None
                    and not can_disclose_report(feedback)
                )
                if hidden_report:
                    # The previous native verify receipt must not bypass filtering
                    # the current report body. Keep only its action acknowledgement.
                    for index, message in enumerate(native_exchange):
                        if message["role"] == "tool" and (
                            loads(message["content"]).get("report_ref") == feedback.report_ref
                        ):
                            native_exchange[index] = {**message, "content": to_json({
                                "status": "admitted", "executed": True, "committed": True,
                            }).decode()}
                payload = {
                        "remaining_llm_calls": remaining,
                        "remaining_case_seconds": seconds,
                        "remaining_supervisor_turns": self._max_turns - revision,
                        "context_pack": model_input(pack) if model_input else project_workbench(
                            pack.model_dump(
                                mode="json", exclude_defaults=True,
                                exclude={"epistemic_state": {"hypotheses": {"__all__": {"revisions"}}}},
                            )
                        ),
                        "diagnosis_revision": revision,
                        "final_turn": stop_code is not None,
                        **({"replanning": True} if replanning else {}),
                        "required_stop": stop_code,
                        "feedback": ({
                            "goal_id": feedback.goal_id,
                            "assignment_ref": feedback.assignment_ref,
                            "execution_outcome": feedback.execution_outcome,
                            "stop_reason": "VERIFICATION_REPORT_DISCLOSURE_UNPROVEN",
                        } if hidden_report else feedback),
                        "admission_feedback": admission_feedback,
                        "admission_correction": correction,
                        "committed_hypothesis_refs": committed_hypothesis_refs(),
                    }
                settlement_policy(payload, revision)
                project = getattr(self._model, "project_payload", lambda value: value)
                managed = getattr(self._model, "manages_model_delivery", False)
                tools: list[dict] = []
                previous = tuple(deepcopy(native_exchange))
                previous_invocation = producing_invocation
                previous_dependencies = dict(proposal_dependencies)
                if previous and previous_invocation and bind_history is not None:
                    previous_dependencies["outcome", previous_invocation] = bind_history(
                        {"history_assistant": previous[0]},
                        tuple(loads(item["content"]) for item in previous[1:]),
                    )
                response_dependencies: dict[tuple[str, str], Callable[[], None]] = {}
                sent_current: tuple[dict, ...] = ()

                def on_sent(actual: Sequence[dict]) -> None:
                    nonlocal sent_current
                    current, results = delivery.current_material(actual)
                    current_wire = delivery.current_wire_results(actual)
                    sent_current = tuple(deepcopy(actual[-len(current_wire) - 2:-1])) if current_wire else ()
                    response_dependencies.clear()
                    for old in delivery.sent_history(actual):
                        response_dependencies.update(history_dependencies[old.invocation])
                    if sent_current and previous_invocation:
                        archive_frame(
                            "tools_sent", previous_invocation, {"messages": list(current_wire)},
                            sent_invocation=delivery.invocation,
                        )
                        response_dependencies.update(previous_dependencies)
                    if bind_history is not None:
                        response_dependencies["input", delivery.invocation] = bind_history(current, results)
                    lookup = current.get("context_pack", {}).get("evidence_access_feedback") or {}
                    if lookup.get("operation") == "recall":
                        for item in lookup.get("interactions", ()):
                            response_dependencies.update(history_dependencies[item["invocation"]])

                def on_response(message: dict) -> None:
                    nonlocal received
                    public = {key: value for key, value in message.items()
                              if key in {"role", "content", "tool_calls", "refusal", "name"}}
                    saved = archive_frame("assistant_received", delivery.invocation, public)
                    received = {key: value for key, value in public.items()
                                if key not in saved.get("omitted_fields", ())}

                def prepare(
                    wire: object, fits: Callable[[object], bool], *,
                    awaiting: bool = awaiting_material, request_pack: ContextPack = pack,
                    request_tools: list[dict] = tools,
                ) -> object:
                    nonlocal stop_code, paths, replanning, settle_delivery, settlement_trigger
                    assert evidence_prepare is not None
                    if isinstance(wire, list):
                        tool_payloads = {
                            index: loads(message["content"]) for index, message in enumerate(wire)
                            if message["role"] == "tool"
                        }

                        def encode(current: dict) -> list:
                            messages = list(wire)
                            for index, result in tool_payloads.items():
                                messages[index] = {**wire[index], "content": to_json(project(result)).decode()}
                            messages[-1] = {**wire[-1], "content": to_json(project(current)).decode()}
                            return messages

                        def fits_current(candidate: dict) -> bool:
                            if candidate["final_turn"] or candidate.get("replanning"):
                                _expose_native_actions(candidate, delivery, request_tools,
                                                       replanning_paths=paths, settle_delivery=False)
                            return fits(encode(candidate))

                        incoming = loads(wire[-1]["content"])
                        if incoming["final_turn"]:
                            incoming["remaining_llm_calls"] = remaining_calls(revision)
                            incoming["remaining_case_seconds"] = remaining_seconds()
                            settlement_policy(incoming, revision)
                        current = evidence_prepare(
                            incoming, delivery.invocation,
                            fits_current, list(tool_payloads.values()),
                        )
                        if awaiting and not awaiting_progress_delivery() and not stop_code:
                            # The real selection found no deliverable Assignment material.
                            # Apply the original stop/recovery rule before sending any request.
                            settle_delivery = False
                            stop_code = required_stop()
                            if (stop_code == "NO_PROGRESS" and replanning_slot
                                    and (paths := replanning_paths(request_pack))):
                                replanning = current["replanning"] = True
                                stop_code = None
                            if stop_code:
                                begin_settlement()
                                settlement_trigger = stop_code
                                current = {
                                    **loads(wire[-1]["content"]),
                                    "final_turn": True, "required_stop": stop_code,
                                }
                                settlement_policy(current, revision)
                                for index in tool_payloads:
                                    tool_payloads[index] = loads(wire[index]["content"])
                                current = evidence_prepare(
                                    current, delivery.invocation, fits_current, list(tool_payloads.values()),
                                )
                            _expose_native_actions(
                                current,
                                delivery,
                                request_tools,
                                replanning_paths=paths,
                                settle_delivery=settle_delivery,
                            )
                        if current["final_turn"]:
                            _expose_native_actions(current, delivery, request_tools,
                                                   settle_delivery=False)
                        return encode(current)
                    assert isinstance(wire, dict)
                    return project(evidence_prepare(
                        wire, delivery.invocation, lambda candidate: fits(project(candidate)), [],
                    ))

                def confirm(current: dict, results: tuple[dict, ...], call_id: str) -> None:
                    nonlocal feedback
                    evidence_delivered(current, call_id, results)
                    if native and previous and previous_invocation and bind_history is not None:
                        frames = sent_current or previous
                        dependencies = dict(previous_dependencies)
                        if sent_current:
                            # The single-lookup path and the Verify dispatch also use
                            # the current Workbench for the authorized result body.
                            # Attach that exact confirmed view only to the historical
                            # projection; the saved tools_sent frame stays unchanged.
                            proof_results = results
                            if len(frames) == 2:
                                name = frames[0]["tool_calls"][0]["function"]["name"]
                                data = loads(frames[1]["content"])
                                if name == "look" and (
                                    "evidence_access_feedback" not in data
                                    and isinstance(lookup := current.get("context_pack", {}).get(
                                        "evidence_access_feedback"
                                    ), dict)
                                ):
                                    data["evidence_access_feedback"] = lookup
                                    proof_results = ({**results[0], "evidence_access_feedback": lookup},)
                                elif name == "verify" and isinstance(report := current.get("feedback"), dict):
                                    if report.get("report_ref") == data.get("report_ref"):
                                        data["verification_feedback"] = report
                                        proof_results = ({**results[0], "verification_feedback": report},)
                                frames = (frames[0], {**frames[1], "content": to_json(data).decode()})
                            dependencies["delivery", previous_invocation] = bind_history(
                                {"history_assistant": frames[0]},
                                proof_results,
                            )
                        history_dependencies[previous_invocation] = dependencies
                        history.append(NativeHistoryBatch(
                            previous_invocation, frames,
                            lambda dependencies=dependencies: verify_dependencies(dependencies),
                            actor=delivery_actor,
                        ))
                    sent = current.get("feedback")
                    if isinstance(feedback, VerificationReport) and isinstance(sent, dict):
                        if (
                            sent.get("goal_id") == feedback.goal_id if (
                                not feedback.report_ref
                                or sent.get("stop_reason") == "VERIFICATION_REPORT_DISCLOSURE_UNPROVEN"
                            ) else report_matches_delivery(feedback, sent)
                        ):
                            feedback = None

                pool_calls = ()
                observe_calls = ()
                reasoning_call = None
                receipts = {}
                selected_index = 0
                recorded_outcomes: set[str] = set()

                def save_result(result: dict, detached: dict | None = None) -> None:
                    call_id = result["call_id"]
                    if call_id in recorded_outcomes:
                        return
                    index = next(i for i, call in enumerate(calls) if call["id"] == call_id)
                    message = tool_result(call_id, result)
                    if detached is not None:
                        message["detached_feedback"] = {
                            **{key: value for key, value in detached.items() if key != "windows"},
                            "window_source_refs": [
                                {key: value for key, value in window.items() if key != "text"}
                                for window in detached.get("windows", ())
                            ],
                        }
                    archive_frame("tool_outcome", delivery.invocation, message, submission_index=index)
                    recorded_outcomes.add(call_id)

                def save_message(index: int) -> None:
                    if native_exchange:
                        msg = native_exchange[index + 1]
                        call = calls[index]
                        save_result({"call_id": call["id"], "tool": call["function"]["name"],
                                     **loads(msg["content"])})

                def check_dispatch_material(current: dict, results: tuple[dict, ...]) -> None:
                    if remaining_seconds() == 0:
                        raise ModelCallFailed("LLM_CASE_DEADLINE", stage="HOST_DISPATCH")
                    if (left := remaining_calls(revision)) == 0:
                        raise ModelCallFailed(exhausted_calls(), stage="HOST_DISPATCH")
                    limits = current.get("settlement") or {}
                    if ((limits.get("response_correction_available") and left < 2)
                            or (current.get("settlement_restore_available") and left < 3)):
                        raise ModelCallFailed("SETTLEMENT_RESOURCE_CHANGED", stage="HOST_DISPATCH")
                    if authorize_wire_material is not None:
                        authorize_wire_material(current, results)

                delivery = ModelDelivery(
                    "diagnosis.general", invocation, confirm,
                    allow_pool_batch=(
                        self._first_action_batch and execute_pool_batch is not None and stop_code is None
                    ),
                    max_retries=0 if replanning or settle_delivery else None,
                    retry_available=lambda: remaining_calls(revision) > 0 and remaining_seconds() != 0,
                    prepare=prepare if evidence_prepare is not None else None,
                    on_dispatch=lambda current, results, call_id: evidence_dispatch(current, call_id, results),
                    on_release=evidence_release,
                    on_transport_rejection=evidence_transport_rejected,
                    authorize_wire=authorize_wire, annotate=annotate_wire, validate_material=check_dispatch_material,
                    actor=delivery_actor,
                    history=(
                        tuple(row for row in history if row.invocation not in recalled_invocations)
                        if native else None
                    ),
                    current_tool_ids=tuple(item["tool_call_id"] for item in previous[1:]) if native else None,
                    authorize_current=(
                        (lambda: verify_dependencies(previous_dependencies)) if previous else None
                    ),
                    on_response=on_response if native else None,
                    on_sent=on_sent if native else None,
                )

                def retry(
                    wire: object, attempt: int, dispatch: ModelDelivery = delivery,
                    base: str = invocation, request_tools: list[dict] = tools,
                ) -> object:
                    nonlocal stop_code, settlement_trigger
                    dispatch.invocation = f"{base}:retry:{attempt}"
                    if not isinstance(wire, list):
                        return wire
                    current = loads(wire[-1]["content"])
                    calls_left = remaining_calls(revision)
                    current["remaining_llm_calls"] = calls_left
                    current["remaining_case_seconds"] = remaining_seconds()
                    if (calls_left == 1 or case_calls() == 0) and stop_code is None:
                        stop_code = "LLM_LAST_CALL"
                        settlement_trigger = stop_code
                        begin_settlement()
                        dispatch.allow_pool_batch = False
                        current.update(
                            final_turn=True, required_stop=stop_code,
                            execution_phase="TERMINAL_ONLY",
                            required_next_action=TERMINAL_TOOL_GUIDANCE,
                        )
                        current.pop("call_combinations", None)
                    settlement_policy(current, revision)
                    if not current.get("settlement", {}).get("may_restore_missing_range"):
                        current.pop("settlement_restore_available", None)
                    # The retried payload carries its investigation guidance from preparation.
                    _expose_native_actions(current, dispatch, request_tools,
                                           settle_delivery=False)
                    return [*wire[:-1], {**wire[-1], "content": to_json(current).decode()}]

                if evidence_prepare is not None:
                    delivery.retry = retry
                if native:
                    from anthill.diagnosis.agents.native_tools import OBSERVE_BATCH_LIMIT
                    from anthill.diagnosis.general_diagnosis.native_tools import (
                        POOL_BATCH_LIMIT,
                        diagnosis_native_actions,
                        independent_lookup,
                    )
                    _compact_topology_view(payload["context_pack"].get("topology", {}))
                    payload["feedback"] = _compact_verification_feedback(payload["feedback"])
                    if isinstance(pending := payload["feedback"], dict) and pending.get("report_ref"):
                        view = payload["context_pack"]
                        view["verification_reports"] = [
                            report for report in view.get("verification_reports", ())
                            if report["report_ref"] != pending["report_ref"]
                        ]
                    _expose_native_actions(payload, delivery, tools, replanning_paths=paths,
                                           settle_delivery=settle_delivery)
                    current_message = {"role": "user", "content": to_json(project(payload)).decode()}
                    messages = [*previous, current_message]
                    if not managed:
                        messages = delivery.prepare_native_current(messages)
                        if delivery.prepare is not None:
                            messages = delivery.prepare(messages, lambda _: True)
                        messages = delivery.render(messages)
                        delivery.check_wire_authority(messages)
                        delivery.record_wire(messages)
                        delivery.dispatch(messages)
                    message = await invoke_with_delivery(
                        self._model.propose_tools(
                            "diagnosis.general", self._instructions, messages, tools,
                        ),
                        delivery, messages, managed=managed, native=True,
                    )
                    native_exchange = []
                    if received is None:
                        delivery.record_response(message)
                    assert received is not None
                    message = received
                    producing_invocation = delivery.invocation
                    proposal_dependencies = dict(response_dependencies)
                    from anthill.diagnosis.agents.native_tools import (
                        skipped_native_calls,
                        tool_calls,
                    )
                    calls = tool_calls(message)
                    if stop_code is not None and len(calls) == 1:
                        tool = calls[0]["function"]["name"]
                        if tool in {row["function"]["name"] for row in tools}:
                            if tool == "respond":
                                settlement_response_attempts += 1
                                terminal_native_tool = "RESPOND"
                            elif tool == "look":
                                settlement_restore_attempted = True
                                terminal_native_tool = "INSPECT_EVIDENCE"
                    try:
                        actions = diagnosis_native_actions(
                            calls, tools, resolve_material=delivery.resolve_material,
                            audit=lambda data, dispatch=delivery: record_tool_arguments({
                                "invocation": dispatch.invocation, **data,
                            }), first_action=self._first_action_batch,
                            case_id=pack.case_id, capabilities=self._capabilities,
                            allow_pool_queries=delivery.allow_pool_batch,
                            rejected=receipts,
                        )
                    except ModelCallFailed as exc:
                        rejected = [receipts.get(call["id"]) or {
                            "call_id": call["id"], **error_result(exc, tool=call["function"]["name"]),
                        } for call in calls]
                        native_exchange = [message, *(tool_result(row["call_id"], row) for row in rejected)]
                        for row in rejected:
                            save_result(row)
                        raise
                    if stop_code is None and awaiting_material and not replanning and (
                        delivery_stop := required_stop()
                    ) is not None:
                        # Confirmation can settle pending progress after the model has
                        # already seen the investigation menu. Preserve that distinction.
                        if any(action is not None and not isinstance(action, (ConcludeAction, PartialAction, AbstainAction))
                               for action in actions):
                            results = [
                                receipts.get(call["id"]) or {
                                    "call_id": call["id"], "tool": call["function"]["name"],
                                    "status": "SKIPPED", "executed": False, "code": delivery_stop,
                                }
                                for call in calls
                            ]
                            record_tool_batch({
                                "role": "diagnosis.general", "invocation": delivery.invocation,
                                "response_calls": len(calls), "executed": 0, "results": results,
                            })
                            native_exchange = [
                                message,
                                *(tool_result(row["call_id"], row) for row in results),
                            ]
                            for row in results:
                                save_result(row)
                            admission_feedback = correction = None
                            continue
                        stop_code = delivery_stop
                    pool = []
                    observes = []
                    valid_indices = [index for index, action in enumerate(actions) if action is not None]
                    for index, (call, action) in enumerate(zip(calls, actions, strict=True)):
                        if action is None:
                            continue
                        call_id, name = call["id"], call["function"]["name"]
                        if isinstance(action, (ProposeHypotheses, ReviseHypothesis, SubmitClaims)):
                            reasoning_call = index, call_id, action
                        elif independent_lookup(action):
                            pool.append((call_id, name, action))
                        elif isinstance(action, (ReadCliDiagnosisAction, ReadNetworkDiagnosisAction)):
                            observes.append((call_id, name, action))
                    observe_calls = ()
                    if (
                        observes
                        and execute_observe_batch is not None
                        and stop_code is None
                        and reasoning_call is None
                        and (not pool or delivery.allow_pool_batch)
                    ):
                        selected = []
                        for call_id, name, action in observes:
                            if len(selected) < OBSERVE_BATCH_LIMIT:
                                selected.append((call_id, name, action))
                            else:
                                receipts[call_id] = {
                                    "call_id": call_id, "tool": name, "status": "SKIPPED",
                                    "executed": False, "code": "OBSERVE_BATCH_LIMIT",
                                }
                        observe_calls = tuple(selected)
                    if (
                        pool and delivery.allow_pool_batch
                        and (
                            (reasoning_call is None and (len(pool) > 1 or observe_calls))
                            or (
                                reasoning_call is not None
                                and not observes
                                and len(pool) + 1 == len(valid_indices)
                            )
                        )
                    ):
                        selected = []
                        available = {"look": POOL_BATCH_LIMIT, "learn": 1}
                        for call_id, name, action in pool:
                            limit = "learn" if isinstance(action, LoadSkillDiagnosisAction) else "look"
                            if available[limit]:
                                available[limit] -= 1
                                selected.append((call_id, name, action))
                            else:
                                receipts[call_id] = {
                                    "call_id": call_id, "tool": name, "status": "SKIPPED",
                                    "executed": False, "code": "POOL_BATCH_LIMIT",
                                }
                        pool_calls = tuple(selected)
                    if pool_calls or observe_calls:
                        if reasoning_call is not None:
                            selected_index = reasoning_call[0]
                            turn = actions[selected_index]
                    elif reasoning_call is not None:
                        selected_index = reasoning_call[0]
                        turn = actions[selected_index]
                    else:
                        selected_index = valid_indices[0]
                        turn = actions[selected_index]
                        skipped = skipped_native_calls([calls[index] for index in valid_indices])
                        receipts.update({row["call_id"]: row for row in skipped})
                        if skipped:
                            record_tool_batch({
                                "role": "diagnosis.general", "invocation": delivery.invocation,
                                "selected_call_id": calls[selected_index]["id"], "skipped": skipped,
                            })
                    native_exchange = [
                        message,
                        *(tool_result(call["id"], receipts.get(call["id"], {})) for call in calls),
                    ]
                    for row in receipts.values():
                        save_result(row)
                else:
                    if not managed and delivery.prepare is not None:
                        payload = delivery.prepare(payload, lambda _: True)
                    if not managed:
                        from anthill.diagnosis.agents.workbench import project_request

                        proof = project(payload)
                        delivery.dispatch([{"role": "user", "content": to_json(proof)}])
                        payload = loads(project_request([{"role": "user"}], proof)[0]["content"])
                    turn = await invoke_with_delivery(
                        self._model.propose(
                            "diagnosis.general", self._instructions, payload, DiagnosisProposal,
                        ),
                        delivery, project(payload) if managed else proof, managed=managed,
                    )
            except BudgetExceeded:
                return DiagnosisStop("LLM_CALL_BUDGET_EXHAUSTED", "LLM call budget exhausted.")
            except ModelCallFailed as exc:
                if native and received is not None and not calls:
                    record_interaction("diagnosis_interaction_protocol", {
                        "role": "diagnosis.general", "actor": delivery_actor,
                        "invocation": delivery.invocation, "code": exc.code,
                    })
                if str(exc).startswith("INVALID_MODEL_OUTPUT:"):
                    admission_feedback = None if native_exchange else f"Correct the previous action. {exc}"
                    details = exc.detail or ({
                        "stage": "MODEL_SCHEMA_VALIDATION", "error_type": "INVALID_MODEL_OUTPUT",
                        "field_path": "$", "constraint": "output_schema",
                        "message": "Follow the output schema.", "retryable": True,
                    },)
                    if stop := reject(revision, details, str(exc), stop_code, action_kind=terminal_native_tool):
                        return stop
                    continue
                if str(exc) == "LLM_CASE_DEADLINE":
                    return DiagnosisStop("LLM_CASE_DEADLINE", "Diagnosis deadline reached.")
                return DiagnosisStop(
                    exc.code, str(exc), failure_stage=exc.stage, trigger=settlement_trigger,
                    interaction_error=last_admission_error,
                    terminal_response="rejected" if rejected_terminal_action else "not_attempted",
                    terminal_action=rejected_terminal_action,
                    secondary_causes=(last_admission_error,) if last_admission_error else (),
                )
            reasoning_issue = None
            if reasoning_call is not None:
                index, call_id, delta = reasoning_call
                if review_reasoning is None:
                    raise RuntimeError("Reasoning admission is unavailable")
                local_refs, reasoning_issue = review_reasoning(
                    delta, revision, stop_code, (delivery.invocation, call_id), bool(pool_calls),
                )
                if isinstance(reasoning_issue, str):
                    reasoning_issue = {"code": reasoning_issue.partition(":")[0], "reason": reasoning_issue}
                receipts[call_id] = {
                    "call_id": call_id, "tool": calls[index]["function"]["name"],
                    "status": "ADMITTED" if reasoning_issue is None else "REJECTED",
                    "executed": False, "committed": reasoning_issue is None,
                    **({"created_refs": list(local_refs.values()), **reasoning_receipt()}
                       if reasoning_issue is None else {
                        "issue": reasoning_issue, "code": reasoning_issue.get("code"),
                    }),
                }
                save_result(receipts[call_id])
                if reasoning_issue is not None:
                    receipts.update({
                        call["id"]: {
                            "call_id": call["id"], "tool": call["function"]["name"],
                            "status": "SKIPPED", "executed": False, "code": "REASONING_REJECTED",
                        }
                        for call in calls if call["id"] != call_id and not pool_calls and call["id"] not in receipts
                    })
                    turn = CognitionRecorded()
                    selected_index = index

            if pool_calls or observe_calls:
                def record_batch_item(row: dict, item_feedback: dict | None = None) -> None:
                    receipts[row["call_id"]] = row
                    save_result(row, item_feedback)

                try:
                    if pool_calls:
                        assert execute_pool_batch is not None
                        execute_pool_batch(
                            pool_calls, revision, delivery.invocation,
                            record_batch_item,
                        )
                    if observe_calls:
                        assert execute_observe_batch is not None
                        await execute_observe_batch(
                            observe_calls, revision, delivery.invocation,
                            record_batch_item,
                        )
                finally:
                    finish_action_batch(delivery.invocation, list(receipts.values()))

            if pool_calls or observe_calls or reasoning_call is not None:
                for index, call in enumerate(calls):
                    if call["id"] in receipts:
                        native_exchange[index + 1] = tool_result(call["id"], receipts[call["id"]])
                        save_result(receipts[call["id"]])

            if pool_calls or observe_calls or reasoning_call is not None and len(calls) > 1:
                if pool_calls or observe_calls or reasoning_issue is not None:
                    results = [receipts[call["id"]] for call in calls]
                    record_tool_batch({
                        "role": "diagnosis.general", "invocation": delivery.invocation,
                        "policy": (
                            "HOST_ORDERED_OBSERVE_BATCH" if observe_calls
                            else "HOST_ORDERED_POOL_BATCH" if reasoning_call is None
                            else "COGNITION_FIRST"
                        ),
                        "response_calls": len(calls), "executed": sum(row["executed"] for row in results),
                        "rejected": sum(row["status"] == "REJECTED" for row in results),
                        "skipped": [row for row in results if row["status"] == "SKIPPED"],
                        "results": results,
                    })
            if (pool_calls or observe_calls) and reasoning_issue is None:
                feedback = admission_feedback = correction = None
                if consecutive_rejections:
                    record_correction({
                        "diagnosis_revision": revision, "consecutive_rejections": 0, "accepted": True,
                    })
                    consecutive_rejections = 0
                if reasoning_call is not None and reasoning_receipt().get("changed"):
                    for failure in tuple(repeat_counts):
                        if failure[0] == "COGNITION_COMMITTED":
                            del repeat_counts[failure]
                continue

            if isinstance(turn, (ProposeHypotheses, ReviseHypothesis, SubmitClaims)):
                turn = CognitionRecorded()
            action = turn.action if isinstance(turn, DiagnosisProposal) else turn
            if reasoning_issue is not None or isinstance(action, CognitionRecorded) and reasoning_call is not None:
                admission_feedback = reasoning_issue
            elif native and isinstance(action, (ConcludeAction, PartialAction, AbstainAction)) and review_native_decision is not None:
                admission_feedback = review_native_decision(
                    action, revision, stop_code, (delivery.invocation, calls[selected_index]["id"]),
                )
            elif native and review_native_action is not None:
                admission_feedback = review_native_action(
                    action, revision, stop_code, (delivery.invocation, calls[selected_index]["id"]),
                )
            else:
                admission_feedback = review_turn(turn, revision, stop_code)
            if native_exchange and not (reasoning_call is not None and isinstance(action, CognitionRecorded)):
                call_id = calls[selected_index]["id"]
                receipt = {
                    "status": "rejected" if admission_feedback is not None else "admitted",
                    "executed": False,
                    "committed": admission_feedback is None,
                    "code": admission_feedback.get("code") if isinstance(admission_feedback, dict) else None,
                    **({"issue": admission_feedback} if admission_feedback is not None else {}),
                }
                native_exchange[selected_index + 1] = tool_result(call_id, receipt)
                if reasoning_call is not None:
                    receipts[call_id] = {
                        **receipt, "call_id": call_id, "tool": calls[selected_index]["function"]["name"],
                        "status": receipt["status"].upper(), "executed": False,
                        **({"issue": admission_feedback} if admission_feedback is not None else {}),
                    }
                    record_tool_batch({
                        "role": "diagnosis.general", "invocation": delivery.invocation,
                        "policy": "COGNITION_FIRST", "response_calls": len(calls),
                        "results": [receipts[call["id"]] for call in calls],
                    })
            if admission_feedback is not None:
                save_message(selected_index)
                issue = admission_feedback if isinstance(admission_feedback, dict) else {}
                reason = str(issue.get("reason", admission_feedback))
                code = str(issue.get("code", reason.partition(":")[0]))
                if issue.get("stage") == "RESOURCE" and stop_code is None:
                    correction = None
                    continue
                responding = isinstance(action, (ConcludeAction, PartialAction, AbstainAction))
                admission_feedback = {
                    **issue, "code": code, "reason": reason, "committed": False,
                    **({"available_responses": ["complete", "partial", "abstain"]} if responding else {}),
                    "committed_hypothesis_refs": committed_hypothesis_refs(),
                    "resubmission": (
                        (
                            "Address the listed response fields or choose a response whose requirements "
                            "are supported by your current findings."
                        ) if responding else
                        "Submit a revised proposal. A permitted read can be proposed on its own."
                        if stop_code is None else "Use respond for a grounded complete diagnosis or abstention."
                    ),
                }
                detail: dict[str, JsonValue] = {
                    **issue,
                    **({"tool": calls[reasoning_call[0]]["function"]["name"]}
                       if reasoning_issue is not None and reasoning_call is not None else {}),
                    "stage": issue.get("stage", "HOST_ADMISSION"), "error_type": code,
                    "field_path": issue.get("field_path", "$"),
                    "constraint": issue.get("constraint", issue.get("constraints", code)),
                    "message": reason[:240], "retryable": issue.get("retryable", True),
                    "hypothesis_ref": issue.get(
                        "hypothesis_ref", issue.get("rejected_hypothesis_refs", issue.get("owner_ref")),
                    ),
                    "value": issue.get("value", issue.get("rejected_fault_targets", issue.get("invalid_refs"))),
                }
                candidate_key = None
                if isinstance(action, (ReadNetworkDiagnosisAction, ReadCliDiagnosisAction)):
                    candidate_key = dumps(action.request.model_dump(
                        mode="json", include={"device", "operation", "scope", "args", "command"},
                    ), sort_keys=True)
                if isinstance(action, (VerifyOpenAction, DelegateScopingAction)):
                    candidate_key = dumps(action.model_dump(
                        mode="json", include={"hypothesis_refs", "targets"},
                    ), sort_keys=True)
                details = (detail,)
                if responding and isinstance(faults := issue.get("errors"), list) and faults:
                    details = tuple({
                        "stage": "HOST_ADMISSION", "error_type": fault["code"],
                        "field_path": fault["field"], "message": fault["message"],
                        "constraint": fault["code"], "value": fault.get("reference"),
                        "responsibility": fault["responsibility"],
                        "signature_path": sub(r"\[\d+\]", "[]", fault["field"]),
                    } for fault in faults)
                    # Compare submitted parameters, never unrelated workbench/readiness projections.
                    candidate_key = dumps(action.model_dump(mode="json"), sort_keys=True)
                owners = {item.get("responsibility", "AGENT") for item in details}
                if owners - {"AGENT"}:
                    guidance = []
                    if "HOST" in owners:
                        guidance.append("Editing arguments cannot resolve the Host failure.")
                    if "AGENT" in owners:
                        guidance.append("Correct the input errors marked AGENT.")
                    if "INVESTIGATION" in owners:
                        guidance.append("Investigate unmet prerequisites with available tools.")
                    guidance.append("You can submit a grounded partial diagnosis or abstain.")
                    admission_feedback["resubmission"] = " ".join(guidance)
                if stop_code is not None and responding and terminal_native_tool is None:
                    settlement_response_attempts += 1
                if stop := reject(
                    revision, details, reason, stop_code, action_kind=action.kind,
                    candidate_key=candidate_key,
                ):
                    return stop
                continue
            if consecutive_rejections:
                record_correction({
                    "diagnosis_revision": revision, "consecutive_rejections": 0,
                    "accepted": True,
                })
                correction = None
                consecutive_rejections = 0
            if not isinstance(action, CognitionRecorded) or reasoning_receipt().get("changed"):
                for failure in tuple(repeat_counts):
                    if failure[0] == action.kind:
                        del repeat_counts[failure]
            if isinstance(action, (ConcludeAction, PartialAction, AbstainAction)):
                decision = DiagnosisTurn(action=action).decision
                summary = action.reason if isinstance(action, AbstainAction) else action.summary
                if native_exchange:
                    call_id = calls[selected_index]["id"]
                    native_exchange[selected_index + 1] = tool_result(call_id, {
                        "status": "COMPLETED", "executed": True, "committed": True,
                        "decision": decision.value,
                    })
                    save_message(selected_index)
                return DiagnosisStop(action.kind, summary, decision, trigger=stop_code)
            actual_outcome = {}
            try:
                if isinstance(action, VerifyOpenAction):
                    if verify_hypothesis is None:
                        raise RuntimeError("Verification dispatcher is unavailable")
                    feedback = await verify_hypothesis(action)
                elif isinstance(action, ReviseScopeAction):
                    feedback = await revise_scope(action.to_scope_expansion_request(
                        request_id=f"scope-req:{pack.case_id}:{revision}",
                        goal_id=f"diagnosis:{pack.case_id}", case_id=pack.case_id,
                        current_scope_ref=pack.investigation_scope.scope_id,
                        base_revision=pack.investigation_scope.revision,
                    ))
                    changed = feedback.startswith("SCOPE_REVISED:")
                    actual_outcome = {
                        "status": "COMMITTED" if changed else "NO_CHANGE" if feedback == "SCOPE_UNCHANGED"
                                  else "REJECTED",
                        "committed": changed, "scope_outcome": feedback,
                    }
                elif isinstance(action, ReadNetworkDiagnosisAction):
                    if read_network is None:
                        raise RuntimeError("Diagnosis read dispatcher is unavailable")
                    await read_network(action.request)
                    feedback = None
                elif isinstance(action, ReadCliDiagnosisAction):
                    if read_cli is None:
                        raise RuntimeError("Diagnosis CLI dispatcher is unavailable")
                    await read_cli(action.request)
                    feedback = None
                elif isinstance(action, LoadSkillDiagnosisAction):
                    if load_skill is None:
                        raise RuntimeError("Skill loader dispatcher is unavailable")
                    skill_status = load_skill(action.request)
                    if skill_status is not None:
                        actual_outcome = {"status": skill_status, "committed": skill_status == "LOADED"}
                    feedback = None
                elif isinstance(action, InspectEvidenceDiagnosisAction):
                    if inspect_evidence is None:
                        raise RuntimeError("Evidence access dispatcher is unavailable")
                    inspect_evidence(action.request)
                    feedback = None
                elif isinstance(action, DelegateScopingAction):
                    if delegate_scoping is None:
                        raise RuntimeError("Scoping dispatcher is unavailable")
                    result = await delegate_scoping(action.goal)
                    actual_outcome = {
                        "request_ref": result.request_ref, "communication_ref": result.communication_ref,
                        "status": result.outcome, "code": result.stop_reason,
                    }
                    feedback = None
                elif isinstance(action, CognitionRecorded):
                    feedback = None
            except (Exception, CancelledError):
                if native_exchange and reasoning_call is None:
                    call = calls[selected_index]
                    save_result({"call_id": call["id"], "tool": call["function"]["name"],
                                 "status": "UNCONFIRMED", "code": "ACTION_INTERRUPTED"})
                raise
            if native_exchange and reasoning_call is None:
                native_exchange[selected_index + 1]["content"] = to_json({
                    "status": "admitted", "executed": True, "committed": True,
                    **action_receipt(action),
                    **({
                        "goal_id": feedback.goal_id, "assignment_ref": feedback.assignment_ref,
                        **({"report_ref": feedback.report_ref} if feedback.report_ref else {}),
                        "status": feedback.execution_outcome,
                        "executed": not feedback.assignment_ref.startswith("unissued:"),
                        "committed": bool(feedback.report_ref and feedback.agent_reported),
                        "code": feedback.stop_reason,
                    } if isinstance(feedback, VerificationReport) else {}),
                    **actual_outcome,
                }).decode()
                call_id = calls[selected_index]["id"]
                save_result({
                    "call_id": call_id, "tool": calls[selected_index]["function"]["name"],
                    **loads(native_exchange[selected_index + 1]["content"]),
                }, evidence_input() if isinstance(action, InspectEvidenceDiagnosisAction) else None)
        return DiagnosisStop("SUPERVISOR_TURN_LIMIT", "Supervisor turn limit reached.")
