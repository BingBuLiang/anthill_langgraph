"""Deterministic, local CTBench scoring of ADAPT's final root-cause field.

This is NOT an assertion of parity with the official CTBench scorer.  Labels,
Markdown wrappers and a terminal full stop are syntax, not a licence to rewrite
an answer. Node/object/cause spelling, case and internal whitespace are retained.
No vocabulary substring matching, semantic correction or LLM formatter is used.
"""

from __future__ import annotations

import re
from typing import Any

SCORING_POLICY = {
    "name": "local_strict_final_root_cause_v1",
    "source": "result_summary.root_cause",
    "case_sensitive": True,
    "official_scorer_parity_verified": False,
    "semantic_or_vocabulary_normalization": False,
    "model_formatter_used": False,
    "extraction": (
        "Use the terminal explicitly labelled final-answer block, or a field "
        "consisting entirely of answer lines. Remove only enclosing Markdown, "
        "list markers, outer whitespace and one terminal sentence full stop. "
        "Keep field case and internal spacing; reject whitespace at semicolons, "
        "negated/speculative causes and mixed prose/answer blocks."
    ),
}

# Only an explicit, sentence/line-initial final label can select a suffix from
# prose. In particular, 'Candidate CTBench answer:' and 'Not final answer:' do
# not match. Selecting the LAST label drops explicitly superseded conclusions.
_FINAL_LABEL = re.compile(
    r"(?:^|(?<=[.!?])\s+)\s*(?:\*\*)?"
    r"(?:(?:in\s+)?CTBench(?:\s+fault-localization)?\s+(?:answer(?:\s+line)?|format)"
    r"|final\s+(?:answer|diagnosis)(?:\s+line)?)\s*:(?:\*\*)?\s*",
    re.IGNORECASE | re.MULTILINE,
)
_NON_FINAL = re.compile(
    r"\b(?:not|no|never|without|ruled\s+out|excluded?|unconfirmed|candidate|"
    r"possible|possibly|suspected|likely|unlikely|uncertain|maybe|could|may|might|"
    r"hypothes[ei]s|hypothetical|alternativ\w*|previous\w*|earlier|historical|"
    r"retracted|withdrawn|considered|example)\b",
    re.IGNORECASE,
)
_IDENTIFIER = r"[A-Za-z0-9_][A-Za-z0-9_./:-]*"
_CAUSE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 /_-]*")


class MissingFinalResult(ValueError):
    """The input is not a completed ADAPT result payload."""


def validate_line(line: str) -> str | None:
    """Validate, without fixing case or internal whitespace, a bare triple."""
    if not isinstance(line, str) or line != line.strip():
        return None
    parts = line.split(";")
    if len(parts) != 3 or re.search(r"\s;|;\s|[\t\r\n]", line):
        return None
    node, obj, cause = parts
    if not re.fullmatch(_IDENTIFIER, node) or not re.fullmatch(_IDENTIFIER, obj):
        return None
    if not _CAUSE.fullmatch(cause):
        return None
    if node.lower() == "node" or obj.lower() in {"object", "destination"}:
        return None
    if cause.lower().startswith("root cause"):
        return None
    return line


def _unwrap_line(line: str) -> str:
    line = line.strip()
    line = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", line)
    # A period after a Markdown wrapper and one inside it are both formatting.
    removed_period = line.endswith(".")
    if removed_period:
        line = line[:-1]
    for wrapper in ("**", "`"):
        if line.startswith(wrapper) and line.endswith(wrapper):
            line = line[len(wrapper):-len(wrapper)].strip()
    if not removed_period and line.endswith("."):
        line = line[:-1]
    return line


def extract_final_answers(payload: dict[str, Any], vocab: list[str]) -> dict[str, Any]:
    """Extract only asserted triples from the authoritative final diagnosis.

    This intentionally fails closed for arbitrary narrative. A nonempty final
    summary with an empty root_cause is a completed run with no answer; a missing
    summary/root_cause is an incomplete result and must not be silently scored.
    Vocabulary is used only to recognise canonical *negative category names*,
    e.g. 'global VRRP ... not enabled', never to replace or repair any text.
    """
    summary = payload.get("result_summary") if isinstance(payload, dict) else None
    if not isinstance(summary, dict) or not isinstance(summary.get("root_cause"), str):
        raise MissingFinalResult("Expected result_summary.root_cause as a string; no completed final result found.")
    raw = summary["root_cause"]
    text = raw.strip()
    report: dict[str, Any] = {
        "source": "result_summary.root_cause",
        "raw_final_root_cause": raw,
        "status": "no_answer",
        "mode": "standalone_answer_block",
        "predicted": [],
        "rejected": [],
    }
    if not text:
        return report
    labels = list(_FINAL_LABEL.finditer(text))
    if labels:
        text = text[labels[-1].end():]
        report["mode"] = "terminal_explicit_final_answer_block"
    canonical = {v.casefold() for v in vocab}
    accepted: list[str] = []
    rejected: list[dict[str, str]] = []
    fence_open = False
    for raw_line in text.splitlines():
        clean = raw_line.strip()
        if not clean:
            continue
        if clean.startswith("```"):
            if clean not in {"```", "```text", "```plaintext"}:
                rejected.append({"text": raw_line, "reason": "unsupported_code_fence"})
            else:
                fence_open = not fence_open
            continue
        line = _unwrap_line(raw_line)
        validated = validate_line(line)
        if not validated:
            rejected.append({"text": raw_line, "reason": "not_a_strict_answer_line_or_contains_prose"})
            continue
        cause = validated.split(";")[2]
        if cause.casefold() not in canonical and _NON_FINAL.search(cause):
            rejected.append({"text": raw_line, "reason": "negated_or_speculative_cause"})
            continue
        if validated not in accepted:
            accepted.append(validated)
    if fence_open:
        rejected.append({"text": "```", "reason": "unclosed_code_fence"})
    # Mixed prose/answer text may negate or qualify otherwise well-formed lines.
    # Never silently salvage only its convenient-looking triples.
    if rejected:
        report["status"] = "unparseable_or_unasserted_final_answer"
        report["rejected"] = rejected
        report["unscored_lines_in_rejected_block"] = accepted
    elif accepted:
        report["status"] = "parsed"
        report["predicted"] = accepted
    return report


def score_answers(predicted: list[str], expected: list[str]) -> dict[str, Any]:
    """Local, case-sensitive exact-set score; not claimed as official parity."""
    exp_set = {line for line in expected if line.strip()}
    pre_set = {line for line in predicted if line.strip()}
    matched = pre_set & exp_set
    return {
        "expected_faults": sorted(exp_set),
        "predicted_faults": sorted(pre_set),
        "exact_matches": sorted(matched),
        "extra_lines": sorted(pre_set - exp_set),
        "missing_lines": sorted(exp_set - pre_set),
        "exact_score": len(matched),
        "expected_count": len(exp_set),
        "predicted_count": len(pre_set),
        "precision": len(matched) / len(pre_set) if pre_set else 0.0,
        "recall": len(matched) / len(exp_set) if exp_set else 0.0,
        "f1": 2 * len(matched) / (len(pre_set) + len(exp_set)) if pre_set or exp_set else 0.0,
    }
