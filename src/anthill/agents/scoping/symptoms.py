"""Classify reported symptoms without claiming a network cause."""

import re

from anthill.contracts.case import SymptomType


# 症状类型线索：只给症状贴语义标签，不判断根因，也不推断协议事实。
# 顺序即优先级：先认明确的“双主 / 缺路由 / 邻接 / 接口 Down”，再认通用的“不可达”。
_DUAL_MASTER_CUES = re.compile(
    r"dual[-\s]?master|both\s+(?:are\s+|become\s+)?master|都是\s*master|双主",
    re.IGNORECASE,
)
_ROUTE_ABSENCE_CUES = re.compile(
    r"\bno\s+(?:matching\s+)?route\s+(?:in|on|for)\b|\bno\s+matching\s+route\b"
    r"|\broute\s+(?:is\s+)?missing\b|\bmissing\s+route\b"
    r"|\bnot\s+(?:present|found)\s+in\s+the\s+routing\s+table\b"
    r"|路由表中?不存在|缺少路由|没有到.{0,20}的路由",
    re.IGNORECASE,
)
_NEIGHBORSHIP_CUES = re.compile(
    r"\bneighbou?rs?\b|\badjacency\b|\bpeering\b"
    r"|\bsession\b[^.]{0,40}\b(?:down|fail\w*|flapp?\w*|not\s+established)\b"
    r"|\bfailed\s+to\s+(?:establish|come\s+up)\b|\bnot\s+established\b"
    r"|邻居|邻接|会话.{0,10}(?:断开|中断|未建立)",
    re.IGNORECASE,
)
_DOWN_CUES = re.compile(
    r"\bdown\b|\bnot\s+up\b|\bwent\s+down\b|\bis\s+unusable\b|无法\s*up|未\s*up|中断",
    re.IGNORECASE,
)
_INTERFACE_TOKEN = re.compile(
    r"\b(?:interface|port|link)\b|\b(?:Vlanif|Vlan|Loopback|Tunnel|Eth-Trunk"
    r"|Port-channel|GigabitEthernet|TenGigE|Ethernet|XGE|GE|Gi|Eth|Lo|Tu)\s?\d",
    re.IGNORECASE,
)
_REACHABILITY_CUES = re.compile(
    r"\bunreachable\b|\bcannot\s+(?:access|reach|ping)\b|\bcan\s+not\s+(?:access|reach|ping)\b"
    r"|\bunable\s+to\s+(?:access|reach)\b|\bnot\s+reachable\b"
    r"|不可达|无法访问|不能访问|访问不了|不通",
    re.IGNORECASE,
)
_ACCESS_PATH_FAILURE = re.compile(
    r"^(?:the\s+)?(?:access|connection|connectivity)\s+from\s+"
    r"([A-Za-z0-9_.:-]+)\s+to\s+([A-Za-z0-9_.:-]+)"
    r"(?:\s*\([^()\n]+\))?\s+(?:fails?|failed|is\s+failing)\b",
    re.IGNORECASE,
)


def classify_symptom_type(description: str) -> SymptomType:
    r"""按确定性规则给症状贴语义标签 $\operatorname{Classify}(g_i)$。

    **只分类，不推断**

    结果只描述“用户报告了哪一类异常”，不证明协议事实、不证明根因，也不读取
    $\omega$：`allowed_fault_reasons` 是答案空间，不能反过来决定症状类型。

    **顺序与保守性**

    先认明确的“双主 / 缺路由 / 邻接断开 / 接口 Down”，再认通用的“不可达”。
    规则看不出来的一律返回 `UNCLASSIFIED`，交给 Scoping Agent 补充；
    错误地贴一个具体标签比留空更糟，因为它会引导后续调查走错方向。

    Args:
        description: 症状原文。

    Returns:
        症状语义标签；无法可靠归类时为 `UNCLASSIFIED`。
    """
    if _DUAL_MASTER_CUES.search(description):
        return SymptomType.VRRP_DUAL_MASTER
    if _ROUTE_ABSENCE_CUES.search(description):
        return SymptomType.ROUTE_ABSENCE
    if _NEIGHBORSHIP_CUES.search(description):
        return SymptomType.NEIGHBORSHIP_FAILURE
    if _DOWN_CUES.search(description) and _INTERFACE_TOKEN.search(description):
        return SymptomType.INTERFACE_DOWN
    if _REACHABILITY_CUES.search(description) or _ACCESS_PATH_FAILURE.search(description):
        return SymptomType.REACHABILITY_FAILURE
    return SymptomType.UNCLASSIFIED


def accept_symptom_type(description: str, proposed: SymptomType) -> SymptomType:
    r"""Host 接受症状类型：确定性规则优先，Agent 只补 `UNCLASSIFIED`。

    \[
    \operatorname{Accept}(g_i,\hat\sigma)=
    \begin{cases}
    \operatorname{Classify}(g_i) & \text{规则能判定}\\
    \hat\sigma & \text{规则判定为 UNCLASSIFIED}
    \end{cases}
    \]

    Agent 因此不能用一个更“具体”的标签覆盖规则已经判定的结果——那等于让
    Agent 改写 $g$ 的语义，而 $g$ 的修訂只能走 TaskContract 修订。

    Args:
        description: 症状原文。
        proposed: Agent 提议的标签。

    Returns:
        实际写入契约的标签。
    """
    rule = classify_symptom_type(description)
    return rule if rule is not SymptomType.UNCLASSIFIED else proposed
