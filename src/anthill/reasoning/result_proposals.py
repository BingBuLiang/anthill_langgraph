"""Agent diagnosis inputs. Host admission owns all binding and verification."""

from re import fullmatch
from typing import Annotated, Literal, Self

from pydantic import Field, TypeAdapter, ValidationInfo, field_validator, model_validator
from pydantic.json_schema import WithJsonSchema
from pydantic_core import PydanticCustomError

from anthill.agents.general_diagnosis.terminal import (
    AbstainAction,
    ConcludeAction,
    DirectBasisRef,
    PartialAction,
    ReportRef,
    TerminalAction,
)
from anthill.case.result import DiagnosisRef, FaultKind, HypothesisRef, ResultID
from anthill.contracts.base import ProposalText, StrictModel
from anthill.reasoning.records import Text

# Omission is allowed. Keep one error location for malformed text rather than
# validating each value against both a string branch and a null branch.
_OptionalText = Annotated[Text | None, WithJsonSchema(TypeAdapter(Text).json_schema())]
_OptionalHypothesis = Annotated[
    HypothesisRef | None, WithJsonSchema(TypeAdapter(HypothesisRef).json_schema())
]


class Output(StrictModel):
    destination: _OptionalText = Field(None, description="Task-requested destination address.")
    fault_port: _OptionalText = Field(None, description="Task-requested interface locator.")
    fault_reason: _OptionalText = Field(None, description="Fault category permitted by the task.")


class Location(StrictModel):
    device: _OptionalText = Field(None, description="Omit only if sources identify one device.")
    object: Text = Field(description="Affected configuration property, object or operational state.")
    fault_kind: FaultKind = Field(description="Type of fault at this location.")
    sources: tuple[DiagnosisRef, ...] = Field(
        min_length=1, max_length=64, serialization_alias="references",
        description="Delivered evidence, stdout spans or exact versions of grounded claims.",
    )
    outputs: tuple[Output, ...] = Field(
        default=(), max_length=64, description="Task-specific rows for this location, if required."
    )


class Explanation(StrictModel):
    symptom: Text = Field(description="Task symptom ID.")
    reason: Text = Field(
        serialization_alias="explanation",
        description="Explain how the mechanism contributes to this symptom.",
    )


_ACTIONS = {"CONCLUDE": ConcludeAction, "PARTIAL": PartialAction, "ABSTAIN": AbstainAction}
_ReportList = Annotated[tuple[ReportRef, ...], Field(min_length=1, max_length=16)]
_ReportMap = dict[str, tuple[ReportRef, ...]]
_REPORT_LIST = TypeAdapter(_ReportList)
_REPORT_MAP = TypeAdapter(_ReportMap)


