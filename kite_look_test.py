#!/usr/bin/env python3
"""Workspace source, colour contrast and offline Node checks with fake DOM elements."""
import os
import re
import shutil
import subprocess
import sys

SRC = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_server.py")).read()

fails = []
def check(name, cond, extra=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {extra}")
    if not cond:
        fails.append(name)


def lum(h):
    h = h.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    ch = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * f(ch[0]) + 0.7152 * f(ch[1]) + 0.0722 * f(ch[2])


def contrast(a, b):
    la, lb = lum(a), lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


CSS = SRC[:SRC.index("</style>\n<script>\n// There is one look, Zerodha's, in three schemes")]
block = re.search(r':root\[data-look="kite"\]\{(.*?)\}', CSS, re.S)
dblock = re.search(r':root\[data-look="kite"\]\[data-scheme="dark"\]\{(.*?)\}', CSS, re.S)
KITE = CSS[CSS.index("THE ZERODHA LOOK"):]
WORK = KITE[KITE.index("/* Workspace surfaces"):]
desktop = WORK.split("@media(min-width:901px){")[1]
wide, narrower = desktop.split("@media(min-width:901px) and (max-width:1379px){")
medium, mobile = narrower.split("@media(max-width:900px){")
mobile = mobile.split("/* Panel titles")[0]


def properties(selector):
    # Combine repeated blocks for this exact selector in source order.
    declarations = re.findall(re.escape(selector) + r"\s*\{([^{}]*)\}", KITE)
    return dict(re.findall(r"--([\w-]+):\s*([^;\n}]+)", ";".join(declarations)))


root = ':root[data-look="kite"]'
dark_root = root + '[data-scheme="dark"]'
base = properties(root)
night = properties(dark_root)
tok = {**base, **properties(root + '[data-scheme="light"]')}
dtok = {**base, **night, **properties(dark_root + ':not([data-skin])')}
terminal = {**base, **night, **properties(dark_root + '[data-skin="terminal"]')}

print("0. ONE LOOK WITH LIGHT, DARK AND TERMINAL CHOICES")
check("the dark and glass looks, their CSS, the 3D scene, its canvas and the card tilt are gone",
      all(w not in SRC for w in ('data-look="terminal"', 'data-look="glass"', "bg3d", "SCENE_BIAS", "card tilt", "THE TERMINAL LOOK", "THE 3D LAYER",
                                  "@keyframes mount", "@keyframes fadeUp")))
check("no signal-coloured bar runs down the signal card or a watchlist row (the user: 'a line from top to bottom for PE red and CE green doesn't look good')",
      "data-bias" not in KITE and not re.search(r"\.mkt\.(bull|bear)\{[^}]*border-(left|top)", KITE))
check("the signal is still said in colour: the verdict and the index's name",
      ".mkt.bull .nm{color:var(--up)}" in KITE and ".mkt.bear .nm{color:var(--down)}" in KITE)

print("1. WORKSPACE PALETTES")
for label, palette, expected in (
        ("light", tok, ("#eff3f7", "#fff", "#f4f7fa", "#1258ac", "#0a7d53", "#c93535")),
        ("dark", dtok, ("#091320", "#111f30", "#192b40", "#85bdff", "#2fd39a", "#ff6b6b")),
        ("terminal", terminal, ("#07090d", "#0d1118", "#11161f", "#7b7bff", "#19e58c", "#ff4d67"))):
    actual = tuple(palette[k] for k in ("bg", "surface", "raised", "accent", "up", "down"))
    check(f"{label} surfaces, actions and direction colours", actual == expected and palette["brand"] == palette["accent"], actual)
check("native widgets follow the scheme", "color-scheme:light" in block.group(1) and "color-scheme:dark" in dblock.group(1))
names = lambda blk: set(re.findall(r"--([\w-]+)\s*:", blk.group(1))) if blk else set()
check("the two schemes define the same tokens (a colour - or a scrim - is never left as the other scheme's)",
      names(dblock) >= names(block) - {"r", "r-sm", "glow-up", "glow-down", "glow-warn"}, sorted(names(block) - names(dblock)))
check("workspace control, tile and panel radii", [base[k] for k in ("r-sm", "r", "r-lg")] == ["7px", "10px", "14px"])

print("2. EVERY GREY AND EVERY SIGNAL COLOUR READS ON THE SURFACE IT SITS ON - IN ALL SCHEMES")
for name, t in (("white", tok), ("dark", dtok), ("terminal", terminal)):
    for ink in ("ink", "ink-2", "ink-3"):
        for sname in ("bg", "surface", "raised"):
            r = contrast(t[ink], t[sname])
            check(f"[{name}] --{ink} {t[ink]} on --{sname} {t[sname]} clears 4.5:1", r >= 4.5, f"{r:.2f}:1")
    for col in ("up", "down", "warn", "accent", "brand"):
        for sname in ("surface", "raised"):
            r = contrast(t[col], t[sname])
            check(f"[{name}] --{col} {t[col]} on --{sname} clears 3:1 (always paired with a sign or a word)", r >= 3.0, f"{r:.2f}:1")
    for surf in ("surface", "raised"):
        r = contrast(t["accent-text"], t[surf])
        check(f"[{name}] the blue as TYPE ({t['accent-text']}: the 'open trade' tag) reads on the {surf} at 4.5:1", r >= 4.5, f"{r:.2f}:1")
    r = contrast("#ffffff", t["accent-strong"])
    check(f"[{name}] the filled buttons' blue {t['accent-strong']} carries white type at 4.5:1", r >= 4.5, f"{r:.2f}:1")
    for nm, ink, bg in (("the standing notice", "note-ink", "note-bg"), ("its bold words", "note-strong", "note-bg"), ("a real warning's bold words", "warn-strong", "warn-bg"),
                        ("a badge on its tint", "note-strong", "hold-bg")):
        r = contrast(t[ink], t[bg])
        check(f"[{name}] {nm}: --{ink} on --{bg} clears 4.5:1", r >= 4.5, f"{r:.2f}:1")
    r = contrast(t["up"], t["ok-bg"])
    check(f"[{name}] green on its pale tint clears 3:1", r >= 3.0, f"{r:.2f}:1")
r = contrast("#ffffff", "#c62828")
check("the live-orders-on red carries white type at 4.5:1", r >= 4.5, f"{r:.2f}:1")

print("3. GLOBAL MOTION AND EFFECT DEFAULTS")
glob = re.search(r':root\[data-look="kite"\] \*,:root\[data-look="kite"\] \*::before,:root\[data-look="kite"\] \*::after\{(.*?)\}', CSS, re.S)
body = glob.group(1) if glob else ""
for prop in ("animation:none", "transition:none", "text-shadow:none", "box-shadow:none", "backdrop-filter:none", "scroll-behavior:auto"):
    check(f"global reset: {prop} !important",
          re.search(r"(?<![-\w])" + re.escape(prop) + r" !important", body) is not None)
check("the page has no perspective", ':root[data-look="kite"] .wrap{perspective:none}' in CSS)
check("no tilt, no sway on the signal card", ".herocard{transform:none !important}" in KITE)
check("the markets strip is the ONE thing that moves: it scrolls again (the user, 25 Sep 2026), beating the no-motion rule, but only when the system has not asked for less motion",
      "@media (prefers-reduced-motion:no-preference){" in KITE
      and ':root[data-look="kite"] .ticker .tk-track{animation:tkslide var(--tkdur,150s) linear infinite !important}' in KITE
      and ':root[data-look="kite"] .ticker{overflow:hidden}' in KITE)
check("...it pauses under the pointer, and stays a still row you can scroll sideways for someone who asked for less motion",
      ':root[data-look="kite"] .ticker:hover .tk-track{animation-play-state:paused !important}' in KITE
      and ".ticker{background:var(--raised);border-bottom:1px solid var(--bd);overflow-x:auto}" in KITE)
check("the animation the override names exists, and the reduced-motion rule for everyone else is still there",
      "@keyframes tkslide{" in CSS and ".tk-track{animation:none}" in CSS)
check("the crypto screen has its strip too: the coins then the world, asked for together, drawn once per market, Home keeps the world block only",
      '"/api/markets" + (crypto ? "?group=crypto,world" : "")' in SRC
      and 'MKT_ROWS = crypto ? d.rows.filter(r => r.group === "world") : d.rows;' in SRC
      and "\n    renderTicker(d.rows);\n" in SRC and "rows = rows.filter(r => !seen.has(r.label) && seen.add(r.label));" in SRC
      and 'strip.style.display = "none"' not in SRC)
check("the menu opens without a slide (the drawer's transition is switched off with the rest)", "transition:none !important" in body)

print("4. NOTHING IS LEFT DARK OR PALE-ON-WHITE")
css_nc = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
rules = re.findall(r"([^{}@]+)\{([^{}]*)\}", css_nc)


def rl(r, g, b):
    f = lambda c: (c / 255) / 12.92 if c / 255 <= .03928 else (((c / 255) + .055) / 1.055) ** 2.4
    return .2126 * f(r) + .7152 * f(g) + .0722 * f(b)


def colours(v):
    out = []
    for c in re.findall(r"rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)", v):
        out.append((rl(*map(int, c[:3])), float(c[3]) if c[3] else 1.0))
    for h in re.findall(r"#([0-9a-fA-F]{6})\b", v):
        out.append((rl(*[int(h[i:i + 2], 16) for i in (0, 2, 4)]), 1.0))
    if v.strip() in ("#fff", "white"):
        out.append((1.0, 1.0))
    return out


# Only the permanent dark navigation has its own fixed palette.
nav_colours = {
    ":root[data-look] #side": {"background": "#102338", "color": "#f5faff"},
    "#side .mtoggle:hover,#side .tab:hover": {"background": "#203951", "color": "white"},
    "#side .tab.on i": {"color": "#a6d7ff"},
    "#side .tab.on": {"color": "white", "background": "#25476c", "border-color": "#365d85",
                     "box-shadow": "inset 3px 0 #89c8ff!important"},
    "#navclose": {"color": "white"},
    "#side select": {"background": "#19334d", "color": "white"},
}
dark, light = set(), set()
for sel, decl in rules:
    sel = " ".join(sel.split())
    if "data-look" in sel or sel in nav_colours:
        continue
    for m in re.finditer(r"background(?:-color|-image)?\s*:\s*([^;]+)", decl):
        v = m.group(1)
        if "gradient" in v or any(a >= .4 and l < .12 for l, a in colours(v)):
            dark.add(sel)
    for m in re.finditer(r"(?<![-\w])color\s*:\s*([^;]+)", decl):
        v = m.group(1).strip()
        if not v.startswith("var(") and any(a >= .5 and l > .3 for l, a in colours(v)):
            light.add(sel)
# The only rules that need no override of their own, and why:
FINE = {".aipicker .lbtn.on .pl": "white type inside .aipicker .lbtn.on, which the Zerodha block fills with blue",
        ".key.dash": "a legend swatch drawn in --vwap, a token",
        ".key.dash2": "a legend swatch drawn in --macd-signal, a token",
        ".notice.risk .more": "covered by `.notice.risk :is(b,.more,summary b)`",
        ".notice.risk b": "covered by `.notice.risk :is(b,.more,summary b)`"}
# the selectors the Zerodha block itself names (its :is(...) groups flattened), so a mention in a comment
# or in a longer selector for something else does not count
kite_rules = [(sel, decl) for sel, decl in re.findall(r"([^{}@]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", KITE, flags=re.S)) if 'data-look="kite"' in sel]
named = set()
for sel, _ in kite_rules:
    sel = " ".join(sel.replace(':root[data-look="kite"]', "").split())
    for part in re.split(r"[,()]", sel):
        named.add(re.sub(r"^:is", "", part).strip().split(":hover")[0])
