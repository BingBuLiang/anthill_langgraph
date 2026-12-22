"""Read-only concatenated FTS, no field-specific weighting or raw prose delivery."""

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .models import Source


def _sha(path: Path) -> str:
    with path.open("rb") as f:
        return sha256(f.read()).hexdigest()


@dataclass(frozen=True)
class Hit:
    source: Source
    family: str
    rank: int


class SourceIndex:
    def __init__(self, fulltext=None, cards=None, fulltext_sha256="", cards_sha256=""):
        self.fulltext = Path(fulltext).resolve() if fulltext else None
        self.cards = Path(cards).resolve() if cards else None
        self.fulltext_sha256 = fulltext_sha256.lower()
        self.cards_sha256 = cards_sha256.lower()
        self.version = (self.fulltext_sha256, self.cards_sha256)
        self._stamps: dict[Path, tuple] = {}

    def _check(self, path: Path | None, expected: str) -> bool:
        if path is None or not re.fullmatch(r"[0-9a-f]{64}", expected):
            return False
        try:
            stat = path.stat()
            stamp = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if self._stamps.get(path) == stamp:
                return True
            if _sha(path) != expected:
                return False
            self._stamps[path] = stamp
            return True
        except OSError:
            return False

    def valid(self) -> bool:
        return self._check(self.fulltext, self.fulltext_sha256) and (
            self.cards is None or self._check(self.cards, self.cards_sha256)
        )

    def _connect(self, path):
        return sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)

    @staticmethod
    def _expression(query: str) -> str:
        # Two approved retrieval paths: bounded keyword-OR or grouped lexical
        # phrases. Only our quoting/AND/OR operators reach SQLite.
        if "&&" in query or "|" in query:
            groups = query.casefold().split("&&")
            if len(groups) > 6:
                return ""
            result = []
            for group in groups:
                variants = group.split("|")
                if len(variants) > 8:
                    return ""
                phrases = []
                for variant in variants:
                    tokens = re.findall(r"[^\W_]+", variant)
                    if not tokens or len(tokens) > 8:
                        return ""
                    phrase = " ".join(tokens)
                    if len(phrase) > 64:
                        return ""
                    phrases.append('"' + phrase + '"')
                result.append("(" + " OR ".join(dict.fromkeys(phrases)) + ")")
            return " AND ".join(result)
        tokens = list(dict.fromkeys(re.findall(r"[^\W_]+", query.casefold())))[:24]
        return " OR ".join('"' + t[:64] + '"' for t in tokens)

    def search(self, query: str, limit: int = 8) -> tuple[Hit, ...]:
        if not self.valid():
            return ()
        # Only bounded lexical tokens, no FTS operators from state strings.
        expr = self._expression(query)
        if not expr or not 1 <= limit <= 32:
            return ()
        try:
            with closing(self._connect(self.fulltext)) as db:
                rows = db.execute(
                    """SELECT p.document_id,p.id,p.text_sha256,p.page,p.block
                    FROM chapters JOIN passages p ON p.id=chapters.rowid
                    WHERE chapters MATCH ? ORDER BY bm25(chapters),p.id LIMIT ?""",
                    (expr, limit),
                ).fetchall()
                output = [Hit(Source(*r), "fulltext", i + 1) for i, r in enumerate(rows)]
                if self.cards:
                    with closing(self._connect(self.cards)) as card_db:
                        card_rows = card_db.execute(
                            """SELECT c.passage_id,c.pdf_sha256,c.anchor_sha256,
                            c.page,c.block,c.source_sha256,c.text FROM searchable
                            JOIN cards c ON c.id=searchable.rowid WHERE searchable MATCH ?
                            ORDER BY bm25(searchable),c.id LIMIT ?""",
                            (expr, limit),
                        ).fetchall()
                        for i, (pid, pdf, digest, page, block, card_hash, card_text) in enumerate(
                            card_rows
                        ):
                            # Anchor and formatted method text must agree with the frozen corpus.
                            if sha256(card_text.encode()).hexdigest() != card_hash:
                                continue
                            anchor = db.execute(
                                """SELECT document_id,id,text_sha256,page,block FROM passages
                                WHERE id=?""",
                                (pid,),
                            ).fetchone()
                            if anchor == (pdf, pid, digest, page, block):
                                output.append(Hit(Source(*anchor), "card", i + 1))
                return tuple(output)
        except (OSError, sqlite3.Error):
            return ()
