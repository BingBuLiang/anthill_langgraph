"""Host checks for untrusted Question proposals before applying deployment policy."""

import re
from collections import Counter
from collections.abc import Collection

from anthill.case.records import DiagnosisGoal, Symptom, UserTaskConstraints
from anthill.entrypoints.interpretation import (
    TaskInterpretation,
    TaskInterpretationError,
    _output_spec,
)
from anthill.entrypoints.task_interpreter import QuestionProposal


def _mention(text: str, name: str, *, bound: bool) -> str | None:
    # Literal matching only. Do not accept R1 inside R10, SW-R1, or a partial address.
    key = name.strip()
    pattern = r"(?<![\w-])(?<!\w\.)" + re.escape(key) + r"(?![\w-]|\.\w)"
    match = re.search(pattern, text, re.ASCII | (re.I if bound else 0))
    return match.group() if match else None


# Independently enforce direct device commands even when the response omits them.
# A diagnostic focus ("only investigate ...") does not imply an access restriction.
_DIRECT = {
    "deny_read": (
        r"\b(?:do not|don't|must not|should not|never)\s+(?:read|access|inspect|log ?in to)\b"
        r"|(?:禁止|不要|不得|请勿)(?:读取|访问|查看|登录)"
    ),
    "limit_read_to": r"\bonly\s+(?:read|access)\b|(?:仅|只)(?:允许)?(?:读取|访问)",
    "exclude_fault_target": (
        r"\b(?:do not|don't|must not|never)\s+(?:look for faults on|attribute faults? to)\b"
        r"|(?:不要|不得|禁止|请勿)(?:将故障归因于|归因于)"
    ),
}


def _direct_restrictions(question: str):
    if re.search(
        r"\b(?:keep|leave)\s+[^.!?]+?\s+(?:untouched|alone)\b"
        r"|\bno\s+[^.!?;\n]*\b(?:config(?:uration)? dumps?|reads?)\s+(?:from|to|on)\b"
        r"|\bno access to\b[^.!?;\n]*\b(?:allowed|permitted)\b",
        question,
        re.I,
    ):
        raise TaskInterpretationError("CONSTRAINT_UNRESOLVED: clarify access restriction")
    for match in re.finditer(
        r"\bkeep\s+([^.!?;\n]+?)\s+out of (?:the )?observation(?:s| set)\b", question, re.I
    ):
        yield "deny_read", match.group(1), match.group()
    # Separate adjacent commands, keeping comma-separated device lists together.
    commands = "|".join(_DIRECT.values())
    end = rf"[。！？;；!?\n]|\.(?=\s|$)|(?:[,，]\s*|\band\s+)(?=(?:and\s+)?(?:{commands}))"
    for kind, cue in _DIRECT.items():
        for match in re.finditer(cue, question, re.I):
            tail = re.split(end, question[match.end() :], maxsplit=1, flags=re.I)[0]
            names = re.sub(r"^\s*(?:devices?\s+|设备)", "", tail, flags=re.I)
            yield kind, names, match.group() + tail


def _constraints(question: str, counts: Counter[str]) -> tuple[UserTaskConstraints, list[str]]:
    """Bind explicit limits from the original request independently of either proposal."""
    allowed = None
    denied = set()
    excluded = set()
    clauses = []
    for kind, names, clause in _direct_restrictions(question):
        clauses.append(clause.strip())
        objects = re.split(
            r"\s*(?:[,，、]\s*(?:and\b|or\b)?|\band\b|\bor\b|和|及)\s*",
            names.strip(),
            flags=re.I,
        )
        targets = {name.strip().upper() for name in objects}
        if any(counts[key] != 1 for key in targets):
            raise TaskInterpretationError("CONSTRAINT_UNRESOLVED: device not uniquely bound")
        if kind == "limit_read_to":
            allowed = targets if allowed is None else allowed & targets
        elif kind == "deny_read":
            denied.update(targets)
        else:
            excluded.update(targets)
    if allowed is not None:
        allowed -= denied
        if not allowed:
            raise TaskInterpretationError("CONSTRAINT_CONFLICT: no readable devices")
    constraints = UserTaskConstraints(
        requested_devices=frozenset(allowed or ()),
        denied_read_devices=frozenset(denied),
        excluded_fault_targets=frozenset(excluded),
        denied_operations=frozenset(),
    )
    return constraints, clauses


def check_question(
    question: str,
    proposal: QuestionProposal,
    devices: Collection[str],
) -> tuple[TaskInterpretation, tuple[str, ...]] | str:
    """Check all spans before constructing the existing task and policy inputs."""
    counts = Counter(device.strip().upper() for device in devices)
    errors = []
    for field in ("symptoms", "conditions"):
        for i, quote in enumerate(getattr(proposal, field)):
            if quote not in question:
                errors.append(f"{field}[{i}]")

    hints = {}
    for i, hint in enumerate(proposal.object_hints):
        key = hint.strip().upper()
        bound = counts[key] == 1
        raw = _mention(question, hint, bound=bound)
        if raw is None:
            errors.append(f"object_hints[{i}]")
        else:
            hints[raw] = key if bound else raw
    if errors:
        return "Copy verbatim from the question: " + ", ".join(errors)
    if not proposal.symptoms:
        raise TaskInterpretationError("NO_SYMPTOM: no reported behavior")

    constraints, clauses = _constraints(question, counts)
    conditions = tuple(
        text
        for text in dict.fromkeys(proposal.conditions)
        if text.strip().rstrip(".。;；!?！？") not in clauses
    )
    reports = tuple(dict.fromkeys(proposal.symptoms))
    symptoms = tuple(
        Symptom(
            symptom_id=f"symptom-{i}",
            description=text,
            source_quote=text,
            # A shared hint list cannot establish cross-sentence ownership.
            object_hints=tuple(
                raw for raw in hints if len(reports) == 1 or _mention(text, raw, bound=False)
            ),
        )
        for i, text in enumerate(reports, 1)
    )
    spec, notes = _output_spec(question.strip())
    result = TaskInterpretation(
        question=question,
        goal=DiagnosisGoal(symptoms=symptoms),
        diagnostic_conditions=conditions,
        requested_constraints=constraints,
        output_spec=spec,
        notes=notes,
    )
    return result, tuple(dict.fromkeys(hints.values()))
