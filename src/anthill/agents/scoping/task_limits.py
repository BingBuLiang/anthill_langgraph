"""Select the original constraints to include in the Scoping input."""

import re

from anthill.entrypoints.interpretation import (
    _AMBIGUOUS_RESTRICTION, _INTENT_CUES, _NARROWING_CUES, _OUTPUT_CUE,
    _READ_DENIAL_CUES, _SYMPTOM_OUTPUT_EXAMPLE, _sentences,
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
