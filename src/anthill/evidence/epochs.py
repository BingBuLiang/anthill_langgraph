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


def current_epochs(tx, case_id):
    for event in reversed(tx.diagnosis_events(case_id)):
        if event["kind"] in {"initialized", "runtime_epochs"}:
            return ContextEpochs(
                config_epoch=event.get("config_epoch"), state_epoch=event.get("state_epoch")
            )
    return ContextEpochs()
