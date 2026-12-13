from typing import Annotated, Literal

from pydantic import Field

from anthill.contracts.base import StrictModel
from anthill.reasoning.diagnosis import (
    AlternativeJudgment,
    ContradictionJudgment,
    HypothesisRef,
    ResponseAnchor,
    SymptomExplanation,
)
from anthill.reasoning.records import Text

DirectBasisRef = Annotated[Text, Field(json_schema_extra={"pattern": "^(E[1-9][0-9]*$|claim:)"})]
ReportRef = Annotated[Text, Field(json_schema_extra={"pattern": "^REPORT:"})]


class SelectedMechanism(StrictModel):
    hypothesis: HypothesisRef = Field(description="Current, delivered Hypothesis version_ref.")
    reports: tuple[ReportRef, ...] = Field(
        max_length=16, description="Adopt delivered independent full-mechanism REPORT IDs for this mechanism.",
    )
    anchor: ResponseAnchor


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
