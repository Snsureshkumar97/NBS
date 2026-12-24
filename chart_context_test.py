"""Offline page functions and actual vendored renderer. No server or account."""
from pathlib import Path
import ast
import threading
import pandas as pd
from types import SimpleNamespace
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parent
src = (root/"web_server.py").read_text()
# Build the Indian page without importing server configuration.
tree = ast.parse(src)
page = {}
for node in tree.body:
    if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "_PAGE_TEMPLATE":
        page["_PAGE_TEMPLATE"] = ast.literal_eval(node.value)
    if isinstance(node, ast.FunctionDef) and node.name == "_market_page":
        exec(ast.get_source_segment(src, node), page)
history = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name=="_indian_history")
exec(compile(ast.Module([history],type_ignores=[]),"web_server.py","exec"),page)
feed = SimpleNamespace(lock=threading.Lock(), hist={}, base_df={},
                       state={"indices":{"NIFTY":{"df":pd.DataFrame({"Open":[999]})}}})
assert page["_indian_history"](feed,"NIFTY") is None
feed.hist["NIFTY"] = pd.DataFrame({"Open":[10,20]},index=[1,2])
feed.base_df["NIFTY"] = pd.DataFrame({"Open":[21,30]},index=[2,3])
assert page["_indian_history"](feed,"NIFTY").Open.tolist() == [10,21,30]
assert feed.hist["NIFTY"].Open.tolist()==[10,20]
other = page["_market_page"](False)
assert 'class="tabs-legacy"' in other and '.tabs-legacy{display:none}' in other
assert "Where the wider market is sitting" in other and 'id="gmk"' in other
assert "const INDIA_CHARTS = false;" in other and 'data-grp="tools"' not in other
assert 'class="chartcontext"' not in other
src = page["_market_page"](True)
assert 'id="gmk"' in src
# Read the real per-token accessor in isolation without importing config or SDKs.
provider = (root/"data_providers.py").read_text()
kite = next(n for n in ast.parse(provider).body if isinstance(n, ast.ClassDef) and n.name=="KiteStreamer")
method = next(n for n in kite.body if isinstance(n, ast.FunctionDef) and n.name=="chart_snapshot")
exec(compile(ast.Module([method], type_ignores=[]), "data_providers.py", "exec"), page)
stream = SimpleNamespace(_lock=threading.Lock(), _price_at={1:100,2:140},
                         _prices={1:10,2:15}, _bars={1:{"c":10}})
sample = page["chart_snapshot"](stream,1)
stream._bars[1]["c"] = 11
assert sample == {"at":100,"price":10,"bar":{"c":10}}
assert page["chart_snapshot"](stream,3) is None

assert "@@INDIA@@" not in src and "const INDIA_CHARTS = true;" in src
assert 'data-grp="tools"' in src and 'id="occontext"' in src
for script in re.findall(r"<script>(.*?)</script>", src, re.S):
    subprocess.run(["node", "--check"], input=script, text=True, check=True)
menu = src.split('id="tabs"')[1].split('</nav>')[0]
tabs = re.findall(r'data-tab="(.*?)"', menu)
assert len(tabs) == len(set(tabs)) and 'tabs-legacy' not in src
assert set(re.findall(r'"(\w+)"', src.split('const TABS = [')[1].split(']')[0])) == set(tabs)
assert src.count('.then(chartResponse)') == 3

def function(name):
    start = src.index('function '+name+'(')
    return src[start:src.index('\n}\n',start)+3]

