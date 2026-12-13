from enum import StrEnum

from anthill.contracts.base import StrictModel


class ContextEpochs(StrictModel):
    """调用方关注的配置和运行状态版本。"""

    config_epoch: str | None = None
    state_epoch: str | None = None


class EpochMatch(StrEnum):
    MATCH = "MATCH"
    MISMATCH = "MISMATCH"
    UNKNOWN = "UNKNOWN"
