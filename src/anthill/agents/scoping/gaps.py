"""Identify missing task information without prescribing protocol exploration."""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum

from anthill.entrypoints.interpretation import (
    NOTE_AMBIGUOUS_CONSTRAINT,
    NOTE_CONSTRAINT_WITHOUT_OBJECT,
    NOTE_FORMAT_WITHOUT_FIELDS,
    TaskInterpretationDraft,
    extract_seeds,
    normalize_device_name,
)


class InterpretationGap(StrEnum):
    NO_SYMPTOM = "NO_SYMPTOM"
    UNBOUND_OBJECT_HINTS = "UNBOUND_OBJECT_HINTS"
    NO_READABLE_SEED = "NO_READABLE_SEED"
    FORMAT_WITHOUT_FIELDS = "FORMAT_WITHOUT_FIELDS"
    CONSTRAINT_WITHOUT_OBJECT = "CONSTRAINT_WITHOUT_OBJECT"
    AMBIGUOUS_CONSTRAINT = "AMBIGUOUS_CONSTRAINT"

    @property
    def blocking(self) -> bool:
        r"""是否必须由 Agent 补齐后才能继续（只有缺症状算阻塞）。"""
        return self is InterpretationGap.NO_SYMPTOM


def detect_gaps(
    draft: TaskInterpretationDraft,
    *,
    known_devices: Iterable[str] = (),
    readable_devices: Iterable[str] = (),
) -> tuple[InterpretationGap, ...]:
    r"""判定确定性解释留下的缺口。

    Args:
        draft: 确定性解释结果。
        known_devices: 可信节点清单（已部署设备）。
        readable_devices: Host 核定后的可读设备；用于判断“症状指向的设备能否读到”。

    Returns:
        按固定顺序排列、去重后的缺口；空元组表示确定性解释已经够用。
    """
    topology = {
        normalize_device_name(str(device)) for device in known_devices if str(device).strip()
    }
    readable = {
        normalize_device_name(str(device)) for device in readable_devices if str(device).strip()
    }

    gaps: list[InterpretationGap] = []
    if draft.goal is None:
        gaps.append(InterpretationGap.NO_SYMPTOM)
    else:
        # 绑定用的是 $S_0$（症状 + 报告上下文），不是只看症状句：
        # “client 访问不到 10.10.10.10，CE/ISP/ORIGIN 依次连接”里可用于定位的
        # 设备来自上下文，不应因为 client 不可读就判定解释失败。
        hints = {
            normalize_device_name(seed)
            for seed in extract_seeds(
                goal=draft.goal, question=draft.question
            )
            if seed.strip()
        }
        bound = hints & topology
        if topology and not bound:
            gaps.append(InterpretationGap.UNBOUND_OBJECT_HINTS)
        elif bound and readable and not (bound & readable):
            gaps.append(InterpretationGap.NO_READABLE_SEED)

    if any(note.startswith(NOTE_FORMAT_WITHOUT_FIELDS) for note in draft.notes):
        gaps.append(InterpretationGap.FORMAT_WITHOUT_FIELDS)
    if any(note.startswith(NOTE_CONSTRAINT_WITHOUT_OBJECT) for note in draft.notes):
        gaps.append(InterpretationGap.CONSTRAINT_WITHOUT_OBJECT)
    if NOTE_AMBIGUOUS_CONSTRAINT in draft.notes:
        gaps.append(InterpretationGap.AMBIGUOUS_CONSTRAINT)

    return tuple(dict.fromkeys(gaps))
