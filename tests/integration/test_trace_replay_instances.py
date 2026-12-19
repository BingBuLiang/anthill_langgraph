"""Role-local instance labels in the offline replay."""

import pytest

from anthill.trace_replay.renderer import html_report


def test_instance_labels_and_filter(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    actors = [("A1", "GDA"), ("A2", "HVA"), ("A3", "HVA"), ("A2", "HVA")]
    events = [
        dict(step=i, agent=agent, role=role, time="", kind="response", raw={}, changes=[])
        for i, (agent, role) in enumerate(actors, 1)
    ]
    html = tmp_path / "replay.html"
    html.write_text(html_report(dict(runtime=True, name="test", events=events)), encoding="utf8")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(offline=True)
        page.goto(html.as_uri())
        assert page.locator("#list .tag").all_text_contents() == ["GDA1", "HVA1", "HVA2", "HVA1"]
        page.select_option("#agent", label="HVA2")
        assert page.locator("#list .tag").all_text_contents() == ["HVA2"]
        assert page.locator("#summary .tag").text_content() == "HVA2"
        assert page.locator("#agent").input_value() == "A3"
        browser.close()