js = 'const INDIA_CHARTS = true;\n' + src[src.index('const IST_S ='):src.index('function ocLib(')]
js += function('chartResponse') + function('ocQuote') + function('selectedSpot') + function('chartTick')
subprocess.run(['node'], input=js + """
const assert = require("node:assert/strict");
const now = 1800000100, open = {market_open:true};
Date.now=()=>now*1000;
assert.throws(()=>chartResponse({ok:false,status:503,json:()=>({})}), /503/);
assert.equal(chartStatus(open,null,"5m",false,now),"Awaiting bars");
assert.equal(chartStatus(open,now+IST_S,"5m",true,now),"Refresh failed");
for(const market of ["nse_index"]){
  assert.equal(chartStatus({...open,market},now+IST_S-600,"5m",false,now),"Stale bars");
  assert.equal(chartStatus({...open,market,stale:true},now+IST_S,"5m",false,now),"Stale feed");
}
assert.equal(chartStatus({market_open:false},now+IST_S-50000,"5m",false,now),"Market closed");
const bars = Array.from({length:25}, (_,i)=>({time:20500*86400+33300+i*900,high:12,low:8,close:10}));
bars.push({time:20501*86400+33300,high:15,low:10,close:14});
assert.equal(rangeContext(bars,"15m",true).label,"Previous session");
assert.equal(rangeContext(bars,"15m",false).label,"Prior 20 bars");
assert.equal(rangeContext(bars.slice(1),"15m",true).label,"Prior 20 bars");
assert.equal(rangeEvent(bars),"");
bars.push({...bars.at(-1),time:bars.at(-1).time+900});
assert.match(rangeEvent(bars),/09:15 IST bar closed above/);
let LAST = {...open,market:"nse_index"}, updates=0;
const el={}, $ = ()=>el;
Object.assign(OC,{rows:[],series:{update(){updates++}},context:{update(){}},data:{market:"nse_index"}});
let draws=0;
const CH={key:"NIFTY",data:{market:"nse_index",interval:"5m",candles:[[10,1,2,1,2]]}};
const chartDraw=()=>draws++;
const start=Math.floor(now/900)*900;
const bar={start,o:19,h:21,l:18,c:20};
const chart={index:"NIFTY",at:now-1,asof:now,price:20,bar};
const tick={live:true,age:0,spots:{NIFTY:999},bar:{NIFTY:bar},chart};
chartTick(tick); assert.equal(draws,0); assert.equal(selectedSpot(),20);
CH.data.interval="1d"; chartTick(tick); assert.equal(draws,0);
CH.data.interval="15m";
for(const bad of [null,{...chart,at:null},{...chart,at:now-15},{...chart,at:now+1},
                  {...chart,index:"BANKNIFTY"},{...chart,asof:now+1},{...chart,price:0}]){
  chartTick({...tick,chart:bad});
  assert.equal(selectedSpot(),null); assert.equal(draws,0);
}
chartTick({...tick,chart:{...chart,bar:{...bar,start:start-900}}}); assert.equal(draws,0);
CH.data.market="other"; chartTick(tick); assert.equal(draws,0);
CH.data.market="nse_index"; chartTick(tick);
assert.equal(draws,0); assert.equal(CH.data.candles.length,1);
assert.equal(selectedSpot(),20); // quote only while awaiting REST
CH.data.candles.push([start,17,24,14,19,null]);
chartTick(tick);
assert.deepEqual(CH.data.candles.at(-1),[start,17,24,14,20,null]);
chartTick({...tick,chart:{...chart,bar:{...bar,h:27,l:12}}});
chartTick({...tick,chart:{...chart,bar:{...bar,o:20,h:20,l:20}}});
assert.deepEqual(CH.data.candles.at(-1),[start,17,27,12,20,null]);
for(const gap of [900,3600]){
  Date.now=()=>(now+gap)*1000;
  chartTick({...tick,chart:{...chart,at:now+gap,asof:now+gap,bar:{...bar,start:start+gap}}});
  assert.equal(CH.data.candles.length,2);
  assert.deepEqual(CH.data.candles.at(-1),[start,17,27,12,20,null]);
}

Date.now=()=>(now+15)*1000; assert.equal(selectedSpot(),null);
Date.now=()=>now*1000;
const q = {age:1,live:true,t:now,received:now-1,ltp:10};
for(const bad of [{t:now+1},{t:NaN},{t:"1"},{age:-1},{age:null},{age:NaN},
                  {received:now+1},{received:now-20},{received:null},{ltp:-1},
                  {ltp:0},{ltp:"10"},{ltp:Infinity},{live:"false"}]){
  ocQuote({...q,...bad}); assert.equal(updates,0); assert.doesNotMatch(el.textContent,/^Live/);
}
OC.data.market="other"; ocQuote(q); assert.equal(updates,0);
OC.data.market="nse_index"; ocQuote({...q,age:20}); assert.match(el.textContent,/Last/);
ocQuote({...q,age:null}); assert.equal(updates,0);
LAST.market_open=false; ocQuote(q); assert.equal(updates,0);
LAST.market_open=true; ocQuote(q);
assert.equal(updates,0); assert.match(el.textContent,/Live 10.*awaiting candle history/);
assert.equal(OC.rows.length,0);
OC.last={time:start+IST_S,open:12,high:15,low:8,close:11};
OC.rows=[OC.last]; ocQuote(q); assert.equal(updates,1);
assert.deepEqual(OC.last,{time:start+IST_S,open:12,high:15,low:8,close:10});
Date.now=()=>(now+300)*1000;
ocQuote({...q,t:now+300,received:now+299,ltp:25});
assert.equal(updates,1); assert.equal(OC.last.close,10);
assert.match(el.textContent,/Live 25.*awaiting candle history/);

ocQuote(null); assert.match(el.textContent,/unavailable/);
console.log("PASS scripts, menu, HTTP, freshness, sessions, events and contract ticks");
""", text=True, check=True)

