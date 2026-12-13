"""Material receipts and stable archive range identities."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256
from json import dumps
from re import Match, sub
from typing import cast

from pydantic import JsonValue

from anthill.evidence.observation_records import OutputStream, RawOutputRef


@dataclass(frozen=True, slots=True)
class Receipt:
    case_id: str
    observation_id: str
    stream: OutputStream
    start: int
    end: int
    blob_digest: str
    slice_digest: str
    raw_ref: RawOutputRef
    epoch_match: str
    epochs: tuple[object, ...]
    task_revision: int

    @property
    def source(self) -> tuple[object, ...]:
        return (
            self.case_id, self.task_revision, self.epochs, self.observation_id,
            self.stream, self.blob_digest,
        )

    @property
    def locator(self) -> tuple[object, ...]:
        return (*self.source, self.start, self.end)

    def audit(self, identity: str) -> dict[str, JsonValue]:
        return {
            "receipt_id": identity, "observation_id": self.observation_id, "stream": self.stream,
            "start_byte": self.start, "end_byte": self.end, "blob_digest": self.blob_digest,
            "slice_digest": self.slice_digest,
        }


def raw_window_bytes(feedback: dict | None) -> int:
    return sum(len(window["text"].encode()) for window in (feedback or {}).get("windows", ())
               if isinstance(window.get("text"), str))


def retained_span_id(receipt: Receipt) -> str:
    return "span:" + sha256(dumps([
        receipt.case_id, receipt.observation_id, receipt.stream, receipt.blob_digest,
        receipt.start, receipt.end,
    ]).encode()).hexdigest()


def _substantive_text(text: str) -> bool:
    return any(not char.isspace() and char not in '[]{},:"' for char in text)


def delivered_fact_refs(wire: dict) -> set[str]:
    """A summary without its active fact is an index, not a delivered fact."""
    return {
        row["evidence_id"] for row in wire.get("evidence_summary", ())
        if row.get("active", True) and row.get("epoch_match") != "MISMATCH" and row.get("fact")
    }


def delivered_answer_refs(wire: dict, receipts: Callable[[str], tuple[str, ...]]) -> set[str]:
    """Only the receiver's own answer receipts can qualify raw references."""
    return {
        row["evidence_id"] for row in wire.get("observation_summary", ())
        if row.get("evidence_id") and row["active"]
        and row["epoch_match"] != "MISMATCH"
        and receipts(row["observation_id"])
    }


def delivered_lookup_ref(feedback: object) -> str | None:
    if not isinstance(feedback, dict) or feedback.get("active") is not True:
        return None
    normalized = feedback.get("normalized_evidence")
    if (
        isinstance(normalized, dict) and isinstance(ref := normalized.get("evidence_id"), str)
        and normalized.get("fact") and feedback.get("epoch_match") not in ("HISTORICAL", "MISMATCH")
    ):
        return ref
    return None


def project_foreign_receipts[T](
    value: T, *, events: Sequence[dict], actor: str,
    sources: Callable[[], Callable[[str], str | None]] | None,
) -> T:
    """Project already authorized provenance without another actor's Receipt."""
    receipts = {
        f"receipt:{row['receipt_id']}": row
        for event in events
        if event["kind"] == "evidence_window_delivered"
        and (row := event["payload"]).get("actor") != actor
    }
    if not receipts:
        return value
    locate = sources() if sources is not None else None

    def replace_receipt(match: Match[str]) -> str:
        ref = match.group()
        if (source := receipts.get(ref)) is None:
            return ref
        if locate is not None and (observation := locate(ref)) is not None:
            return source.get("evidence_ref") or observation
        return "source not available to this assignment"

    def project(item):
        if isinstance(item, str) and "receipt:" in item:
            return sub(r"\breceipt:[A-Za-z0-9_-]+", replace_receipt, item)
        if isinstance(item, dict):
            return {key: project(child) for key, child in item.items()}
        if isinstance(item, list):
            return [project(child) for child in item]
        return item

    return cast(T, project(value))


def window_key(window: dict) -> tuple:
    return tuple(window.get(field) for field in (
        "observation_id", "stream", "blob_digest", "start_byte", "end_byte",
    ))


def report_receipts(
    events: Sequence[dict], actor: str,
) -> tuple[dict[str, dict], Callable[[str], str | None]]:
    """Resolve a producer's source only to identical bytes actually received by this verifier."""
    receipts = {
        f"receipt:{row['receipt_id']}": row
        for event in events
        if event["kind"] == "evidence_window_delivered"
        and (row := event["payload"]).get("substantive")
    }
    own = {
        window_key(row) + (row["slice_digest"],): ref
        for ref, row in receipts.items() if row["actor"] == actor
    }

    def received(ref: str) -> str | None:
        original = receipts.get(ref)
        if original is None:
            return None
        return own.get(window_key(original) + (original["slice_digest"],))

    return receipts, received


def report_observations(
    material: Sequence[str], *, evidence: Callable, receipts: dict[str, dict], visible_span: Callable | None,
) -> tuple[str, ...]:
    """Resolve observation identities only after the cited material has been authorized."""
    observations = []
    for ref in material:
        if record := evidence(ref):
            observations.append(record.observation_id)
        elif row := receipts.get(ref):
            observations.append(row["observation_id"])
        elif visible_span is not None and ref.startswith("span:"):
            if span := visible_span(ref):
                observations.append(span.observation_id)
    return tuple(dict.fromkeys(observations))
