from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints


class StrictModel(BaseModel):
    """拒绝额外字段，允许常规类型转换。frozen 仅限制字段重绑定，嵌套容器仍可变。model_copy(update=...) 不重新校验更新值。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


Ref = Annotated[str, StringConstraints(min_length=1)]
ProposalText = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
