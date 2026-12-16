"""Evidence registration, delivery and graph references on the offline Replay timeline."""

import json
import shutil
import sqlite3
from hashlib import sha256
from pathlib import Path

import pytest

from anthill.evidence.pool import EvidenceSpan, register_span
from anthill.infrastructure.storage.sqlite_schema import SCHEMA_VERSION
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.trace_replay.renderer import render
from anthill.trace_replay.runtime_changes import project

ROOT = Path(__file__).resolve().parents[2] / ".anthill/ctbench/20261216-051110-Q1"


@pytest.mark.parametrize("valid", [True, False])
def test_registration_is_separate_from_delivery_and_reuse(valid):
    data = "一段\n".encode()
    digest = sha256(data).hexdigest()
    span = EvidenceSpan(
        device="A", command="display", origin="UNKNOWN",
        captured_bytes=7, capture_complete=True, truncated=False,
        coverage={"domain": "fixture"}, version={"observed_at": "2026-01-01T00:00:00Z"},
        initiator=None, executor=None,
        span_id="E1", observation_id="O1", stream="stdout", start_byte=3, end_byte=7,
        blob_digest=digest, slice_digest=sha256(data[3:]).hexdigest() if valid else digest,
    )
    obs = {
        "device": "A", "payload": {}, "streams": {"stdout": data.decode()},
        "raw_output_refs": [{"stream": "stdout", "digest": digest}],
    }
    read = dict(kind="action", name="read_cli", outcome="EXECUTED", result={"observation_id": "O1"})
    restore = dict(kind="action", name="read_observation", outcome="EXECUTED",
                   result={"observation_id": "O1", "material_ref": "E1"})
    receipt = dict(kind="material_delivered", raw_spans=["E1"])
    events = [
        dict(step=i, raw=raw, agent="GDA", changes=[])
        for i, raw in enumerate([read, restore, receipt, restore], 1)
    ]
    events[0]["read"] = ["A", "display"]
    notes = []
    project("case", events, {"O1": obs}, {"E1": span}, notes)
    assert [[c["group"] for c in e["changes"]] for e in events] == [["obs"], ["span"], [], []]
    value = events[1]["changes"][0]["value"]
    assert value["device"] == "A" and value["coverage"]["negative_proof"] == "OPEN_WORLD"
    assert value["version"] == span.version.model_dump(mode="json")
    if valid:
        assert not notes and value["text"] == "段\n"
    else:
        assert notes and "text" not in value


def replay_fixture(tmp_path):
    """Re-register the local v29 windows in a disposable copy. Never open the original for writes."""
    root = tmp_path / ROOT.name
    root.mkdir()
    shutil.copyfile(ROOT / f"{ROOT.name}.json", root / f"{ROOT.name}.json")
    for folder in ("sdk", "state.sqlite3.raw_outputs"):
        shutil.copytree(ROOT / folder, root / folder)
    path = root / "state.sqlite3"
    shutil.copyfile(ROOT / path.name, path)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA journal_mode = DELETE")
        assert db.execute("PRAGMA user_version").fetchone() == (29,)
        anchors = db.execute("SELECT case_id,payload FROM evidence_spans ORDER BY rowid").fetchall()
        db.execute("DELETE FROM evidence_spans")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    with SQLiteDomainStore(path).transaction() as tx:
        for case, payload in anchors:
            old = json.loads(payload)
            oid = old["observation_id"]
            raw = next(r for r in tx.observation(case, oid).raw_output_refs if r.stream == old["stream"])
            start = old["start_byte"]
            data = tx.raw_outputs(case).read_range(raw.digest, raw.captured_bytes, start, old["end_byte"])
            span = register_span(tx, case, oid, raw, start, data.data)
            assert old.items() <= span.model_dump(mode="json").items()
    return root


@pytest.mark.skipif(not ROOT.is_dir(), reason="Local Q1 archive unavailable")
def test_evidence_timeline_in_chrome(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    html = tmp_path / "replay.html"
    html.write_text(render(replay_fixture(tmp_path)), encoding="utf8")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(offline=True)
        errors = []
        page.on("pageerror", errors.append)
        page.goto(html.as_uri())
        page.locator('#tabs [data-tab="2"]').click()
        counts = page.evaluate("""() => {
          const counts = []
          for (const step of [1,15,19,337,338,417,418,421,423]) {
            show(step)
            counts.push([...document.querySelectorAll('.metrics b')]
              .slice(2,6).map(b=>Number(b.textContent)))
          }
          return counts
        }""")
        assert counts == [
            [0, 0, 0, 0], [1, 1, 0, 0], [1, 1, 1, 0],
            [37, 23, 23, 0], [37, 23, 23, 8], [37, 23, 23, 8],
            [38, 24, 23, 8], [39, 25, 23, 8], [39, 25, 23, 8],
        ]
        cards = page.locator("#view [data-span]")
        assert cards.count() == 25
        assert cards.filter(has_text="OPEN_WORLD").count() == 25
        assert cards.filter(has_text="EXPLICIT_CONFIG").count() > 0
        assert cards.filter(has_text="OBSERVED_STATE").count() > 0
        assert cards.filter(has_text="暂无回执").count() == 2
        assert cards.filter(has_text="display logbuffer").count() == 3
        assert cards.filter(has_text="GROUNDS").count() == 8
        assert "HVA" in page.locator('[data-span="E1"]').inner_text()
        assert "暂无回执" in page.locator('[data-span="E25"]').inner_text()
        texts = cards.evaluate_all("""cards=>Object.fromEntries(cards.map(
          c=>[c.dataset.span,c.querySelector('pre').textContent]))""")
        page.evaluate("show(19)")
        assert cards.count() == 1
        assert "HVA" not in cards.inner_text() and "暂无引用" in cards.inner_text()
        page.evaluate("show(1)")
        assert cards.count() == 0
        page.evaluate("show(423)")
        page.locator('#tabs [data-tab="1"]').click()
        failed = page.locator("#view .card").filter(has_text="COMMAND_ERROR")
        assert failed.count() == 17 and failed.filter(has_text="暂无证据片段").count() == 17
        assert not errors
        browser.close()

    uri = (ROOT / "state.sqlite3").as_uri() + "?mode=ro&immutable=1"
    with sqlite3.connect(uri, uri=True) as db:
        spans = [json.loads(row) for row, in db.execute("SELECT payload FROM evidence_spans")]
    assert set(texts) == {s["span_id"] for s in spans}
    for span in spans:
        digest = span["blob_digest"]
        path, = ROOT.glob(f"state.sqlite3.raw_outputs/*/sha256/{digest[:2]}/{digest}")
        raw = path.read_bytes()
        assert sha256(raw).hexdigest() == digest
        part = raw[span["start_byte"]:span["end_byte"]]
        assert sha256(part).hexdigest() == span["slice_digest"]
        assert texts[span["span_id"]].encode() == part
