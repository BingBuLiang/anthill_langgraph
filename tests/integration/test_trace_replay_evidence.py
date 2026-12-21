"""Evidence registration, delivery and graph references on the offline Replay timeline."""

import asyncio
import json
from hashlib import sha256
from pathlib import Path

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_hva_runtime import request
from test_runtime_evaluation import CASE, HVA, WAIT, inconclusive

from anthill.evidence.pool import EvidenceSpan
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.trace_replay.renderer import html_report
from anthill.trace_replay.runtime import build_runtime
from anthill.trace_replay.runtime_changes import project

ROOT = Path(__file__).resolve().parents[2] / ".anthill/ctbench"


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


async def replay_fixture(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    commands = {"display current-configuration": "ospf 1\n",
                "display logbuffer": "port down\n",
                "display version": "Error: Unrecognized command found at '^' position.\n"}
    hypothesis = {"mechanism": "OSPF configuration may affect forwarding.",
                  "fault_targets": ["EXAMPLE"], "sources": ["E1"]}
    steps = iter([
        [read(command) for command in commands],
        [("record_evidence", {"observation_id": oid, "line_ranges": [[1, 1]]})
         for oid in ("O1", "O2")],
        [("record_hypotheses", {"hypotheses": [hypothesis]})],
        [request("H1", "Check the cause."), WAIT],
        [WAIT], [WAIT],
    ])

    def respond(ctx):
        if ctx["capability"] == HVA:
            return [inconclusive(ctx["inbound"][0], "Needs more evidence."), WAIT]
        return next(steps)

    await run_captures(store, monkeypatch, respond, {"EXAMPLE": commands})
    return store, build_runtime(store.path, CASE)


def test_evidence_timeline_in_chrome(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    html = tmp_path / "replay.html"
    store, data = asyncio.run(replay_fixture(tmp_path, monkeypatch))
    html.write_text(html_report(data), encoding="utf8")
    events = data["events"]
    assert isinstance(events, list)
    registered = [e["step"] for e in events if e["raw"].get("name") == "record_evidence"]
    receipt = next(e["step"] for e in events if "E1" in e["raw"].get("raw_spans", ()))
    linked = next(e["step"] for e in events if e["kind"] == "cognition_committed")
    steps = [1, *registered, receipt, linked, len(events)]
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
        counts = page.evaluate("""steps => {
          const counts = []
          for (const step of steps) {
            show(step)
            counts.push([...document.querySelectorAll(
              '.metrics [data-tab="0"] b, .metrics [data-tab="1"] b, .delivery-counts b'
            )].map(b=>Number(b.textContent)))
          }
          return counts
        }""", steps)
        assert counts == [
            [0, 0, 0, 0], [3, 1, 0, 0], [3, 2, 0, 0],
            [3, 2, 2, 0], [3, 2, 2, 1], [3, 2, 2, 1],
        ]
        cards = page.locator("#view [data-span]")
        assert cards.count() == 2
        assert cards.filter(has_text="OPEN_WORLD").count() == 2
        assert cards.filter(has_text="EXPLICIT_CONFIG").count() > 0
        assert cards.filter(has_text="OBSERVED_STATE").count() > 0
        assert cards.filter(has_text="暂无回执").count() == 0
        assert cards.filter(has_text="display logbuffer").count() == 1
        assert cards.filter(has_text="GROUNDS").count() == 1
        assert "HVA1" in page.locator('[data-span="E1"]').inner_text()
        assert "HVA1" not in page.locator('[data-span="E2"]').inner_text()
        texts = cards.evaluate_all("""cards=>Object.fromEntries(cards.map(
          c=>[c.dataset.span,c.querySelector('pre').textContent]))""")
        grounded = cards.filter(has_text="GROUNDS").first.get_attribute("data-span")
        unreferenced = cards.filter(has_text="暂无引用").first.get_attribute("data-span")
        page.locator('#tabs .tab-group > [data-tab="3"]').click()
        assert "已记录的证据窗口" not in page.locator("#view").inner_text()
        assert page.locator(f'#view [data-key="{grounded}"]').count() > 0
        assert page.locator(f'#view [data-key="{unreferenced}"]').count() == 0
        page.locator('#tabs .tab-group > [data-tab="1"]').click()
        page.evaluate("show", receipt)
        assert cards.filter(has_text="暂无引用").count() == 2
        assert cards.filter(has_text="HVA1").count() == 0
        page.evaluate("show", registered[0])
        assert cards.count() == 1 and "暂无回执" in cards.inner_text()
        page.evaluate("show(1)")
        assert cards.count() == 0
        page.evaluate("show(E.length)")
        page.locator('#tabs .tab-group > [data-tab="0"]').click()
        failed = page.locator("#view .card").filter(has_text="COMMAND_ERROR")
        assert failed.count() == 1 and failed.filter(has_text="暂无证据片段").count() == 1
        assert not errors
        browser.close()

    with store.transaction(write=False) as tx:
        spans = tx.spans(CASE, limit=-1)
    assert set(texts) == {s.span_id for s in spans}
    for span in spans:
        raw = store.raw_outputs(CASE).read_capture(
            span.blob_digest, span.captured_bytes, account=lambda _: None,
        )
        assert sha256(raw).hexdigest() == span.blob_digest
        part = raw[span.start_byte:span.end_byte]
        assert sha256(part).hexdigest() == span.slice_digest
        assert texts[span.span_id].encode() == part


def test_argument_graph_in_chrome(tmp_path):
    import re

    archive = ROOT / "20261215-211718-Q1/trace_replay.html"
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
