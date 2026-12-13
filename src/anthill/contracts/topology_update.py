"""Shared Scoping discoveries and directed-only removals."""

from json import dumps
from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    AfterValidator,
    BeforeValidator,
    ConfigDict,
    Field,
    FiniteFloat,
    JsonValue,
    TypeAdapter,
    field_validator,
    model_validator,
)

from anthill.contracts.base import StrictModel
from anthill.contracts.verification import ProposalText

class TopologyRemoval(StrictModel):
    ref: ProposalText
    reason: ProposalText = Field(max_length=400)
    basis_refs: tuple[ProposalText, ...] = Field(min_length=1, max_length=8)
    attribute: ProposalText | None = None


class DirectedRemovals(StrictModel):
    removals: tuple[TopologyRemoval, ...] = Field(min_length=1, max_length=8)


MAX_STRUCTURAL_ASSERTIONS = 4
MAX_STRUCTURAL_ITEM_BYTES = 12 * 1024
MAX_STRUCTURAL_RESULT_BYTES = 8 * 1024
MAX_STRUCTURAL_ITEM_OUTCOME_BYTES = 2 * 1024


def _bounded_utf8(max_bytes: int):
    def check(value: str) -> str:
        if (
            not value.strip()
            or len(value.encode("utf-8")) > max_bytes
            or any(ord(char) < 32 for char in value)
        ):
            raise ValueError("Use nonblank bounded UTF-8 text without control characters.")
        return value

    return check


def _as_float(value: object) -> object:
    if type(value) is not float:
        raise ValueError("Use a finite float, or a signed 64-bit integer.")
    return value


_Ref = Annotated[str, Field(min_length=1, max_length=256), AfterValidator(_bounded_utf8(256))]
_Label = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")]
# Case-insensitive known attribute aliases are narrowed by semantic admission.
_AttributeKey = Annotated[
    str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z][A-Za-z0-9_]*( [A-Za-z0-9_]+)*$"),
]
_Text = Annotated[str, Field(min_length=1, max_length=512), AfterValidator(_bounded_utf8(512))]
_Number = Annotated[int, Field(ge=-(2**63), le=2**63 - 1)]
_Float = Annotated[FiniteFloat, BeforeValidator(_as_float)]
type _Scalar = _Text | _Number | _Float | bool | None
_Identifier = Annotated[str, Field(min_length=1, max_length=96, pattern=r"^[A-Za-z0-9_.:@/-]+$")]
_Code = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Z][A-Z0-9_]*$")]
_FieldPath = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.\[\]/:$@<>-]+$")
]
_ClosedKeys: dict[str, JsonValue] = {"additionalProperties": False}
_ScalarArray = Annotated[list[_Scalar], Field(min_length=1, max_length=8)]
_ScalarMap = Annotated[
    dict[_Label, _Scalar],
    Field(min_length=1, max_length=8, json_schema_extra=_ClosedKeys),
]
type _Value1 = _Scalar | _ScalarArray | _ScalarMap
type _Value2 = (
    _Scalar
    | Annotated[list[_Value1], Field(min_length=1, max_length=8)]
    | Annotated[
        dict[_Label, _Value1], Field(min_length=1, max_length=8, json_schema_extra=_ClosedKeys)
    ]
)
_Attributes = Annotated[
    dict[_AttributeKey, _Value2],
    Field(min_length=1, max_length=8, json_schema_extra=_ClosedKeys),
]


class _AssertionModel(StrictModel):
    model_config = ConfigDict(strict=True)


class StructuralAssertion(_AssertionModel):
    """One sourced network discovery. Supply both relation and target for a link."""

    subject: _Text = Field(description="Device, visible node, or device and named network object.")
    attributes: _Attributes | None = None
    relation: _Label | None = None
    target: _Text | None = None
    basis_refs: Annotated[list[_Ref], Field(min_length=1, max_length=8)]
    reason: _Text | None = None

    @field_validator("attributes")
    @classmethod
    def normalize_labels(cls, attributes: dict | None) -> dict | None:
        if not attributes:
            return attributes
        normalized = {key.lower().replace(" ", "_"): value for key, value in attributes.items()}
        if len(normalized) != len(attributes):
            raise ValueError("Specify each property once.")
        return normalized

    @property
    def kind(self) -> Literal["object", "attribute", "relation"]:
        if self.relation:
            return "relation"
        return "attribute" if self.attributes else "object"

    @model_validator(mode="after")
    def check_discovery(self) -> Self:
        if bool(self.relation) != bool(self.target):
            raise ValueError("Supply both the relationship and the other endpoint.")
        if len(self.basis_refs) != len(set(self.basis_refs)):
            raise ValueError("List each supporting reference only once.")
        return self


class StructuralAssertionArguments(_AssertionModel):
    """Provider-facing envelope; actual admission validates each item independently."""

    assertions: Annotated[
        list[StructuralAssertion], Field(min_length=1, max_length=MAX_STRUCTURAL_ASSERTIONS)
    ]


class ScopingStructuralAssertions(_AssertionModel):
    """Strict outer native action, with undecided JSON items for ordered validation."""

    kind: ClassVar[str] = "SUBMIT_STRUCTURAL_ASSERTIONS"
    assertions: Annotated[
        list[JsonValue], Field(min_length=1, max_length=MAX_STRUCTURAL_ASSERTIONS)
    ]


