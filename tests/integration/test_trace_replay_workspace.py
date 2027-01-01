import hashlib
import json

from anthill.trace_replay.parser import dsh_request
from anthill.trace_replay.runtime_changes import project


def test_dsh_archive_requires_matching_actor_and_wire(tmp_path):
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    data = b'{"messages": []}\n'
    (sdk / "0001-A2.request.json").write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    assert dsh_request(tmp_path, 1, "A2", digest)["body"] == json.loads(data)
    assert not dsh_request(tmp_path, 1, "A1", digest)
    assert not dsh_request(tmp_path, 1, "A2", "wrong")


def test_snapshot_scoped_access_does_not_publish_future_or_other_files():
    observations = {
        key: dict(workspace_path=path, snapshot_id=snapshot)
        for key, path, snapshot in [("O1", "a", "old"), ("O2", "a", "new"), ("O3", "b", "old")]
    }
    events = [
        dict(step=i, agent="A1", changes=[], raw=dict(
            kind="action", name="bash", feedback=dict(snapshot_id=snapshot),
            runtime_facts=dict(accessed=["a"]),
        ))
        for i, snapshot in enumerate(["old", "new"], 1)
    ]
    notes = []
    project("case", events, observations, {}, notes)
    assert [[c["key"] for c in e["changes"]] for e in events] == [["O1"], ["O2"]]
    assert len(notes) == 1


def test_workspace_browser_tracks_cursor_and_tool_receipts():
    import pytest

    from anthill.trace_replay.renderer import html_report

    playwright = pytest.importorskip("playwright.sync_api")
    events = [
        dict(kind="provider_request", call=1, raw={"payload": {}}, request={"messages": []}),
        dict(kind="action", call=1, raw={"name": "bash", "feedback": {"output": "<file>"}},
             tool={"id": "t", "name": "bash", "args": {"command": "cat sample"}},
             runtime_facts={"accessed": ["sample"]}, files={"sample": None}),
        dict(kind="provider_request", call=2, raw={"payload": {"presentation": {}}},
             request={"messages": [{"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "t", "content": "sample"}
             ]}]}),
    ]
    for step, event in enumerate(events, 1):
        event.update(agent="A1", role="GDA", step=step, time="", changes=[], turn=event["call"])
    report = html_report(dict(runtime=True, name="test", events=events))
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(offline=True)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(3000)
        page.set_content(report)
        assert "<file>" in page.locator("#view").inner_text()
        page.get_by_role("button", name="Workspace").click()
        assert "未见对应 SDK 回执" in page.locator("#view").inner_text()
        page.locator("#next").click()
        assert "SDK 含该工具回执" in page.locator("#view").inner_text()
        page.locator("#contextToggle").click()
        page.locator('button[data-context="上下文"]').click()
        assert "工具回执" in page.locator("#contextBody").inner_text()
        page.locator("#contextToggle").click()
        page.locator("#step").fill("1")
        page.locator("#step").press("Enter")
        assert page.locator(".file").count() == 0
        assert not errors
        browser.close()


def test_meter_only_matches_same_instance_after_topology_archive():
    from unittest.mock import Mock

    from anthill.trace_replay.runtime import normalize

    tx = Mock()
    tx.instances.return_value = {}
    payload = dict(actor="A1", turn="turn", wire_sha256="digest")
    trace = [
        dict(kind="harness_request", actor="A1", simulated=False, compact=False,
             input_tokens=40, output_tokens=3),
        dict(kind="topology_archived"),
        dict(kind="invoked", actor="A1", turn="turn"),
        dict(kind="provider_request", payload=payload),
        dict(kind="provider_response", payload=payload),
    ]
    events = list(normalize(tx, "case", trace, None))
    assert events[-1]["usage"]["total_tokens"] == 43
    assert events[-1]["meter_step"] == 1
    trace[0]["actor"] = "A2"
    assert "usage" not in list(normalize(tx, "case", trace, None))[-1]