missing = []
for sel in sorted(dark | light):
    for part in [p.strip() for p in sel.split(",")]:
        needle = part.split(":hover")[0].split("::")[0]
        if needle in ("body", "header", "body::before") or part in FINE:
            continue
        if needle not in named:
            missing.append(part)
check("every base rule that paints a dark surface or a pale-on-dark colour is named in the Zerodha block",
      not missing, sorted(set(missing))[:8])
check("the two notices are pale tints with dark type in white and tinted dark with light type in dark - all tokens, none a literal",
      ".notice.risk{background:var(--note-bg);border:1px solid var(--note-bd);color:var(--note-ink);padding:7px 14px;font-size:13px}" in KITE
      and ".notice.stale{background:var(--warn-bg);border:1px solid var(--warn-bd);color:var(--ink-2)}" in KITE)
fixed = {**nav_colours, root + " .xpick": {"background": "rgba(0,0,0,.4)"},
         root + " .botnav": {"box-shadow": "0 -12px 30px -20px rgba(0,0,0,.5) !important"}}
literals = {}
for selector, decl in re.findall(r"([^{}@]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", KITE, flags=re.S)):
    for prop, value in re.findall(r"([\w-]+):\s*([^;]+)", decl):
        if prop.startswith("--") or not re.search(r"#[\da-f]{3,8}\b|\bwhite\b|rgba?\(", value, re.I):
            continue
        if (prop == "color" and value == "#fff") or value == "#c62828":
            continue
        literals.setdefault(selector.strip(), {})[prop] = value
check("fixed colours confined to navigation, white button labels and live red", literals == fixed,
      {k:v for k,v in literals.items() if fixed.get(k) != v})
side = properties(":root[data-look] #side")
for ink in ("ink", "ink-2", "ink-3", "accent"):
    check(f"sidebar {ink} clears 4.5:1", min(contrast(side[ink], bg) for bg in ("#102338", side["surface"], side["raised"])) >= 4.5)
for bg in ("#203951", "#25476c", "#19334d", side["raised"], side["accent-strong"]):
    check(f"white navigation labels on {bg} clear 4.5:1", contrast("#fff", bg) >= 4.5)
check("the survey found the rules it should (so the test is not passing on an empty list)", len(dark) >= 15 and len(light) >= 6, (len(dark), len(light)))

print("5. THE SWITCH: WHITE, DARK AND TERMINAL (27 Oct 2026)")
check("a three-way switch in the menu: White, Dark, Terminal",
      'id="looksw"' in SRC and 'data-scheme="light">White</button>' in SRC and 'data-scheme="dark">Dark</button>' in SRC
      and 'data-scheme="terminal">Terminal</button>' in SRC and "data-look=\"glass\">" not in SRC)
