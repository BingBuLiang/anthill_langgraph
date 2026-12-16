"""Topology Pool views over the archived Q1 replay, with no live calls."""

from pathlib import Path

import pytest

from anthill.trace_replay.renderer import render


ROOT = Path(__file__).resolve().parents[2] / ".anthill/ctbench/20261216-213247-Q1-remove-root cause"


@pytest.mark.skipif(not ROOT.is_dir(), reason="Local Q1 topology archive unavailable")
def test_topology_layers_in_chrome(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    # The archived folder was renamed after the manifest was generated.
    archive = tmp_path / "20261216-213247-Q1"
    archive.symlink_to(ROOT, target_is_directory=True)
    html = tmp_path / "replay.html"
    html.write_text(render(archive), encoding="utf8")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(offline=True)
        page.set_default_timeout(3000)
        errors = []
        page.on("pageerror", errors.append)
        page.goto(html.as_uri())
        page.locator('#tabs .tab-group > [data-tab="2"]').click()
        page.evaluate("show(68)")
        help_text = page.locator(".topo-help")
        assert "未撤回" in help_text.inner_text()
        nodes = page.locator(".topo-node")
        edges = page.locator(".topo-edge")
        assert (nodes.count(), edges.count()) == (8, 13)
        page.locator('[data-layer="protocol"]').click()
        assert "VRRP" in help_text.inner_text()
        assert (nodes.count(), edges.count()) == (0, 0)
        page.locator('[data-layer="l3"]').click()
        assert "下一跳" in help_text.inner_text()
        assert (nodes.count(), edges.count()) == (0, 0)
        page.evaluate("show(E.length)")
        assert (nodes.count(), edges.count()) == (2, 0)
        assert "Vlanif120" in page.locator(".topo-fields").inner_text()
        assert "vrrp_vrid6" in page.locator(".topo-fields").inner_text()
        page.locator('[data-layer="protocol"]').click()
        assert (nodes.count(), edges.count()) == (2, 1)
        assert edges.first.get_attribute("aria-label").startswith("e14 · ")
        fields = page.locator(".topo-fields").inner_text()
        assert "vrrp_vrid6" in fields and "stp_instance3_state" in fields
        assert "vlan120_svi" not in fields
        page.locator('[data-layer="functional"]').click()
        assert "地址转换" in help_text.inner_text()
        assert (nodes.count(), edges.count()) == (0, 0)
        assert "没有匹配" in page.locator(".topo-map").inner_text()
        page.locator("#ech-expand").click()
        page.locator('[data-layer="l2"]').click()
        assert "以太网帧" in help_text.inner_text()
        assert page.locator(".topo-map.expanded").is_visible()
        assert (nodes.count(), edges.count()) == (6, 10)
        assert "vrrp_vrid6" not in page.locator(".topo-fields").inner_text()
        edges.first.locator("text").hover()
        assert "vlan120_tagged" in page.locator(".ech-info").inner_text()
        page.locator("#ech-expand").click()
        page.locator('[data-layer="physical"]').click()
        assert "端口" in help_text.inner_text()
        assert (nodes.count(), edges.count()) == (8, 14)
        edges.first.locator("text").hover()
        assert "GE1/0/1" in page.locator(".ech-info").inner_text()
        assert page.locator(".topo-node.lit").count() == 2
        edges.first.locator("text").click()
        assert "Eth-Trunk1" in page.locator("#detail").inner_text()
        page.locator("#close").click()
        page.locator('[data-layer="all"]').click()
        assert edges.filter(has_text="Eth-Trunk1").count() == 2
        for group, elements in [("node", nodes), ("edge", edges)]:
            assert elements.evaluate_all("els=>els.map(e=>e.dataset.key).sort()") == page.evaluate(
                "g=>group(g).map(c=>c.key).sort()", group
            )
        nodes.filter(has_text="CORE_SW_01").click()
        assert "CORE_SW_01" in page.locator("#detail").inner_text()
        page.locator("#close").click()
        # In-memory rendering fixture only. Neither a device ID nor free text creates a function.
        page.evaluate("""() => {
          const rows = [
            {id:'GW',type:'router',properties:{nat_policy:[{value:'outbound'}]}},
            {id:'P',type:'security_policy',properties:{action:[{value:'deny'}]}},
            {id:'VPN',type:'device',properties:{description:[{value:'NAT ACL'}]}},
            {id:'e1',source:'GW',target:'P',relation:'applies_acl',properties:{direction:'in'}},
            {id:'e2',source:'GW',target:'VPN',relation:'connected_to',properties:{}}
          ]
          state=new Map(rows.map(value=>[value.id,{key:value.id,value,step:1,
            group:value.type?'node':'edge'}]))
          panel()
        }""")
        page.locator('[data-layer="functional"]').click()
        assert (nodes.count(), edges.count()) == (2, 1)
        assert "applies_acl" in edges.text_content()
        details = page.locator(".topo-fields").inner_text()
        assert "outbound" in details and "deny" in details and "direction" in details
        assert "VPN" not in details
        assert not errors
        browser.close()
