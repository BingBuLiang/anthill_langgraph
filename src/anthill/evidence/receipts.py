"""Material receipts and stable archive range identities."""

from dataclasses import dataclass
from hashlib import sha256
from json import dumps

from pydantic import JsonValue

from anthill.contracts.observations import OutputStream, RawOutputRef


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


def retained_span_id(receipt: Receipt) -> str:
    return "span:" + sha256(dumps([
        receipt.case_id, receipt.observation_id, receipt.stream, receipt.blob_digest,
        receipt.start, receipt.end,
    ]).encode()).hexdigest()


def _substantive_text(text: str) -> bool:
    return any(not char.isspace() and char not in '[]{},:"' for char in text)