check("...and the Home button names the scheme and steps to the next", 'lb.textContent = "Theme: " + SCHEMES[SCHEME]' in SRC
      and 'setScheme(NEXT_SCHEME[SCHEME])' in SRC and 'const NEXT_SCHEME = {light: "dark", dark: "terminal", terminal: "light"};' in SRC)
check("white is the default", 'let scheme = "light", skin = "";' in SRC)
NODE = shutil.which("node") or ("/opt/homebrew/bin/node" if os.path.exists("/opt/homebrew/bin/node") else None)
if not NODE:
    check("node is available to run the page's own switch code", False, "install node")
else:
    h0 = SRC.index("// There is one look, Zerodha's, in three schemes: white (the default), dark, and terminal")
    h1 = SRC.index("</script></head><body>", h0)
    head_js = SRC[SRC.index("(function(){", h0):h1]
    s0 = SRC.index("const SCHEMES = {light:")
    s1 = SRC.index('[["kite", "sidekite"]]', s0)
    sw_js = SRC[s0:s1]
    import json
    prog = r"""
const assert = require("assert");
function head(store, throws){
  const meta = {content: "light", setAttribute(k, v){ this.content = v; }};
  const doc = {documentElement: {dataset: {}}, querySelector: sel => sel === 'meta[name="color-scheme"]' ? meta : null};
  const localStorage = {getItem(k){ if(throws) throw new Error("blocked"); return store[k] === undefined ? null : store[k]; }};
  new Function("document", "localStorage", %s)(doc, localStorage);
  const out = {look: doc.documentElement.dataset.look, scheme: doc.documentElement.dataset.scheme, theme: doc.documentElement.dataset.theme, meta: meta.content};
  if(doc.documentElement.dataset.skin !== undefined) out.skin = doc.documentElement.dataset.skin;
  return out;
}
let r = head({});
assert.deepStrictEqual(r, {look: "kite", scheme: "light", theme: "light", meta: "light"}, "nothing saved: white");
r = head({"nbs.scheme.v1": "dark"}); assert.deepStrictEqual(r, {look: "kite", scheme: "dark", theme: "dark", meta: "dark"}, "dark, and the browser's own widgets and the TradingView tab told");
assert.strictEqual(head({"nbs.scheme.v1": "light"}).scheme, "light");
r = head({"nbs.scheme.v1": "terminal"});
assert.deepStrictEqual(r, {look: "kite", scheme: "dark", theme: "dark", meta: "dark", skin: "terminal"}, "terminal: the dark scheme with its own skin, TradingView told dark");
assert.strictEqual(head({"nbs.scheme.v1": "dark"}).skin, undefined, "dark has no skin");
assert.strictEqual(head({"nbs.scheme.v1": "neon"}).scheme, "light", "an unknown value never reaches the page");
assert.strictEqual(head({"nbs.scheme.v1": "DARK"}).scheme, "light", "the value is exact");
assert.strictEqual(head({"nbs.look.v1": "terminal"}).scheme, "dark", "the old switch's dark screen carries over as the dark scheme");
assert.strictEqual(head({"nbs.look.v1": "kite"}).scheme, "light", "the old Zerodha choice is the white scheme");
assert.strictEqual(head({"nbs.look.v1": "glass"}).scheme, "light", "the glass look is gone: white");
assert.strictEqual(head({"nbs.look.v1": "terminal", "nbs.scheme.v1": "light"}).scheme, "light", "a choice made in the new switch wins over the old one");
r = head({}, true); assert.deepStrictEqual(r, {look: "kite", scheme: "light", theme: "light", meta: "light"}, "storage that throws (a private window): white");
console.log("ok:head");

function page(scheme){
  const saved = {}; let reloaded = 0; const clicks = {};
  const mk = (data) => ({dataset: data || {}, classList: {t: {}, toggle(c, on){ this.t[c] = on; }}, attrs: {}, setAttribute(k, v){ this.attrs[k] = v; },
                         addEventListener(ev, f){ clicks[(data && data.scheme) || "btn"] = f; }, textContent: ""});
  const lookbtn = mk(); const btns = ["light", "dark", "terminal"].map(k => mk({scheme: k}));
  const ds = scheme === "terminal" ? {scheme: "dark", skin: "terminal"} : {scheme};
  const document = {documentElement: {dataset: ds}, getElementById: id => id === "lookbtn" ? lookbtn : null,
                    querySelectorAll: sel => sel === "#looksw button[data-scheme]" ? btns : []};
  const localStorage = {setItem(k, v){ saved[k] = v; }};
  const location = {reload(){ reloaded++; }};
  const api = new Function("document", "localStorage", "location", %s + "; return {SCHEME, SCHEMES};")(document, localStorage, location);
  return {api, saved, get reloaded(){ return reloaded; }, clicks, lookbtn, btns};
}
let p = page("light");
assert.strictEqual(p.api.SCHEME, "light"); assert.strictEqual(p.lookbtn.textContent, "Theme: White");
assert.strictEqual(p.btns[0].attrs["aria-pressed"], "true"); assert.strictEqual(p.btns[1].attrs["aria-pressed"], "false");
p.clicks["btn"]();
assert.strictEqual(p.saved["nbs.scheme.v1"], "dark", "the Home button swaps to the other scheme"); assert.strictEqual(p.reloaded, 1);
p = page("dark"); assert.strictEqual(p.lookbtn.textContent, "Theme: Dark"); p.clicks["btn"]();
assert.strictEqual(p.saved["nbs.scheme.v1"], "terminal", "...then to Terminal");
p = page("terminal"); assert.strictEqual(p.api.SCHEME, "terminal"); assert.strictEqual(p.lookbtn.textContent, "Theme: Terminal");
assert.strictEqual(p.btns[2].attrs["aria-pressed"], "true", "the menu marks Terminal as the one in use"); p.clicks["btn"]();
assert.strictEqual(p.saved["nbs.scheme.v1"], "light", "...and round to White");
p = page("dark"); p.clicks["terminal"](); assert.strictEqual(p.saved["nbs.scheme.v1"], "terminal", "the menu chooses Terminal");
p = page("light"); p.clicks["dark"]();
assert.strictEqual(p.saved["nbs.scheme.v1"], "dark", "the switch in the menu chooses that scheme"); assert.strictEqual(p.reloaded, 1);
p = page("dark"); p.clicks["dark"]();
assert.strictEqual(p.reloaded, 0, "pressing the scheme you are in does not reload the page");
p = page("junk"); assert.strictEqual(p.api.SCHEME, "light", "an unknown scheme on the page reads as white");
console.log("ok:switch");
""" % (json.dumps(head_js), json.dumps(sw_js))
    r = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, timeout=60)
    out = (r.stdout or "") + (r.stderr or "")
    check("the head script, run for real: white unless dark is saved, the old switch's choices carried over, safe with storage blocked, "
          "and the page, the browser's widgets and the TradingView tab all told", "ok:head" in r.stdout, out[-600:])
    check("the switch code, run for real: swapping, choosing, staying put, no needless reload", "ok:switch" in r.stdout and r.returncode == 0, out[-600:])


print("6. SHARED WORKSPACE NAVIGATION")
sidebar = SRC[SRC.index('<aside class="side"'):SRC.index('</aside>', SRC.index('<aside class="side"'))]
check("fixed sidebar and matching desktop offset, hidden drawer until opened on mobile",
      ".side{position:fixed;left:0;top:0;bottom:0;width:236px" in CSS and ".main{margin-left:236px" in CSS
      and "transform:translateX(-104%);visibility:hidden" in CSS and "body.navopen .side{transform:none;visibility:visible" in CSS
      and ".main{margin-left:0;width:100%" in CSS and "KITE_NAV" not in SRC)
