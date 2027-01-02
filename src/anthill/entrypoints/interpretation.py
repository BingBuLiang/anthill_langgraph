"""Extract reported symptoms, explicit constraints and unverified hints from the original question."""

from __future__ import annotations

import re
from collections.abc import Iterable

from pydantic import Field

from anthill.case.records import (
    DiagnosisGoal,
    OutputSpec,
    Symptom,
    UserTaskConstraints,
)
from anthill.contracts.base import StrictModel
from anthill.contracts.errors import ContractViolation
from anthill.ctbench.output import _closed_reason_set, scoring_fields
from anthill.knowledge import protocol_acronyms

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
# 词汇表由 `anthill.knowledge` 的协议词汇查询提供，
# 这里只取并集用于过滤；不再在解释层维护第二份协议词汇。
_PROTOCOL_ACRONYMS: frozenset[str] = protocol_acronyms()

# Only detect reported abnormal behavior. Preserve the original words.
_SYMPTOM_MARKERS = (
    "dual-master",
    "dual master",
    "both master",
    "unreachable",
    "cannot access",
    "can not access",
    "unable to access",
    "cannot reach",
    "can not reach",
    "unable to reach",
    "cannot ping",
    "not reachable",
    "failed to establish",
    "failed to come up",
    "flapping",
    "is down",
    "are down",
    "went down",
    "missing",
    "not present",
    "packet loss",
    "timed out",
    "timeouts",
    "无法访问",
    "不能访问",
    "不可达",
    "不通",
    "双主",
    "振荡",
    "中断",
    "缺失",
    "丢包",
    "超时",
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
_ACCESS_PATH_FAILURE = re.compile(
    r"^(?:the\s+)?(?:access|connection|connectivity)\s+from\s+"
    r"([A-Za-z0-9_.:-]+)\s+to\s+([A-Za-z0-9_.:-]+)"
    r"(?:\s*\([^()\n]+\))?\s+(?:fails?|failed|is\s+failing)\b",
    re.IGNORECASE,
)




class TaskInterpretationError(ContractViolation):
    """缺少构造诊断任务所需的症状或上下文。"""

    code = "TASK_INTERPRETATION_INCOMPLETE"


class TaskInterpretation(StrictModel):
    """Reported task before Host admission. User statements confer no authority."""

    question: str = Field(min_length=1)
    goal: DiagnosisGoal
    diagnostic_conditions: tuple[str, ...] = Field(default=(), exclude_if=lambda v: not v)
    requested_constraints: UserTaskConstraints = Field(default_factory=UserTaskConstraints)
    output_spec: OutputSpec | None = None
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


class TaskInterpretationDraft(StrictModel):
    """Allow missing symptoms until interpretation has resolved the gaps."""

    question: str = Field(min_length=1)
    goal: DiagnosisGoal | None = None
    requested_constraints: UserTaskConstraints = Field(default_factory=UserTaskConstraints)
    output_spec: OutputSpec | None = None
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
            notes=self.notes,
        )


def draft_interpretation(question: str, *, scoping: bool = False) -> TaskInterpretationDraft:
    """Preserve the question and identify reported symptoms and explicit restrictions."""
    text = question.strip()
    sentences = _sentences(text)
    symptoms = [] if scoping else _symptoms(sentences)
    output_spec, notes = _output_spec(text)
    notes = list(notes)
    constraints, constraint_note = _constraints(sentences)
    if constraint_note is not None:
        notes.append(constraint_note)
    return TaskInterpretationDraft(
        question=question,
        goal=DiagnosisGoal(symptoms=tuple(symptoms)) if symptoms else None,
        requested_constraints=constraints,
        output_spec=output_spec,
        notes=tuple(notes),
    )


def _sentences(text: str) -> tuple[str, ...]:
    return tuple(
        sentence.strip()
        for sentence in _SENTENCE_SPLIT.split(text)
        if sentence.strip()
    )


def _symptoms(sentences: Iterable[str]) -> list[Symptom]:
    symptoms: list[Symptom] = []
    seen: set[str] = set()
    for sentence in sentences:
        if _OUTPUT_CUE.search(sentence) or _SYMPTOM_OUTPUT_EXAMPLE.search(sentence):
            continue
        if not _ACCESS_PATH_FAILURE.search(sentence) and not any(
            marker in sentence.casefold() for marker in _SYMPTOM_MARKERS
        ):
            continue
        if sentence in seen:
            continue
        seen.add(sentence)
        symptoms.append(
            Symptom(
                symptom_id=f"symptom-{len(symptoms) + 1}",
                description=sentence,
                object_hints=object_hints(sentence),
            )
        )
    return symptoms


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


def extract_seeds(*, goal: DiagnosisGoal, question: str) -> tuple[str, ...]:
    """Keep symptom hints first. Other operator statements remain unverified leads."""
    hints = [hint for symptom in goal.symptoms for hint in symptom.object_hints]
    for sentence in _sentences(question):
        if not _OUTPUT_CUE.search(sentence) and not _SYMPTOM_OUTPUT_EXAMPLE.search(sentence):
            hints.extend(object_hints(sentence))
    return tuple(dict.fromkeys(hints))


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
    field_sets, delimiter = scoring_fields(text)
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
        if any(cue.search(sentence) for cue in _READ_DENIAL_CUES):
            devices = object_hints(sentence)
            if devices:
                denied_read.extend(devices)
            else:
                unresolved_cue = True
            continue
        if any(cue.search(sentence) for cue in _EXCLUSION_CUES):
            devices = object_hints(sentence)
            if devices:
                excluded.extend(devices)
            else:
                unresolved_cue = True
            continue
        if any(cue.search(sentence) for cue in _NARROWING_CUES):
            devices = object_hints(sentence)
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
