"""CLI execution identity supplied by the Host."""

from pydantic import Field

from anthill.contracts.base import StrictModel

READ_CLI = "READ_CLI"
STATIC_REPLAY_CONFIGURATION = "static_replay_configuration"


class ReadRequest(StrictModel):
    request_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    device: str = Field(min_length=1)
    command: str = Field(min_length=1)
    task_ref: str | None = Field(default=None, min_length=1)