check("vertical tablist, visible focus, labelled close button and touch targets",
      'role="tablist" aria-orientation="vertical"' in sidebar and 'aria-label="Close menu"' in sidebar
      and ":focus-visible{outline:3px solid var(--accent)" in WORK and "#navclose{display:block" in mobile
      and "#side .tab,#side button{min-height:44px}" in mobile)
check("primary pages and collapsible groups in the shared menu",
      re.findall(r'data-tab="(\w+)" role="tab"', sidebar.split('data-grp=')[0]) ==
      ["home", "positions", "tradeset", "signal", "chart", "tradingview", "chain"]
      and re.findall(r'data-grp="(\w+)"', sidebar) == ["tools", "market", "analysis", "research"]
      and '.mgrp[data-open="false"] .mgrp-items{display:none}' in CSS)
check("account links, hidden Admin, theme and sign-out remain in the sidebar",
      all(x in sidebar for x in ('href="/connect"', 'href="/how-it-works"', 'data-tab="admin" role="tab" type="button" hidden',
                                 'id="looksw"', 'class="sidefoot"', 'href="/logout"', 'aria-label="Sign out"')))

if NODE:
    # Run the selection portion only, stopping before history and page loaders.
    nav = SRC[SRC.index("const drawerWidth ="):SRC.index('  if(push !== false && location.hash', SRC.index("const drawerWidth ="))] + "}\n"
    start = SRC.index('document.querySelectorAll(".tab[data-tab]").forEach(b =>', SRC.index("function showTab(name, push)"))
    nav += SRC[start:SRC.index('addEventListener("hashchange"', start)]
    prog = r"""
const assert = require("node:assert/strict");
class El {
  constructor(dataset={}){ this.dataset=dataset; this.events={}; this.attrs={}; this.classList={toggle:(k,v)=>this[k]=v}; }
  addEventListener(k,f){ this.events[k]=f; }
  fire(k,e={}){ this.events[k](e); }
  focus(){ document.activeElement=this; }
  closest(q){ return q==="#navbtn,#bnmore" ? this : null; }
  getClientRects(){ return this.hidden || this.group?.dataset.open === "false" ? [] : [1]; }
  setAttribute(k,v){ this.attrs[k]=v; }
  getAttribute(k){ return this.attrs[k]; }
  removeAttribute(k){ delete this.attrs[k]; }
}
const els={}, $=id=>els[id] ||= new El(), classes=new Set(), saved={};
const localStorage={getItem:k=>saved[k],setItem:(k,v)=>saved[k]=v};
const media=new El(), matchMedia=q=>{assert.equal(q,"(max-width:900px)");return media};
const addEventListener=(k,f)=>$("window").addEventListener(k,f);
const TABS=["home","vol"], TAB_LABEL={home:"Home",vol:"Volatility"};
let TAB="home";
const [home,vol]=TABS.map(tab=>new El({tab})), bottom=new El({tab:"home"});
home.childNodes=[{nodeType:3,textContent:"Home"}];
home.attrs.role=vol.attrs.role="tab";
const groups=["market","analysis"].map(grp=>new El({grp}));
const [market,analysis]=groups;
groups.forEach(g=>g.querySelector=()=>$(g.dataset.grp));
vol.group=analysis;
vol.closest=q=>q===".mgrp" ? vol.group : null;
bottom.closest=q=>q==="#botnav" ? $("botnav") : null;
const panes=TABS.map(pane=>new El({pane}));
const tabs=[home,vol,bottom];
const document={body:{classList:{contains:k=>classes.has(k),add:k=>classes.add(k),remove:k=>classes.delete(k)}},
  querySelectorAll:q=>({".mgrp":groups,".tab":tabs,".tab[data-tab]":tabs,".pane":panes})[q],
  querySelector:q=>q.includes('"vol"') ? vol : home};
$("tabs").querySelector=q=>q===".tab.on" ? tabs.find(t=>t.on) : home;
$("hidden").hidden=true;
const menu=[home,$("hidden"),$("market"),$("analysis"),vol];
$("tabs").querySelectorAll=q=>{ assert.equal(q,".tab,.mtoggle"); return menu; };
$("side").querySelectorAll=()=>[$("navclose"),...menu];
""" + nav + r"""
function group(g,open){
  assert.equal(g.dataset.open,String(open));
  assert.equal(g.querySelector().attrs["aria-expanded"],String(open));
}
function drawer(open,focus){
  assert.equal(classes.has("navopen"),open);
  for(const id of ["navbtn","bnmore"]) assert.equal($(id).attrs["aria-expanded"],String(open));
  for(const id of ["main","botnav"]) assert.equal($(id).inert,open);
  assert.equal(document.activeElement,focus);
}
function key(id,key,target,expected,shiftKey=false){
  assert(target.getClientRects().length);
  target.focus();
  let prevented=false;
  $(id).fire("keydown",{key,target,shiftKey,preventDefault(){prevented=true}});
  assert(prevented); assert.equal(document.activeElement,expected);
}
assert.equal(home.childNodes[0].textContent,"Dashboard");
assert.equal($("navtitle").textContent,"Dashboard");
$("navbtn").fire("click"); assert(!classes.has("navopen"));
group(market,true); group(analysis,false);
$("analysis").fire("click"); group(analysis,true); group(market,true);
$("analysis").fire("click"); group(analysis,false);
assert.equal(JSON.parse(saved["nbs.navgroups.v1"]).analysis,false);
home.fire("click"); assert.equal(bottom.attrs["aria-current"],"page");
media.matches=true; media.fire("change");
assert.equal(home.childNodes[0].textContent,"Home"); assert.equal($("navtitle").textContent,"Home");
for(const trigger of ["bnmore","navbtn"]){
  $(trigger).focus(); $(trigger).fire("click"); drawer(true,$("navclose"));
  group(analysis,false);
  key("side","Tab",$("analysis"),$("navclose")); key("side","Tab",$("navclose"),$("analysis"),true);
  key("tabs","ArrowDown",home,$("market")); key("tabs","ArrowUp",home,$("analysis"));
  key("tabs","ArrowDown",$("analysis"),home); key("tabs","End",home,$("analysis"));
  $("analysis").fire("click"); group(analysis,true);
  key("side","Tab",vol,$("navclose")); key("side","Tab",$("navclose"),vol,true);
  key("tabs","ArrowDown",$("analysis"),vol); key("tabs","ArrowUp",$("analysis"),$("market"));
  key("tabs","ArrowDown",vol,home); key("tabs","ArrowUp",home,vol);
  key("tabs","Home",vol,home); key("tabs","End",home,vol);
  $("analysis").fire("click"); group(analysis,false);
  assert.equal(TAB,"home");
  $("window").fire("keydown",{key:"Escape"}); drawer(false,$(trigger));
}
for(const close of ["navclose","navscrim"]){
  $("navbtn").fire("click"); $(close).fire("click"); drawer(false,$("navbtn"));
}
showTab("vol",false); group(analysis,true);
home.fire("click");
$("navbtn").fire("click"); vol.fire("click"); drawer(false,$("navbtn"));
group(analysis,true); assert.equal($("navtitle").textContent,"Volatility");
assert.deepEqual(panes.map(p=>p.on),[false,true]);
assert.deepEqual([home,vol].map(b=>b.attrs["aria-selected"]),["false","true"]);
assert.equal(bottom.attrs["aria-current"],undefined);
$("navbtn").fire("click"); media.matches=false; media.fire("change"); drawer(false,vol);
assert.equal($("navtitle").textContent,"Volatility");
"""
    r = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, timeout=60)
    check("group state, labels, keyboard focus, drawer dismissal, tab selection and resize", r.returncode == 0, r.stderr[-900:])

