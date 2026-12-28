"""One persisted wall deadline, advanced by monotonic elapsed time within a run."""

from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from math import ceil
from time import monotonic
from time import time as wall_time

from anthill.host.history import GENERAL, SCOPING, VERIFIER


class DiagnosisPhase(StrEnum):
    INVESTIGATING = "INVESTIGATING"
    FINALIZING = "FINALIZING"


_OFFSET = ContextVar("case_clock_offset", default=None)


@contextmanager
def running_clock(limits):
    offset = wall_time() - monotonic() if limits.get("finalization_reserve_seconds") else None
    token = _OFFSET.set(offset)
    try:
        yield
    finally:
        _OFFSET.reset(token)


def now():
    offset = _OFFSET.get()
    return wall_time() if offset is None else offset + monotonic()


def finalizing(limits, current):
    reserve = limits.get("finalization_reserve_seconds", 0)
    return bool(
        reserve
        and current < limits["deadline"]
        and (
            limits.get("phase") == DiagnosisPhase.FINALIZING
            or current >= limits["deadline"] - reserve
        )
    )


def allowance(limits, current, *, closing=False):
    """Bound investigating I/O by the transition, finalizing I/O by the hard deadline."""
    reserve = 0 if closing else limits.get("finalization_reserve_seconds", 0)
    return max(0, limits["deadline"] - current - reserve)


def time_view(limits, current):
    closing = finalizing(limits, current)
    return {
        "phase": DiagnosisPhase.FINALIZING if closing else DiagnosisPhase.INVESTIGATING,
        "remaining_seconds": max(0, ceil(limits["deadline"] - current)),
        "finalization_reserve_seconds": limits["finalization_reserve_seconds"],
    }


NOTICES = {
    GENERAL: (
        "进入收尾阶段。先处理已有 REPORT，复核反证，立即用 save_diagnosis 保存已确认的根因。"
        "停止新建假设和委托，仅做交付必需的补充取证，避免大规模账本整理和等待。"
        "满足完整条件就结案，否则可用 reason=TIME_BUDGET 和 unresolved 部分结案，"
        "选齐有效成果，无须等齐所有报告。不得降低交付标准。"
    ),
    VERIFIER: (
        "进入收尾阶段。聚焦当前验证，优先用已有 Evidence 和 Claim 尽快 report。"
        "依据不足时如实说明未确定原因和缺口，不扩大范围、不降低验证标准。"
    ),
    SCOPING: (
        "进入收尾阶段。停止非必要拓扑扩展，优先交付已有成果。"
        "初始调查请尽快向 GDA handoff，否则尽快回复已有请求。"
    ),
}
