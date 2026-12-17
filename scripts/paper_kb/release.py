"""Offline import from normalized source rows and independent review shards."""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from anthill.knowledge.paper_kb import sha256_file

from .cards import compile_reviews, digest

_FULL_SCHEMA = """
    CREATE TABLE documents(id TEXT PRIMARY KEY, work_id TEXT UNIQUE, pages INTEGER NOT NULL);
    CREATE TABLE passages(id INTEGER PRIMARY KEY, document_id TEXT REFERENCES documents(id),
        page INTEGER, block INTEGER, text_sha256 TEXT, text TEXT, UNIQUE(document_id,page,block));
    CREATE VIRTUAL TABLE chapters USING fts5(text, content='passages', content_rowid='id');
"""
_CARD_SCHEMA = """
    CREATE TABLE cards(id INTEGER PRIMARY KEY, doc INTEGER, passage_id INTEGER, pdf_sha256 TEXT,
        page INTEGER, block INTEGER, anchor_sha256 TEXT, source_sha256 TEXT UNIQUE, text TEXT);
    CREATE VIRTUAL TABLE searchable USING fts5(text, content='cards', content_rowid='id');
"""
_DOCS = "SELECT id,work_id,pages FROM documents ORDER BY id"
_BLOCKS = "SELECT id,document_id,page,block,text_sha256,text FROM passages ORDER BY id"
_CARDS = """SELECT id,doc,passage_id,pdf_sha256,page,block,anchor_sha256,source_sha256,text
    FROM cards ORDER BY id"""


def _read_only(path: Path) -> sqlite3.Connection:
    uri = path.resolve(strict=True).as_uri()
    db = sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _json(path: Path, data: object) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, sort_keys=True, ensure_ascii=True, indent=2, allow_nan=False)
        stream.write("\n")


def verify_sources(db: sqlite3.Connection) -> dict:
    """Check every normalized passage rather than trusting an FTS virtual table's row count."""
    docs = {pdf: pages for pdf, _, pages in db.execute(_DOCS)}
    if not docs or any(not re.fullmatch("[a-f0-9]{64}", pdf) for pdf in docs):
        raise ValueError("invalid source identifiers")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("damaged source database")
    seen = set()
    count = 0
    for pid, pdf, page, block, checksum, text in db.execute(_BLOCKS):
        if (
            pid <= 0
            or pdf not in docs
            or not 1 <= page <= docs[pdf]
            or block < 0
            or not text.strip()
            or checksum != digest(text)
        ):
            raise ValueError(f"invalid source passage {pid}")
        count += 1
        seen.add(pdf)
    if seen != docs.keys():
        raise ValueError("documents without passages")
    return dict(documents=len(docs), passages=count, pages=sum(docs.values()))


def _rebuild(db: sqlite3.Connection, table: str) -> None:
    if table not in {"chapters", "searchable"}:
        raise ValueError("unexpected FTS table")
    db.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
    # rank=1 asks FTS5 to compare the inverted index to the external content table.
    db.execute(f"INSERT INTO {table}({table},rank) VALUES('integrity-check',1)")
    db.commit()
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("rebuilt database failed integrity check")


def _compile(source: sqlite3.Connection, shards: list[Path]) -> tuple[dict, list, dict, list]:
    summary = verify_sources(source)
    coverage, notes, rows = compile_reviews(source, shards)
    summary.update(
        cards=len(rows),
        anchors=sum(len(m["anchors"]) for r in coverage for m in r["methods"])
        + sum(len(r.get("anchors", [])) for r in coverage),
        coverage=dict(Counter(r["status"] for r in coverage)),
    )
    return summary, coverage, notes, rows


def build(source: Path, shards: list[Path], output: Path) -> dict:
    """Rebuild retrieval indexes only. The source DB need not contain an FTS index."""
    output = output.resolve()
    if output.exists():
        raise FileExistsError(output)
    with closing(_read_only(source)) as parent:
        summary, coverage, notes, rows = _compile(parent, shards)
        with TemporaryDirectory(dir=output.parent) as tmp:
            stage = Path(tmp) / "release"
            stage.mkdir()
            full, cards = stage / "anthill_papers.sqlite3", stage / "cards.sqlite3"
            with closing(sqlite3.connect(full)) as db:
                db.execute("PRAGMA foreign_keys=ON")
                db.executescript(_FULL_SCHEMA)
                db.executemany("INSERT INTO documents VALUES(?,?,?)", parent.execute(_DOCS))
                db.executemany("INSERT INTO passages VALUES(?,?,?,?,?,?)", parent.execute(_BLOCKS))
                _rebuild(db, "chapters")
            with closing(sqlite3.connect(cards)) as db:
                db.executescript(_CARD_SCHEMA)
                db.executemany("INSERT INTO cards VALUES(?,?,?,?,?,?,?,?,?)", rows)
                _rebuild(db, "searchable")
            _json(stage / "coverage.json", coverage)
            _json(stage / "notes.json", notes)
            manifest = {
                "schema": "paper-kb/v1",
                "sqlite": sqlite3.sqlite_version,
                "parent_sha256": sha256_file(source),
                "shards_sha256": {file.name: sha256_file(file) for file in shards},
                "assets": {p.name: sha256_file(p) for p in sorted(stage.iterdir())},
                "counts": summary,
            }
            _json(stage / "release.json", manifest)
            if output.exists():
                raise FileExistsError(output)
            stage.rename(output)
    return manifest


def verify(source: Path, shards: list[Path], card_dir: Path, manifest: dict) -> dict:
    """Verify a release against independently supplied pins and recomputed review records."""
    if manifest.get("schema") != "paper-kb/v1":
        raise ValueError("unsupported release schema")
    paths = [
        source,
        *(card_dir / name for name in ("cards.sqlite3", "notes.json", "coverage.json")),
    ]
    actual = dict(
        zip(
            ("anthill_papers.sqlite3", "cards.sqlite3", "notes.json", "coverage.json"),
            map(sha256_file, paths),
            strict=True,
        )
    )
    if actual != manifest["assets"]:
        raise ValueError("asset fingerprints differ from release")
    if {file.name: sha256_file(file) for file in shards} != manifest["shards_sha256"]:
        raise ValueError("review shards differ from release")
    with closing(_read_only(source)) as db, closing(_read_only(paths[1])) as card_db:
        summary, coverage, notes, rows = _compile(db, shards)
        if summary != manifest["counts"] or card_db.execute(_CARDS).fetchall() != rows:
            raise ValueError("card provenance or coverage mismatch")
        for path, expected in [(paths[2], notes), (paths[3], coverage)]:
            if json.loads(path.read_text(encoding="utf-8")) != expected:
                raise ValueError(f"reviewed data mismatch: {path.name}")
    return summary