print("7. WORKSPACE PANELS AND STATUS")
check("one look and a single instrument tablist moved ahead of the panels",
      "LOOK_KITE" not in SRC and '<div class="kcol" id="kcol">\n  <div class="kstick">' in SRC
      and SRC.count('id="markets" role="tablist"') == 1 and '<div class="kside" id="kside"></div>' in SRC
      and 'rail.className = "mrail"' in SRC and 'kc.before(rail);\n    rail.appendChild(mk);' in SRC
      and ".kcol,.kstick{display:contents}" in CSS and ".kside,.kdash{display:none}" in CSS)
check("responsive instrument cards, visible selection and scrollable mobile prices",
      ".mrail > #markets{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr))" in KITE
      and 'grid-template-areas:"nm px" "ex st"' in KITE
      and ".mkt[aria-selected=true]{background:var(--tint);box-shadow:inset 0 -3px var(--accent)" in wide
      and ".mrail #markets{grid-auto-columns:minmax(148px,1fr);overflow-x:auto" in mobile)
check("rounded, bordered panels, tabular numbers and a highlighted ticket",
      ".pane > :is(.card,.top3 > .card" in KITE and "background:var(--surface);border:1px solid var(--bd);border-radius:var(--r-lg);box-shadow:var(--shadow)" in KITE
      and ".pane td{font-variant-numeric:tabular-nums}" in WORK and ".herocard#sigcard{margin-top:0!important" in WORK
      and "background:linear-gradient(var(--tint),transparent 160px),var(--surface)" in WORK)
header = SRC[SRC.index("<header><div class=\"hd\">"):].split("</header>")[0]
check("visible wrapping header owns accessible market, feed, clock and market switch",
      "header{display:block;top:0}" in WORK and ".hd .status{display:flex;flex-wrap:wrap" in WORK
      and ".status :is(.feedtag,.st-clock){display:inline-flex}" in WORK
      and all(x in header for x in ('id="beat"', 'id="mkt" role="status"', 'id="feed" role="status"', 'id="upd"', 'id="mktsw"', 'id="kite"'))
      and 'id="tlivestat" role="status"' in SRC and '#tlivestat.err{background:var(--warn-bg);color:var(--warn-strong)}' in WORK)
sig_order = ["> .thead", "> .hero", "#twhy", "#tstats", "#tiles", "#tcontract", "#tissued", "#tlivestat", "#lswitch", "#sigtrade",
             "#reason", "#tovernight", "#gauges", "#room", "#sigmovers", "#risk", "#gnote"]
orders = []
for sel in sig_order:
    m = re.search(r':root\[data-look="kite"\] ' + (r"#sigcard " if sel.startswith(">") else "") + re.escape(sel) + r"\{order:(\d+)", KITE)
    orders.append(int(m.group(1)) if m else None)
check("(2) the Signal card reads: the verdict, why it is held (with its clock), Index price and Reward : risk, then the trade, targets and stop, the "
      "risk and reward, the indicators, then the sizing note and the footnote last", None not in orders and orders == sorted(orders) and orders[0] == 1, orders)
check("(2) and the page: the signal first; the session block and its counts are gone (25 Sep 2026: the Today box in the side panel says it)",
      ":root[data-look=\"kite\"] #sigcard{order:1}" in KITE and "#session{" not in KITE and "#sfeed" not in KITE)
check("wide ticket puts indicators and room to run in separate columns",
      "#sigcard{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);" in KITE
      and "var(--surface);column-gap:20px}" in WORK
      and "#gauges{order:16;grid-column:1;grid-row:span 2}" in KITE and "#room{order:17;grid-column:2}" in KITE
      and "#sigmovers{order:18;grid-column:2}" in KITE)
check("(4) the live-orders control is a switch with its state in colour, on the card and in the side panel",
      "#tlive::before,:root[data-look=\"kite\"] #ailive::before" in KITE and ".klive.on{color:#fff;background:#c62828" in KITE
      and ":is(#tlive.on,#ailive.on,#dashlive.on){background:#c62828;border-color:#c62828;color:#fff}" in KITE)
check("(5) the day's move and the trend's strength are said once (context cards below the signal), the tile that repeated them is hidden",
      '.tile[data-k="day-move"],:root[data-look="kite"] #sigcard .tile[data-k="trend-strength"]{display:none}' in KITE
      and 'data-k="${esc(String(l).toLowerCase()' in SRC)
check("prominent figures use workspace fonts and tabular digits",
      base["f-ui"].startswith("system-ui") and base["f-mono"].startswith("ui-monospace")
      and ".tile .v{font-size:26px" in KITE and "#snet" not in KITE and ".kd-n{font-size:44px" in KITE
      and ".psum.kd-kpi b{font-size:22px;font-weight:650}" in WORK
      and ":is(td,.knum,.kr b,.tile .v,.mkt .px){font-variant-numeric:tabular-nums}" in KITE)
check("standing disclosure wraps and remains distinct from stale warnings",
      "#riskbox{background:var(--note-bg);color:var(--note-ink);border:1px solid var(--note-bd)" in WORK
      and "#riskbox > summary{white-space:normal;overflow:visible" in WORK
      and ".notice.stale{background:var(--warn-bg);" in KITE)
check("(9) the session block is gone: no strip, no per-index chips, no runs-all-session switch, no endpoint for it",
      "function sessionStrip" not in SRC and 'id="schips"' not in SRC and "aotog" not in SRC and "/api/alwayson" not in SRC
      and "_do_always_on" not in SRC)
check("(10) no data: one quiet line, the empty rows hidden - and the card says when it has none, and when it has some",
      '#sigcard[data-state="blank"] #bias{font-size:18px' in KITE and 'sc.dataset.state = "blank"' in SRC and 'sc.dataset.state = ""; }' in SRC)
check("(11) the Signal page keeps the whole width at every size - the chart no longer sits beside it (16 Oct 2026: \"remove "
      "the chart from the signal section so everything can have more room\"); the chart is drawn on its own tab only",
      "min-width:1500px" not in SRC and "KITE_SPLIT" not in SRC and '> .pane[data-pane="chart"]{display:block;position:sticky' not in KITE
      and 'if(name === "chart"){ try{ chartDraw(); sparkline(); }catch(e){} }' in SRC)
check("(12) the Dashboard leads with its two big figures and every index in a row; the Today recap and the side panels that repeat them step aside, "
      "and the wider markets come last",
      ".kdash{display:block;order:2;" in KITE and ".hsec:has(#htoday){display:none}" in KITE and ":has(.pane[data-pane=\"home\"].on) .kside :is(.kb-today,.kb-funds){display:none}" in KITE
      and ".hsec:has(#gmk){order:5}" in KITE and '<div class="kdash" id="kdash"></div>' in SRC)

