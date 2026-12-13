r"""确定性任务解释留下的缺口，以及“是否值得调用 Agent”的判定。

**边界**

缺口判定是 Host 侧的升级决策：它只读确定性解释结果 $(\hat g,\hat\pi_u,
\hat\omega,\hat\eta)$ 与可信拓扑，不访问网络、不调用模型，也不构造调查范围。
判定结论决定 Application 是调用 Scoping Agent 补齐，还是直接拒绝 / 带说明继续。

线索派生（种子、设备名规范化、协议域）来自 `anthill.entrypoints.interpretation`：
本模块因此只依赖“任务解释”，不依赖 Host 侧的范围构造 `anthill.host.scope`。

**为什么用 $S_0$ 而不是只看症状句**

绑定用的是种子集合 $S_0=\operatorname{ExtractSeeds}(g,\eta)$：报告上下文里的
设备名同样可以定位故障。`Traffic from the client ... CE, ISP, ORIGIN are
connected in that order` 这类叙述，可用于定位的设备来自上下文，
不应因为 `client` 不在可读集合里就判定解释失败。
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum

from anthill.entrypoints.interpretation import (
    NOTE_AMBIGUOUS_CONSTRAINT,
    NOTE_CONSTRAINT_WITHOUT_OBJECT,
    NOTE_FORMAT_WITHOUT_FIELDS,
    TaskInterpretationDraft,
    extract_seeds,
    infer_protocol_domains,
    normalize_device_name,
)
from anthill.contracts.case import SymptomType


class InterpretationGap(StrEnum):
    r"""确定性解释留下的缺口；用于决定是否把 Question 交给 Scoping Agent。

    **是否阻塞**

    只有 `NO_SYMPTOM` 阻塞：没有 $\hat g$ 就没有诊断任务，必须补出来。
    其余缺口表示“解释质量不足”，可以带着说明继续运行，Agent 在时顺手补齐。

    `NO_PROTOCOL_DOMAIN` 尤其不是初始化错误：它只是“还不知道涉及哪个协议”这个
    调查上下文缺口。范围可以 `READY`（对象已知）而协议域为空，
    即

    \[
    \mathrm{NO\_PROTOCOL\_DOMAIN}\not\Rightarrow\mathrm{SCOPE\_NOT\_READY}.
    \]

    把“没有协议域”当成失败，会迫使用户在提问时先替系统选定 BGP / OSPF / VRRP，
    这与 Symptom-Driven RCA 相反。

    Attributes:
        NO_SYMPTOM: 没有识别出任何可诊断的异常行为。
        UNBOUND_OBJECT_HINTS: 有症状，但症状里的对象名一个也绑定不到已部署设备。
        NO_READABLE_SEED: 症状指向的设备都不在本次可读集合内。
        FORMAT_WITHOUT_FIELDS: 提到输出格式，但没有可提取的字段列表。
        CONSTRAINT_WITHOUT_OBJECT: 有排除 / 禁止读取 / 只查的措辞，但没有对象名。
        NO_PROTOCOL_DOMAIN: 没有可推断的协议 / 功能域；属调查上下文缺口，不阻塞。
        UNCLASSIFIED_SYMPTOM: 有症状，但确定性规则给不出语义标签；可由 Agent 补充。
    """

    NO_SYMPTOM = "NO_SYMPTOM"
    UNBOUND_OBJECT_HINTS = "UNBOUND_OBJECT_HINTS"
    NO_READABLE_SEED = "NO_READABLE_SEED"
    FORMAT_WITHOUT_FIELDS = "FORMAT_WITHOUT_FIELDS"
    CONSTRAINT_WITHOUT_OBJECT = "CONSTRAINT_WITHOUT_OBJECT"
    AMBIGUOUS_CONSTRAINT = "AMBIGUOUS_CONSTRAINT"
    NO_PROTOCOL_DOMAIN = "NO_PROTOCOL_DOMAIN"
    UNCLASSIFIED_SYMPTOM = "UNCLASSIFIED_SYMPTOM"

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
                goal=draft.goal, reported_context=draft.reported_context
            )
            if seed.strip()
        }
        bound = hints & topology
        if topology and not bound:
            gaps.append(InterpretationGap.UNBOUND_OBJECT_HINTS)
        elif bound and readable and not (bound & readable):
            gaps.append(InterpretationGap.NO_READABLE_SEED)

        domains = infer_protocol_domains(
            goal=draft.goal,
            reported_context=draft.reported_context,
        )
        if not domains:
            gaps.append(InterpretationGap.NO_PROTOCOL_DOMAIN)
        # 规则给不出标签不等于初始化失败：`UNCLASSIFIED` 本身合法，
        # 这里只是告诉 Application“Agent 在时可以让它补一个语义标签”。
        if any(
            symptom.symptom_type is SymptomType.UNCLASSIFIED
            for symptom in draft.goal.symptoms
        ):
            gaps.append(InterpretationGap.UNCLASSIFIED_SYMPTOM)

    if any(note.startswith(NOTE_FORMAT_WITHOUT_FIELDS) for note in draft.notes):
        gaps.append(InterpretationGap.FORMAT_WITHOUT_FIELDS)
    if any(note.startswith(NOTE_CONSTRAINT_WITHOUT_OBJECT) for note in draft.notes):
        gaps.append(InterpretationGap.CONSTRAINT_WITHOUT_OBJECT)
    if NOTE_AMBIGUOUS_CONSTRAINT in draft.notes:
        gaps.append(InterpretationGap.AMBIGUOUS_CONSTRAINT)

    return tuple(dict.fromkeys(gaps))
