r"""L1 任务解释：$u\xrightarrow{\operatorname{InterpretTask}}
(\hat g,\hat\pi_u,\hat\omega,\hat\eta)$。

**本模块只做一件事**

把用户的自然语言 Question 拆成四类**候选**：

- $\hat g$：诊断目标（症状、定位粒度偏好）；
- $\hat\pi_u$：用户提出的调查限制（禁止读取、排除故障归因、只查某设备）；
- $\hat\omega$：输出规格；
- $\hat\eta$：报告上下文（拓扑、设计意图、根因线索）。

帽号表示它们尚未被 Host 接受。本模块不连接设备、不核定授权、不产生 Evidence，
也不生成 Hypothesis：用户说的“可能是 VLAN 配置错误”进入 $\eta$，
General Diagnosis 之后提出的候选原因才进入 $\mathcal H_t$。

**为什么先解释、再核定**

\[
u\longrightarrow(\hat g,\hat\pi_u,\hat\omega,\hat\eta)
\longrightarrow\pi\longrightarrow K^{\mathrm{core}}
\longrightarrow\rho_0 .
\]

用户可以在 Question 里写“不要调查 Core_SW_02”，但这句话只能变成
$\hat\pi_u$ 的一部分；能不能读 Core_SW_02 仍由 Host 依据环境清单与策略核定。
反过来，用户没有提出任何限制时 $\hat\pi_u=\varnothing$，这表示“用户没有额外要求”，
不表示系统没有权限。

**实现取向**

v1 只做确定性规则，而且**只保证处理规则覆盖得到的部分**：

- 明确写出症状、字段列表、原因闭集、`exclude / 不要查找故障` 的 Question，
  可以被完整解释；
- 只给出输出格式、口语化描述、对象名与实验设备名不一致等情形，确定性规则
  无法可靠判断，留给 Scoping Agent 补齐。

因此本模块同时提供两个入口：`interpret_task()` 要求解释完整，
`draft_interpretation()` 允许 $\hat g$ 为空。后者配合
`anthill.diagnosis.scoping.detect_gaps()` 判断“哪些没处理”，再由 Application
决定是调用 Agent 还是直接拒绝。换成 LLM 时输出必须仍是 `TaskInterpretation`，
并继续经过 `ResolvePolicy`；模型输出不得直接写入 `TaskContract.readable_devices`。

**本模块也提供线索派生**

`extract_seeds()`、`normalize_device_name()`、`infer_protocol_domains()`、
`classify_symptom_type()` 只从 $\hat g,\hat\eta$ 派生线索，不读环境、不构造范围、
不授予权限：

- 种子 $S_0$ 是派生结果，不是与 $g,\eta$ 并列的第二个事实来源；
- 设备名规范化不证明对象就是设备，是否真实存在仍由可信拓扑决定；
- 协议域只是“先看哪里”的提示，不是能力声明。它只从“网络是什么样”的陈述
  （症状、报告上下文）派生，**不**从 $\hat\omega$ 派生：用户规定的答案空间
  不等于网络事实；
- 症状类型只是“用户报告了哪类异常”的标签，不是根因、不是协议事实；
  规则判不出来就是 `UNCLASSIFIED`，由 Scoping Agent 补充。

Scoping（`anthill.case.scoping`）与缺口判定（`anthill.diagnosis.scoping`）
因此都只依赖本模块，而不必互相依赖。
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.case import (
    DiagnosisGoal,
    OutputSpec,
    ReportedContextItem,
    ReportedContextKind,
    ReportedSymptom,
    SymptomType,
)
from anthill.contracts.errors import TaskInterpretationError
from anthill.knowledge import protocol_acronyms, protocol_knowledge_for_text

# 确定性解释“识别到了要求，却没能提取出对象”的说明前缀。
# Scoping Agent 的缺口判定依赖这两个常量，不要改写它们的开头。
NOTE_FORMAT_WITHOUT_FIELDS = "output format is mentioned but no field list was extracted"
NOTE_CONSTRAINT_WITHOUT_OBJECT = (
    "a device constraint was mentioned but no device identifier was extracted"
)
NOTE_AMBIGUOUS_CONSTRAINT = "a device restriction needs interpretation"

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+|(?<=[。！？])")
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?(?![\d.])")
_INTERFACE = re.compile(
    r"\b(?:Vlanif|Vlan|Loopback|Tunnel|Eth-Trunk|Port-channel|GigabitEthernet"
    r"|TenGigE|Ethernet|XGE|GE|Gi|Eth|Lo|Tu)\s?\d+(?:/\d+)*\b",
    re.IGNORECASE,
)
_COMPOUND_NAME = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b")
_ACRONYM = re.compile(r"\b[A-Z][A-Z0-9]{1,7}\b")
_NAMED_OBJECT = re.compile(
    r"\b(?:host|router|switch|firewall|device|node|server|client|peer)"
    r"\s+(?:named\s+|called\s+)?([A-Za-z][A-Za-z0-9_-]*)",
    re.IGNORECASE,
)
_LEADING_OBJECT = re.compile(
    r"\b(?:from|on|at|via|through)\s+([A-Za-z][A-Za-z0-9_-]*)", re.IGNORECASE
)
_FIELD_GROUP = re.compile(
    r"\b([A-Za-z][A-Za-z0-9_-]*(?:\s*[;|]\s*[A-Za-z][A-Za-z0-9_-]*)+)"
)
_FORMAT_CUE = re.compile(r"format|格式", re.IGNORECASE)
_OUTPUT_CUE = re.compile(
    r"output format|format requirements?|field list|字段|格式|fault-node|fault-port"
    r"|destination-IP|English characters|whitespace|blank lines"
    r"|no extra characters",
    re.IGNORECASE,
)
_SYMPTOM_OUTPUT_EXAMPLE = re.compile(
    r"^\s*(?:fault root causes? include\s*[:：]|"
    r"(?:route|port) fault examples?\s*[:：]|"
    r"[A-Za-z0-9_-]+;(?:\d{1,3}(?:\.\d{1,3}){3}|"
    r"[A-Za-z][A-Za-z-]*\d+(?:/\d+)*);[^;\n]+\s*$)",
    re.IGNORECASE,
)
# 出现在“字段列表”位置却只是普通英文词的记号，说明这不是格式定义。
_FIELD_STOPWORDS = frozenset(
    {
        "use",
        "and",
        "or",
        "the",
        "no",
        "with",
        "for",
        "in",
        "on",
        "of",
        "to",
        "is",
        "are",
        "return",
        "line",
        "lines",
        "format",
        "english",
        "characters",
        "whitespace",
        "blank",
        "categories",
        "fault",
        "faults",
    }
)

# 设备名之后不会跟着这些词；它们只是普通名词，不是对象名。
_NON_OBJECTS = frozenset(
    {
        "the",
        "a",
        "an",
        "this",
        "that",
        "these",
        "those",
        "both",
        "each",
        "any",
        "all",
        "address",
        "interface",
        "faults",
        "fault",
        "cause",
        "order",
        "name",
        "format",
        "line",
        "categories",
        "category",
        "question",
        "topology",
        "requirements",
        "characters",
        "whitespace",
        "lines",
    }
)

# 英文虚词：`_NAMED_OBJECT` / `_LEADING_OBJECT` 会在 "firewall in this question"
# 这类句子里把紧随其后的虚词当成对象名（得到 "in"）。它们不构成设备身份。
# 只列虚词，不按“首字母大写”过滤：合法设备名可以是 ce、r1、core-sw-01。
_FUNCTION_WORDS = frozenset(
    {
        "in",
        "on",
        "at",
        "of",
        "to",
        "for",
        "with",
        "by",
        "from",
        "via",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "it",
        "its",
        "they",
        "them",
        "their",
        "there",
        "here",
        "when",
        "while",
        "after",
        "before",
        "between",
        "under",
        "over",
        "about",
        "without",
        "within",
        "into",
        "through",
        "upon",
        "across",
        "above",
        "below",
        "during",
        "and",
        "or",
        "but",
        "not",
        "no",
        "if",
        "then",
        "than",
        "so",
        "such",
        "per",
        "each",
        "any",
        "all",
        "both",
        "only",
        "also",
        "same",
        "other",
        "another",
    }
)

# 大写缩写里属于协议/格式词而不是节点名的记号。
# 词汇表由 `anthill.knowledge` 的协议知识模型持有（可版本化、可校验），
# 这里只取并集用于过滤；不再在解释层维护第二份协议词汇。
_PROTOCOL_ACRONYMS: frozenset[str] = protocol_acronyms()

# 协议域关键词：只用于给 General Diagnosis 一个起点，不是能力声明。
# 匹配逻辑迁到协议知识模型（`protocol_knowledge_for_text`），保持边界语义不变。

# 症状标记：命中即认为该句报告了一个可识别的异常。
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

_SYMPTOM_MARKERS: tuple[tuple[str, str], ...] = (
    ("dual-master", "VRRP dual-master"),
    ("dual master", "VRRP dual-master"),
    ("both master", "VRRP dual-master"),
    ("unreachable", "destination unreachable"),
    ("cannot access", "destination unreachable"),
    ("can not access", "destination unreachable"),
    ("unable to access", "destination unreachable"),
    ("cannot reach", "destination unreachable"),
    ("can not reach", "destination unreachable"),
    ("unable to reach", "destination unreachable"),
    ("cannot ping", "destination unreachable"),
    ("not reachable", "destination unreachable"),
    ("failed to establish", "session down"),
    ("failed to come up", "session down"),
    ("flapping", "session flapping"),
    ("is down", "object down"),
    ("are down", "object down"),
    ("went down", "object down"),
    ("missing", "object missing"),
    ("not present", "object missing"),
    ("packet loss", "packet loss"),
    ("timed out", "timeout"),
    ("timeouts", "timeout"),
    ("无法访问", "destination unreachable"),
    ("不能访问", "destination unreachable"),
    ("不可达", "destination unreachable"),
    ("不通", "destination unreachable"),
    ("双主", "VRRP dual-master"),
    ("振荡", "session flapping"),
    ("中断", "object down"),
    ("缺失", "object missing"),
    ("丢包", "packet loss"),
    ("超时", "timeout"),
)

_EXCLUSION_CUES = (
    re.compile(
        r"\b(?:do not|don't|must not|should not|never)\b[^.]*\b(?:fault|failure|root cause)s?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:exclude|excluding|except)\b", re.IGNORECASE),
    re.compile(r"(?:不要|不得|禁止|请勿)[^。！？]*?(?:查找|寻找|排查|归因).{0,4}故障"),
)
_READ_DENIAL_CUES = (
    re.compile(
        r"\b(?:do not|don't|must not|should not|never)\b[^.]*\b(?:read|access|log ?in)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(?:禁止|不要|不得)[^。！？]{0,8}(?:读取|访问|登录)"),
)
_NARROWING_CUES = (
    re.compile(r"\bonly\b[^.]*\b(?:investigate|look at|read|examine|check)\b", re.IGNORECASE),
    re.compile(r"(?:仅|只)(?:调查|检查|读取|排查)"),
)
_AMBIGUOUS_RESTRICTION = re.compile(r"\b(?:keep|leave)\s+[^.!?]+?\s+(?:untouched|alone)\b", re.I)
_INTENT_CUES = re.compile(
    r"\b(?:not planned|no plan|does not plan|do not plan|is not planned|won't deploy"
    r"|will not deploy|not intended to)\b|不计划|不打算|不会部署|未规划",
    re.IGNORECASE,
)
_ROOT_CAUSE_CUES = re.compile(
    r"\b(?:may be|might be|could be|possibly|suspect|suspects|likely due to|root cause is)\b"
    r"|可能|怀疑|估计是",
    re.IGNORECASE,
)
_TOPOLOGY_CUES = re.compile(
    r"\b(?:connected|connects?|linked|links?|topology|in that order|peers? with)\b"
    r"|连接|相连|拓扑|依次|直连",
    re.IGNORECASE,
)
_ENVIRONMENT_CUES = re.compile(
    r"\b(?:linux host|containerlab|virtual machine|platform|environment)\b"
    r"|运行环境|操作系统",
    re.IGNORECASE,
)


class UserTaskConstraints(StrictModel):
    r"""用户提出的调查限制 $\hat\pi_u$；它是**候选**，不是授权。

    **语义**

    - 空集表示“用户没有额外要求”，不表示系统没有权限；
    - `requested_devices` 只能收窄调查，不能凭 Question 扩大读取范围；
    - `excluded_fault_targets` 与 `denied_read_devices` 是两个维度：
      排除故障归因不禁止读取，禁止读取也不自动排除故障可能。

    **不变量**

    \[
    \mathrm{requested\_devices}\cap\mathrm{denied\_read\_devices}=\varnothing.
    \]

    Attributes:
        requested_devices: 用户要求只关注哪些设备；只能收窄。
        denied_read_devices: 用户要求禁止读取的设备。
        excluded_fault_targets: 用户要求不得认定为故障根因的设备。
        denied_operations: 用户明确禁止的操作。
    """

    requested_devices: frozenset[str] = frozenset()
    denied_read_devices: frozenset[str] = frozenset()
    excluded_fault_targets: frozenset[str] = frozenset()
    denied_operations: frozenset[str] = frozenset()

    @model_validator(mode="after")
    def no_self_contradiction(self) -> UserTaskConstraints:
        if self.requested_devices & self.denied_read_devices:
            raise ValueError("requested_devices overlaps denied_read_devices")
        return self


class TaskInterpretation(StrictModel):
    r"""Question 的解释结果：$(\hat g,\hat\pi_u,\hat\omega,\hat\eta)$ 加审计备注。

    本对象是 Host 核定前的中间产物。它不能直接当作 `TaskContract` 使用：
    $\hat g$ 需要确认症状非空，$\hat\pi_u$ 需要与 Host 策略一起核定，
    $\hat\omega$ 与 $\hat\eta$ 只是展示与背景信息。

    Attributes:
        question: 被解释的原始 Question $u$；保留原文以便复核。
        goal: 候选诊断目标 $\hat g$。
        requested_constraints: 候选用户限制 $\hat\pi_u$。
        output_spec: 候选输出规格 $\hat\omega$；`None` 表示用户未提出格式要求。
        reported_context: 候选报告上下文 $\hat\eta$。
        notes: 抽取过程中的说明（例如“提到输出格式但未给出字段列表”），
            供人工复核；不参与任何判定。
    """

    question: str = Field(min_length=1)
    goal: DiagnosisGoal
    requested_constraints: UserTaskConstraints = Field(default_factory=UserTaskConstraints)
    output_spec: OutputSpec | None = None
    reported_context: tuple[ReportedContextItem, ...] = ()
    notes: tuple[str, ...] = ()

    def constraints_with_exclusions(self, devices: Iterable[str]) -> UserTaskConstraints:
        r"""把操作者通过命令行附加的排除项并入 $\hat\pi_u$。

        命令行与 Question 都是“用户希望”，两者合并后仍然只是候选，
        必须再经过 `ResolvePolicy` 核定；这里不会直接改动 `TaskContract`。

        Args:
            devices: 操作者要求不得作为故障归因的设备。

        Returns:
            合并后的用户限制候选；没有新增项时原样返回。
        """
        return _merge_cli_exclusions(self.requested_constraints, devices)


def _merge_cli_exclusions(
    current: UserTaskConstraints, devices: Iterable[str]
) -> UserTaskConstraints:
    r"""把命令行排除项并入已有的 $\hat\pi_u$（两个解释结果共用）。"""
    extra = frozenset(device.strip() for device in devices if device.strip())
    if not extra:
        return current
    return UserTaskConstraints(
        requested_devices=current.requested_devices,
        denied_read_devices=current.denied_read_devices,
        excluded_fault_targets=current.excluded_fault_targets | extra,
        denied_operations=current.denied_operations,
    )


class TaskInterpretationDraft(StrictModel):
    r"""确定性解释的**可能不完整**结果；$\hat g$ 允许为空。

    与 `TaskInterpretation` 的唯一区别是 `goal` 可为 `None`：

    \[
    \operatorname{Draft}(u)=(\hat g^{\,?},\hat\pi_u,\hat\omega,\hat\eta),
    \qquad
    \hat g^{\,?}\in\mathcal G\cup\{\bot\}.
    \]

    $\hat g=\bot$ 表示“确定性规则没有识别出可诊断的异常”，**不表示**这段输入
    不是故障描述：它可能只是口语化、缺少标记词，或在描述一种规则没覆盖的异常。
    这类缺口应由 `detect_gaps()` 判定，再交给 Scoping Agent 补齐；
    只有在没有 Agent 或 Agent 仍然补不出 $\hat g$ 时，才拒绝任务。

    Attributes:
        question: 原始 Question $u$。
        goal: 候选诊断目标；`None` 表示确定性规则未识别出症状。
        requested_constraints: 候选用户限制 $\hat\pi_u$。
        output_spec: 候选输出规格 $\hat\omega$。
        reported_context: 候选报告上下文 $\hat\eta$。
        notes: 抽取说明；缺口判定会读取其中的固定前缀。
    """

    question: str = Field(min_length=1)
    goal: DiagnosisGoal | None = None
    requested_constraints: UserTaskConstraints = Field(default_factory=UserTaskConstraints)
    output_spec: OutputSpec | None = None
    reported_context: tuple[ReportedContextItem, ...] = ()
    notes: tuple[str, ...] = ()

    def constraints_with_exclusions(self, devices: Iterable[str]) -> UserTaskConstraints:
        r"""把操作者通过命令行附加的排除项并入 $\hat\pi_u$（见 `TaskInterpretation`）。"""
        return _merge_cli_exclusions(self.requested_constraints, devices)

    def require_goal(self, *, gaps: Iterable[object] = ()) -> TaskInterpretation:
        r"""要求 $\hat g\neq\bot$，否则拒绝任务。

        Args:
            gaps: 缺口标识（任意带 `value` 属性的枚举）；只用于把拒绝理由写清楚。

        Returns:
            完整的解释结果。

        Raises:
            TaskInterpretationError: 确定性规则与 Scoping Agent 都没有给出症状。
        """
        if self.goal is None:
            detail = ""
            codes = [str(getattr(gap, "value", gap)) for gap in gaps]
            if codes:
                detail = " unresolved gaps: " + ", ".join(codes)
            raise TaskInterpretationError(
                "no identifiable fault symptom in the question; "
                "state the observed abnormal behaviour (for example which destination is "
                "unreachable)" + detail
            )
        return TaskInterpretation(
            question=self.question,
            goal=self.goal,
            requested_constraints=self.requested_constraints,
            output_spec=self.output_spec,
            reported_context=self.reported_context,
            notes=self.notes,
        )


def draft_interpretation(question: str) -> TaskInterpretationDraft:
    r"""把 Question 解释为四类候选，允许症状为空。

    解释顺序：

    1. 分句；
    2. 找到报告异常的句子，构造 $\hat g$；一句都没有时保留 $\hat g=\bot$；
    3. 从全文中抽取输出规格 $\hat\omega$；
    4. 从非症状句抽取报告上下文 $\hat\eta$；
    5. 从全文抽取用户限制 $\hat\pi_u$。

    Args:
        question: 用户原始故障叙述。

    Returns:
        可能不完整的解释结果；是否可执行由 `detect_gaps()` 与 Host 决定。
    """
    text = question.strip()
    sentences = _sentences(text)
    symptoms = _symptoms(sentences)
    output_spec, notes = _output_spec(text)
    notes = list(notes)
    constraints, constraint_note = _constraints(sentences)
    if constraint_note is not None:
        notes.append(constraint_note)
    symptom_texts = {symptom.description for symptom in symptoms}
    return TaskInterpretationDraft(
        question=question,
        goal=DiagnosisGoal(symptoms=tuple(symptoms)) if symptoms else None,
        requested_constraints=constraints,
        output_spec=output_spec,
        reported_context=_reported_context(sentences, symptom_texts),
        notes=tuple(notes),
    )


def interpret_task(question: str) -> TaskInterpretation:
    r"""把用户 Question 解释为四类候选，并要求 $\hat g$ 非空。

    这是 `draft_interpretation()` 的严格版本：确定性规则识别不到症状就直接拒绝，
    不调用任何 Agent。需要给 Scoping Agent 兜底的调用方应使用
    `draft_interpretation()` + `detect_gaps()`。

    Args:
        question: 用户原始故障叙述。

    Returns:
        解释结果；其中 `goal.symptoms` 至少一条。

    Raises:
        TaskInterpretationError: 全文没有任何可识别的异常陈述。
    """
    return draft_interpretation(question).require_goal()


def _sentences(text: str) -> tuple[str, ...]:
    return tuple(
        sentence.strip()
        for sentence in _SENTENCE_SPLIT.split(text)
        if sentence.strip()
    )


def scoping_task_limits(question: str) -> tuple[str, ...]:
    """Select explicit user constraints from the original task for Scoping."""
    limits = []
    for clause in _sentences(question):
        if _OUTPUT_CUE.search(clause) or _SYMPTOM_OUTPUT_EXAMPLE.search(clause):
            continue
        if (
            _INTENT_CUES.search(clause) or _AMBIGUOUS_RESTRICTION.search(clause)
            or any(cue.search(clause) for cue in (*_READ_DENIAL_CUES, *_NARROWING_CUES))
            or re.match(
                r"^(?:constraint\s*[:：]|(?:please\s+)?(?:do not|don't|never|avoid)\b|"
                r"约束[:：]?|禁止|请勿|不得|不要|仅限)",
                clause, re.I,
            )
            or re.search(r"\b(?:must not|shall not|restricted to|not permitted to)\b", clause, re.I)
        ):
            limits.append(clause)
    return tuple(dict.fromkeys(limits))


def _symptoms(sentences: Iterable[str]) -> list[ReportedSymptom]:
    symptoms: list[ReportedSymptom] = []
    seen: set[str] = set()
    for sentence in sentences:
        if _OUTPUT_CUE.search(sentence) or _SYMPTOM_OUTPUT_EXAMPLE.search(sentence):
            continue
        if _symptom_label(sentence) is None:
            continue
        description = sentence[:500]
        if description in seen:
            continue
        seen.add(description)
        symptoms.append(
            ReportedSymptom(
                symptom_id=f"symptom-{len(symptoms) + 1}",
                description=description,
                object_hints=object_hints(sentence),
                symptom_type=classify_symptom_type(description),
            )
        )
    return symptoms


def _symptom_label(sentence: str) -> str | None:
    if _ACCESS_PATH_FAILURE.search(sentence):
        return "destination unreachable"
    lowered = sentence.casefold()
    for needle, label in _SYMPTOM_MARKERS:
        if needle in lowered:
            return label
    return None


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


def object_hints(text: str) -> tuple[str, ...]:
    r"""抽取对象线索；只做候选绑定，不保证对象真实存在。

    线索用于两处：症状的 `object_hints`，以及 Scoping 的种子 $S_0$。
    它不是设备清单，也不是授权依据。
    """
    hints: list[str] = []
    for match in _IPV4.finditer(text):
        hints.append(match.group(0))
    if path := _ACCESS_PATH_FAILURE.search(text):
        hints.extend(path.groups())
    for pattern in (_INTERFACE, _COMPOUND_NAME, _NAMED_OBJECT, _LEADING_OBJECT, _ACRONYM):
        for match in pattern.finditer(text):
            token = match.group(1) if match.groups() else match.group(0)
            hints.append(token)
    return _unique_objects(hints)


def _unique_objects(tokens: Iterable[str]) -> tuple[str, ...]:
    unique: list[str] = []
    for token in tokens:
        cleaned = token.strip().strip(".,;:()[]'\"")
        if not cleaned:
            continue
        folded = cleaned.casefold()
        if folded in _NON_OBJECTS or folded in _FUNCTION_WORDS:
            continue
        if cleaned.upper() in _PROTOCOL_ACRONYMS:
            continue
        if _IPV4.fullmatch(cleaned) is None and not any(char.isalnum() for char in cleaned):
            continue
        if cleaned not in unique:
            unique.append(cleaned)
    return tuple(unique)


def normalize_device_name(hint: str) -> str:
    r"""把对象线索规范化成设备标识候选。

    只做保守变换：去空白、去标点、空格转下划线、转大写。它不保证该名字是设备：
    `Core_SW_02` 可能是设备，`Vlanif120` 只是接口，`10.10.10.10` 只是地址。
    是否真的是设备，由 `known_topology` 决定。
    """
    cleaned = hint.strip().strip(".,;:()[]'\"")
    return re.sub(r"\s+", "_", cleaned).upper()


def extract_seeds(
    *, goal: DiagnosisGoal, reported_context: Iterable[ReportedContextItem]
) -> tuple[str, ...]:
    r"""$S_0=\operatorname{ExtractSeeds}(g,\eta)$。

    种子是**派生结果**，不是独立事实来源：它只由症状的对象线索与报告上下文生成，
    因此不会与 $g,\eta$ 互相矛盾。顺序保留首次出现次序，可作为探索优先级。
    """
    seeds: list[str] = []
    for symptom in goal.symptoms:
        seeds.extend(symptom.object_hints)
    for item in reported_context:
        seeds.extend(object_hints(item.statement))
    unique: list[str] = []
    for seed in seeds:
        if seed and seed not in unique:
            unique.append(seed)
    return tuple(unique)


def infer_protocol_domains(
    *,
    goal: DiagnosisGoal,
    reported_context: Iterable[ReportedContextItem],
) -> frozenset[str]:
    r"""从症状与症状相关上下文推断协议 / 功能域。

    **来源限定（为什么只扫这两类）**

    Question 里出现的协议词并不都属于当前调查。VRRP 题里有一句
    “Huawei firewall in this question is not planned to deploy NAT”：它说的是
    设计意图，不是症状涉及的协议。把它当作 `nat` 域，会让后续调查去查一条与
    当前症状无关的路径。

    因此参与推断的只有两类：

    - $g$ 的症状描述：必须解释的异常；
    - $\eta$ 中除 `INTENT_ASSUMPTION` 之外的上下文：与症状相关的报告。

    **$\omega$ 不参与推断**

    用户给出的故障类别闭集（`allowed_fault_reasons`）是**答案空间**，不是网络事实：

    \[
    \omega\not\Rightarrow\text{network protocol fact}.
    \]

    `import-policy` 既可能是 BGP 的导入策略，也可能是任何“导入某类信息”的机制；
    闭集里还可能包含与本次故障无关的干扰项。若用它反推协议，等于让“用户以为
    可能出错的东西”变成“网络上实际运行的东西”。

    因此 $\Pi$ 可以为空，而且空 $\Pi$ 不是失败：范围可以 `READY`（已经知道查哪台
    设备）而协议域为空，表示“当前无法从输入中可靠确定相关协议”。后续由
    General Diagnosis 依据配置、路由表与邻接信息识别协议；空 $\Pi$ 既不触发
    `SCOPE_NOT_READY`，也不阻断初始化。

    **匹配方式**

    关键词按字母边界匹配，而不是裸子串：`nat` 不会命中 `destination`
    （`desti-nat-ion`），`vlan` 不会命中 `vlanif`（后者由 `vlanif` 关键词负责），
    但 `vlanif120` 仍能通过 `vlanif` 命中。词汇表与匹配逻辑来自协议知识模型
    （`anthill.knowledge.protocols`），本函数只负责“取哪几类文本”的限定。
    """
    parts = [symptom.description for symptom in goal.symptoms]
    parts.extend(
        item.statement
        for item in reported_context
        if item.kind is not ReportedContextKind.INTENT_ASSUMPTION
    )
    return protocol_knowledge_for_text(" ".join(parts))


def _output_spec(text: str) -> tuple[OutputSpec | None, tuple[str, ...]]:
    r"""抽取输出规格 $\hat\omega$。

    没有字段列表就不构造 $\omega$：宁可让系统用默认诊断报告格式，
    也不要让解释器猜一个用户从未要求的格式。
    """
    notes: list[str] = []
    groups = [
        match.group(1)
        for match in _FIELD_GROUP.finditer(text)
        if _FORMAT_CUE.search(text[max(0, match.start() - 120) : match.start()])
    ]
    field_sets: list[tuple[str, ...]] = []
    delimiter: str | None = None
    # Natural-language format labels can contain spaces; do not mistake fragments
    # such as "node;destination" for the complete requested field list.
    labels = {
        "fault node": "fault-node", "destination ip": "destination-IP",
        "fault port": "fault-port", "fault root cause": "fault-reason",
    }
    for match in re.finditer(r"output format\s*:\s*([^\n.]+)", text, re.IGNORECASE):
        parts = [part.strip().casefold() for part in match.group(1).split(";")]
        if len(parts) >= 2 and all(part in labels for part in parts):
            fields = tuple(labels[part] for part in parts)
            if fields not in field_sets:
                field_sets.append(fields)
                delimiter = ";"
    if field_sets:
        groups = []
    for group in groups:
        separator = ";" if ";" in group else "|"
        fields = tuple(part.strip() for part in group.split(separator) if part.strip())
        if len(fields) < 2:
            continue
        if any(
            not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", field)
            or field.casefold() in _FIELD_STOPWORDS
            for field in fields
        ):
            continue
        if delimiter is None:
            delimiter = separator
        if fields not in field_sets:
            field_sets.append(fields)

    constraints = _formatting_constraints(text)
    reasons, reason_note = _closed_reason_set(text)
    if reason_note is not None:
        notes.append(reason_note)

    if not field_sets:
        if re.search(r"output format|输出格式", text, re.IGNORECASE):
            notes.append(
                f"{NOTE_FORMAT_WITHOUT_FIELDS}; output_spec left unset instead of guessing a format"
            )
        return None, tuple(notes)

    if len(field_sets) > 1:
        notes.append(
            f"multiple output field sets found ({len(field_sets)}); "
            "the first is primary and the rest are alternate field sets"
        )
    return (
        OutputSpec(
            format="LINE_RECORDS",
            fields=field_sets[0],
            delimiter=delimiter,
            allowed_fault_reasons=reasons,
            one_fault_per_line=bool(
                re.search(r"\bone line\b|\bper line\b|\beach line\b|每行|一行", text, re.IGNORECASE)
            ),
            formatting_constraints=constraints,
            alternate_field_sets=tuple(field_sets[1:]),
        ),
        tuple(notes),
    )


def _formatting_constraints(text: str) -> tuple[str, ...]:
    constraints: list[str] = []
    if re.search(r"\benglish\b|英文", text, re.IGNORECASE):
        constraints.append("ENGLISH_ONLY")
    if re.search(
        r"no extra whitespace|no additional whitespace|no extra spaces?"
        r"|without extra whitespace|无多余空格",
        text,
        re.IGNORECASE,
    ):
        constraints.append("NO_EXTRA_WHITESPACE")
    if re.search(
        r"\b(?:no|without)\b[^.]{0,40}\bblank lines?\b|no empty lines?|无空行",
        text,
        re.IGNORECASE,
    ):
        constraints.append("NO_BLANK_LINES")
    return tuple(constraints)


def _closed_reason_set(text: str) -> tuple[tuple[str, ...], str | None]:
    r"""抽取用户给出的原因闭集。

    没有闭集时返回空元组并给出说明：系统不得为了满足输出格式而编造类别。
    """
    match = re.search(r"categories?\s*[:：]\s*([^.;。；]+)", text, re.IGNORECASE)
    if match is None:
        match = re.search(
            r"fault[-\s]?reasons?[^.;。；]*?[:：]\s*([^.;。；]+)", text, re.IGNORECASE
        )
    if match is not None:
        items: list[str] = []
        for raw in re.split(r"[,，、/]", match.group(1)):
            item = re.sub(r"^(?:or|and)\s+", "", raw.strip(), flags=re.IGNORECASE)
            item = item.strip().strip(".;。；")
            if item and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", item):
                items.append(item)
        if items:
            return tuple(items), None
    if re.search(
        r"permitted categories|allowed categories|允许的类别", text, re.IGNORECASE
    ):
        return (), (
            "fault reasons are restricted to permitted categories, but no closed set was "
            "listed; output_spec.allowed_fault_reasons stays empty and the presenter must "
            "not invent a category"
        )
    return (), None


def _constraints(
    sentences: Iterable[str],
) -> tuple[UserTaskConstraints, str | None]:
    r"""抽取用户限制 $\hat\pi_u$，并报告“有约束措辞但没有对象”的缺口。

    Returns:
        候选限制，以及可选的缺口说明：命中排除 / 禁止读取 / 只查这类措辞，
        却没有抽到任何对象名时，确定性规则无法判断用户在限制谁。
    """
    requested: list[str] = []
    denied_read: list[str] = []
    excluded: list[str] = []
    unresolved_cue = False
    ambiguous = False
    for sentence in sentences:
        devices = object_hints(sentence)
        if any(cue.search(sentence) for cue in _READ_DENIAL_CUES):
            if devices:
                denied_read.extend(devices)
            else:
                unresolved_cue = True
            continue
        if any(cue.search(sentence) for cue in _EXCLUSION_CUES):
            if devices:
                excluded.extend(devices)
            else:
                unresolved_cue = True
            continue
        if any(cue.search(sentence) for cue in _NARROWING_CUES):
            if devices:
                requested.extend(devices)
            else:
                unresolved_cue = True
        elif _AMBIGUOUS_RESTRICTION.search(sentence):
            ambiguous = True
    return (
        UserTaskConstraints(
            requested_devices=frozenset(requested),
            denied_read_devices=frozenset(denied_read),
            excluded_fault_targets=frozenset(excluded),
        ),
        NOTE_CONSTRAINT_WITHOUT_OBJECT if unresolved_cue else NOTE_AMBIGUOUS_CONSTRAINT if ambiguous else None,
    )


def _reported_context(
    sentences: Iterable[str], symptom_texts: set[str]
) -> tuple[ReportedContextItem, ...]:
    r"""抽取报告上下文 $\eta$；症状句已经进入 $g$，不重复记录。"""
    items: list[ReportedContextItem] = []
    for sentence in sentences:
        if sentence[:500] in symptom_texts:
            continue
        if _OUTPUT_CUE.search(sentence):
            continue
        kind = _context_kind(sentence)
        if kind is None:
            continue
        items.append(
            ReportedContextItem(
                kind=kind,
                statement=sentence[:500],
                source_text=sentence[:500],
            )
        )
    return tuple(items)


def _context_kind(sentence: str) -> ReportedContextKind | None:
    if _INTENT_CUES.search(sentence):
        return ReportedContextKind.INTENT_ASSUMPTION
    if _ROOT_CAUSE_CUES.search(sentence):
        return ReportedContextKind.ROOT_CAUSE_HINT
    if _TOPOLOGY_CUES.search(sentence):
        return ReportedContextKind.TOPOLOGY_HINT
    if _ENVIRONMENT_CUES.search(sentence):
        return ReportedContextKind.ENVIRONMENT_DESCRIPTION
    if _INTERFACE.search(sentence):
        return ReportedContextKind.OBJECT_HINT
    return None
