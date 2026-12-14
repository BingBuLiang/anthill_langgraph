from typing import Annotated, Literal

from pydantic import Field, ValidationError, WrapValidator, model_validator
from pydantic_core import InitErrorDetails, PydanticCustomError

from anthill.contracts.base import StrictModel
from anthill.case.result_contract import (
    FaultLocation,
    HypothesisRef,
    SymptomContribution,
    TaskOutputSelection,
)
from anthill.reasoning.records import Text

DirectBasisRef = Annotated[Text, Field(pattern="^(E[1-9][0-9]*$|ev:|span:|claim:)")]
ReportRef = Annotated[Text, Field(pattern="^m:")]


class ConcludeAction(StrictModel):
    model_config = {"json_schema_extra": {
        "if": {"properties": {"locations": {"minItems": 2}}},
        "then": {"properties": {"output_selections": {"items": {"required": ["location_index"]}}}},
    }}

    kind: Literal["CONCLUDE"] = "CONCLUDE"
    summary: Text
    hypothesis: HypothesisRef = Field(description="Current, delivered Hypothesis version_ref.")
    reports: tuple[ReportRef, ...] = Field(
        default=(), min_length=1, max_length=16,
        description="Select delivered full support for this version. Omit if unique.",
    )
    locations: tuple[FaultLocation, ...] = Field(min_length=1, max_length=32)
    output_selections: tuple[TaskOutputSelection, ...] = Field(
        default=(), max_length=64,
        description="When the task requires scoring rows, explicitly select their category and locator.",
    )
    basis: tuple[DirectBasisRef, ...] = Field(
        default=(), max_length=32, description="Additional causal grounds.",
    )
    explained_symptoms: tuple[SymptomContribution, ...] = Field(
        min_length=1,
        max_length=32,
        description="Explain this mechanism’s contribution to each covered symptom.",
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

    @model_validator(mode="after")
    def require_location_mapping(self):
        if len(self.locations) > 1 and any(
            "location_index" not in row.model_fields_set for row in self.output_selections
        ):
            raise PydanticCustomError(
                "diagnosis_location_index_required",
                "Select a location_index for each output when there are multiple locations.",
                {"field": "output_selections"},
            )
        return self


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
