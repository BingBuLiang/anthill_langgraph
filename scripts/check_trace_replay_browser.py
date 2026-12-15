"""Optional offline Chrome smoke test for the generated Q1 report."""

from pathlib import Path

from playwright.sync_api import expect, sync_playwright

with sync_playwright() as driver:
    browser = driver.chromium.launch(channel="chrome", headless=True)
    page = browser.new_page(offline=True, viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(Path("Anthill-Q1.html").resolve().as_uri())
    assert page.evaluate("""() => {
      for(let j=1;j<=E.length;j++){
        show(j)
        if(cur.step!==j)throw Error(j)
      }
      for(const j of [1,16,40,58,178,211,270,370,501,505,527,588,620,623,656,657,16]){
        show(j)
        for(selected=0;selected<6;selected++)panel()
        selected=0
      }
      return [n,group('node').length,group('ev').length,group('hyp').length]
    }""") == [16, 12, 1, 0]
    page.locator("#stats").click()
    page.locator('dialog [data-step="657"]').first.click()
    page.get_by_text("E–C–H", exact=True).click()
    page.locator('#view [data-key^="hyp"]').first.click()
    assert "FULL_MECHANISM" in page.locator("dialog").inner_text()
    page.locator("#close").click()
    page.locator("#step").fill("16")
    page.locator("#step").press("Enter")
    page.get_by_text("观测", exact=True).click()
    page.locator("#view summary").last.click()
    page.locator("#view input").last.fill("Master")
    assert page.locator("mark").count() > 0
    page.locator("#filter").select_option(label="全部事件")
    page.locator("#prev").click()
    assert page.evaluate("n===15 && state.size===0")
    page.locator("#filter").select_option(label="网络读取")
    page.locator("#agent").select_option(label="HVA")
    assert page.evaluate("n===505")
    page.locator("#agent").select_option(index=0)
    page.locator("#filter").select_option(label="全部事件")
    page.locator("#speed").select_option(label="5×")
    page.locator("#play").click()
    expect(page.locator("#step")).not_to_have_value("505")
    page.locator("#play").click()
    assert page.evaluate("!timer")
    assert not errors, errors
    browser.close()
    print("Offline Chrome Q1 checks passed")
