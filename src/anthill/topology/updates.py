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

from anthill.contracts.base import ProposalText, StrictModel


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
    """Provide either individual assertions or an atomic list of explicit removals."""

    model_config = ConfigDict(json_schema_extra={"minProperties": 1, "maxProperties": 1})
    removals: list[TopologyRemoval] = Field(default_factory=list, min_length=1, max_length=8)

    assertions: Annotated[
        list[StructuralAssertion], Field(default_factory=list, min_length=1, max_length=MAX_STRUCTURAL_ASSERTIONS)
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
