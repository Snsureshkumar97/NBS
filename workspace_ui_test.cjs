// node workspace_ui_test.cjs [preview.html] [--browser] [--screenshots]
// The optional browser checks require an existing Playwright + Chrome installation.
// No Python imports, server, application boot, storage or real requests. Settings handlers use inert doubles.
const fs = require('node:fs');
const assert = require('node:assert/strict');

const source = fs.readFileSync(__dirname+'/web_server.py','utf8').split('_PAGE_TEMPLATE = r"""')[1].split('"""')[0];

// Extract only standalone UI functions. No app bootstrap or order handlers.
function uiFunction(html,name){
  const start = html.search(new RegExp('^(?:async )?function '+name+'\\(', 'm'));
  const end = html.indexOf('\n}',start);
  assert(start>=0 && end>start,name);
  return html.slice(start,end+2);
}

async function testPanel(html){
  const nodes = {}, clicks = [];
  const $ = id => nodes[id] ??= {
    style:{},dataset:{},classList:{toggle(){},remove(){}},setAttribute(k,v){this[k]=v},getAttribute(k){return this[k]},
    addEventListener(k,fn){this[k]=fn}, click(){clicks.push(id)}
  };
  const panel = $('kside');
  let attached;
  panel.contains = b => b===attached;
  const state = {order:['A','B'],indices:{A:{spot:100}},market_open:true,updated:'10:00',
    tickets:{A:{ticket:{open:true,strike:100,option_type:'CE'}}}};
  const strip = $('markets');
  strip.children=[];
  strip.appendChild = child => strip.children.push(child);
  Object.defineProperty(strip,'innerHTML',{set(){this.children=[]}});
  let buttons=0;
  state.live={enabled:{A:true,B:true}};
  const response = data => ({ok:true,json:async()=>data});
  const failed=async()=>{throw Error('offline')};
  let poll=failed, price=failed, post=failed, allow=false, prompts=0;
  const alerts=[], charts=[];
  const noop=()=>'', env = {$, LAST:state, TAB:'signal', CH:{}, esc:String,num:String,money:String,
    exnessPick:async()=>({kind:'demo',id:'offline'}),EXNESS_EDGE_NOTE:'',
    document:{createElement:()=>$('button'+(++buttons))},
    INDIA_CHARTS:html.includes('const INDIA_CHARTS = true;'),
    fetchWithin:url=>url==='/api/state'?poll():url.startsWith('/api/tick?')?price():failed(),
    fetch:(url,opts)=>post(url,opts), confirm:()=>{prompts++;return allow},alert:m=>alerts.push(m),
    ocOpen:(...args)=>charts.push(args),entryLabel:noop,entryNote:noop,contractName:noop,
    chartTick:noop,aiTick:noop};
  for(const fn of ['greet','venueTabs','gateTabs','posGreeks','overnightWarn','expiryText',
    'roomSub','ladder','riskBox','rrBox','recapDraw','gauges','roomRun','sigCpr',
    'xrayAll','ringBox','chartWant','sparkline','heatMap','chartDraw','trTag','tradeTag']) env[fn]=noop;
  const code = ['clearSignalChart','sameTicket','markets','ticketBox','posPanel','liveBox','liveStatusHTML',
    'dashBulkBox','setLive','ocOpenFrom','priceTickOnce','selectIndex','render','blank','tile','kiteSide',
    'livePnl','paperPnl','feedTag','tick','exnessLive']
    .map(name=>uiFunction(html,name)).join('\n');
  const ui = new Function(...Object.keys(env),`
    let CUR,CCY,KSIDE_HTML="",FEEDSTATE=null,TICK_BUSY=false,HOLD_UNTIL=null,LIVE=null,LASTHIT=null,READAT={};
    ${html.match(/^let stateLost=.*$/m)[0]}
    ${html.match(/^\$\("tlive"\).onclick = [\s\S]*?^};/m)[0]}
    ${html.match(/^\$\("dashlive"\).onclick = async [\s\S]*?^};/m)[0]}
    ${html.match(/^\$\("tskip"\).onclick = [\s\S]*?^};/m)[0]}
    ${code}
    return {selectIndex,render,feedTag,tick,priceTickOnce,setLive,ocOpenFrom,last:()=>LAST};
  `)(...Object.values(env));
  ui.feedTag(true,0);
  ui.selectIndex('A');
  assert.match(panel.innerHTML,/A 100 CE/);
  assert.match(panel.innerHTML,/data-kact="live"/);
  assert.match(panel.innerHTML,/data-kact="clear"/);
  assert.equal($('feed').textContent,'Live');
  const stale = attached = {dataset:{kact:'live'},closest(){return this}};
  ui.selectIndex('B');
  assert.equal(panel.innerHTML,'');
  assert.equal($('tlive').style.display,'none');
  panel.click({target:stale});
  assert.deepEqual(clicks,[]);
  ui.selectIndex('A');
  assert.match(panel.innerHTML,/A 100 CE/); // same markup must be restored
  ui.selectIndex('B');
  state.indices.B={spot:200};
  state.tickets.B={ticket:{open:true,strike:200,option_type:'PE'}};
  ui.render(state);
  assert.match(panel.innerHTML,/B 200 PE/);
  assert.doesNotMatch(panel.innerHTML,/A 100 CE/);
  assert.match(panel.innerHTML,/data-kact="live"/);
  attached = null;
  panel.click({target:stale});
  assert.deepEqual(clicks,[]);
  ui.feedTag(false,30);
  assert.equal($('feed').textContent,'Stalled');
  assert.equal($('mkt').textContent,'Market open');
  assert.equal($('upd').textContent,'10:00 IST');
  await ui.tick();
  assert.equal($('mkt').textContent,'connection lost');
  assert.equal($('beat').className,'beat');
  assert.doesNotMatch(panel.innerHTML,/kstat|Market open|10:00 IST|<span>Live<\/span>/);
  ui.selectIndex('A');
  assert.equal($('mkt').textContent,'connection lost');
  price=async()=>response({spots:{A:101},live:true});
  await ui.priceTickOnce();
  assert.equal($('beat').className,'beat');
  assert.equal($('mkt').textContent,'connection lost');
  for(const bad of [{...response(state),ok:false},response(null),response({})]){
    poll=async()=>bad;
    await ui.tick();
    assert.equal(ui.last(),state);
    assert.equal($('mkt').textContent,'connection lost');
  }
  poll=async()=>response(state);
  await ui.tick();
  assert.equal($('mkt').textContent,'Market open');
  assert.equal($('feed').textContent,'Live');
  ui.selectIndex("B");
  state.indices.B=null;
  ui.render(state);
  assert.equal(panel.innerHTML,'');
  assert.deepEqual(clicks,[]);
  // Positive control for the click spy. Only the fake node receives this.
  ui.selectIndex('A');
  attached = {dataset:{kact:'live'},closest(){return this}};
  panel.click({target:attached});
  assert.deepEqual(clicks,['tlive']);

  state.order=['B','A'];
  ui.render(state);
  assert.match(strip.children[0].innerHTML,/px-B/);
  strip.children[0].click();
  assert.equal($('bias').textContent,'No data yet for B');
  strip.children[1].click();
  const chart=$('ocopen'), skip=$('tskip');
  ui.ocOpenFrom(chart);
  assert.deepEqual(charts,[['A','100','CE','']]);
  state.indices.A={bias:'BEARISH',strike:111,option_type:'PE',expiry:'2026-12-31'};
  state.tickets.A={wait:{code:'ticket_gap'}};
  ui.render(state);
  assert.equal(skip.style.display,'');
  skip.onclick();
  assert.equal(prompts,1); // cancel before any action
  assert.equal(chart.dataset.strike,'111');
  ui.selectIndex('B');
  assert.equal(skip.style.display,'none');
  assert.equal(chart.style.display,'none');
  assert.deepEqual(chart.dataset,{});
  skip.onclick();
  ui.ocOpenFrom(chart);
  assert.equal(prompts,1);
  assert.equal(charts.length,1);
  ui.selectIndex('A');
  assert.equal(skip.style.display,'');
  assert.equal(chart.dataset.expiry,'2026-12-31');
  state.indices.A={spot:100};
  const old={index:'A',trade_id:'old',open:true,status:'OPEN',strike:100,option_type:'CE',now:1,pnl:0};
  state.tickets.A={ticket:old};
  ui.render(state);
  assert.equal(skip.style.display,'none');
  let release;
  const delayed=()=>new Promise(resolve=>{release=data=>resolve(response(data))});
  price=delayed;
  const late=ui.priceTickOnce();
  const current={...old,trade_id:'new',now:20};
  const next={...state,indices:{A:{spot:105,ltp:20}},tickets:{A:{ticket:current}}};
  poll=async()=>response(next);
  await ui.tick();
  release({spots:{A:80},tickets:{A:{...old,now:5,open:false}},premium:{A:5}});
  await late;
  assert.equal(next.indices.A.spot,105);
  assert.equal(next.indices.A.ltp,20);
  for(const ticket of [old,null,{...current,open:undefined,status:undefined,now:5},{...old,trade_id:null},{...current,strike:99}]){
    price=async()=>response({tickets:{A:ticket},premium:{A:5}});
    await ui.priceTickOnce();
    assert.deepEqual(current,{...old,trade_id:'new',now:20});
    assert.equal(next.indices.A.ltp,20);
  }
  price=failed;
  await ui.priceTickOnce();
  assert.equal($('feed').textContent,'Idle');
  price=async()=>response({live:true,tickets:{A:{...current,now:25,pnl:5}},premium:{A:25}});
  await ui.priceTickOnce();
  assert.equal(current.now,25);
  assert.equal(next.indices.A.ltp,25);
  assert.equal($('feed').textContent,'Live');
  assert.match(panel.innerHTML,/Now<\/span><b>25/);

  // A status-only close must repaint and request totals once.
  let refreshes=0;
  poll=async()=>{refreshes++;return response(next)};
  price=async()=>response({tickets:{A:{...current,open:false,status:'CLOSED'}}});
  await ui.priceTickOnce();
  assert.equal(refreshes,1);
  assert.equal(current.open,false);
  assert.doesNotMatch(panel.innerHTML,/data-kact="clear"/);
  assert.deepEqual(chart.dataset,{});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal($('mkt').textContent,'Market open');

  await ui.setLive('A',false,$('tlive')); // cancelled
  assert.deepEqual(alerts,[]);
  assert.equal($('tlive')['aria-pressed'],'true');
  allow=true;
  for(const bulk of [false,true]){
    poll=delayed;
    const pending=ui.tick();
    const enabled={A:false,B:!bulk};
    post=async(url,opts)=>{
      assert.equal(url,'/api/live');
      assert.equal(opts.method,'POST');
      assert.equal(opts.body.get('index'),bulk?'ALL':'A');
      assert.equal(opts.body.get('on'),'0');
      return response({ok:true,live:{enabled}});
    };
    assert.equal($('dashlive').dataset.on,'1');
    if(bulk) await $('dashlive').onclick();
    else await ui.setLive('A',false,$('tlive'));
    assert.deepEqual(alerts,[]);
    const fresh={...next,updated:'10:01',live:{enabled:{A:true,B:true}}};
    release(fresh);
    await pending;
    assert.deepEqual(ui.last().live.enabled,enabled);
    assert.equal($('dashlive').dataset.on,'0');
    assert.equal($('upd').textContent,'10:01 IST');
    assert.match(panel.innerHTML,/aria-checked="false"/);
    poll=async()=>response({...fresh,live:{enabled:{A:true,B:true}}});
    await ui.tick();
    assert.match(panel.innerHTML,/aria-checked="true"/);
  }
  post=delayed;
  const saving=ui.setLive('A',false,$('tlive'));
  assert.equal($('tlive').disabled,true);
  await ui.tick();
  release({ok:true,live:{enabled:{A:false,B:true}}});
  await saving;
  assert.equal($('tlive').disabled,false);
  assert.match(panel.innerHTML,/aria-checked="false"/);
  poll=delayed;
  const afterFailure=ui.tick();
  post=failed;
  await ui.setLive('A',true,$('tlive'));
  assert.equal(alerts.length,1);
  assert.equal($('tlive').disabled,false);
  assert.match(panel.innerHTML,/aria-checked="false"/);
  release({...next,live:{enabled:{A:true,B:true}}});
  await afterFailure;
  assert.match(panel.innerHTML,/aria-checked="true"/);
  post=async()=>response({ok:false,message:'Rejected'});
  await ui.setLive('A',false,$('tlive'));
  assert.equal(alerts.at(-1),'Rejected');
  assert.equal($('tlive').disabled,false);
  assert.match(panel.innerHTML,/aria-checked="true"/);

  // Exness returns early from both handlers. Hold the older state poll
  // until the actual switch handler has applied its POST response.
  alerts.length=0;
  for(const bulk of [false,true]) for(const on of [true,false]){
    const before={venue:'Exness',enabled:{A:!on,B:bulk ? !on : true}};
    const acknowledged={venue:'Exness',enabled:{A:on,B:bulk ? on : true}};
    const snapshot=(updated)=>({...next,venue:'exness',updated,live:before});
    const check=(live,message)=>{
      const all=live.enabled.A && live.enabled.B;
      assert.deepEqual(ui.last().live,live,message);
      assert.equal($('tlive')['aria-pressed'],String(live.enabled.A));
      assert.equal($('dashlive').dataset.on,all?'1':'0');
      assert.match(panel.innerHTML,new RegExp('aria-checked="'+live.enabled.A+'"'));
    };
    poll=async()=>response(snapshot('10:02'));
    await ui.tick();
    check(before);
    poll=delayed;
    const older=ui.tick();
    const releasePoll=release;
    let request;
    post=(url,opts)=>{
      request={url,method:opts.method,body:Object.fromEntries(opts.body)};
      return delayed();
    };
    const button=$(bulk?'dashlive':'tlive');
    const change=button.onclick();
    await new Promise(resolve=>setImmediate(resolve)); // allow demo picker to resolve
    assert.equal(button.disabled,true);
    assert.deepEqual(request,{url:'/api/live',method:'POST',body:{
      index:bulk?'ALL':'A',on:on?'1':'0',source:'rule',...(on?{account:'offline'}:{})
    }});
    release({ok:true,live:acknowledged});
    await change;
    assert.deepEqual(alerts,[]);
    assert.equal(button.disabled,false);
    check(acknowledged);
    releasePoll(snapshot('10:03'));
    await older;
    assert.equal($('upd').textContent,'10:03 IST');
    check(acknowledged,'Older poll overwrote acknowledged Exness setting');
    poll=async()=>response(snapshot('10:04'));
    await ui.tick();
    assert.equal($('upd').textContent,'10:04 IST');
    check(before);
  }
}

