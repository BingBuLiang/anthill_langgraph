from json import loads
from math import isfinite
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints


class StrictModel(BaseModel):
    """拒绝额外字段，允许常规类型转换。frozen 仅限制字段重绑定，嵌套容器仍可变。model_copy(update=...) 不重新校验更新值。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


Ref = Annotated[str, StringConstraints(min_length=1)]
ProposalText = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]


class DuplicateJSONKey(ValueError):
    """A model or transport object specified the same field twice."""


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise DuplicateJSONKey("duplicate JSON key")
    return result


def _finite_number(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("non-finite number")
    return number


def strict_json(raw: str | bytes) -> object:
    return loads(
        raw,
        object_pairs_hook=_unique_object,
        parse_constant=_finite_number,
        parse_float=_finite_number,
    )