# Drive the actual polling callbacks with manually resolved promises. Never call a URL.
polling = "".join(function(name) for name in ("ocFetch", "ocTick", "chartWant"))
subprocess.run(["node"], input=js + polling + r"""
const assert = require("node:assert/strict");
const elements={}, $=id=>elements[id] ||= {}, document={hidden:false};
const LAST={market:"nse_index",market_open:true}, CH={}, LWC={context:{status(){}}};
const TF_LABEL={}, chartDraw=()=>{}, sparkline=()=>{};
let applied, failed=false;
const ocApply=d=>applied=d;
Object.assign(OC,{k:"NIFTY",strike:"23500",side:"CE",open:true,generation:1,series:{update(){}},rows:[],
  context:{status(){failed=true},update(){}},data:{market:"nse_index"}});
const pending=[];
const fetch=()=>new Promise((resolve,reject)=>pending.push({resolve,reject}));
async function respond(i,body,ok=true){
  pending[i].resolve({ok,status:ok?200:503,json:()=>body});
  await new Promise(resolve=>setImmediate(resolve));
}
(async()=>{
  chartWant("A"); chartWant("B");
  await respond(1,{index:"B"}); await respond(0,{index:"A"});
  assert.equal(CH.data.index,"B");
  CH.at=0; chartWant("B"); await respond(2,{},false);
  assert.equal(CH.failed,true); assert.equal(CH.data.index,"B");
  ocFetch(); ocFetch(); await respond(4,"new"); await respond(3,"old");
  assert.equal(applied,"new");
  ocFetch(); OC.generation++; await respond(5,{},false); assert.equal(failed,false);
  ocFetch(); await respond(6,{},false); assert.equal(failed,true);
  ocTick(); ocTick();
  const now=Math.floor(Date.now()/1000);
  await respond(8,{ltp:22,t:now,received:now-1,live:true,age:1});
  await respond(7,{},false); assert.match($("oclive").textContent,/Live 22/);
  ocTick(); await respond(9,{},false); assert.match($("oclive").textContent,/unavailable/);
  ocTick(); OC.generation++; await respond(10,{ltp:77,t:now,received:now-1,live:true,age:1});
  assert.equal(OC.last,null); assert.deepEqual(OC.rows,[]);
  const last={time:IST_S+300,open:10,high:14,low:8,close:12};
  assert.equal(ocMerge(last,99,299,300),null);
  assert.deepEqual(ocMerge(last,13,599,300),{...last,close:13});
  for(const step of [60,300,900]){
    assert.equal(ocMerge(null,15,step+20,step),null);
    assert.equal(ocMerge({...last,time:IST_S},15,step,step),null);
  }
  console.log("PASS failed and late history, quote polls and option rollover");
})().catch(e=>{console.error(e);process.exitCode=1});
""", text=True, check=True)

