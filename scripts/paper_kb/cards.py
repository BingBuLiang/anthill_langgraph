"""Compile independently reviewed JSONL rows, preserving all provenance locally."""

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable, Iterator
from pathlib import Path

FIELDS = ("action", "requires", "support", "refute", "stop")
EXCLUDED = {"no_method_found", "evaluation_only", "insufficient_source"}
RENDER = (
    "Check: {action} | Requires: {requires} | Support: {support} | Refute: {refute} | Stop: {stop}"
)
_FORBIDDEN = re.compile(
    r"\b(?:CTBench|Anthill|DeepSeek|GDA|Vlanif\d+|Q\s*\d+|question\s*\d+|golden[_ -]?"
    r"solution|standard[_ -]?answer|prompt|ignore (?:all|previous)|api[_ -]?key|"
    r"answer[_ -]?key|holdout|scenario[_ -]?id|raw[_ -]?cli|paper_method_guidance|"
    r"password|passwd|credential|authentication-key|payload|exploit)\b"
    r"|https?://|[/\\]{2}|[A-F0-9]{32,}|(?:\d+\.){3}\d+|[\x00-\x1f\x7f]|"
    r"[\x22\x60{}<>\\|]|[A-Za-z]+_[A-Za-z]+_\d+",
    re.I,
)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _unique(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def _check_field(value: str) -> None:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not 8 <= len(value) <= 420
        or value != " ".join(value.split())
        or len(re.findall(r"[a-zA-Z]+", value)) < 2
        or _FORBIDDEN.search(value)
        or value.lower() in {"not applicable", "unknown value", "not available"}
    ):
        raise ValueError("invalid or unsafe review field")


def _anchors(db: sqlite3.Connection, pdf: str, ids: list[int]) -> list[dict]:
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 10
        or any(type(i) is not int or i < 1 for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("invalid anchor list")
    anchors = []
    for pid in ids:
        row = db.execute(
            "SELECT page, block, text_sha256, text FROM passages WHERE id=? AND document_id=?",
            (pid, pdf),
        ).fetchone()
        if not row or row[2] != digest(row[3]):
            raise ValueError("missing, cross-document, or corrupted anchor")
        anchors.append(
            dict(passage_id=pid, pdf_sha256=pdf, page=row[0], block=row[1], text_sha256=row[2])
        )
    return anchors


def _review(db: sqlite3.Connection, docs: dict, row: dict) -> dict:
    if not isinstance(row, dict) or type(row.get("i")) is not int or row["i"] not in docs:
        raise ValueError("unknown reviewed source")
    i, status = row["i"], row.get("status")
    pdf, work_id = docs[i]
    record = dict(i=i, pdf_sha256=pdf, work_id=work_id, status=status, methods=[])
    if status in EXCLUDED:
        if row.keys() != {"i", "status", "reason", "anchors"}:
            raise ValueError("invalid exclusion record")
        _check_field(row["reason"])
        record.update(reason=row["reason"], anchors=_anchors(db, pdf, row["anchors"]))
        return record
    if (
        status != "candidate"
        or row.keys() != {"i", "status", "methods"}
        or not isinstance(row["methods"], list)
        or not row["methods"]
    ):
        raise ValueError("invalid candidate")
    for method in row["methods"]:
        if not isinstance(method, dict) or method.keys() != {*FIELDS, "anchors"}:
            raise ValueError("unexpected method fields")
        fields = {key: method[key] for key in FIELDS}
        for value in fields.values():
            _check_field(value)
        text = RENDER.format(**fields)
        if len(text) > 420 or len(set(map(str.lower, fields.values()))) != len(FIELDS):
            raise ValueError("oversized rendering or repeated roles")
        record["methods"].append(
            dict(
                fields=fields,
                anchors=_anchors(db, pdf, method["anchors"]),
                source_sha256=digest(text),
            )
        )
    return record


def _spans(text: str) -> Iterator[tuple[str, ...]]:
    words = re.findall("[a-z0-9]+", text.lower())
    for offset in range(len(words) - 7):
        yield tuple(words[offset : offset + 8])


def compile_reviews(db: sqlite3.Connection, shards: Iterable[Path]) -> tuple[list, dict, list]:
    """Source order fixes document and card IDs, independent of the input file order."""
    docs = dict(enumerate(db.execute("SELECT id, work_id FROM documents ORDER BY id"), 1))
    reviewed = {}
    for path in shards:
        with path.open(encoding="utf-8-sig") as stream:
            for line, text in enumerate(stream, 1):
                if not text.strip():
                    continue
                try:
                    row = _review(db, docs, json.loads(text, object_pairs_hook=_unique))
                    if row["i"] in reviewed:
                        raise ValueError("duplicate source review")
                    reviewed[row["i"]] = row
                except (ValueError, TypeError) as exc:
                    raise ValueError(f"{path.name}:{line}: {exc}") from exc
    if not docs or reviewed.keys() != docs.keys():
        raise ValueError("incomplete source review")
    coverage = [reviewed[i] for i in docs]
    notes, rows, spans = {}, [], set()
    for record in coverage:
        for method in record["methods"]:
            anchor = method["anchors"][0]
            key = method["source_sha256"]
            if key in notes:
                raise ValueError("duplicate card")
            notes[key] = RENDER.format(**method["fields"])
            for value in method["fields"].values():
                spans.update(_spans(value))
            rows.append(
                (
                    len(rows) + 1,
                    record["i"],
                    anchor["passage_id"],
                    record["pdf_sha256"],
                    anchor["page"],
                    anchor["block"],
                    anchor["text_sha256"],
                    key,
                    notes[key],
                )
            )
    if not rows:
        raise ValueError("no eligible cards")
    for (text,) in db.execute("SELECT text FROM passages"):
        if not spans.isdisjoint(_spans(text)):
            raise ValueError("review contains a copied eight-token span")
    return coverage, notes, rows