if NODE:
    start = SRC.index('$("beat").className = "beat" +')
    status = SRC[start:SRC.index("\n", SRC.index('$("upd").textContent =', start))]
    feed = SRC[SRC.index("let FEEDSTATE ="):SRC.index('$("honest").innerHTML=')]
    state_decl = re.search(r"^\s*(?:let|var)\s+stateLost\s*=\s*false\b", SRC, re.M)
    check("connection loss flag starts clear", state_decl is not None)
    prog = """
"use strict";
const assert = require("node:assert/strict");
const els = {}, $ = id => els[id] ||= {};
const LAST = {market_open:true, updated:"23:28:13"};
""" + (state_decl.group() if state_decl else "") + """;
function update(s,cas=false){
""" + status + "}\n" + feed + """
update(LAST); feedTag(true,0);
assert.equal($("mkt").textContent,"Market open");
assert.equal($("beat").className,"beat live");
assert.equal($("upd").textContent,"23:28:13 IST");
assert.equal($("feed").textContent,"Live");
feedTag(false,45);
assert.equal($("feed").textContent,"Stalled");
assert.equal($("feed").className,"feedtag off");
update({...LAST,stale:true});
assert.equal($("mkt").textContent,"feed down");
assert.equal($("beat").className,"beat");
stateLost=true; update(LAST);
assert.equal($("mkt").textContent,"connection lost");
assert.equal($("beat").className,"beat");
stateLost=false; update(LAST);
assert.equal($("mkt").textContent,"Market open");
assert.equal($("beat").className,"beat live");
"""
    r = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, timeout=60)
    check("header updates market, clock, live and stale feed states, connection loss and recovery", r.returncode == 0, r.stderr[-800:])

    a0 = SRC.index("let KSIDE_HTML = \"\", KDASH_HTML = \"\";")
    a1 = SRC.index("function homeDraw(s){", a0)
    reset_start = SRC.index('const panel = $("kside");', SRC.index("if(!CUR || !(s.order||[]).includes(CUR))"))
    reset = SRC[reset_start:SRC.index("markets(s);", reset_start)]
    fn_src = SRC[a0:a1] + "\nfunction resetPanel(s){\n" + reset + "}\n"
    prog = r"""
const assert = require("assert");
class Fake { constructor(){ this.style = {}; this.dataset = {}; this.attrs = {}; this.textContent = ""; this.className = ""; this.L = {}; this.clicks = 0; this.writes = 0; this._html = ""; }
  contains(b){ return b.parent === this; }
  set innerHTML(v){ this._html = v; this.writes++; } get innerHTML(){ return this._html; }
  getAttribute(k){ return this.attrs[k] === undefined ? null : this.attrs[k]; } addEventListener(ev, f){ this.L[ev] = f; } click(){ this.clicks++; } }
function world(look){
  const els = {kside: new Fake(), kdash: new Fake(), beat: new Fake(), mkt: new Fake(), feed: new Fake(), upd: new Fake(), tlive: new Fake(), tclear: new Fake(), bias: new Fake()};
  els.beat.className = "beat live"; els.mkt.textContent = "Market open"; els.feed.textContent = "Live"; els.upd.textContent = "23:28:13 IST";
  els.tlive.style.display = ""; els.tlive.attrs["aria-pressed"] = "false"; els.tclear.style.display = "none"; els.bias.textContent = "No trade";
  const calls = {selected: [], tabs: []};
  const LAST = {indices:{BTC:{}}};
  const env = {CUR: "BTC", LAST, $: id => els[id] || null,
    esc: t => String(t).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c])),
    money: v => (v >= 0 ? "+" : "−") + "$" + Math.abs(Math.round(v)).toLocaleString("en-US"),
    num: (v, d = 2) => v === null || v === undefined || isNaN(v) ? "—" : Number(v).toFixed(d),
    fundsLabel: f => f.asset + " " + f.available.toFixed(2),
    selectIndex: k => calls.selected.push(k), showTab: t => calls.tabs.push(t),
    switchMarketShortcut: () => { calls.switched = (calls.switched || 0) + 1; }};
  const f = new Function(...Object.keys(env), """ + __import__("json").dumps(fn_src) + r""" + "; return {kiteSide, kiteDash, resetPanel};")(...Object.values(env));
  return {els, calls, LAST, ...f};
}
const S = (over) => Object.assign({
  indices: {BTC: {bias: "NEUTRAL", spot: 84090.9, confidence: "N/A"}}, order: ["BTC"], tickets: {BTC: {ticket: null}},
  session: {net: 98, booked: 98, open: 0, issued: 10, wins: 0, stops: 2}, broker: {name: "Delta Exchange", connected: true, funds: {asset: "USD", available: 0.56}},
  paper_pnl: {booked: 98, closed: 10, open: 0, open_n: 0, ai_open: 0, ai_open_n: 0, net: 98},
  market_label: "Bitcoin"}, over || {});
const TK = {status: "OPEN", strike: 84000, option_type: "CE", entry: 730, now: 786.5, pnl: 1412.5, stop: 610, targets: [860, 940, 1020], hit: {T1: true, T2: false, T3: false}};

// a page that lacks the panels' elements (another market's, a page in the middle of loading) is not an error
let w = world("kite"); delete w.els.kside; delete w.els.kdash; w.kiteSide(S()); w.kiteDash(S());
w = world("kite"); w.kiteSide(null); w.kiteDash(null);
assert.strictEqual(w.els.kside.writes, 0, "no state, nothing drawn");

// a quiet day
w = world("kite"); w.kiteSide(S());
let h = w.els.kside.innerHTML;
assert.ok(!/kstat|Market open|beat live|23:28:13 IST/.test(h), "no stale status copy in the panel");
assert.equal(w.els.kside.dataset.instrument,"BTC");
assert.ok(h.includes('data-kact="live" role="switch"'), "accessible live switch");
assert.ok(h.includes("Live orders") && h.includes('aria-checked="false"') && h.includes(">OFF<") && !h.includes("klive on"), "the switch reads OFF");
assert.ok(h.includes("No open trade on BTC. No trade."), "no trade open");
assert.ok(h.includes("Today") && h.includes("+$98") && h.includes("<span>Tickets</span><b>10</b>")
          && h.includes("<span>Stopped out</span><b>2</b>"), "today - a table and three counters (7 Oct 2026)");
assert.ok(h.includes("<td>Live</td>") && h.includes("<td>Paper</td>") && h.includes("no live order today"),
          "today: the real money and the paper trades as two figures (7 Oct 2026), never one");
assert.ok(h.includes("Funds") && h.includes("USD 0.56") && h.includes("available on Delta Exchange") && h.includes('data-kact="switchmarket"'), "funds and the way to the other market - now a button that opens the header's own dropdown, not a link to a separate page");
assert.ok(h.includes("kb-today") && h.includes("kb-funds"), "the panels the Dashboard hides are marked");

// an open trade, live orders on
w = world("kite"); w.els.tlive.attrs["aria-pressed"] = "true"; w.els.tclear.style.display = "";
w.kiteSide(S({tickets: {BTC: {ticket: TK}}}));
h = w.els.kside.innerHTML;
assert.ok(h.includes("Open trade &middot; BTC 84000 CE") && h.includes("+$1,413"), "the trade and its live result");
assert.ok(h.includes("730.00") && h.includes("786.50") && h.includes("610.00"), "entry, now and stop");
assert.ok(h.includes("T1 860.00 ✓") && h.includes("T2 940.00") && !h.includes("T2 940.00 ✓"), "targets, the one that has been hit ticked");
assert.ok(h.includes("Clear ticket"), "an exit when there is one to make");
assert.ok(h.includes('aria-checked="true"') && h.includes("klive on") && h.includes(">ON<"), "the switch reads ON");
assert.ok(!h.includes("No open trade"));
w.els.tclear.style.display = "none";
w.kiteSide(S({tickets: {BTC: {ticket: TK}}}));
assert.ok(!w.els.kside.innerHTML.includes("Clear ticket"), "no exit button when the page has none to press");

// a hidden live switch (the market cannot place real orders) leaves no switch
w = world("kite"); w.els.tlive.style.display = "none"; w.kiteSide(S());
assert.ok(!w.els.kside.innerHTML.includes("Live orders"));

// rewritten only when it changes
w = world("kite"); w.kiteSide(S()); w.kiteSide(S()); w.kiteSide(S());
assert.strictEqual(w.els.kside.writes, 1, "the same picture is not written again");
w.kiteSide(S({session: {net: 120, booked: 120, open: 0, issued: 11}}));
assert.strictEqual(w.els.kside.writes, 2, "a change is");

// A missing instrument clears the controls and invalidates cached markup.
const original = w.els.kside.innerHTML;
w.resetPanel({indices:{}});
assert.equal(w.els.kside.innerHTML,"");
assert.equal(w.els.kside.dataset.instrument,undefined);
w.kiteSide(S({session: {net: 120, booked: 120, open: 0, issued: 11}}));
assert.equal(w.els.kside.innerHTML,original);
w.els.kside.dataset.instrument="ETH";
w.resetPanel(S());
assert.equal(w.els.kside.innerHTML,"");

// the buttons delegate only to the fake card controls
w = world("kite"); w.kiteSide(S({tickets: {BTC: {ticket: TK}}}));
const panel = w.els.kside;
const press = (k,parent=panel) => panel.L.click({target: {closest: () => ({parent,dataset: {kact: k}})}});
press("live",null);
panel.dataset.instrument="ETH";
press("live"); press("clear");
panel.dataset.instrument="BTC";
delete w.LAST.indices.BTC;
press("clear"); press("live");
assert.deepStrictEqual([w.els.tlive.clicks,w.els.tclear.clicks],[0,0],"detached, mismatched and missing instruments cannot act");
w.LAST.indices.BTC={};
press("live"); press("clear"); press("clear");
assert.strictEqual(w.els.tlive.clicks, 1, "the switch presses the card's own switch (which asks you to confirm)");
assert.strictEqual(w.els.tclear.clicks, 2);
panel.L.click({target: {closest: () => null}});
assert.strictEqual(w.els.tlive.clicks, 1, "a click elsewhere in the column does nothing");

// nothing from outside is trusted as markup
w = world("kite"); w.els.bias.textContent = "<img src=x onerror=alert(1)>"; w.kiteSide(S());
assert.ok(!w.els.kside.innerHTML.includes("<img") && w.els.kside.innerHTML.includes("&lt;img"), "escaped");
w = world("kite"); w.kiteSide(S({broker: {name: "Zerodha", connected: false, connect_url: "/connect"}}));
assert.ok(w.els.kside.innerHTML.includes("Zerodha is not connected") && w.els.kside.innerHTML.includes('href="/connect"'), "a broker that is not connected says so and links to it");

// the Dashboard
w = world("kite");
const D = S({indices: {NIFTY: {bias: "BULLISH", spot: 24000, confidence: "High"}, BANKNIFTY: {bias: "BEARISH", spot: 55000, confidence: "N/A"}, SENSEX: {bias: "NEUTRAL", spot: 78000}},
             order: ["NIFTY", "BANKNIFTY", "SENSEX"],
             tickets: {NIFTY: {ticket: {status: "OPEN", strike: 24000, option_type: "CE", pnl: -450}}, BANKNIFTY: {ticket: null}, SENSEX: {}}});
w.kiteDash(D);
h = w.els.kdash.innerHTML;
assert.ok(h.includes("Live trades &middot; real money") && h.includes("No live order today") && h.includes("Paper trades")
          && h.includes("−$352") && h.includes("booked +$98") && !h.includes("Today's result")
          && h.includes("Funds available") && h.includes("USD 0.56"),
          "the big figures: the real money and the paper trades apart (7 Oct 2026) - paper = booked +98 and the open paper ticket's -450 - and the funds");
assert.ok(h.includes('>Paper</span>'), "the open trade (no real order) is tagged Paper");
assert.strictEqual((h.match(/<tr data-k=/g) || []).length, 3, "a row per index");
const rowOf = k => (h.split('<tr data-k="' + k + '"')[1] || "").split("</tr>")[0];
assert.ok(rowOf("NIFTY").includes("Buy CE") && rowOf("NIFTY").includes("var(--up)"), "a bullish index reads Buy CE, in green");
assert.ok(rowOf("BANKNIFTY").includes("Buy PE") && rowOf("BANKNIFTY").includes("var(--down)"), "a bearish one reads Buy PE, in red");
assert.ok(rowOf("SENSEX").includes("No trade"), "a neutral one reads No trade");
assert.ok(h.includes("24000 CE") && h.includes("−$450"), "the open trade and its result");
assert.ok(h.includes(">High<") || h.includes("High"), "confidence, where there is one");
assert.strictEqual((h.match(/—<\/td>/g) || []).length >= 4, true, "an index with no trade shows dashes, not zeros");
w.els.kdash.L.click({target: {closest: () => ({dataset: {k: "BANKNIFTY"}})}});
assert.deepStrictEqual(w.calls.selected, ["BANKNIFTY"]); assert.deepStrictEqual(w.calls.tabs, ["signal"], "a row opens that index's Signal page");
w.kiteDash(D); assert.strictEqual(w.els.kdash.writes, 1, "not rewritten when nothing changed");
w = world("kite"); w.kiteDash(S({broker: {name: "Zerodha", connected: false}}));
assert.ok(w.els.kdash.innerHTML.includes("Zerodha is not connected"));
// the market, and the way to the other one (the user, 4 Oct 2026: "add switch market on dasboard as well")
assert.ok(w.els.kdash.innerHTML.includes(">Market<") && w.els.kdash.innerHTML.includes("Bitcoin")
          && w.els.kdash.innerHTML.includes("This server runs one market") && !w.els.kdash.innerHTML.includes('data-kact="switchmarket"'),
          "one market: named, no switch");
const X = S({market: "crypto", market_label: "Crypto (BTC · Gold)", markets: ["nse_index", "crypto"],
             market_options: {nse_index: "Indian indices", crypto: "Crypto (BTC · Gold)"},
             indices: {BTC: {bias: "NEUTRAL", spot: 84775.21, cfd: true}}, order: ["BTC"],
             broker: {name: "Exness", accounts: [{ok: true, kind: "demo", balance: 5006.36, equity: 5006.36, freeMargin: 5006.36, leverage: 200}]}});
w = world("kite"); w.kiteDash(X);
h = w.els.kdash.innerHTML;
assert.ok(h.includes("Crypto (BTC · Gold)") && h.includes('data-kact="switchmarket"') && h.includes("Switch to Indian indices"),
          "two markets: this one named, a button straight to the other");
w.els.kdash.L.click({target: {closest: q => q === "[data-kact]" ? {dataset: {kact: "switchmarket"}} : null}});
assert.strictEqual(w.calls.switched, 1, "the button switches (the same shortcut as the Funds box's)");
assert.deepStrictEqual(w.calls.tabs, [], "...and opens no Signal page");
assert.ok(h.includes("$5006.36") && h.includes("DEMO Exness account") && !h.includes("is not connected"),
          "a connected Exness account's free margin, not 'not connected'");
assert.ok(h.includes("<th>Market</th>") && h.includes(">Price</th>") && !h.includes("Index price"), "crypto: Market / Price, not Index");
w.els.kdash.L.click({target: {closest: q => q === "tr[data-k]" ? {dataset: {k: "BTC"}} : (q === "[data-kact]" ? null : null)}});
assert.deepStrictEqual(w.calls.selected, ["BTC"], "a row still opens its Signal page");
console.log("ok:panels");
"""
    import json as _json, subprocess as _sp
    r = _sp.run([NODE, "-e", prog], capture_output=True, text=True, timeout=60)
    check("the side panel's and the Dashboard's own code, run for real: what they say, what they press, what they escape, and that they cope with what is missing",
          "ok:panels" in r.stdout and r.returncode == 0, ((r.stdout or "") + (r.stderr or ""))[-800:])