def _check_item_size(item: JsonValue) -> JsonValue:
    if (
        len(dumps(item, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
        > MAX_STRUCTURAL_ITEM_BYTES
    ):
        raise ValueError("Each assertion must fit within 12 KiB of compact UTF-8 JSON.")
    return item


_ASSERTION_ITEM = TypeAdapter(StructuralAssertion)
_MAX_ITEM = TypeAdapter(Annotated[JsonValue, AfterValidator(_check_item_size)])


def validate_structural_assertion(item: JsonValue) -> StructuralAssertion:
    """Bind one assertion without coupling its validation to any sibling item."""
    return _ASSERTION_ITEM.validate_python(_MAX_ITEM.validate_python(item))


type StructuralAssertionStatus = Literal[
    "WRITTEN",
    "ALREADY_EXISTS",
    "PARTIAL",
    "AMBIGUOUS_SUBJECT",
    "INSUFFICIENT_BASIS",
    "INVALID_RELATION",
    "UNSUPPORTED_REPRESENTATION",
    "SOURCE_NOT_AUTHORIZED",
    "INVALID_ARGUMENTS",
    "SYSTEM_FAILURE",
    "NOT_EXECUTED",
]
type StructuralChange = Literal["STRUCTURE", "ATTRIBUTES", "SOURCE"]
type StructuralAssurance = Literal["DETERMINISTIC", "GROUNDED_INTERPRETATION"]
type StructuralAggregateStatus = Literal["COMPLETED", "PARTIAL", "REJECTED", "STOPPED"]


class StructuralAssertionPart(_AssertionModel):
    fact: Literal["LOCAL_RIB", "REMOTE_ADDRESS", "INTERFACE_ADDRESS", "INTERFACE_STATE",
                  "INTERFACE_MAC", "VRRP_INSTANCE"]
    outcome: Literal["WRITTEN", "ALREADY_EXISTS", "REJECTED"]
    code: _Code | None = None
    basis_indices: list[Annotated[int, Field(ge=0, lt=8)]] | None = Field(default=None, max_length=8)

    @model_validator(mode="after")
    def check_part(self) -> Self:
        if (self.outcome == "REJECTED") != bool(self.code):
            raise ValueError("Only rejected facts carry a rejection code.")
        if self.basis_indices and (
            self.outcome == "REJECTED" or self.basis_indices != sorted(set(self.basis_indices))
        ):
            raise ValueError("Accepted fact basis positions must be unique and ordered.")
        return self


class StructuralAssertionOutcome(_AssertionModel):
    """Host-only result for one real assertion position, private before any aggregate."""

    index: Annotated[int, Field(ge=0, lt=MAX_STRUCTURAL_ASSERTIONS)]
    outcome: StructuralAssertionStatus
    refs: Annotated[list[_Identifier], Field(min_length=1, max_length=3)] | None = None
    changes: Annotated[list[StructuralChange], Field(min_length=1, max_length=3)] | None = None
    assurance: StructuralAssurance | None = None
    code: _Code | None = None
    field_path: _FieldPath | None = None
    detail: _Text | None = None
    basis_indices: (
        Annotated[list[Annotated[int, Field(ge=0, lt=8)]], Field(min_length=1, max_length=8)] | None
    ) = None
    parts: list[StructuralAssertionPart] | None = Field(default=None, min_length=1, max_length=4)

    @model_validator(mode="after")
    def check_record(self) -> Self:
        if (self.outcome == "PARTIAL") != bool(self.parts):
            raise ValueError("Only PARTIAL records carry fact-level results.")
        if self.parts and (
            not any(part.outcome != "REJECTED" for part in self.parts)
            or len({part.fact for part in self.parts}) != len(self.parts)
            or self.code is None
        ):
            raise ValueError("A partial result needs accepted facts and the original rejection.")
        written = self.outcome == "WRITTEN" or any(
            part.outcome == "WRITTEN" for part in self.parts or ()
        )
        if written != bool(self.changes):
            raise ValueError("Only actual writes may carry changes.")
        if self.basis_indices is not None and self.basis_indices != sorted(set(self.basis_indices)):
            raise ValueError("Consumed basis positions must be unique and ordered.")
        return self


class _StructuralAssertionResult(_AssertionModel):
    status: StructuralAggregateStatus
    results: Annotated[
        list[StructuralAssertionOutcome], Field(min_length=1, max_length=MAX_STRUCTURAL_ASSERTIONS)
    ]

    @model_validator(mode="after")
    def check_record(self) -> Self:
        if [row.index for row in self.results] != list(range(len(self.results))):
            raise ValueError("Assertion results must follow real array positions.")
        halted = any(row.outcome in {"SYSTEM_FAILURE", "NOT_EXECUTED"} for row in self.results)
        successes = sum(row.outcome in {"WRITTEN", "ALREADY_EXISTS"} for row in self.results)
        expected = (
            "STOPPED"
            if halted
            else "REJECTED"
            if not successes and not any(row.outcome == "PARTIAL" for row in self.results)
            else "COMPLETED"
            if successes == len(self.results)
            else "PARTIAL"
        )
        if self.status != expected:
            raise ValueError("Aggregate status must reflect real item outcomes.")
        return self


def structural_assertion_result(
    status: StructuralAggregateStatus,
    outcomes: list[StructuralAssertionOutcome],
) -> dict[str, JsonValue]:
    """Build a bounded aggregate for the original real call ID, without truncation."""
    result = _StructuralAssertionResult(status=status, results=outcomes).model_dump(
        mode="json", exclude_none=True
    )
    if (
        len(dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
        > MAX_STRUCTURAL_RESULT_BYTES
    ):
        raise ValueError("Structural assertion result exceeds the approved wire bound.")
    return result
