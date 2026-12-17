"""Approve exact reviewed notes only in the current GDA context, not in history."""

import json
import re
from collections.abc import Callable

from anthill.knowledge.paper_kb.delivery import GUIDANCE_FIELD, PaperPlan

from .wire import Rejected, _deserialize

_OLD = {"paper_method_guidance", "paper_method_unit_id", "research_notes"}
_LOCAL = {"source_sha256", "pdf_sha256", "passage_id", "notes_sha256", "card_id", "anchor_sha256"}


def require_reviewed(plan: PaperPlan) -> Callable[[dict], list[str]]:
    installed_payload = plan.payload
    notes = plan.notes
    expected_hashes = list(plan.note_hashes)
    fragments = plan.source_fragments

    def check(body: dict) -> list[str]:
        messages = body["messages"]
        gda = any(
            row["role"] == "system"
            and str(row.get("content")).startswith("# General Diagnosis Agent")
            for row in messages
        )
        # This very last user context, and not a previous user/tool/assistant message.
        current_user = max(
            (i for i, row in enumerate(messages) if row["role"] == "user"), default=-1
        )
        target = ("messages", current_user, "content", "context_pack")
        try:
            user = _deserialize(messages[current_user]["content"]) if current_user >= 0 else {}
        except json.JSONDecodeError:
            user = {}
        active = isinstance(user, dict) and (
            user.get("final_turn") is False and user.get("execution_phase") == "INVESTIGATION"
        )
        found = False

        def walk(item, path: tuple, *, decoded: bool = False):
            nonlocal found
            if isinstance(item, dict):
                if (_OLD | _LOCAL) & item.keys():
                    raise Rejected("UNREVIEWED_PAPER_METADATA")
                if GUIDANCE_FIELD in item:
                    if (
                        found
                        or path != target
                        or not decoded
                        or not gda
                        or not active
                        or installed_payload is None
                        or item[GUIDANCE_FIELD] != installed_payload
                    ):
                        raise Rejected("UNREVIEWED_GUIDANCE")
                    found = True
                for key, value in item.items():
                    if key != GUIDANCE_FIELD:
                        walk(value, (*path, key), decoded=decoded)
            elif isinstance(item, list):
                for index, value in enumerate(item):
                    walk(value, (*path, index), decoded=decoded)
            elif isinstance(item, str):
                if item.lstrip().startswith(("{", "[", '"')):
                    try:
                        inner = _deserialize(item)
                    except json.JSONDecodeError:
                        pass
                    else:
                        walk(inner, path, decoded=not decoded)
                        return
                if GUIDANCE_FIELD in item or any(note in item for note in notes):
                    raise Rejected("ORPHAN_PAPER_TEXT")

        walk(body, ())
        if fragments:
            encoded = json.dumps(body, ensure_ascii=True)
            words = " " + " ".join(re.findall("[a-z0-9]+", encoded.lower())) + " "
            if any(f" {phrase} " in words for phrase in fragments):
                raise Rejected("MATCHED_SOURCE_FRAGMENT")
        return expected_hashes if found else []

    return check