if "--node-only" in __import__("sys").argv:
    raise SystemExit()
chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
if not chrome.exists():
    print("SKIP Chrome unavailable")
    raise SystemExit()
vendor = (root/"vendor/lightweight-charts.standalone.production.js").read_text()
html = """<meta http-equiv="Content-Security-Policy" content="default-src 'none';script-src 'unsafe-inline';style-src 'unsafe-inline'">
<div id="chart" style="width:720px;height:360px"></div><strong id="cvstatus"></strong><span id="cvcontext"></span>
<output id="result">pending</output><script>
onerror = msg=>document.querySelector("output").textContent=msg;
</script><script>""" + vendor + "\n</script><script>" + js + """
const $=id=>document.getElementById(id), LAST={market_open:true}, CH={};
const LW=LightweightCharts, chart=LW.createChart($("chart"),{width:720,height:360});
const series=chart.addSeries(LW.CandlestickSeries);
const fills=new Set();
let histogram;
const add=chart.addSeries.bind(chart);
chart.addSeries=(kind,...args)=>{
  const s=add(kind,...args);
  if(kind===LW.HistogramSeries) histogram=s;
  return s;
};
const original=CanvasRenderingContext2D.prototype.fillRect;
CanvasRenderingContext2D.prototype.fillRect=function(...args){
  if(Math.abs(this.globalAlpha-.11)<.001 && Math.abs(args[3])>1 && args[2]>0) fills.add(this.fillStyle);
  return original.apply(this,args);
};
const ctx=chartContext(chart,series,"cv",{up:"#008844",down:"#aa2244"});
const rows=Array.from({length:40},(_,i)=>({time:1800000000+i*900,open:101,high:110,low:90,close:100,volume:i===18?42:null}));
series.setData(rows);
ctx.fill(rows,"15m",true,"Contract",rows);
chart.timeScale().fitContent();
setTimeout(()=>{
  chart.takeScreenshot();
  if(fills.size===2 && $("cvcontext").textContent.includes("Latest volume unavailable") &&
     histogram.data().length===1 && histogram.data()[0].value===42){
    const clean=rows.map((r,i)=>({...r,volume:[null,0,-1,NaN,Infinity][i%5]}));
    ctx.fill(clean,"15m",true,"Contract",clean);
    if(histogram.data().length || !$("cvcontext").textContent.includes("Volume unavailable"))
      throw Error("Missing volume left old columns");
    clean[38].volume=7;
    ctx.fill(clean,"15m",true,"Contract",clean.slice(0,-1));
    if($("cvcontext").textContent.includes("Latest volume unavailable")) throw Error("Fresh volume");
    const next={...clean[39],time:clean[39].time+900};
    series.update(next);
    ctx.update([...clean,next]);
    if(!$("cvcontext").textContent.includes("Latest volume unavailable") || histogram.data().length!==1)
      throw Error("Rollover carried volume");
    ctx.fill([],"15m",false,null,[]);
    if(!$("cvcontext").textContent) $("result").textContent="render-ok";
  }else $("result").textContent="fills "+fills.size;
},350);
</script>"""
with tempfile.TemporaryDirectory() as tmp:
    page = Path(tmp).resolve()/"fixture.html"
    page.write_text(html)
    r = subprocess.run([str(chrome),"--headless","--disable-background-networking","--disable-sync",
        "--disable-component-update","--no-first-run","--no-default-browser-check","--disable-extensions",
        "--host-resolver-rules=MAP * ~NOTFOUND","--disable-gpu","--use-mock-keychain",
        "--user-data-dir="+str(page.parent/"profile"),"--virtual-time-budget=1200","--dump-dom",page.as_uri()],
        capture_output=True,text=True,timeout=20)
    result = re.search(r'<output id="result">(.*?)</output>',r.stdout)
    assert result and result[1]=="render-ok", (result[1] if result else r.stderr[:400],r.returncode)
print("PASS vendored candlesticks, histogram, shaded bands and reset")
