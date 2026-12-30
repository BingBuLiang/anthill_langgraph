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
    device: Text = Field(description="Device containing this fault.")
    object: Text = Field(description="Affected configuration property, object or operational state.")
    fault_kind: FaultKind = Field(description="Type of fault at this location.")
    sources: tuple[DiagnosisRef, ...] = Field(
        min_length=1, max_length=64, serialization_alias="references",
        description="Evidence IDs for excerpts you have read or exact delivered grounded "
        "Claim versions supporting this location.",
    )
    outputs: tuple[Output, ...] = Field(
        default=(), max_length=64, description="Task-specific rows for this location, if required."
    )


class PendingPartial(PartialAction):
    """Public report IDs awaiting binding to their delivered targets."""

    reports: tuple[ReportRef, ...] = ()


_ACTIONS = {"CONCLUDE": ConcludeAction, "PARTIAL": PartialAction, "ABSTAIN": AbstainAction}


class SaveDiagnosis(StrictModel):
    """Save a Result without ending investigation of other possible faults.
    CONCLUDE requires hypothesis, summary, locations and independent full support.
    PARTIAL requires summary, unresolved and substantive sources or reports.
    ABSTAIN requires reason. Success returns a Result ID. Rejection saves nothing."""

    model_config = {
        "json_schema_extra": {
            "if": {"properties": {"kind": {"const": "CONCLUDE"}}},
            "then": {"required": ["hypothesis", "summary", "locations"]},
            "else": {
                "if": {"properties": {"kind": {"const": "PARTIAL"}}},
                "then": {"required": ["summary", "unresolved"]},
                "else": {"required": ["reason"]},
            },
        }
    }

    kind: Literal["CONCLUDE", "PARTIAL", "ABSTAIN"] = Field(
        description="CONCLUDE for a verified cause, PARTIAL for supported findings with gaps, ABSTAIN if neither is justified.",
    )
    hypothesis: _OptionalHypothesis = Field(
        None, description="For CONCLUDE, copy the exact current delivered ref (H1@1) "
        "returned by update_hypothesis. Do not construct it from prose.",
    )
    summary: _OptionalText = Field(
        None, description="Causal explanation for CONCLUDE or supported findings for PARTIAL.",
    )
    locations: tuple[Location, ...] = Field(
        default=(), min_length=1, max_length=32,
        description="Grounded fault locations for CONCLUDE.",
    )
    reports: tuple[ReportRef, ...] = Field(
        default=(), max_length=16,
        description="Delivered report IDs; CONCLUDE may omit when support is unique.",
    )
    sources: tuple[DirectBasisRef, ...] = Field(
        default=(), max_length=32, serialization_alias="basis",
        description="Evidence IDs for excerpts you have read or exact delivered grounded "
        "Claim versions for PARTIAL.",
    )
    unresolved: tuple[Text, ...] = Field(
        default=(), max_length=16,
        description="Open questions: required for PARTIAL (1–16), optional for ABSTAIN (up to 8).",
    )
    reason: _OptionalText = Field(None, description="Required for ABSTAIN only. Explain why the evidence is insufficient.")

    @field_validator("*", mode="before")
    @classmethod
    def _applicable(cls, value, info: ValidationInfo):
        key, kind = info.field_name, info.data.get("kind")
        if (
            key
            and kind
            and key not in {
                "CONCLUDE": {"kind", "hypothesis", "summary", "locations", "reports"},
                "PARTIAL": {"kind", "summary", "sources", "reports", "unresolved"},
                "ABSTAIN": {"kind", "reason", "unresolved"},
            }[kind]
        ):
            raise PydanticCustomError(
                "diagnosis_inapplicable_field",
                "Remove {key} for {kind}.",
                {"key": key, "kind": kind},
            )
        return value

    @classmethod
    def required_fields(cls, kind):
        return {
            "CONCLUDE": ("hypothesis", "summary", "locations"),
            "PARTIAL": ("summary", "unresolved"),
            "ABSTAIN": ("reason",),
        }.get(kind, ())

    @model_validator(mode="after")
    def _check_kind(self) -> Self:
        for key in self.required_fields(self.kind):
            if not getattr(self, key):
                raise PydanticCustomError(
                    "diagnosis_required_field",
                    "Supply {field} for {kind}.",
                    {"field": key, "kind": self.kind},
                )
        if self.kind == "PARTIAL" and not self.sources and not self.reports:
            raise PydanticCustomError(
                "diagnosis_basis_required", "Supply sources or reports for PARTIAL.", {"field": "sources"}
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
        if self.kind == "PARTIAL":
            return PendingPartial.model_validate(data)
        return _ACTIONS[self.kind].model_validate(data)


class Finish(StrictModel):
    model_config = {
        "json_schema_extra": {
            "description": (
                "End the Case by selecting saved Results. Select CONCLUDE IDs for confirmed faults, "
                "for PARTIAL include reason and unresolved issues, or select ABSTAIN alone. "
                "Call alone in a later turn; review all investigation responsibilities first."
            )
        }
    }

    results: list[ResultID] = Field(
        description="All valid saved CONCLUDE IDs (one per cause), plus optional PARTIAL IDs. "
        "Use [] only for PARTIAL without results. ABSTAIN must stand alone."
    )
    # Validate the gaps before reason so both missing fields can be reported together.
    unresolved: list[Text] = Field(
        default_factory=list, max_length=16, validate_default=True,
        description="PARTIAL only. Supply at least one gap unless a selected PARTIAL lists them.",
    )
    reason: _OptionalText = Field(
        None, validate_default=True, description="PARTIAL only. Explain why investigation and "
        "waiting for any open requests cannot reasonably continue.",
    )

    @field_validator("unresolved")
    @classmethod
    def _check_gaps(cls, gaps: list[Text], info: ValidationInfo) -> list[Text]:
        if info.data.get("results") == [] and not gaps:
            raise PydanticCustomError(
                "finish_unresolved_required",
                "Empty results are only for PARTIAL. List at least one actual unresolved issue. "
                "For complete diagnosis, select valid Result IDs returned by save_diagnosis.",
            )
        return gaps

    @field_validator("reason")
    @classmethod
    def _check_reason(cls, reason: str | None, info: ValidationInfo) -> str | None:
        if not reason and (info.data.get("results") == [] or info.data.get("unresolved")):
            raise PydanticCustomError(
                "finish_reason_required",
                "Explain why investigation and waiting for outstanding work cannot continue.",
            )
        return reason

    def internal(self) -> dict:
        return {"references": self.results, **self.model_dump(exclude={"results"}, exclude_unset=True)}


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
