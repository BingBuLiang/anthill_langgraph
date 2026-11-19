from pydantic import Field
from anthill.contracts.base import StrictModel


class ReadRequest(StrictModel):
    request_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    device: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    args: dict[str, str] = Field(default_factory=dict)


