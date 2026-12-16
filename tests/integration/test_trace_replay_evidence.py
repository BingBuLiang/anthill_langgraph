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
        assert page.locator("#tabs .tab-group > button").all_text_contents() == [
            "观测回显", "Evidence Pool", "topology pool", "E-C-H graph", "agent 通信", "RCA",
        ]
        assert page.locator("#tabs .active").inner_text() == "观测回显"
        groups = page.locator("#tabs .tab-group")
        assert [groups.nth(i).locator(".metrics span").all_text_contents() for i in range(6)] == [
            ["观测"], ["已持久化片段"], ["节点", "边"], ["假设 Hypothesis", "命题 Claims"], [], [],
        ]
        page.locator(".metrics button").filter(has_text="节点").click()
        assert page.locator("#tabs .active").inner_text() == "topology pool"
        page.locator('#tabs .tab-group > [data-tab="1"]').click()
        counts = page.evaluate("""() => {
          const counts = []
          for (const step of [1,15,19,337,338,417,418,421,423]) {
            show(step)
            counts.push([...document.querySelectorAll(
              '.metrics [data-tab="0"] b, .metrics [data-tab="1"] b, .delivery-counts b'
            )].map(b=>Number(b.textContent)))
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
        grounded = cards.filter(has_text="GROUNDS").first.get_attribute("data-span")
        unreferenced = cards.filter(has_text="暂无引用").first.get_attribute("data-span")
        page.locator('#tabs .tab-group > [data-tab="3"]').click()
        assert "已记录的证据窗口" not in page.locator("#view").inner_text()
        assert page.locator(f'#view [data-key="{grounded}"]').count() > 0
        assert page.locator(f'#view [data-key="{unreferenced}"]').count() == 0
        page.locator('#tabs .tab-group > [data-tab="1"]').click()
        page.evaluate("show(19)")
        assert cards.count() == 1
        assert "HVA" not in cards.inner_text() and "暂无引用" in cards.inner_text()
        page.evaluate("show(1)")
        assert cards.count() == 0
        page.evaluate("show(423)")
        page.locator('#tabs .tab-group > [data-tab="0"]').click()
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


def test_argument_graph_in_chrome(tmp_path):
    import re

    from anthill.trace_replay.renderer import html_report

    archive = ROOT.parent / "20261215-211718-Q1/trace_replay.html"
    if not archive.exists():
        pytest.skip("Local Q1 argument archive unavailable")
    playwright = pytest.importorskip("playwright.sync_api")
    # Reuse the historical replay payload without migrating its database.
    payload = re.search(r'<script[^>]*id="data"[^>]*>(.*?)</script>', archive.read_text(), re.S)
    data = json.loads(payload[1])
    html = tmp_path / "arguments.html"
    html.write_text(html_report(data))
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(offline=True)
        page.set_default_timeout(3000)
        errors = []
        page.on("pageerror", errors.append)
        page.goto(html.as_uri())
        page.locator('#tabs .tab-group > [data-tab="3"]').click()
        page.evaluate("show(160)")
        assert page.locator(".ech-node.hyp").count() == 2
        assert page.locator(".ech-node.claim").count() == 0
        assert page.locator(".ech-edge.GROUNDS").count() == 6
        page.evaluate("show(E.length)")
        assert page.locator(".ech-edge").count() == 18
        assert page.locator(".ech-node.span").count() == 4
        assert page.locator(".ech-edge.REFUTES text").text_content() == "反驳"
        page.locator("#ech-expand").click()
        assert page.locator(".ech-map.expanded").is_visible()
        page.locator(".ech-node.claim").first.hover()
        assert page.locator(".ech-edge.lit.GROUNDS").count() == 4
        assert page.locator(".ech-edge.lit.SUPPORTS").count() == 1
        assert page.locator(".ech-node.lit.span").count() == 4
        page.locator(".ech-edge.SUPPORTS text").hover()
        assert page.locator(".ech-node.lit").count() == 2
        assert "SUPPORTS" in page.locator(".ech-info").inner_text()
        page.locator("#ech-expand").click()
        for selector, field in [
            (".ech-node.hyp", "mechanism"), (".ech-node.claim", "statement"),
            (".ech-node.span", "text"), (".ech-edge.SUPPORTS", "reason"),
            (".ech-edge.REFUTES", "reason"),
        ]:
            button = page.locator(selector).first
            value = button.evaluate("(b,f)=>state.get(b.dataset.key).value[f]", field)
            button.click()
            assert not errors
            assert page.locator("#detail details[open] pre").first.text_content() == value
            page.locator("#close").click()
        browser.close()
