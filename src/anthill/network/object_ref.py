from collections.abc import Mapping

from pydantic import Field, field_validator

from anthill.contracts.base import StrictModel
from anthill.network.read_types import ObjectType


class ObjectRef(StrictModel):
    """网络对象的类型与身份键。缺失键保持缺失，不推断通配范围。"""

    object_type: ObjectType
    identity: dict[str, str] = Field(min_length=1)

    @field_validator("identity", mode="before")
    @classmethod
    def _drop_unset_selectors(cls, value: object) -> object:
        """剔除值为 `None` 的身份键。"""
        if isinstance(value, Mapping):
            return {key: item for key, item in value.items() if item is not None}
        return value
