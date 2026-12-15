"""Offline context regression for one or more standalone reports."""

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


def check(browser, path):
    page = browser.new_page(offline=True)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(path.resolve().as_uri())
    page.locator("#contextToggle").click()
    counts = page.evaluate("""()=>{
      const calls=E.filter(isRequest)
      let gaps=0,usage=0
      for(const req of calls){
        contextTab='输入'
        show(req.step)
        if(providerUsage(req)||callContext().events.some(e=>e.response))throw Error('future result')
        if(!req.request)gaps++
        const before=canonical(beforeRequest(req))
        for(const tab of ['规模趋势','同角色差分','知识视图','Workbench','SDK 原文','输出与执行']){
          contextTab=tab
          contextPanel()
        }
        show(E.findLast(e=>e.call===req.call).step)
        if(before!==canonical(beforeRequest(req)))throw Error('projection moved past request')
        if(providerUsage(req)?.prompt_tokens)usage++
        if(!req.request){
          if(profile(req))throw Error('invented request')
          continue
        }
        const data=profile(req)
        if(data.messages!==req.request.messages)throw Error('message sequence changed')
        if(callContext().prior.some(e=>e.agent!==req.agent||e.step>=req.step))throw Error('peer')
        for(const scope of ['topology','cognition','materials']){
          const {rows}=visibility(req,scope)
          if(rows.some(r=>r.global?.step>=req.step))throw Error('future write')
        }
      }
      const a={request:{messages:[],tools:[{function:{name:'a'}}]},step:1}
      const b={request:{messages:[],tools:[{function:{name:'b'}}]},step:2}
      if(compareContext(profile(a),[a,b]).再次出现.length!==1)throw Error('reappearance')
      return [calls.length,usage,gaps]
    }""")
    page.locator('[data-context="知识视图"]').click()
    for scope in ("topology", "cognition", "materials"):
        page.locator(f'[data-scope="{scope}"]').click()
        for mode in ("Global View", "Agent View", "Diff View"):
            page.locator(f'[data-mode="{mode}"]').click()
    page.locator("#callPicker").select_option(index=1)
    page.locator('[data-context="输出与执行"]').click()
    assert "尚未到达输出" in page.locator("#contextBody").inner_text()
    page.locator("[data-exit]").click()
    assert page.locator("#contextPane").is_hidden()
    assert not errors, errors
    print(path, "(requests, usage, gaps)", counts, flush=True)
    page.close()


if __name__ == "__main__":
    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome", headless=True)
        for filename in sys.argv[1:]:
            check(browser, Path(filename))
        browser.close()
