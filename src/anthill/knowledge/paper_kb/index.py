"""Read-only FTS5 search over digest-pinned full text or reviewed method cards."""

import hashlib
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

type Mode = Literal["fulltext", "card"]


@dataclass(frozen=True, slots=True)
class Hit:
    """Return provenance, never the raw paragraph. For cards source_sha256 hashes the card."""

    rank: int
    bm25: float
    passage_id: int
    pdf_sha256: str
    page: int
    block: int
    source_sha256: str
    card_id: int | None = None
    anchor_sha256: str | None = None


_SQL = {
    "fulltext": """
        SELECT bm25(chapters), p.id, p.document_id, p.page, p.block, p.text_sha256,
               NULL, NULL, p.text
        FROM chapters JOIN passages p ON p.id = chapters.rowid
        WHERE chapters MATCH ? ORDER BY bm25(chapters), p.id LIMIT ?
    """,
    "card": """
        SELECT bm25(searchable), c.passage_id, c.pdf_sha256, c.page, c.block, c.source_sha256,
               c.id, c.anchor_sha256, c.text
        FROM searchable JOIN cards c ON c.id = searchable.rowid
        WHERE searchable MATCH ? ORDER BY bm25(searchable), c.id LIMIT ?
    """,
}


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class _Index:
    mode: Mode
    _db: sqlite3.Connection

    def source_fragments(self, hit: Hit) -> frozenset[str]:
        """Compute local copy-screen fingerprints, not a passage-delivery API."""
        if self.mode != "fulltext" or hit.card_id is not None:
            raise ValueError("a full-text source hit is required")
        row = self._db.execute(
            "SELECT text FROM passages WHERE id=? AND text_sha256=?",
            (hit.passage_id, hit.source_sha256),
        ).fetchone()
        if not row or hashlib.sha256(row[0].encode()).hexdigest() != hit.source_sha256:
            raise ValueError("paper passage changed")
        words = re.findall("[a-z0-9]+", row[0].lower())
        width = min(8, len(words))
        if width < 3:
            return frozenset()
        return frozenset(" ".join(words[i:i + width]) for i in range(len(words) - width + 1))

    def search(self, terms: Sequence[str], *, limit: int = 2) -> tuple[Hit, ...]:
        """OR over complete terms; smaller BM25 is better. Never pad or substitute hits."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer from 1 to 100")
        if (
            isinstance(terms, (str, bytes))
            or len(terms) > 32
            or any(not isinstance(t, str) or not re.fullmatch("[a-z]{3,}", t) for t in terms)
        ):
            raise ValueError("expected at most 32 lowercase ASCII terms of length >= 3")
        if not terms:
            return ()
        expression = " OR ".join(f'"{term}"' for term in terms)
        rows = self._db.execute(_SQL[self.mode], (expression, limit))
        hits = []
        for rank, row in enumerate(rows, 1):
            hit = Hit(rank, *row[:-1])
            text = row[-1]
            if hashlib.sha256(text.encode()).hexdigest() != hit.source_sha256:
                raise ValueError("indexed content failed digest check")
            if self.mode == "card" and not (text.isascii() and 0 < len(text) <= 420):
                raise ValueError("invalid card rendering")
            hits.append(hit)
        return tuple(hits)


@contextmanager
def open_index(mode: Mode, path: Path, expected_sha256: str) -> Iterator[_Index]:
    """Open a trusted immutable release. Its fingerprint must come from outside the DB."""
    if mode not in _SQL:
        raise ValueError("unknown paper index mode")
    path = Path(path).resolve(strict=True)
    if not path.is_file() or sha256_file(path) != expected_sha256:
        raise ValueError("paper index fingerprint mismatch")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        # Detect a wrong backend even for an empty query.
        db.execute("EXPLAIN " + _SQL[mode], ("probe", 1))
        yield _Index(mode, db)
