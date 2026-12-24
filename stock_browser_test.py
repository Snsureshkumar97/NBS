"""Render the shipped pages offline. No server, config, account or external requests."""
import ast
import re
import subprocess
import sys
from playwright.sync_api import sync_playwright
from stock_views_test import ROOT, START, PREV, STEP, PRIOR, BARS, sv, candle


def pages():
    tree=ast.parse((ROOT/'web_server.py').read_text())
    env={}
    for n in tree.body:
        if isinstance(n,ast.Assign) and getattr(n.targets[0],'id','')=='_PAGE_TEMPLATE':
            env['_PAGE_TEMPLATE']=ast.literal_eval(n.value)
        if isinstance(n,ast.FunctionDef) and n.name=='_market_page':
            exec(compile(ast.Module([n],type_ignores=[]),'web_server.py','exec'),env)
    return env['_market_page'](True),env['_market_page'](False)


def fixture():
    now=START+5*STEP
    def row(sym,bars,stale=False):
        return dict(sv.analyse(bars,now,START,PREV),sym=sym,stale=stale)
    rows=[row("AAA",PRIOR+BARS),row("BBB",PRIOR+[candle(START+i*STEP,100,101,99,100,None) for i in range(5)]),
          row("OLD", PRIOR+BARS[:1],True),row("SHORT",BARS),dict(sym="MISSING",note="No history")]
    rows[0]["quote"]=dict(price=92,at=now.timestamp()+198,live=False)
    return dict(session='2026-12-24',previous='2026-12-23',now=now.timestamp()+240,oldest=now.timestamp(),opened=True,
                cached=now.timestamp()+30,rows=rows,total=len(rows))


def capture(page,tab):
    # Overlay only a provenance notice. All charts, status and controls are the page's own.
    page.set_viewport_size(dict(width=1840,height=2100))
    page.evaluate("window.scrollTo(0,0)")
    page.add_style_tag(content=""".pane.on:before {content:'SYNTHETIC FIXTURE    /    OFFLINE PREVIEW    /    NO MARKET DATA';
        display:block; background:#142b45;color:white;padding:10px 18px;font:600 14px monospace;
        letter-spacing:1px;margin-bottom:10px}""")
    folder=ROOT/'stock-previews'
    folder.mkdir(exist_ok=True)
    pane=page.locator('.pane.on')
    pane.scroll_into_view_if_needed()
    assert pane.bounding_box()['y']>52
    pane.screenshot(path=str(folder/(tab+'.png')))
    page.set_viewport_size(dict(width=1280,height=800))


def run():
    india,other=pages()
    tabs=['breakouts','trendflip','pricezones']
    for k in tabs:
        assert f'data-tab="{k}"' not in other and f'data-pane="{k}"' not in other
    for html in [india,other]:
        for script in re.findall('<script>(.*?)</script>',html,re.S):
            subprocess.run(['node','--check'],input=script,text=True,check=True)
    menu=india.split('id="tabs"')[1].split('</nav>')[0]
    names=re.findall('data-tab="(.*?)"',menu)
    assert len(names)==len(set(names))
    assert set(names)==set(re.findall(r'"(\w+)"',india.split('const TABS = [')[1].split(']')[0]))
    calls=[]
    def route(r):
        calls.append(r.request.url.split("/")[-1])
        url=r.request.url
        if url=='https://fixture.invalid/app':
            r.fulfill(content_type="text/html",body=india)
        elif url=='https://fixture.invalid/api/stock-views':
            r.fulfill(json=fixture())
        else:
            r.abort()
    with sync_playwright() as p:
        b=p.chromium.launch(args=['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND'])
        for width in [1280,375]:
            page=b.new_page(viewport=dict(width=width,height=800),offline=True)
            page.route("**/*",route)
            page.set_default_timeout(4000)
            page.clock.install()
            page.goto('https://fixture.invalid/app#breakouts')
            page.locator('#stocks-breakouts select').wait_for()
            before=calls.count('stock-views')
            page.clock.fast_forward(16000)
            page.wait_for_function('!stockBusy')
            assert calls.count('stock-views')>before and calls.count('state')>=2, calls
            page.clock.resume()
            for k in tabs:
                if width<900:
                    page.locator('#bnmore').click()
                tab=page.locator(f'.menu [data-tab="{k}"]')
                if not tab.is_visible():
                    page.locator('[data-grp="market"] .mtoggle').click()
                tab.click()
                pane=page.locator('#stocks-'+k)
                select=pane.locator('select')
                select.wait_for()
                assert 'Phoenix' in pane.inner_text() and 'STALE' in pane.inner_text()
                assert 'Stale · 42s' in pane.inner_text()
                assert pane.locator('.stock-volume').count()==4
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth'),(width,k)
                assert pane.locator('.scrwrap').evaluate("e=>getComputedStyle(e).overflowX==='auto'")
                if width==1280 and '--capture' in sys.argv:
                    capture(page,k)
                if k=='breakouts':
                    old=pane.locator('.stock-older [data-stock=OLD]')
                    assert '09:20' in old.inner_text()
                    old.click()
                    assert select.input_value()=='OLD'
                    assert not pane.locator('.stock-older [data-stock=SHORT]').count()
                    assert pane.locator('details button').count()==2
                    pane.locator('details [data-stock=BBB]').click()
                    assert select.input_value()=='BBB'
                    assert 'Prior H 105' in pane.inner_text() and 'Prior L 95' in pane.inner_text()
                    assert pane.locator('svg path[stroke-dasharray]').count()==2
                    assert 'Volume unavailable' in pane.inner_text()
                    select.select_option(label='SHORT')
                    assert not pane.locator('svg path[stroke-dasharray]').count()
                elif k=='trendflip':
                    assert pane.locator('svg circle').count()==1
                else:
                    assert pane.locator('svg rect[fill-opacity]').count()>0
                select.select_option(label='BBB')
                assert 'BBB' in pane.locator('svg').get_attribute('aria-label')
                assert pane.locator('.stock-volume').count()==0
                select.select_option(label="MISSING")
                assert not pane.locator('svg').count()
            page.close()
            print("PASS navigation, stock selection and layout",width)
        b.close()


if __name__=='__main__':
    run()