class SaveDiagnosis(StrictModel):
    """Save an established diagnosis or a partial diagnostic result without ending the
    investigation. A concluded fault mechanism must reference an existing hypothesis and
    the required independent verification. Saved results may be retained while investigating
    other possible faults. Use finish_diagnosis to finalize the diagnosis. CONCLUDE requires independent
    full support. Use PARTIAL for unresolved findings or ABSTAIN when no diagnosis is
    justified. Success returns a Result ID and diagnostic progress. Rejection saves no result."""

    model_config = {
        "json_schema_extra": {
            "if": {"properties": {"kind": {"const": "CONCLUDE"}}},
            "then": {"required": ["hypothesis", "summary", "locations", "explains"]},
            "else": {
                "if": {"properties": {"kind": {"const": "PARTIAL"}}},
                "then": {"required": ["summary", "unresolved"]},
                "else": {"required": ["reason"]},
            },
        }
    }

    kind: Literal["CONCLUDE", "PARTIAL", "ABSTAIN"] = Field(
        "CONCLUDE", description="Defaults to CONCLUDE."
    )
    hypothesis: _OptionalHypothesis = Field(
        None, description="For CONCLUDE, use the current delivered hypothesis version returned by "
        "record_hypotheses or revise_hypothesis. Do not construct a reference from a mechanism "
        "description.",
    )
    summary: _OptionalText = Field(
        None, description="Causal explanation for CONCLUDE or supported findings for PARTIAL.",
    )
    locations: tuple[Location, ...] = Field(
        default=(), min_length=1, max_length=32,
        description="Grounded fault locations for CONCLUDE.",
    )
    explains: tuple[Explanation, ...] = Field(
        default=(), min_length=1, max_length=32, serialization_alias="explained_symptoms",
        description="Symptom contributions for CONCLUDE.",
    )
    reports: _ReportList | _ReportMap = Field(
        default=(),
        description="Report IDs; omit if unique. PARTIAL: map exact target versions to IDs.",
    )
    sources: tuple[DirectBasisRef, ...] = Field(
        default=(), max_length=32, serialization_alias="basis",
        description="Additional evidence, spans or grounded claims for CONCLUDE or PARTIAL.",
    )
    relation_refs: tuple[Text, ...] = Field(
        (), description="Delivered rel: IDs discussed in the conclusion.",
    )
    alternative_hypotheses: tuple[HypothesisRef, ...] = Field(
        (), description="Other current delivered hypotheses considered for CONCLUDE.",
    )
    decisive_counterevidence: bool = Field(
        False, description="True when unresolved contradictions prevent a complete conclusion.",
    )
    limitations: tuple[Text, ...] = Field(
        default=(), max_length=16, description="Limits on the findings or investigation.",
    )
    unresolved: tuple[Text, ...] = Field(
        default=(), max_length=16,
        description="Remaining gaps. Required for PARTIAL. At most eight for ABSTAIN.",
    )
    hypotheses: tuple[HypothesisRef, ...] = Field(
        default=(), max_length=16, description="Current delivered hypothesis references for PARTIAL."
    )
    follow_up: _OptionalText = Field(None, description="PARTIAL or ABSTAIN only.")
    reason: _OptionalText = Field(None, description="ABSTAIN only.")

    @field_validator("reports", mode="plain", json_schema_input_type=_ReportList | _ReportMap)
    @classmethod
    def _reports(cls, value, info: ValidationInfo):
        # Validate only the selected shape, not both sides of a union.
        if info.data.get("kind") == "PARTIAL":
            if not isinstance(value, dict):
                raise PydanticCustomError(
                    "diagnosis_reports", "Map each exact target version to report IDs."
                )
            return _REPORT_MAP.validate_python(value)
        if isinstance(value, dict):
            raise PydanticCustomError(
                "diagnosis_reports", "List report IDs, or omit reports if unique."
            )
        return _REPORT_LIST.validate_python(value)

    @field_validator("*", mode="before")
    @classmethod
    def _applicable(cls, value, info: ValidationInfo):
        key, kind = info.field_name, info.data.get("kind")
        if (
            key
            and kind
            and (cls.model_fields[key].serialization_alias or key)
            not in _ACTIONS[kind].model_fields
        ):
            raise PydanticCustomError(
                "diagnosis_inapplicable_field",
                "Remove {key} for {kind}.",
                {"key": key, "kind": kind},
            )
        return value

    @classmethod
    def required_fields(cls, kind):
        if not isinstance(kind, str) or kind not in _ACTIONS:
            return ()
        fields = _ACTIONS[kind].model_fields
        return tuple(
            key for key, field in cls.model_fields.items()
            if (internal := fields.get(field.serialization_alias or key)) and internal.is_required()
        )

    @model_validator(mode="after")
    def _check_kind(self) -> Self:
        for key in self.required_fields(self.kind):
            if not getattr(self, key):
                raise PydanticCustomError(
                    "diagnosis_required_field",
                    "Supply {field} for {kind}.",
                    {"field": key, "kind": self.kind},
                )
        if self.kind == "ABSTAIN" and len(self.unresolved) > 8:
            raise PydanticCustomError(
                "diagnosis_unresolved_limit",
                "Supply at most 8 unresolved items for ABSTAIN.",
                {"field": "unresolved"},
            )
        if sum(len(location.outputs) for location in self.locations) > 64:
            raise PydanticCustomError(
                "diagnosis_output_limit",
                "Supply at most 64 outputs across all locations.",
                {"field": "locations"},
            )
        return self

    def terminal(self) -> TerminalAction:
        data = self.model_dump(by_alias=True, exclude_unset=True)
        if self.kind == "CONCLUDE":
            data["output_selections"] = [
                {"location_index": index, **row}
                for index, location in enumerate(data["locations"])
                for row in location.pop("outputs", ())
            ]
        return _ACTIONS[self.kind].model_validate(data)


class Finish(StrictModel):
    model_config = {
        "json_schema_extra": {
            "description": (
                "End the Case by selecting still-valid saved Results. Select CONCLUDE IDs for confirmed faults, "
                "include PARTIAL for unresolved findings, or select ABSTAIN alone. "
                "Call in a later turn after receiving coverage feedback. Review unresolved conditions first."
            )
        }
    }

    results: list[ResultID] = Field(
        min_length=1, description="Saved Result IDs to include."
    )
    note: ProposalText = Field(
        "Finish with the selected Results.", description="Optional closing statement."
    )

    def internal(self) -> dict:
        return {"references": self.results, "content": self.note}


def result_field(field: str, proposal: SaveDiagnosis | TerminalAction | dict | None = None) -> str:
    """Translate admission paths using the same row order as terminal()."""
    if field.startswith("output_selections"):
        if isinstance(proposal, StrictModel):
            proposal = proposal.model_dump(exclude_unset=True)
        data = proposal or {}
        locations = data.get("locations", ())
        if "output_selections" in data:  # FINISH revalidates the frozen internal action.
            indices = [row.get("location_index", 0) for row in data["output_selections"]]
        else:
            indices = [
                i for i, location in enumerate(locations) for _ in location.get("outputs", ())
            ]
        match = fullmatch(r"output_selections\[(\d+)](\.\w+)?", field)
        if match and (offset := int(match[1])) < len(indices):
            index = indices[offset]
            if match[2] == ".location_index":
                return f"locations[{index}].device"
            row = indices[:offset].count(index)
            return f"locations[{index}].outputs[{row}]{match[2] or ''}"
        return "locations[0].outputs" if len(locations) == 1 else "locations"
    if field.startswith("locations["):
        return field.replace(".references", ".sources")
    if field.startswith(("explained_symptoms", "symptom_explanations")):
        return (
            field.replace("explained_symptoms", "explains")
            .replace("symptom_explanations", "explains")
            .replace(".explanation", ".reason")
        )
    if field.startswith("basis"):
        return "sources" + field.removeprefix("basis")
    if field.startswith("references"):
        return "results" + field.removeprefix("references")
    return "note" if field == "content" else field