def test_observation_actors_at_cursor():
    import pytest

    from anthill.trace_replay.renderer import html_report

    playwright = pytest.importorskip("playwright.sync_api")
    events = [
        dict(kind="topology_capture", agent="Host", raw={}, changes=[
            dict(group="obs", key="O1", op="add", value=dict(device="R", streams={"stdout": "x"}))
        ]),
        dict(kind="action", agent="A1", role="Scoping", raw={"name": "bash"},
             files={"sample": "O1"}),
        dict(kind="material_delivered", agent="A2", role="GDA",
             raw={"raw_spans": ["window:O1:0:1"]}),
    ]
    for step, event in enumerate(events, 1):
        event.update(step=step, time="")
        event.setdefault("changes", [])
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(offline=True)
        page.set_content(html_report(dict(runtime=True, name="test", events=events)))
        page.set_default_timeout(2000)
        page.evaluate("selected=0;show(2)")
        view = page.locator("#view .card").inner_text()
        assert "Host · 采集观测" in view and "Scoping1 A1 · Bash 访问文件" in view
        assert "GDA1" not in view
        page.locator('[data-perspective="A2"]').click()
        assert page.locator("#view .card").count() == 0
        page.evaluate("show(3)")
        card = page.locator("#view .card")
        assert "Host → GDA1 A2 · 原文交付确认" in card.inner_text()
        assert "Bash" not in card.inner_text()
        page.locator('[data-perspective="A1"]').click()
        assert "Bash" in card.inner_text() and "GDA1" not in card.inner_text()
        page.locator('[data-perspective="Host"]').click()
        assert "采集观测" in card.inner_text() and "Bash" not in card.inner_text()
        page.locator('[data-perspective="全局"]').click()
        assert "Bash" in card.inner_text() and "GDA1" in card.inner_text()
        browser.close()


def test_workspace_files_by_instance_and_step():
    import pytest

    from anthill.trace_replay.renderer import html_report

    playwright = pytest.importorskip("playwright.sync_api")
    events = []
    for step, (agent, paths) in enumerate([
        ("A1", ["shared", "first"]), ("A2", ["shared", "second"]), ("A2", None)
    ], 1):
        events.append(dict(
            step=step, call=step, turn=step, kind="action", agent=agent, role="HVA",
            time="", changes=[], raw={"name": "bash", "feedback": {"snapshot_id": "s"}},
            runtime_facts={"accessed": paths}, files=dict.fromkeys(paths or []),
        ))
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(offline=True)
        page.set_default_timeout(2000)
        page.set_content(html_report(dict(runtime=True, name="test", events=events)))
        page.evaluate("selected=7;show(3)")
        rows = page.locator(".file summary")
        assert "2 次 shared" in rows.first.inner_text()
        page.locator('[data-perspective="A2"]').click()
        assert rows.count() == 2 and "first" not in page.locator("#view").inner_text()
        assert "1 次 shared" in rows.filter(has_text="shared").inner_text()
        assert "访问清单未知" in page.locator("#view").inner_text()
        page.evaluate("show(1)")
        assert rows.count() == 0
        page.evaluate("show(3)")
        page.locator('[data-perspective="A1"]').click()
        assert "second" not in page.locator("#view").inner_text()
        assert "访问清单未知" not in page.locator("#view").inner_text()
        page.locator('[data-perspective="全局"]').click()
        assert rows.count() == 3
        browser.close()


def test_evidence_registration_by_actor_and_step():
    import pytest

    from anthill.trace_replay.renderer import html_report

    playwright = pytest.importorskip("playwright.sync_api")
    events = []
    for step, (agent, status, created) in enumerate([
        ("A1", "RECORDED", ["E1", "E2"]), ("A2", "UNCHANGED", []), ("A2", "FAILED", [])
    ], 1):
        events.append(dict(
            step=step, call=step, turn=step, kind="action", agent=agent, role="HVA",
            time="", tool=dict(name="record_evidence", args=dict(observation_id="O1")),
            raw=dict(name="record_evidence", outcome="REJECTED" if status == "FAILED" else "EXECUTED",
                     feedback=dict(status=status, evidence_refs=[{"ref": "E1"}])),
            runtime_facts=dict(created_refs=created),
            changes=[dict(group="span", key=k, op="add", value=dict(observation_id="O1", text=k))
                     for k in created],
        ))
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(offline=True)
        page.set_default_timeout(2000)
        page.set_content(html_report(dict(runtime=True, name="test", events=events)))
        page.evaluate("selected=1;show(1)")
        log = page.locator("#registrations")
        assert "1 次调用" in log.inner_text() and "新增 2 条" in log.inner_text()
        assert "HVA1" in page.locator('[data-span="E2"]').inner_text()
        page.evaluate("show(3)")
        assert "3 次调用" in log.inner_text() and "新增 2 条" in log.inner_text()
        page.locator('[data-perspective="A2"]').click()
        assert "新增 0 条" in log.inner_text()
        assert "UNCHANGED" in log.inner_text() and "FAILED" in log.inner_text()
        assert "HVA1" not in log.inner_text()
        browser.close()
