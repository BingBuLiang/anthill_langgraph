"""Topology write contracts for directed Scoping and Initial assertions."""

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
    model_validator,
)

from anthill.contracts.base import StrictModel
from anthill.contracts.enums import ObjectType
from anthill.contracts.goals import ProposalText
from anthill.contracts.relations import NetworkRelationType

type MaterialRefs = Annotated[tuple[ProposalText, ...], Field(max_length=8)]
TOPOLOGY_BASIS = (
    "Use delivered normalized Evidence IDs, stdout source_ref (receipt:), or retained span: IDs. "
    "Match the device and assertion. Bare raw-cli IDs and provenance-only IDs are locators."
)


class TopologyObjectUpdate(StrictModel):
    ref: ProposalText | None = Field(
        default=None,
        description="Same-update alias matching [A-Za-z][A-Za-z0-9_-]{0,63}.",
    )
    node_ref: ProposalText | None = None
    object_type: ObjectType | None = None
    identity: dict[str, str] = Field(default_factory=dict, max_length=12)
    basis_refs: MaterialRefs = Field(default=(), description="Overrides the shared basis_refs.")
    attributes: dict[str, JsonValue] = Field(default_factory=dict, max_length=12)
    attribute_basis: dict[str, MaterialRefs] = Field(
        default_factory=dict,
        max_length=12,
        description="Sources by attribute name.",
    )

    @model_validator(mode="after")
    def select_identity(self) -> Self:
        if self.node_ref is not None:
            if self.object_type is not None or self.identity:
                raise ValueError("Use node_ref or object_type and identity.")
        elif self.object_type is None or not self.identity:
            raise ValueError("Supply object_type and identity for a new object.")
        return self


class TopologyRelationUpdate(StrictModel):
    ref: ProposalText | None = None
    source: ProposalText
    target: ProposalText
    relation_type: NetworkRelationType
    basis_refs: MaterialRefs = Field(default=(), description="Overrides the shared basis_refs.")
    attributes: dict[str, JsonValue] = Field(default_factory=dict, max_length=12)
    attribute_basis: dict[str, MaterialRefs] = Field(
        default_factory=dict,
        max_length=12,
        description="Sources by attribute name.",
    )


class TopologyRemoval(StrictModel):
    ref: ProposalText
    reason: ProposalText = Field(max_length=400)
    basis_refs: MaterialRefs
    attribute: ProposalText | None = None


class TopologyUpdate(StrictModel):
    basis_refs: MaterialRefs = ()
    objects: tuple[TopologyObjectUpdate, ...] = Field(default=(), max_length=12)
    relations: tuple[TopologyRelationUpdate, ...] = Field(default=(), max_length=12)
    removals: tuple[TopologyRemoval, ...] = Field(default=(), max_length=8)


# Bounded public assertion grammar for Initial Scoping. The outer action retains
# raw decoded items; the very same item models describe the provider-facing
# schema and serve as the authority for each independent item.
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
_SubjectRef = Annotated[str, Field(min_length=1, max_length=96), AfterValidator(_bounded_utf8(96))]
_Device = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")]
_Label = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")]
# Case-insensitive known attribute aliases are narrowed by semantic admission.
# No colon-bearing key other than the existing route_hints context alias is accepted.
_AttributeKey = Annotated[
    str,
    Field(
        min_length=1,
        max_length=64,
        pattern=(
            r"^(?:[A-Za-z][A-Za-z0-9_]*|[Rr][Oo][Uu][Tt][Ee]_[Hh][Ii][Nn][Tt][Ss]:[A-Za-z0-9_.-]+)$"
        ),
    ),
]
_Name = Annotated[str, Field(min_length=1, max_length=128), AfterValidator(_bounded_utf8(128))]
_Text = Annotated[str, Field(min_length=1, max_length=512), AfterValidator(_bounded_utf8(512))]
_Number = Annotated[int, Field(ge=-(2**63), le=2**63 - 1)]
_Float = Annotated[FiniteFloat, BeforeValidator(_as_float)]
_Scalar = _Text | _Number | _Float | bool | None
_ContextScalar = _Name | _Number | bool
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
_Value1 = _Scalar | _ScalarArray | _ScalarMap
_Value2 = (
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


class StructuralLocator(_AssertionModel):
    """Real network subject located by an authorized device and domain identity."""

    device: _Device
    type: _Label
    name: _Name | None = None
    context: (
        Annotated[
            dict[_Label, _ContextScalar],
            Field(max_length=8, json_schema_extra=_ClosedKeys),
        ]
        | None
    ) = None


type StructuralSubject = _SubjectRef | StructuralLocator


class _StructuralAssertionBase(_AssertionModel):
    subject: StructuralSubject = Field(
        description="Authorized device name, visible object reference, or network locator."
    )
    basis_refs: Annotated[list[_Ref], Field(min_length=1, max_length=8, description=TOPOLOGY_BASIS)]
    reason: _Text | None = Field(
        default=None,
        description="Explain how the material supports an open or cross-observation claim.",
    )

    @model_validator(mode="after")
    def distinct_sources(self) -> Self:
        if len(self.basis_refs) != len(set(self.basis_refs)):
            raise ValueError("List each supporting reference only once.")
        return self


class StructuralObjectAssertion(_StructuralAssertionBase):
    kind: Literal["object"]
    attributes: _Attributes | None = None


class StructuralAttributeAssertion(_StructuralAssertionBase):
    kind: Literal["attribute"]
    attributes: _Attributes


class StructuralRelationAssertion(_StructuralAssertionBase):
    kind: Literal["relation"]
    relation: _Label
    target: StructuralSubject
    attributes: _Attributes | None = None


type StructuralAssertion = Annotated[
    StructuralObjectAssertion | StructuralAttributeAssertion | StructuralRelationAssertion,
    Field(discriminator="kind"),
]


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

    @model_validator(mode="after")
    def check_record(self) -> Self:
        if (self.outcome == "WRITTEN") != bool(self.changes):
            raise ValueError("Only WRITTEN records may carry actual changes.")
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
            if not successes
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