function template(india) {
  const html = source.replace(/@@INDIA@@\n([\s\S]*?)@@OTHER@@\n([\s\S]*?)@@END@@\n/g,
    (_,local,other) => india ? local : other)
    .replace('const INDIA_CHARTS = true;', 'const INDIA_CHARTS = '+india+';');
  for (const script of html.matchAll(/<script>([\s\S]*?)<\/script>/g)) new Function(script[1]);
  return html;
}

function mock(india){
  const html = template(india);
  function part(start,end){
    const a = html.indexOf(start), b = html.indexOf(end,a);
    assert(a>0 && b>a,start);
    return html.slice(a,b);
  }
  const nav = [
    'const $ = id => document.getElementById(id); let TAB="home";',
    part('const TABS =','aidesk:"AI trades"};') + 'aidesk:"AI trades"};',
    india ? part('Object.assign(TAB_LABEL','// Stock views') : '',
    part('const drawerWidth =','  try{ localStorage.setItem("nbs.tab'),
    '}',
    part('document.querySelectorAll(".tab[data-tab]").forEach','addEventListener("hashchange"'),
    part('// Keep the same instrument','// The Funds box'),
    uiFunction(html,'markets'),
    `const CUR='BANKNIFTY', num=String, esc=String, expiryText=()=> '31 Dec (today)';
    markets({order:['NIFTY','BANKNIFTY','SENSEX'],indices:{
      NIFTY:{spot:24123,bias:'BULLISH'},BANKNIFTY:{spot:54321,macd_blocked:true},SENSEX:{spot:81234,adx_blocked:true}}});
    $("mktsw").innerHTML='<option selected>Indian markets</option>';
    $("mktsw").style.display='inline-flex';
    $("kite").textContent='Sample broker · ₹1,23,456 available'; $("kite").style.display='';`,
    `$("mkt").textContent="Offline mock"; $("feed").textContent="No feed";
    $("who").textContent="offline preview"; $("bias").textContent="No reading";
    $("sideuser").parentElement.firstChild.textContent="Offline "; $("sideuser").textContent="Preview only";
    document.querySelectorAll("button,input,select,textarea").forEach(el=>{
      if(!el.matches("[data-tab],.mtoggle,#navbtn,#navclose,#bnmore")) el.disabled=true;
    });
    showTab("signal");`
  ].join('\n').replace(/try\{ .*localStorage.*$/gm,'');
  assert(!/fetch\(|WebSocket|localStorage|\.submit\(/.test(nav));
  return html.split('<script>')[0].replace('<head>',`<head><meta http-equiv="Content-Security-Policy"
    content="default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-nav'; form-action 'none'; base-uri 'none'">`)
    .replace('<html ', '<html data-look="kite" data-scheme="light" ')
    .replace(/<link[^>]*>|@font-face\{[^}]+\}/g,'')
    + '</head><body>' + part('<a class="skip"','<script>')
      .replace(/\s(?:href|src|action|on\w+)="[^"]*"/gi,'')
      .replace('<header>', '<header><div style="padding:5px;background:#713900;color:white;text-align:center;font-size:13px">OFFLINE MOCK · No market data · Network and orders disabled</div>')
    + '<script nonce="nav">'+nav+'</script></body></html>';
}

// Exercise the production drawer functions without a browser or any app bootstrap.
function testDrawer(script,tabs){
  const classes = new Set(), media = {matches:true};
  const document = {body:{classList:{add:v=>classes.add(v),remove:v=>classes.delete(v),contains:v=>classes.has(v)}}};
  const nodes = {};
  const $ = id => nodes[id] ??= {
    setAttribute(k,v){this[k]=v}, focus(){document.activeElement=this},
    closest(){return this},querySelector(){return $('selected')}
  };
  const {navOpen,navClose,navGroup} = new Function('$','document','matchMedia',
    script.slice(script.indexOf('const drawerWidth'),script.indexOf('document.querySelectorAll(".mgrp")'))
      +'return {navOpen,navClose,navGroup}')($,document,query=>{
        assert.equal(query,'(max-width:900px)'); return media;
      });
  const group={dataset:{},querySelector:()=>$('toggle')};
  for(const expanded of [true,false]){
    navGroup(group,expanded);
    assert.equal(group.dataset.open,String(expanded));
    assert.equal($('toggle')['aria-expanded'],String(expanded));
  }
  $('bnmore').focus();
  navOpen();
  assert.equal(document.activeElement,$('navclose'));
  assert($('main').inert && $('botnav').inert);
  navClose();
  assert.equal(document.activeElement,$('bnmore'));
  navOpen();
  media.matches=false;
  navClose();
  navOpen();
  assert(!classes.has('navopen') && !$('main').inert && !$('botnav').inert);
  assert.equal($('navbtn')['aria-expanded'],'false');
  assert.equal(document.activeElement,$('selected'));

  // Exercise the same selection loop as the preview for every registered pane.
  const elements = tabs.map(name=>({
    dataset:{tab:name,pane:name}, closest:()=>null,
    getAttribute:()=> 'tab', setAttribute(k,v){this[k]=v},
    classList:{toggle(k,v){this[k]=v}}
  }));
  document.querySelectorAll = sel => sel==='.pane' || sel==='.tab' ? elements : [];
  document.querySelector = () => null;
  $('bnmore').classList={toggle(){}};
  const show = new Function('$','document','navClose',
    'let TAB;'+script.slice(script.indexOf('const TABS'),script.indexOf('const drawerWidth'))+
    script.slice(script.indexOf('function showTab'),script.indexOf('document.querySelectorAll(".tab[data-tab]")'))+
    'return showTab;')($,document,navClose);
  for(const name of [...tabs,'missing']){
    show(name);
    assert.deepEqual(elements.filter(e=>e.classList.on && e['aria-selected']==='true')
      .map(e=>e.dataset.tab),[name==='missing'?'home':name]);
    assert($('navtitle').textContent && $('navtitle').textContent!=='Menu');
  }
}

(async()=>{
  for(const variant of [true,false]){
    const html=template(variant);
    await testPanel(html);
    // Negative control. Remove only the Exness increment in memory.
    const handler=uiFunction(html,'exnessLive');
    const mutant=html.replace(handler,handler.replace('liveRevision++;',''));
    assert.notEqual(mutant,html);
    await assert.rejects(testPanel(mutant),{
      code:'ERR_ASSERTION',message:/Older poll overwrote acknowledged Exness setting/
    });
    const documentText = mock(variant);
    const script = documentText.split('<script nonce="nav">')[1].split('</script>')[0];
    new Function(script);
    assert(!/\s(?:href|src|action|on\w+)=/i.test(documentText));
    assert.equal(documentText.match(/<script/g).length,1);
    const ids = [...documentText.matchAll(/\sid="([^"]+)"/g)].map(m=>m[1]);
    assert.equal(new Set(ids).size, ids.length, 'duplicate static ID');
    for(const id of ['main','side','tabs','botnav','navbtn','navclose','bnmore','navscrim',
                     'mkt','feed','upd','riskbox','sigcard','lswitch','tlive','tlivestat','markets']){
      assert(ids.includes(id), id);
    }
    const panes = [...documentText.matchAll(/<section [^>]*data-pane="([^"]+)"/g)].map(m=>m[1]);
    const menu = documentText.split('id="tabs"')[1].split('</nav>')[0];
    const tabs = [...menu.matchAll(/data-tab="([^"]+)"/g)].map(m=>m[1]);
    assert.deepEqual(tabs.sort(),panes.sort());
    assert.equal(tabs.includes('breakouts'),variant);
    assert(documentText.includes('@media(max-width:900px)'));
    assert(documentText.includes('aria-orientation="vertical"'));
    testDrawer(script,tabs);
    if(variant && process.argv[2] && !process.argv[2].startsWith("--")) fs.writeFileSync(process.argv[2],documentText);
  }
  console.log('Both variants passed offline syntax, panel, status, delayed tick, settings, market reorder, navigation and drawer checks.');
  if(!process.argv.includes('--browser')) return;
  const { chromium } = require('playwright');
  const browser = await chromium.launch({channel:'chrome',args:['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND']});
  try{
    for(const india of [true,false]){
      const page = await browser.newPage({offline:true, reducedMotion:'reduce'});
      const errors=[];
      page.on('pageerror',e=>errors.push(e.message));
      await page.route('**/*',route=>{errors.push(route.request().url());return route.abort()});
      const content=mock(india);
      await page.setContent(content);
      await page.locator('#tabs [data-tab=home]').focus();
      await page.keyboard.press('ArrowDown');
      assert.equal(await page.evaluate(()=>document.activeElement.dataset.tab),'positions');
      assert.deepEqual(errors,[]);
      for(const width of [1440,1024,901,900,390,320,1440]){
        await page.setViewportSize({width,height:850});
        const mobile=width<=900;
        assert.equal(await page.isVisible('#side'),!mobile);
        if(mobile){
          await page.click('#navbtn');
          assert(await page.evaluate(()=>document.activeElement.id==='navclose'));
          await page.keyboard.press('Escape');
          assert(await page.evaluate(()=>document.activeElement.id==='navbtn'));
          await page.click('#bnmore');
        }
        await page.click('[data-grp=analysis] .mtoggle');
        if(!await page.isVisible('#tabs [data-tab=vol]')) await page.click('[data-grp=analysis] .mtoggle');
        await page.click('#tabs [data-tab=vol]');
        assert(await page.isVisible('.pane.on[data-pane=vol]'));
        assert.equal(await page.isVisible('#side'),!mobile);
        await page.click(mobile?'#botnav [data-tab=signal]':'#tabs [data-tab=signal]');
        assert.equal(await page.locator('.pane.on').count(),1);
        for(const id of ['feed','riskbox','sigcard','lswitch','kite','mktsw']) assert(await page.isVisible('#'+id),id);
        assert.equal(await page.locator('#markets .mkt').count(),3);
        assert.equal(await page.locator('#mktsw option:checked').textContent(),'Indian markets');
        const wide=await page.evaluate(()=>[...document.querySelectorAll('.main,.wrap,.pane.on,#side,#botnav,#sigcard,.hd,#markets .mkt,#markets .mkt div,#kite,#mktsw')].filter(e=>e.scrollWidth>e.clientWidth+2).map(e=>[e.id||e.className,e.scrollWidth,e.clientWidth]));
        assert.deepEqual(wide,[],width+JSON.stringify(wide));
        if(process.argv.includes("--screenshots") && india && [1440,390].includes(width)) await page.screenshot({path:'/tmp/tp-'+width+'.png'});
      }
      assert.deepEqual(errors,[]);

      await page.close();
    }
    console.log('Both template variants passed.');
  }finally{await browser.close()}
})();