print("8. SIGNAL FIRST, RESPONSIVE CONTEXT CARDS BELOW")
check("the responsive trend, move and confidence grid follows the ticket",
      "#sigcard{order:1}" in KITE and ".pane[data-pane=signal] .top3{order:3;gap:12px;grid-template-columns:repeat(auto-fit,minmax(min(225px,100%),1fr))}" in WORK
      and ".top3 .card{background:var(--surface);border:1px solid var(--bd)" in KITE)
check("narrow ticket stacks indicators and keeps ladder details visible",
      "@media(max-width:1100px){" in WORK and "#sigcard > :is(#gauges,#room,#sigcpr,#sigmovers){grid-column:1/-1;grid-row:auto}" in WORK
      and "@media(max-width:560px){" in WORK and 'grid-template-areas:"d k n" ". od rs" ". bar bar"' in WORK
      and "#ladder > .rung > .od{display:block" in WORK)
check("the confidence ring sits beside its words in the band, so the band is no taller than its other two cards",
      ".top3 .ring{display:grid;grid-template-columns:auto 1fr;grid-template-rows:auto auto;" in KITE and ".top3 .ring svg{grid-row:1 / span 2}" in KITE)
print("9. RESPONSIVE SIDE PANELS")
check("wide layout keeps the scrolling right column in the work row above disclosures",
      ".wrap{grid-template-columns:minmax(0,1fr) clamp(260px,20vw,344px)" in wide
      and ".wrap > .sections{grid-column:1;grid-row:work" in wide
      and ".wrap > #kcol{grid-column:2;grid-row:work" in wide
      and "[work] auto [disclosures] auto" in wide and ".wrap > footer{grid-row:disclosures}" in wide
      and re.search(r"\.kcol > \.kstick\{[^}]*position:sticky;[^}]*overflow-y:auto", KITE)
      and "#kcol .kstick{top:70px;max-height:calc(100dvh - 88px)}" in wide)
