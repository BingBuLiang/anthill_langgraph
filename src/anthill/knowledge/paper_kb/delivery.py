"""Frozen source-reviewed delivery plans; never reading raw passages into model context."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .index import Hit, Mode, open_index

GUIDANCE_FIELD = "paper_retrieval_guidance"
BOUNDARY = (
    "Optional literature guidance only, not a fact or citable evidence about this case. "
    "Use it only if it suggests an authorized check with an explicit object, observation scope "
    "and distinguishable predictions. Base any diagnosis on actual current observations."
)
_ASSETS = {
    "fulltext": ("anthill_papers.sqlite3", "fulltext_review_notes.json"),
    "card": ("cards.sqlite3", "notes.json"),
}
_MAX_NOTE_BYTES = 2_000_000
_NOTE = re.compile(r"[ -~]{1,420}")
_SHA = re.compile(r"[a-f0-9]{64}")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate paper asset JSON keys")
    return result


@dataclass(frozen=True, slots=True)
class PaperPlan:
    mode: Mode
    index_sha256: str
    notes_sha256: str
    query_terms: tuple[str, ...]
    hits: tuple[Hit, ...]
    notes: tuple[str, ...] = field(repr=False)
    source_fragments: frozenset[str] = field(repr=False)

    @property
    def payload(self) -> dict | None:
        if not self.notes:
            return None
        return {"boundary": BOUNDARY, "notes": list(self.notes)}

    @property
    def note_hashes(self) -> tuple[str, ...]:
        return tuple(_sha(note.encode()) for note in self.notes)

    @property
    def digest(self) -> str | None:
        return _sha(_json_bytes(payload)) if (payload := self.payload) else None

    def receipt(self) -> dict:
        return {
            "mode": self.mode,
            "index_sha256": self.index_sha256,
            "notes_sha256": self.notes_sha256,
            "query_terms": list(self.query_terms),
            "hits": [asdict(hit) for hit in self.hits],
            "note_hashes": list(self.note_hashes),
            "guidance_sha256": self.digest,
        }


def load_paper_plan(
    mode: Mode, index: Path, notes: Path, release_manifest: Path, public_question: str,
) -> PaperPlan:
    """Search all eligible rows before looking up source-reviewed delivery text by hash."""
    from .query import legacy_terms

    if mode not in _ASSETS:
        raise ValueError("unexpected paper retrieval mode")
    manifest = json.loads(release_manifest.read_bytes(), object_pairs_hook=_unique)
    if manifest.get("schema") != "paper-kb/v1" or not isinstance(manifest.get("assets"), dict):
        raise ValueError("unrecognized paper release manifest")
    db_key, note_key = _ASSETS[mode]
    db_sha = manifest["assets"].get(db_key)
    note_sha = manifest.get("delivery_assets", {}).get(note_key) if mode == "fulltext" else (
        manifest["assets"].get(note_key)
    )
    if any(not isinstance(pin, str) or not _SHA.fullmatch(pin) for pin in (db_sha, note_sha)):
        raise ValueError("unreviewed paper asset")
    with notes.open("rb") as f:
        source_notes = f.read(_MAX_NOTE_BYTES + 1)
    if len(source_notes) > _MAX_NOTE_BYTES or _sha(source_notes) != note_sha:
        raise ValueError("paper note asset fingerprint mismatch")
    bank = json.loads(source_notes, object_pairs_hook=_unique)
    if not isinstance(bank, dict) or not all(
        _SHA.fullmatch(key) and isinstance(note, str) and _NOTE.fullmatch(note) and note.strip()
        for key, note in bank.items()
    ):
        raise ValueError("invalid reviewed paper note shape")

    terms = legacy_terms(public_question)
    selected = []
    with open_index(mode, index, db_sha) as corpus:
        hits = corpus.search(terms)
        fragments = (
            frozenset(fragment for hit in hits for fragment in corpus.source_fragments(hit))
            if mode == "fulltext" else frozenset()
        )
        for hit in hits:
            note = bank.get(hit.source_sha256)
            if mode == "card" and (note is None or _sha(note.encode()) != hit.source_sha256):
                raise ValueError("reviewed card differs from indexed card rendering")
            if note is not None:
                selected.append(note)
    for item in selected:
        words = " " + " ".join(re.findall("[a-z0-9]+", item.lower())) + " "
        if any(" " + fragment + " " in words for fragment in fragments):
            raise ValueError("raw phrase in proposed paper note")
    return PaperPlan(mode, db_sha, note_sha, terms, hits, tuple(selected), fragments)
