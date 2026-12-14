from typing import Annotated, Literal

from pydantic import Field, ValidationError, WrapValidator
from pydantic_core import InitErrorDetails, PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.case.result_contract import (
    FaultLocation,
    HypothesisRef,
    SymptomExplanation,
    TaskOutputSelection,
)
from anthill.reasoning.records import Text

DirectBasisRef = Annotated[Text, Field(pattern="^(E[1-9][0-9]*$|ev:|span:|claim:)")]
ReportRef = Annotated[Text, Field(pattern="^m:")]


class SelectedMechanism(StrictModel):
    hypothesis: HypothesisRef = Field(description="Current, delivered Hypothesis version_ref.")
    reports: tuple[ReportRef, ...] = Field(
        min_length=1,
        max_length=16,
        description="Delivered formal REPORT message IDs (m:) for this exact hypothesis version.",
    )
    locations: tuple[FaultLocation, ...] = Field(min_length=1, max_length=32)
    output_selections: tuple[TaskOutputSelection, ...] = Field(
        default=(), max_length=64,
        description="When the task requires scoring rows, explicitly select their category and locator.",
    )


class ConcludeAction(StrictModel):
    """Submit one independently supported mechanism and explain its relevant symptoms."""

    kind: Literal["CONCLUDE"] = "CONCLUDE"
    summary: Text = Field(
        description="Explain the fault mechanism and supporting reasoning in natural language."
    )
    selected: tuple[SelectedMechanism, ...] = Field(min_length=1, max_length=1)
    basis: tuple[DirectBasisRef, ...] = Field(
        default=(), max_length=32,
        description="Additional causal grounds; no need to repeat location citations here.",
    )
    explained_symptoms: tuple[SymptomExplanation, ...] = Field(
        min_length=1,
        max_length=32,
        description="Give each Task symptom ID explained by this RCA, its explanation and the exact mechanisms involved.",
    )
    relation_refs: tuple[Text, ...] = Field(
        default=(),
        description="Delivered rel: IDs discussed in the summary, including counterarguments.",
    )
    alternative_hypotheses: tuple[HypothesisRef, ...] = Field(
        default=(), description="Other candidate versions considered in the summary."
    )
    decisive_counterevidence: bool = Field(
        default=False,
        description="True when an unresolved contradiction prevents complete diagnosis.",
    )
    limitations: tuple[Text, ...] = Field(default=(), max_length=16)
    unresolved: tuple[Text, ...] = Field(
        default=(),
        max_length=16,
        description="Remaining conditions that do not prevent explaining the Task symptoms.",
    )


class PartialAction(StrictModel):
    """State an evidence-grounded diagnosis with remaining causal or localization limits."""

    kind: Literal["PARTIAL"] = "PARTIAL"
    summary: Text
    basis: tuple[DirectBasisRef, ...] = Field(
        default=(),
        max_length=32,
        description="Cite a delivered evidence_ref, substantive evidence_id or Claim ID.",
    )
    hypotheses: tuple[HypothesisRef, ...] = Field(default=(), max_length=16)
    reports: dict[str, tuple[ReportRef, ...]] = Field(
        default_factory=dict,
        description="Map each exact Hypothesis or Claim version to the delivered REPORT message IDs adopted.",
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


_TERMINAL_BY_KIND = {"CONCLUDE": ConcludeAction, "PARTIAL": PartialAction, "ABSTAIN": AbstainAction}


def _validate_terminal_kind(value, handler):
    """Use the explicit kind without validating any of the other branches."""
    if not isinstance(value, dict):
        return handler(value)
    if "kind" not in value:
        # Preserve previously accepted untagged proposals; on failure ask for a kind.
        try:
            return handler(value)
        except ValidationError:
            pass
    elif isinstance(kind := value["kind"], str) and kind in _TERMINAL_BY_KIND:
        return _TERMINAL_BY_KIND[kind].model_validate(value)
    raise ValidationError.from_exception_data("TerminalAction", [InitErrorDetails(
        type=PydanticCustomError(
            "diagnosis_terminal_kind",
            "Select the diagnosis result kind before submitting its fields.",
            {"requirement": "CONCLUDE, PARTIAL, or ABSTAIN",
             "next_step": "Set kind to the result type you intend to submit and supply that type's fields.",
             "value_present": "kind" in value},
        ),
        loc=("kind",), input=value.get("kind"),
    )])


TerminalAction = Annotated[ConcludeAction | PartialAction | AbstainAction, WrapValidator(_validate_terminal_kind)]