check("intermediate widths release sticky positioning and fit panels into rows",
      ".wrap{display:block}" in medium and "#kcol .kstick{position:static;max-height:none}" in medium
      and "#kside{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr))" in medium)

print("10. WHY A TICKET IS HELD, WITH ITS CLOCK, AND SPOT / REWARD : RISK, RIGHT UNDER THE VERDICT (25 Sep 2026)")
i_hero = SRC.index('<div class="hero">\n  <div class="v" id="bias">')
pos = [SRC.index(f'id="{k}"', i_hero) for k in ("twhy", "tstats", "tiles", "tcontract", "tissued", "tlivestat", "tovernight", "reason", "lswitch")]
check("in the markup (so on a phone too) the hold text and the tiles come straight after the verdict, before the contract and the ticket lines",
      pos == sorted(pos), pos)
check("the underlying's level is called 'Index price' on the Signal page (tile and ticket row), the Dashboard's table, and the Gann and option-clock panels - never 'Spot' (the user, 25 Sep 2026)",
      'tile("Index price", num(r.spot), CUR)' in SRC and '["Index price", num(r.spot, 0)]' in SRC and '<th class="r">Index price</th>' in SRC
      and '[t.cfd ? "Price" : "Index price", num(idx.spot, t.cfd ? 2 : 0)]' in SRC and '["Index price", num(d.spot, dp)]' in SRC
      and "<span>Index price</span>" in SRC and not re.search(r'>Spot<|"Spot"', SRC))
check("an open ticket's own row of figures (which already holds Index price and Reward : risk) replaces the two signal tiles, not repeats them",
      '$("tiles").style.display = open ? "none" : "";' in SRC)
check("a hold that is a clock is drawn with its reason and a clock beside it, re-synced by each poll",
      "HOLD_UNTIL = Date.now() + Math.round(wait.left_s * 1000);" in SRC and 'class="holdclock" id="holdclock"' in SRC
      and "wait.base || wait.why" in SRC and "setInterval(holdTick, 1000);" in SRC)
if NODE:
    a = SRC.index("// The clock beside a hold.")
    b = SRC.index("setInterval(holdTick, 1000);", a)
    prog = """
const assert = require("assert");
const EL = {};
function $(id){ return EL[id] || (EL[id] = {id, innerHTML: ""}); }
""" + SRC[a:b] + r"""
assert.strictEqual(holdFmt(47000), "0:47"); assert.strictEqual(holdFmt(763000), "12:43");
assert.strictEqual(holdFmt(3725000), "1:02:05"); assert.strictEqual(holdFmt(0), "0:00"); assert.strictEqual(holdFmt(-5000), "0:00");
assert.strictEqual(holdFmt(46100), "0:47", "a part-second counts up: never shows 0:00 while time is left");
const real = Date.now; let now = 1000000; Date.now = () => now;
holdTick();                                   // no clock element: nothing happens, nothing throws
$("holdclock"); HOLD_UNTIL = now + 47000; holdTick();
assert.ok(EL.holdclock.innerHTML.startsWith("0:47") && EL.holdclock.innerHTML.includes("to go"), EL.holdclock.innerHTML);
now += 1000; holdTick(); assert.ok(EL.holdclock.innerHTML.startsWith("0:46"), "it counts down: " + EL.holdclock.innerHTML);
now += 60000; holdTick(); assert.ok(EL.holdclock.innerHTML.startsWith("now"), "and ends on 'now': " + EL.holdclock.innerHTML);
HOLD_UNTIL = null; EL.holdclock.innerHTML = "keep"; holdTick(); assert.strictEqual(EL.holdclock.innerHTML, "keep", "no hold, no writing");
Date.now = real;
console.log("ok:holdclock");
"""
    r = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, timeout=60)
    print(r.stdout.strip()[-200:], r.stderr.strip()[-500:])
    check("the clock formats, counts down, ends on 'now' and stays quiet with no hold - run in node", r.returncode == 0 and "ok:holdclock" in r.stdout)

print("KITE LOOK TEST PASSED" if not fails else f"KITE LOOK TEST FAILED: {fails}")
sys.exit(1 if fails else 0)
