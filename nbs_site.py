"""
nbs_site.py — the public website for TradePicker
================================================================================
Every page a visitor can reach without an account, plus the login and Zerodha
connect screens that sit between them and the app:

    /              what it is, and the short version of everything below
    /how-it-works  the rule set, step by step, including what blocks a signal
    /screen        every screen in the app, with what each part is for
    /results       what it measured when it was tested, and what it has done here
    /security      what is stored, how, and what never leaves this server
    /access        how accounts and the Zerodha connection actually work
    /faq           the questions worth asking
    /disclaimer    the SEBI position and the risk statement, in full
    /login         the way in
    /connect       each user's own Zerodha session

WHY THE SITE IS LIGHT AND THE APP IS DARK
    They are doing different jobs. The app is stared at for hours next to a
    broker terminal, where a dark screen is easier on the eyes and lets green
    and red carry meaning. These pages are read once, in daylight, probably on
    a phone — so they are white, and the screenshots sit on them as objects
    with a border rather than bleeding into the background.

WHY THE MEASURED RESULT IS NOT BURIED
    A marketing site for a signal tool writes itself, and it writes itself
    dishonestly: the winning days, a confidence dial, a running P&L in green.
    This site has all three, because they are what the app actually renders —
    so the measurement gets its own page in the main navigation, is linked from
    the home page above the fold, and says plainly what it found - including
    how thin the result is, what it rests on, and what the test cannot show.

    India regulates investment advice. Publishing buy/sell calls can fall under
    SEBI's Research Analyst and Investment Adviser rules, and a disclaimer is
    not a licence. See /disclaimer, and the SEBI section of the README before
    money enters this picture in any form.

ABOUT THE SCREENSHOTS
    They are the real thing — the browser tool itself, captured at 2x from a
    live session against a real Zerodha feed. Nothing here is a mockup of a
    screen that does not exist, and nothing has been retouched. They were taken
    after the close, so the header says the market is shut and the session
    total is zero; the signal, the levels and the indicator readings are the
    genuine ones from that day. The account name is replaced with "trader" —
    the only edit made to any of them.
"""

import hashlib
import os
import struct

import accounts
import config

BRAND = "TradePicker"
TAGLINE = "Nifty · Bank Nifty · Sensex · Bitcoin"

NAV = [
    ("/how-it-works", "How it works"),
    ("/screen",       "The screen"),
    ("/results",      "Results"),
    ("/security",     "Security"),
    ("/access",       "Access"),
    ("/kite",         "Connect Zerodha"),
    ("/faq",          "FAQ"),
]

# The only files this server will serve as images. A whitelist rather than a
# directory, because "serve any png from the app folder" and "serve any file
# from the app folder" are one path-traversal bug apart, and the app folder is
# where .env used to live.
SHOTS = {
    "board":   ("web_board.png", "The signal board",
                "Nifty after the close, with no trade and the reason in words: trend strength (ADX 19.4) is under the gate of 20, so the indicators agreeing is treated as noise. The nearest expiry is flagged as expiring today, the ladder is empty because there is no signal to price, the risk box shows the daily loss limit for a sample \u20b92,00,000 account, and the bars below show how each input voted and how far the index has room to run each way."),
    "chart":   ("web_chart.png", "The chart",
                "Fifteen-minute candles with the 20 and 50 EMAs and a VWAP weighted by the index future\u2019s real volume. Switch to five-minute or daily, zoom, and drag back through earlier sessions. When a signal is live, its T1, T2, T3 and stop are drawn as lines where they sit."),
    "trend":   ("web_trend.png", "Trend, day move and confidence",
                "Three readings side by side: the trend label with its ADX and how far price has actually travelled in ATR terms; the day\u2019s move, here the last session\u2019s because the market is shut; and the confidence dial, which reads N/A when there is no signal rather than showing a number it cannot stand behind."),
    "map":     ("web_map.png",    "The market map",
                "Every index constituent sized by its weight and coloured by its move today, so you can see whether an index is being carried by two heavyweights or genuinely moving as a whole. Breadth is counted underneath \u2014 how many up, how many down, and how many are actually streaming right now."),
    "why":     ("web_why.png", "Why \u2014 every input, in full",
                "The reasoning in sentences for every input, including the ones that abstained: the averages not stacked, MACD, RSI and VWAP voting up, the put/call ratio neutral \u2014 and the ADX gate overruling all of them, which is why the verdict is no trade."),
    "connect": ("web_connect.png", "The connection page",
                "What you land on after connecting, and what you check when something looks stale. It names the Zerodha user the token belongs to and when it was issued, and it says in as many words that no order is ever placed and that the token is cleared every morning."),
    "login":   ("web_login.png",  "Signing in",
                "The door. Accounts are made by the owner rather than by signing up, so there is no registration form here and no email reset - a forgotten password is reset by hand."),
    "phone":   ("web_phone.png",  "On a phone",
                "The same tool on a phone. The menu sits behind the button at the top, which names the section you are on; Home, Signal, Chart and the option chain are in a bar along the bottom, and the three indices share one row."),
    "full":    ("web_full.png", "The whole screen",
                "The desktop layout: every section in a rail down the left, the three indices and the session total across the top, and the signal below them. Nothing is more than one click away."),
    "journal": ("web_journal.png", "The journal's day view",
                "One day, with the tool's own tickets and what you typed in yourself side by side. Entered and Closed are two separate columns — an entry time is read from the OPEN record, not just the close — and Strike range is that contract's own high and low for the day, read from the real per-minute option candles the tool records, not the index's. Captured on a sanitised demo account with invented round-number trades, not a real session — every other image on this site is real, and this is the one exception, said plainly.",),
    "aidesk":  ("web_aidesk.png", "The AI desk's own record",
                "Its own tab, its own switch per index, and its own closed trades — paper unless real orders are switched on. Today's count, the all-time record, and today's entries and decisions against the daily caps sit above a table of what it has closed and why, in the same words it used to decide. Captured on a sanitised demo account with an invented round-number trade, not a real session."),
}


def shot_path(name):
    """Absolute path of a whitelisted screenshot, or None.

    Accepts a bare slug or the hashed form the pages actually link to
    ("board.4f2a91c8"), so the router does not need to know about the hash.
    """
    slug = SHOTS.get(name) and name or name.split(".")[0]
    entry = SHOTS.get(slug)
    if not entry:
        return None
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), entry[0])
    return path if os.path.isfile(path) else None


_SHOT_META = {}


def _shot_meta(slug):
    """(hash8, width, height) for a screenshot, remembered per file version."""
    path = shot_path(slug)
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime_ns, st.st_size)
    hit = _SHOT_META.get(slug)
    if hit and hit[0] == key:
        return hit[1]
    try:
        with open(path, "rb") as f:
            blob = f.read()
    except OSError:
        return None
    h = hashlib.sha256(blob).hexdigest()[:8]
    # PNG: 8-byte signature, then the IHDR chunk, whose width and height are
    # the two big-endian uint32s at offset 16. Read rather than hard-coded, so
    # a re-shot image at a different size cannot leave the page reserving the
    # wrong box and shifting everything under it as it loads.
    w = ht = None
    if blob[:8] == b"\x89PNG\r\n\x1a\n" and len(blob) >= 24:
        w, ht = struct.unpack(">II", blob[16:24])
    meta = (h, w, ht)
    _SHOT_META[slug] = (key, meta)
    return meta


def shot_url(slug):
    """The URL a page should link a screenshot at.

    The filename carries a hash of the bytes. Screenshots are served
    `immutable` for a day, which is only true if a URL's content never
    changes - and replacing board.png in place broke exactly that promise:
    the file on the server was the new one while every browser that had
    already seen the old one went on showing it, with nothing to revalidate
    against. A new image is now simply a new URL.
    """
    meta = _shot_meta(slug)
    if not meta:
        return f"/shot/{slug}.png"
    return f"/shot/{slug}.{meta[0]}.png"


def _esc(s):
    return (str(s if s is not None else "").replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


# ===========================================================================
# LOOK
# ===========================================================================
CSS = """
/* The tool's own Kite look, not a separate site theme - asked for by the user, 28 Sep 2026:
   "i want all the images to be updated and the every data should be updated every text should be
   updated and change the theme as well ... the same tool theme like zerodha theme white and dark."
   These are web_server.py's own :root[data-look="kite"] variables, copied exactly rather than
   re-derived, so a visitor who logs in after reading this site sees the identical white page, not
   a close cousin of it - and the dark variant, activated by the same data-scheme="dark" attribute
   and the same nbs.scheme.v1 localStorage key the app itself reads (same origin, so a choice made
   on either carries to the other). White by default: this is a document read once, not a screen
   watched for hours, so the lamp-in-your-face argument the app's own dark default rests on does not
   apply here the same way. */
:root{
  --bg:#ffffff; --surface:#ffffff; --raised:#f9f9f9; --sunken:#f4f4f4;
  --bd:#e0e0e0; --bd-soft:#eeeeee;
  --ink:#444444; --ink-2:#666666; --ink-3:#6e6e6e;
  --up:#388e3c; --down:#df514c; --warn:#b26a00; --accent:#387ed1;
  --brand:#ff5722; --accent-strong:#2f6fc0;
  /* the app's own pale amber "stale notice" tint (--note-*), reused here for .warm - the same
     colours, not a close cousin of them */
  --warm-bg:#fff8e1; --warm-bd:#f1dca0; --warm-ink:#5f4b00; --warm-strong:#8a5a00;
  --ok-bg:#eaf5ea; --ok-bd:#b7dcb9; --ok-strong:#2e7d32;
  --bad-bg:#fff4ef; --bad-bd:#ffd0bd; --bad-strong:#c2410c;
  --r:3px; --r-sm:3px;
}
:root[data-scheme="dark"]{
  --bg:#1a1a1a; --surface:#1a1a1a; --raised:#232323; --sunken:#141414;
  --bd:#363636; --bd-soft:#2a2a2a;
  --ink:#e0e0e0; --ink-2:#b5b5b5; --ink-3:#9a9a9a;
  --up:#4caf50; --down:#e8615c; --warn:#e8a33d; --accent:#4184f3;
  --brand:#ff5722; --accent-strong:#2f6fc0;
  --warm-bg:#2a2410; --warm-bd:#4d4318; --warm-ink:#e8dca8; --warm-strong:#f0c65a;
  --ok-bg:#1c2e1f; --ok-bd:#2f5233; --ok-strong:#7ed492;
  --bad-bg:#2f1d17; --bad-bd:#5a3324; --bad-strong:#ff8a65;
}
/* Kite's own rule, copied exactly: nothing moves, blurs, glows or casts a shadow. The hero's line
   graph, the pipeline diagram and the reveal-on-scroll fade-ins all lose their motion here, not
   because they were removed, but because this is what "no animation effects, pure kind of Zerodha"
   (the app's own look, asked for 24 Sep 2026) means applied to a page that scrolls rather than one
   that sits still - see kite_look_test.py for the app's version of this same rule. */
*,*::before,*::after{animation:none !important;transition:none !important;text-shadow:none !important;
  box-shadow:none !important;backdrop-filter:none !important;-webkit-backdrop-filter:none !important;
  scroll-behavior:auto !important}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);
  font:16px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",sans-serif;
  -webkit-font-smoothing:antialiased}
/* height:auto matters because the figures now carry real width and height
   attributes, which reserve the right box while the image loads. Without it
   the attribute height is taken literally and a 2000x1000 shot scaled to
   1016px wide is still drawn 1000px tall. */
img{max-width:100%;height:auto;display:block}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1060px;margin:0 auto;padding:0 22px}
/* Left-aligned, not centred: the page heading above it sits at the
   wrapper's left edge, and a centred column under a left-aligned title
   reads as an accidental indent rather than as a measure. */
.narrow{max-width:760px;margin:0}

/* ---------- background ----------
   Kite's own rule: a flat surface, nothing behind the words. The three glows
   and the chart-grid mask this page used to carry under its old dark-hero
   look are gone with the theme itself - see the "nothing moves, blurs, glows"
   rule above; a gradient can technically stand still, but it is the same
   spirit that dropped it. */
body{background-color:var(--bg)}

/* ---------- header ---------- */
header{position:sticky;top:0;z-index:30;background:var(--surface);border-bottom:1px solid var(--bd)}
.hd{max-width:1060px;margin:0 auto;padding:11px 22px;display:flex;
  align-items:center;gap:18px;justify-content:space-between}
.brand{display:flex;align-items:center;gap:11px;font-weight:700;letter-spacing:-.2px;
  color:var(--ink);font-size:15.5px;flex:none}
.brand:hover{text-decoration:none}
.brand small{display:block;font-weight:500;font-size:10.5px;color:var(--ink-3);
  letter-spacing:.4px;text-transform:uppercase}
nav{display:flex;gap:20px;align-items:center;font-size:14px}
nav a{color:var(--ink-2);font-weight:500;white-space:nowrap}
nav a:hover{color:var(--ink);text-decoration:none}
nav a.on{color:var(--ink);font-weight:650}
.btn{display:inline-block;background:var(--accent-strong);color:#fff;font-weight:700;
  padding:9px 17px;border-radius:var(--r);font-size:14.5px;border:0;cursor:pointer;
  font-family:inherit}
.btn:hover{text-decoration:none}
.btn.ghost{background:transparent;color:var(--ink);border:1px solid var(--bd)}
.lbtn{background:var(--surface);border:1px solid var(--bd);border-radius:var(--r);
  color:var(--ink-2);font-size:13px;font-weight:500;padding:7px 12px;cursor:pointer;font-family:inherit}
.lbtn:hover{background:var(--raised);color:var(--ink)}
@media(max-width:1000px){nav .hide{display:none}}

/* Below 1000px the header links are hidden to keep the bar from wrapping, so
   they reappear here as a strip that scrolls sideways. A hamburger would need
   state and JavaScript to hide six links that fit perfectly well in a row you
   can push with your thumb. */
.subnav{display:none}
@media(max-width:1000px){
  .subnav{display:block;position:sticky;top:56px;z-index:29;background:var(--bg);
    border-bottom:1px solid var(--bd-soft);overflow-x:auto;
    -webkit-overflow-scrolling:touch;scrollbar-width:none}
  .subnav::-webkit-scrollbar{display:none}
  .subnav ul{display:flex;gap:20px;list-style:none;margin:0;
    padding:11px 22px;white-space:nowrap;font-size:14px}
  .subnav a{color:var(--ink-2);font-weight:500}
  .subnav a.on{color:var(--accent);font-weight:700}
}

/* ---------- page head ---------- */
.phead{padding:60px 0 34px;border-bottom:1px solid var(--bd-soft);margin-bottom:52px}
.phead h1{font-size:clamp(30px,4.6vw,44px);line-height:1.12;margin:0 0 14px;
  letter-spacing:-.6px;font-weight:800}
.phead p{color:var(--ink-2);font-size:17px;max-width:660px;margin:0}

/* ---------- hero ---------- */
.hero{padding:74px 0 8px;text-align:center}
.eyebrow{display:inline-flex;align-items:center;gap:8px;background:var(--surface);
  border:1px solid var(--bd);border-radius:var(--r);padding:6px 14px;font-size:12.5px;
  font-weight:600;color:var(--ink-2);margin-bottom:26px}
.dot{width:7px;height:7px;border-radius:50%;background:var(--up);flex:none}
h1{font-size:clamp(34px,6vw,58px);line-height:1.08;margin:0 0 20px;
  letter-spacing:-.8px;font-weight:800}
h1 .thin{color:var(--ink-3);font-weight:500;letter-spacing:-.6px;
  display:block;font-size:clamp(15px,2.4vw,20px);margin-top:14px}
.lede{font-size:clamp(16px,2.1vw,19px);color:var(--ink-2);max-width:660px;
  margin:0 auto 30px}
.cta{display:flex;gap:12px;justify-content:center;flex-wrap:wrap}
.shotwrap{margin:52px 0 0;border:1px solid var(--bd);border-radius:var(--r);
  overflow:hidden;background:var(--sunken);
  box-shadow:none}

/* ---------- sections ---------- */
section{padding:70px 0;border-top:1px solid var(--bd-soft)}
section.first{border-top:0;padding-top:0}
.kicker{font-size:11.5px;font-weight:700;letter-spacing:1.3px;text-transform:uppercase;
  color:var(--accent);margin:0 0 12px}
h2{font-size:clamp(24px,3.4vw,32px);line-height:1.2;margin:0 0 16px;
  letter-spacing:-.4px;font-weight:750}
h3{font-size:17px;margin:0 0 7px;font-weight:700}
h4{font-size:15px;margin:26px 0 8px;font-weight:700}
.sub{color:var(--ink-2);max-width:680px;margin:0 0 36px;font-size:16.5px}
p{margin:0 0 15px}
.mut{color:var(--ink-3)}
.prose p{color:var(--ink-2);font-size:16px}
.prose b{color:var(--ink)}
.prose ul{color:var(--ink-2);padding-left:22px;margin:0 0 16px}
.prose li{margin-bottom:8px}

/* ---------- cards ---------- */
.grid{display:grid;gap:16px}
.g3{grid-template-columns:repeat(3,1fr)}
.g2{grid-template-columns:repeat(2,1fr)}
@media(max-width:840px){.g3,.g2{grid-template-columns:1fr}}
.card{background:var(--surface);border:1px solid var(--bd);border-radius:var(--r);
  padding:22px 22px 24px}
.card p{color:var(--ink-2);font-size:14.5px;margin:0}
.card .idx{font-size:12px;font-weight:700;color:var(--accent);letter-spacing:.6px;
  text-transform:uppercase;margin-bottom:10px}

/* ---------- steps ---------- */
ol.steps{list-style:none;counter-reset:s;margin:0;padding:0;display:grid;gap:14px}
ol.steps li{counter-increment:s;background:var(--surface);border:1px solid var(--bd);
  border-radius:var(--r);padding:20px 22px 20px 68px;position:relative}
ol.steps li::before{content:counter(s);position:absolute;left:22px;top:19px;
  width:30px;height:30px;border-radius:50%;background:var(--raised);
  border:1px solid var(--bd);color:var(--accent);font-weight:700;font-size:14px;
  display:flex;align-items:center;justify-content:center}
ol.steps p{color:var(--ink-2);font-size:14.5px;margin:0}
ol.steps p + p{margin-top:9px}

/* ---------- tables ---------- */
.tbl{width:100%;border-collapse:collapse;font-size:14.5px;margin:0 0 8px}
.tbl th{text-align:left;font-size:11px;letter-spacing:.8px;text-transform:uppercase;
  color:var(--ink-3);font-weight:700;padding:0 14px 9px 0;border-bottom:1px solid var(--bd)}
.tbl td{padding:13px 14px 13px 0;border-bottom:1px solid var(--bd-soft);
  color:var(--ink-2);vertical-align:top}
.tbl td:first-child{color:var(--ink);font-weight:650;white-space:nowrap}
.tbl code{background:var(--raised);border-radius:var(--r);padding:2px 6px;font-size:13px}

/* ---------- figures ---------- */
figure{margin:0 0 44px}
figure:last-child{margin-bottom:0}
figure img{border:1px solid var(--bd);border-radius:var(--r);background:var(--sunken);
  box-shadow:none}
figcaption{color:var(--ink-2);font-size:14.5px;margin-top:14px;max-width:760px}
figcaption b{color:var(--ink);display:block;margin-bottom:3px}

/* For the things on the Zerodha page that have to be copied exactly - the
   redirect URL, the two environment variable names. A proportional font makes
   a trailing space or a missing slash invisible, and both of those break the
   connection in a way whose error message says nothing useful. */
.mgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));
  gap:16px;margin-top:8px}
.mcard{margin:0}
.mcard button{width:100%;text-align:left;cursor:pointer;font:inherit;
  background:var(--surface);border:1px solid var(--bd);border-radius:var(--r);
  padding:22px 24px;color:var(--ink);display:flex;flex-direction:column;gap:7px;
  transition:border-color .15s ease,background .15s ease}
.mcard button:hover{border-color:var(--accent);background:var(--raised)}
.mcard b{font-size:19px;letter-spacing:-.3px}
.msub{color:var(--ink-2);font-size:13.5px}
.mdet{color:var(--ink-3);font-size:12.5px;line-height:1.6}
.mkeys{color:var(--ink-3);font-size:11px;letter-spacing:.4px;
  text-transform:uppercase;margin-top:4px}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  font-size:.92em;background:var(--sunken);border:1px solid var(--bd-soft);
  border-radius:var(--r);padding:2px 7px;color:var(--ink);
  overflow-wrap:anywhere}

/* ---------- callouts ---------- */
.callout{border-radius:var(--r);padding:26px 28px 22px;margin:0}
.callout h2,.callout h3{margin-top:0}
.callout p:last-child{margin-bottom:0}
.warm{background:var(--warm-bg);border:1px solid var(--warm-bd);color:var(--warm-ink)}
.warm .kicker{color:var(--warm-strong)}
.warm h2,.warm h3{color:var(--warm-strong)}
.warm b{color:var(--warm-strong)}
.warm a{color:var(--warm-strong);text-decoration:underline}
.cool{background:var(--surface);border:1px solid var(--bd);color:var(--ink-2)}
.figs{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin:24px 0 20px}
@media(max-width:760px){.figs{grid-template-columns:repeat(2,1fr)}}
.fig{background:var(--warm-bg);border:1px solid var(--warm-bd);border-radius:var(--r-sm);
  padding:16px 16px 14px}
.fig .n{font-size:25px;font-weight:700;letter-spacing:-.6px;color:var(--warm-strong);line-height:1.1}
.fig .l{font-size:12px;color:var(--ink-2);margin-top:5px;line-height:1.45}

/* ---------- lists with marks ---------- */
ul.plain{list-style:none;margin:0;padding:0;display:grid;gap:11px}
ul.plain li{display:flex;gap:12px;align-items:flex-start;color:var(--ink-2);font-size:15px}
ul.plain .x,ul.plain .t{flex:none;width:20px;height:20px;border-radius:50%;
  font-size:12px;display:flex;align-items:center;justify-content:center;
  margin-top:2px;font-weight:700}
ul.plain .x{background:var(--bad-bg);border:1px solid var(--bad-bd);color:var(--bad-strong)}
ul.plain .t{background:var(--ok-bg);border:1px solid var(--ok-bd);color:var(--ok-strong)}

/* ---------- faq ---------- */
details{background:var(--surface);border:1px solid var(--bd);border-radius:var(--r-sm);
  padding:16px 20px;margin-bottom:10px}
details[open]{background:var(--raised)}
summary{cursor:pointer;font-weight:650;font-size:15.5px;list-style:none}
summary::-webkit-details-marker{display:none}
summary::after{content:"+";float:right;color:var(--ink-3);font-weight:400;font-size:19px;
  line-height:1}
details[open] summary::after{content:"\\2212"}
details p{color:var(--ink-2);font-size:14.5px;margin:12px 0 0}

/* ---------- next / prev ---------- */
.next{display:flex;gap:14px;flex-wrap:wrap;margin-top:56px;padding-top:28px;
  border-top:1px solid var(--bd-soft)}
.next a{background:var(--surface);border:1px solid var(--bd);border-radius:var(--r-sm);
  padding:14px 18px;flex:1 1 220px;color:var(--ink)}
.next a:hover{text-decoration:none;border-color:var(--accent)}
.next b{display:block;font-size:11px;text-transform:uppercase;letter-spacing:.8px;
  color:var(--ink-3);font-weight:700;margin-bottom:3px}

/* ---------- footer ---------- */
footer{border-top:1px solid var(--bd-soft);padding:48px 0 60px;color:var(--ink-3);
  font-size:13.5px;margin-top:70px;background:var(--sunken)}
footer .legal{background:var(--warm-bg);border:1px solid var(--warm-bd);border-radius:var(--r-sm);
  padding:18px 20px;margin-bottom:32px;line-height:1.7;color:var(--warm-ink);font-size:13px}
footer .legal b{color:var(--warm-strong)}
.fcols{display:grid;grid-template-columns:2fr 1fr 1fr;gap:26px;margin-bottom:30px}
@media(max-width:760px){.fcols{grid-template-columns:1fr 1fr}}
.fcols h5{font-size:11px;text-transform:uppercase;letter-spacing:.9px;color:var(--ink-3);
  margin:0 0 12px;font-weight:700}
.fcols ul{list-style:none;margin:0;padding:0;display:grid;gap:9px}
.fcols a{color:var(--ink-2)}
.foot{display:flex;justify-content:space-between;gap:20px;flex-wrap:wrap;
  padding-top:22px;border-top:1px solid var(--bd)}

/* ---------- motion ----------------------------------------------------- */
/* Everything below is decoration, and decoration that moves has a cost: it
   competes for attention with the numbers, and for some people it causes
   actual discomfort. So it is all short, none of it loops forever except the
   one thing that is genuinely conveying "this is live", and the whole lot is
   switched off for anyone who has asked their system for reduced motion. */
@media(prefers-reduced-motion:no-preference){
  /* Gated on html.js, which the one-line script in <head> adds. A .reveal
     element starts invisible and is shown when the observer adds .in - so if
     the script never runs, hiding it is a promise nothing will keep.
     On the exported site nothing does run: vercel.json sends
     script-src 'none', which blocked every script on the page and left all
     nine reveals on the homepage, and all six screenshots, permanently at
     opacity 0. The site looked like it had lost its images.
     No script, no class, nothing hidden. The animation is decoration; the
     content is not. */
  html.js .reveal{opacity:0;transform:translateY(14px);
    transition:opacity .6s cubic-bezier(.2,.7,.3,1),
               transform .6s cubic-bezier(.2,.7,.3,1)}
  html.js .reveal.in{opacity:1;transform:none}
  /* Staggered, so a row of cards arrives as a sequence rather than a flash. */
  html.js .reveal[data-d="1"]{transition-delay:.07s}
  html.js .reveal[data-d="2"]{transition-delay:.14s}
  html.js .reveal[data-d="3"]{transition-delay:.21s}

  /* Kite draws nothing in - these used to animate to their visible state
     (a drawn line, a fade, a pop), and the site-wide "nothing moves" rule
     above kills animation globally, which would otherwise leave every one
     of these stuck at its HIDDEN starting frame forever. Same principle the
     comment above already established for .reveal: the animation was
     decoration, so losing it must never take the content with it - these
     are simply set to their finished state directly. */
  .drawline{stroke-dashoffset:0}
  .fadein{opacity:1}
  .popin{opacity:1;transform:none}
  .flow{stroke-dasharray:5 9}
}
@media(prefers-reduced-motion:reduce){
  html.js .reveal{opacity:1;transform:none}
  .fadein,.popin{opacity:1}
}

/* ---------- the pipeline diagram --------------------------------------- */
.diagram{background:var(--surface);border:1px solid var(--bd);
  border-radius:var(--r);padding:22px 18px 16px;margin:0 0 14px}
.diagram svg{width:100%;height:auto;display:block;overflow:visible}
.diagram figcaption{color:var(--ink-3);font-size:13px;margin-top:14px;
  text-align:center}
.dg-label{font-size:11px;font-weight:700;letter-spacing:.4px;
  fill:var(--ink-2);text-transform:uppercase}
.dg-sub{font-size:10.5px;fill:var(--ink-3)}
.dg-box{fill:var(--raised);stroke:var(--bd)}
.dg-gate{fill:var(--warm-bg);stroke:var(--warm-bd)}
.dg-out{fill:var(--ok-bg);stroke:var(--ok-bd)}
.dg-wait{fill:var(--raised);stroke:var(--bd)}
.dg-wire{stroke:var(--bd);stroke-width:1.5;fill:none}

/* ---------- the hero chart --------------------------------------------- */
.heroart{margin:34px auto 0;max-width:560px}
.heroart svg{width:100%;height:auto;display:block;overflow:visible}

/* ---------- forms (login / connect) ---------- */
.mid{max-width:520px;margin:0 auto;padding:56px 0 20px}
.panel{background:var(--surface);border:1px solid var(--bd);border-radius:var(--r);
  padding:26px 26px 28px;box-shadow:none}
.panel h1{font-size:22px;letter-spacing:-.4px;margin:0 0 6px}
.panel .sub{font-size:14.5px;margin:0 0 20px}
label.f{display:block;font-size:12px;color:var(--ink-2);font-weight:700;
  margin:14px 0 6px;letter-spacing:.2px}
input[type=email],input[type=password],input[type=text]{width:100%;background:var(--sunken);
  color:var(--ink);border:1px solid var(--bd);border-radius:var(--r);padding:11px 12px;
  font-size:15px;font-family:inherit}
input:focus{outline:2px solid var(--accent);outline-offset:1px}
button.wide{width:100%;margin-top:20px}
.err{background:#2a1610;border:1px solid #5c2a18;color:#ff8a65;border-radius:var(--r-sm);
  padding:11px 13px;font-size:13.5px;margin-bottom:16px}
.ok{background:#122017;border:1px solid #1f4a2c;color:#7ed492;border-radius:var(--r-sm);
  padding:11px 13px;font-size:13.5px;margin-bottom:16px}
.warnbox{background:#1c1710;border:1px solid #3a2f18;color:#d8c9a8;border-radius:var(--r-sm);
  padding:11px 13px;font-size:13.5px;margin-bottom:16px}
.warnbox b{color:var(--warm-strong)}
.hint{color:var(--ink-3);font-size:12.5px;margin-top:8px}
.alt{text-align:center;margin-top:16px;font-size:13.5px;color:var(--ink-3)}
.state{display:inline-flex;align-items:center;gap:8px;border-radius:var(--r);
  padding:6px 13px;font-size:12.5px;font-weight:700;border:1px solid var(--bd);
  background:var(--surface);color:var(--ink-2)}
.state .d{width:8px;height:8px;border-radius:50%;flex:none;background:var(--ink-3)}
.state.on{background:var(--ok-bg);border-color:var(--ok-bd);color:var(--ok-strong)}
.state.on .d{background:var(--up)}
.state.off{background:var(--warm-bg);border-color:var(--warm-bd);color:var(--warm-strong)}
.state.off .d{background:var(--warn)}
.rows{margin:18px 0 0;border-top:1px solid var(--bd-soft)}
.row{display:flex;justify-content:space-between;gap:16px;padding:11px 0;
  border-bottom:1px solid var(--bd-soft);font-size:14px}
.row b{font-weight:600;color:var(--ink-2)}
.row span{color:var(--ink);text-align:right}
form.inline{display:inline}
button.link{background:none;border:0;color:var(--ink-3);font-size:13px;cursor:pointer;
  padding:0;text-decoration:underline;font-family:inherit}
"""

# The tab icon. An SVG rather than an .ico because it is the same mark as the
# header logo, scales to any tab size, and costs a few hundred bytes — and
# because a missing favicon is a 404 in every visitor's console.
FAVICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="24" height="24" rx="6" fill="#4d94e8"/><rect x="4.6" y="12" width="2.4" height="6" rx="1" fill="#bcd9f7"/><rect x="8.4" y="10" width="2.4" height="8" rx="1" fill="#bcd9f7"/><rect x="12.2" y="6.5" width="2.8" height="11.5" rx="1.2" fill="#ffffff"/><rect x="16.6" y="13" width="2.4" height="5" rx="1" fill="#bcd9f7"/><circle cx="13.6" cy="4.2" r="2.2" fill="#8ee6a8"/></svg>')


def robots_txt(base=""):
    """Public pages are meant to be found; everything behind the login is not.

    The gated paths are already refused without a session — this only keeps
    them out of search results, where a login form indexed under someone's
    brand name is noise at best.
    """
    lines = ["User-agent: *"]
    for path in ("/app", "/admin", "/api/", "/connect", "/chart/", "/login",
                 "/signup", "/logout", "/kite/"):
        lines.append(f"Disallow: {path}")
    lines.append("Allow: /")
    if base:
        lines.append(f"Sitemap: {base}/sitemap.xml")
    return "\n".join(lines) + "\n"


def sitemap_xml(base):
    urls = "".join(f"<url><loc>{base}{'' if path == '/' else path}</loc></url>"
                   for path in PAGES)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + urls + "</urlset>")


LOGO = ('<svg width="26" height="26" viewBox="0 0 24 24" fill="none" aria-hidden="true"><rect x="1" y="1" width="22" height="22" rx="6" fill="#1b1b20" stroke="#2a2a31"/><rect x="4.6" y="11.5" width="2.2" height="6" rx="1" fill="#3a4050"/><rect x="8.3" y="9.5" width="2.2" height="8" rx="1" fill="#3a4050"/><rect x="12" y="6.5" width="2.6" height="11" rx="1.1" fill="#4d94e8"/><rect x="16.4" y="12.5" width="2.2" height="5" rx="1" fill="#3a4050"/><circle cx="13.3" cy="4.4" r="2.1" fill="#4caf50"/><path d="M12.4 4.4l.7.7 1.3-1.4" stroke="#0d1117" stroke-width="1" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>')


# ===========================================================================
# SHELL
# ===========================================================================


def shell(title, body, user=None, active="", description="", noindex=False):
    """Every page on the site, wrapped in the same chrome."""
    links = "".join(
        f'<a class="hide{" on" if href == active else ""}" href="{href}">{_esc(label)}</a>'
        for href, label in NAV)
    if user:
        links += '<a class="hide" href="/connect">Zerodha</a><a class="hide" href="/logout">Log out</a>'
        cta = '<a class="btn" href="/app">Open the tool</a>'
    else:
        cta = '<a class="btn" href="/login">Log in</a>'

    foot_nav = "".join(f'<li><a href="{href}">{_esc(label)}</a></li>'
                       for href, label in NAV)
    sub = list(NAV) + ([("/connect", "Zerodha"), ("/logout", "Log out")] if user
                       else [("/login", "Log in")])
    sublinks = "".join(
        f'<li><a class="{"on" if href == active else ""}" href="{href}">'
        f'{_esc(label)}</a></li>' for href, label in sub)
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light">
<script>document.documentElement.className+=" js"</script>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
{'<meta name="robots" content="noindex">' if noindex else ''}
<meta name="description" content="{_esc(description or (BRAND + ' — a rule-based decision-support screen for Nifty, Bank Nifty and Sensex index options. Not advice, not SEBI-registered.'))}">
<title>{_esc(title) if title.startswith(BRAND) else _esc(title) + ' — ' + _esc(BRAND)}</title>
<style>{CSS}</style>
<script>
// The same white-by-default, dark-on-choice scheme as the app, read from the SAME localStorage key
// (same origin, so a choice made on either side carries to the other) - set before anything paints,
// so the page never flashes white then dark.
(function(){{
  const de = document.documentElement;
  let scheme = "light";
  try{{
    const v = localStorage.getItem("nbs.scheme.v1");
    scheme = (v === "dark" || v === "light") ? v : "light";
  }}catch(e){{}}
  de.dataset.scheme = scheme;
  const m = document.querySelector('meta[name="color-scheme"]');
  if(m) m.setAttribute("content", scheme);
}})();
</script>
</head><body>

<header><div class="hd">
 <a class="brand" href="/">{LOGO}<div>{_esc(BRAND)}<small>{_esc(TAGLINE)}</small></div></a>
 <nav>{links}<button class="lbtn" type="button" id="schemebtn">Theme</button>{cta}</nav>
</div></header>
<div class="subnav"><ul>{sublinks}</ul></div>

{body}

<footer><div class="wrap">
 <div class="legal">
  <b>Not investment advice.</b> {_esc(BRAND)} is a decision-support screen that
  applies a fixed, published rule set to index data. It is not the output of a
  SEBI-registered Research Analyst or Investment Adviser, no recommendation is
  being made to any person, and no order is ever placed by this software.
  Trading index options can lose you your entire capital. The rule set was
  measured across three years of history and returned a negative expectancy
  after costs — <a href="/results">the figures are here</a>. You are
  responsible for anything you do with what you see.
 </div>
 <div class="fcols">
  <div>
   <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px">
    {LOGO}<b style="color:var(--ink);font-size:15px">{_esc(BRAND)}</b></div>
   <p style="margin:0;max-width:320px">A rule-based second opinion on Nifty,
    Bank Nifty and Sensex index options. It shows its working, it says WAIT most
    of the time, and it places no orders unless you switch live orders on.</p>
  </div>
  <div><h5>The tool</h5><ul>{foot_nav}</ul></div>
  <div><h5>Account</h5><ul>
   <li><a href="/login">Log in</a></li>
   <li><a href="/access">How access works</a></li>
   <li><a href="/disclaimer">Disclaimer</a></li>
  </ul></div>
 </div>
 <div class="foot">
  <div>{_esc(BRAND)} · {_esc(TAGLINE)}</div>
  <div>No orders are ever placed by this software.</div>
 </div>
</div></footer>

<script>
// Reveal-on-scroll. An IntersectionObserver rather than a scroll handler,
// because the browser can do this off the main thread and a scroll listener
// firing on every pixel cannot. Elements are revealed once and unobserved —
// content that re-animates when you scroll back up is a distraction.
//
// THE IMPORTANT PART IS THE FALLBACK. A .reveal element starts at opacity 0,
// so anything that stops the observer firing does not merely skip an
// animation, it leaves the page BLANK. That has to be impossible, so:
// no observer support, reduced motion, a hidden or background tab, or simply
// three seconds passing — any of them shows everything. The animation is
// allowed to fail; the content is not.
(function(){{
  var els = [].slice.call(document.querySelectorAll(".reveal"));
  if(!els.length) return;

  function showAll(){{
    for(var i=0;i<els.length;i++) els[i].classList.add("in");
  }}

  var reduce = window.matchMedia
    && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // A tab that is not being looked at may never lay out, and an observer that
  // never fires would leave this reader with an empty page when they return.
  if(reduce || document.hidden || !("IntersectionObserver" in window)){{
    showAll();
    return;
  }}

  try{{
    var io = new IntersectionObserver(function(entries){{
      entries.forEach(function(e){{
        if(e.isIntersecting){{
          e.target.classList.add("in");
          io.unobserve(e.target);
        }}
      }});
    }}, {{rootMargin: "0px 0px -8% 0px", threshold: 0.08}});
    els.forEach(function(el){{ io.observe(el); }});
  }}catch(err){{
    showAll();
    return;
  }}

  // The backstop. Whatever happened above, nothing stays invisible for long.
  setTimeout(showAll, 3000);
}})();

// The theme switch: same localStorage key as the app (nbs.scheme.v1), so a
// choice made here or in the tool carries to the other, same origin.
(function(){{
  var btn = document.getElementById("schemebtn");
  if(!btn) return;
  var cur = document.documentElement.dataset.scheme === "dark" ? "dark" : "light";
  btn.textContent = "Theme: " + (cur === "dark" ? "Dark" : "White");
  btn.addEventListener("click", function(){{
    var next = cur === "dark" ? "light" : "dark";
    try{{ localStorage.setItem("nbs.scheme.v1", next); }}catch(e){{}}
    location.reload();
  }});
}})();
</script>
</body></html>"""


def _phead(title, sub):
    return (f'<div class="wrap"><div class="phead"><h1>{title}</h1>'
            f'<p>{sub}</p></div></div>')


def _next(*pairs):
    links = "".join(f'<a href="{href}"><b>{_esc(kicker)}</b>{_esc(label)}</a>'
                    for href, kicker, label in pairs)
    return f'<div class="next">{links}</div>'


def pipeline_svg():
    """The five steps as a diagram, with the two gates drawn as gates.

    Worth the space because the shape of the thing is the argument: price data
    goes in, most of it is stopped, and only what clears both gates becomes a
    ticket. A list of five bullet points says the same words and none of that.

    Drawn as inline SVG rather than an image so it inherits the page's colours,
    stays sharp at any size, and the labels are real text a screen reader can
    read out in order.
    """
    return """
<figure class="diagram reveal">
 <svg viewBox="0 0 880 220" role="img"
      aria-label="The pipeline: 15-minute candles feed trend, momentum and the
      option chain. A trend-strength gate and a reward-to-risk gate sit in
      front of the output, and most readings are stopped by one of them,
      leaving WAIT. Only what clears both becomes a ticket.">

  <!-- the wire everything sits on -->
  <path class="dg-wire" d="M84 110 H796"/>
  <path class="dg-wire flow" d="M84 110 H796" stroke="#4d94e8" stroke-width="2"/>

  <!-- 1. candles -->
  <g class="popin" style="animation-delay:.1s">
   <rect class="dg-box" x="20" y="76" width="128" height="68" rx="3"/>
   <text class="dg-label" x="84" y="100" text-anchor="middle">CANDLES</text>
   <text class="dg-sub" x="84" y="118" text-anchor="middle">15-minute bars</text>
   <text class="dg-sub" x="84" y="132" text-anchor="middle">pre-open dropped</text>
  </g>

  <!-- 2. the three readings, stacked -->
  <g class="popin" style="animation-delay:.25s">
   <rect class="dg-box" x="186" y="34" width="132" height="46" rx="3"/>
   <text class="dg-label" x="252" y="54" text-anchor="middle">TREND</text>
   <text class="dg-sub" x="252" y="70" text-anchor="middle">EMA 20 / 50</text>

   <rect class="dg-box" x="186" y="88" width="132" height="46" rx="3"/>
   <text class="dg-label" x="252" y="108" text-anchor="middle">MOMENTUM</text>
   <text class="dg-sub" x="252" y="124" text-anchor="middle">MACD · RSI · VWAP</text>

   <rect class="dg-box" x="186" y="142" width="132" height="46" rx="3"/>
   <text class="dg-label" x="252" y="162" text-anchor="middle">OPTION CHAIN</text>
   <text class="dg-sub" x="252" y="178" text-anchor="middle">PCR · open interest</text>

   <path class="dg-wire" d="M148 110 H170 M170 57 V163 M170 57 H186
                            M170 110 H186 M170 163 H186"/>
  </g>

  <!-- 3. the ADX gate -->
  <g class="popin" style="animation-delay:.4s">
   <path class="dg-wire" d="M318 110 H356"/>
   <rect class="dg-gate" x="356" y="76" width="118" height="68" rx="3"/>
   <text class="dg-label" x="415" y="100" text-anchor="middle"
         style="fill:#f0bf55">ADX GATE</text>
   <text class="dg-sub" x="415" y="118" text-anchor="middle">strength floor</text>
   <text class="dg-sub" x="415" y="132" text-anchor="middle">blocks, not weights</text>
  </g>

  <!-- 4. the reward:risk gate -->
  <g class="popin" style="animation-delay:.55s">
   <path class="dg-wire" d="M474 110 H512"/>
   <rect class="dg-gate" x="512" y="76" width="130" height="68" rx="3"/>
   <text class="dg-label" x="577" y="100" text-anchor="middle"
         style="fill:#f0bf55">REWARD : RISK</text>
   <text class="dg-sub" x="577" y="118" text-anchor="middle">reach from ATR</text>
   <text class="dg-sub" x="577" y="132" text-anchor="middle">below the floor = no</text>
  </g>

  <!-- 5. the two outcomes -->
  <g class="popin" style="animation-delay:.7s">
   <path class="dg-wire" d="M642 110 H690"/>
   <rect class="dg-out" x="690" y="52" width="170" height="46" rx="3"/>
   <text class="dg-label" x="775" y="72" text-anchor="middle"
         style="fill:#3d8b40">TICKET</text>
   <text class="dg-sub" x="775" y="88" text-anchor="middle">strike · T1 T2 T3 · stop</text>

   <rect class="dg-wait" x="690" y="122" width="170" height="46" rx="3"/>
   <text class="dg-label" x="775" y="142" text-anchor="middle">WAIT</text>
   <text class="dg-sub" x="775" y="158" text-anchor="middle">most of most days</text>

   <path class="dg-wire" d="M690 75 H668 V145 H690 M668 110 H642"/>
  </g>
 </svg>
 <figcaption>Two gates sit in front of the output, and they are the point:
  most readings are stopped by one of them.</figcaption>
</figure>
"""


def hero_svg():
    """A small chart that draws itself once, then marks a level and stops.

    It is the only ornament on the page that exists purely to be looked at, so
    it is deliberately small, runs once rather than looping, and is drawn from
    the same shapes the real chart uses — candles, a moving average, a target
    line — rather than an abstract swoosh that could belong to any product.
    """
    return """
<div class="heroart" aria-hidden="true">
 <svg viewBox="0 0 560 150">
  <defs>
   <linearGradient id="hg" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="#4d94e8" stop-opacity=".16"/>
    <stop offset="1" stop-color="#4d94e8" stop-opacity="0"/>
   </linearGradient>
  </defs>

  <!-- the target line the price is heading for -->
  <line class="fadein" x1="0" y1="38" x2="560" y2="38" stroke="#4caf50"
        stroke-width="1" stroke-dasharray="5 5" style="animation-delay:2s"/>
  <text class="fadein" x="556" y="32" text-anchor="end" font-size="10"
        fill="#4caf50" font-weight="700" style="animation-delay:2.1s">T1</text>

  <path d="M0 116 L60 108 L120 118 L180 96 L240 102 L300 78 L360 84 L420 60
           L480 66 L540 44 L560 40 V150 H0 Z" fill="url(#hg)"
        class="fadein" style="animation-delay:1.4s"/>
  <path class="drawline"
        d="M0 116 L60 108 L120 118 L180 96 L240 102 L300 78 L360 84 L420 60
           L480 66 L540 44 L560 40"
        fill="none" stroke="#4d94e8" stroke-width="2.4"
        stroke-linecap="round" stroke-linejoin="round"/>
  <circle class="fadein" cx="540" cy="44" r="4" fill="#4d94e8"
          style="animation-delay:2.2s"/>
 </svg>
</div>
"""


def _figure(slug):
    entry = SHOTS.get(slug)
    if not entry or not shot_path(slug):
        return ""
    _, head, caption = entry
    meta = _shot_meta(slug)
    dims = (f' width="{meta[1]}" height="{meta[2]}"'
            if meta and meta[1] and meta[2] else "")
    return (f'<figure class="reveal"><img src="{shot_url(slug)}" alt="{_esc(head)}"'
            f'{dims} loading="lazy">'
            f'<figcaption><b>{_esc(head)}</b>{_esc(caption)}</figcaption></figure>')


# ===========================================================================
# HOME
# ===========================================================================
def _hhmm(pair):
    return f"{pair[0]:02d}:{pair[1]:02d}"


def _session_open():
    return _hhmm(config.MARKET_OPEN_TIME)


def _session_close():
    return _hhmm(config.MARKET_CLOSE_TIME)


def _first_rows():
    """The morning, as the entry rules actually run it.

    With the opening-range filter on, the first half hour forms the range and
    nothing is issued; after it, a ticket may also need a break of that range
    in its own direction (REGIME_OR_REQUIRE_BREAK). Read from config so the
    page cannot promise entries - or conditions - the server no longer uses.
    """
    o, c = _session_open(), _cas_start()
    if getattr(config, "REGIME_OR_BREAK", False):
        after = ('tickets, but only once price breaks the opening range in the '
                 'trade&rsquo;s direction &mdash; above its high for a CE, below its '
                 'low for a PE'
                 if getattr(config, "REGIME_OR_REQUIRE_BREAK", True) else
                 'tickets, once the opening range is complete &mdash; no break of '
                 'it is required')
        return (f'<tr><td><code>{o}</code></td><td><code>09:45</code></td>'
                '<td>analysing while the opening range forms &mdash; no entries</td></tr>'
                f'<tr><td><code>09:45</code></td><td><code>{c}</code></td>'
                f'<td>{after}</td></tr>')
    return (f'<tr><td><code>{o}</code></td><td><code>{c}</code></td>'
            '<td>the full session &mdash; analysing, and issuing tickets</td></tr>')


def _early_exit_text():
    """Read from config, same reason _first_rows() is: the page cannot promise
    a rule the server no longer runs."""
    if not getattr(config, "EARLY_EXIT_ON_REVERSAL", False):
        return ""
    return (" A ticket also closes early if the opposite direction holds for "
            "the same confirmation a fresh entry itself needs, rather than "
            "riding out to target or stop &mdash; in use from 27 Sep 2026, see "
            "<a href=\"/results\">what it measured</a>.")


def _stop_plan_text():
    """The rules' stop plan as config.RULES_EXIT sets it - read from config like the two below, so the page never
    promises a plan the server no longer runs."""
    plan = getattr(config, "RULES_EXIT", "steps")
    if plan == "breakeven_t1_t2":
        return ("Once a ticket is open its stop only ever moves in its favour: on the Indian indices, when T1 is "
                "reached the stop moves to the entry price, and when T2 is reached it moves up to T1; out at T3 "
                "&mdash; a reversal after T1 closes at about break-even, after T2 at T1. In use from 4 Dec 2026: on "
                "six years of history it lost less than moving the stop up to each target, or to the entry alone, in "
                "both periods.")
    if plan == "breakeven_t1":
        return ("Once a ticket is open its stop only ever moves in its favour: on the Indian indices, when T1 is "
                "reached the stop moves to the entry price, and nothing else moves it before the exit target &mdash; "
                "a reversal after T1 closes at about break-even. In use from 4 Dec 2026: on six years of history it "
                "lost less than moving the stop up to each target or trailing it, in both periods.")
    if plan == "fixed":
        return ("On the Indian indices a ticket keeps one stop until its exit target &mdash; nothing moves it on "
                "the way.")
    return ("Once a ticket is open its stop only ever moves in its favour: each tier before the exit one becomes the "
            "new stop the instant price reaches it, so a reversal after T1 costs back only to T1, never all the way "
            "to the original stop.")


def _time_breakeven_text():
    """Read from config, same reason _early_exit_text() is: the page cannot promise
    a rule the server no longer runs."""
    minutes = getattr(config, "TIME_BREAKEVEN_MINUTES", 0)
    if not minutes:
        return ""
    hours = minutes / 60.0
    when = f"{hours:g} hours" if hours != 1 else "an hour"
    return (f" On the Indian indices, if T1 is not reached within {when} of entry the stop tightens to "
            "breakeven and never loosens again &mdash; it does not close the "
            "ticket by itself, only gives less back if a stalled trade turns "
            "&mdash; in use from 29 Sep 2026, see "
            "<a href=\"/results\">what it measured</a>.")


def _watch_only_text():
    names = [n for n in getattr(config, "WATCH_ONLY_INDICES", ())]
    if not names:
        return "Nothing is watch-only at the moment."
    return (_esc(", ".join(names)) + " is watch-only: since its weekly expiry "
            "ended in November 2024 the same rules lost money on it over the "
            "held-out year, after costs, while Nifty and Sensex made money")


def _bn_card():
    if "BANKNIFTY" in getattr(config, "WATCH_ONLY_INDICES", ()):
        return ("<h3>Watched, not ticketed</h3>"
                "<p>Same checks, shown and explained in full &mdash; but no "
                "tickets. Its weekly expiry ended in November 2024, and on the "
                "held-out year the rules lost money on it after costs.</p>")
    return ("<h3>Same checks, wider range</h3>"
            "<p>Bigger points per move, so targets and stop come out further "
            "apart — they are derived from ATR, not from a fixed number of "
            "points.</p>")


def _cas_start():
    return _hhmm(config.CAS_START_TIME)


def _cfg(name, fallback=""):
    """Render a live config value.

    The strategy pages quote real numbers, so they read them out of config
    rather than repeating them in prose. A page that says ADX 20 while the
    server runs ADX 25 is worse than a page that says nothing.
    """
    return _esc(getattr(config, name, fallback))


def _record_figs(record):
    """The measured result — the fixed backtest, plus this server's own closed
    trades when it has any.

    The two are shown separately rather than combined. The backtest is a
    finished measurement over a fixed window; the live count is a running
    sample, and averaging them would quietly let a good week improve a
    three-year result.
    """
    # pro_study.py / time_breakeven_study.py pricing on history to 11 Sep 2026: the rules
    # live from 29 Sep 2026 (no opening-range wait, T3 >= 1x stop, no entry into an RSI
    # divergence, more room on a trend day, the faster trend measure, an early exit on a
    # sustained reversal, a stop that tightens to breakeven if T1 is not reached within 2
    # hours, all three indices), priced as the options you would buy, per lot, after
    # Zerodha's charges and 0.25% slippage a side. Held out from 15 Aug 2025.
    figs = [
        ("6,012", "trades on the current rules over three years"),
        ("PF 1.29", "profit factor in the held-out year, after costs: positive"),
        ("\u20b91.30 lakh", "worst drawdown per lot in that year"),
        ("modelled", "option prices, not real fills - unproven"),
    ]
    html = "".join(f'<div class="fig"><div class="n">{_esc(n)}</div>'
                   f'<div class="l">{_esc(l)}</div></div>' for n, l in figs)
    live = ""
    if record and record.get("n"):
        r = record
        live = (f'<p style="font-size:14px">This server has logged '
                f'<b>{r["n"]}</b> closed trades of its own '
                f'({_esc(r.get("first") or "?")} to {_esc(r.get("last") or "?")}): '
                f'T1 reached on {r.get("t1")}%, T2 on {r.get("t2")}%, '
                f'T3 on {r.get("t3")}%, the stop hit on {r.get("sl")}%. '
                f'A few dozen trades is a sample, not a verdict — the '
                f'three-year figures above are the measurement.</p>')
    return f'<div class="figs">{html}</div>{live}'


def home_page(user=None, record=None):
    cta = ('<a class="btn" href="/app">Open the tool</a>' if user
           else '<a class="btn" href="/login">Log in</a>')
    body = f"""
<div class="wrap">
 <div class="hero">
  <div class="eyebrow"><span class="dot"></span>Reads the market · no orders unless you switch them on</div>
  <h1>A second opinion you can argue with
   <span class="thin">{_esc(BRAND)} applies one fixed rule set to Nifty, Bank
   Nifty and Sensex, and shows you every reason it reached its answer.</span></h1>
  <p class="lede">Trend, momentum and option-chain open interest go in. What
   comes out is BUY CE, BUY PE or WAIT — with a strike, three targets, a stop,
   and the working shown in sentences rather than hidden behind a score.</p>
  <div class="cta">{cta}
   <a class="btn ghost" href="/how-it-works">See how it decides</a></div>
  {hero_svg()}
  <div class="shotwrap reveal"><img src="{shot_url("board")}"
   alt="The {_esc(BRAND)} signal board"
   width="{_shot_meta("board")[1] if _shot_meta("board") else 2000}"
   height="{_shot_meta("board")[2] if _shot_meta("board") else 1000}"></div>
 </div>

 <section class="first" style="padding-top:70px">
  <p class="kicker">What it is</p>
  <h2>Three indices, one rule set, no discretion</h2>
  <p class="sub">The same checks run on all three. Nothing is tuned per index
   after the fact, because a rule that needed different settings on Sensex than
   on Nifty to look good is a rule that was fitted to the past rather than
   found in it.</p>
  <div class="grid g3">
   <div class="card reveal"><div class="idx">Nifty 50</div>
    <h3>15-minute candles</h3>
    <p>Trend from stacked EMAs, momentum from MACD and RSI, position from VWAP,
     and the strike taken from the nearest expiry's chain.</p></div>
   <div class="card reveal" data-d="1"><div class="idx">Bank Nifty</div>
    {_bn_card()}</div>
   <div class="card reveal" data-d="2"><div class="idx">Sensex</div>
    <h3>Same checks again</h3>
    <p>Run identically, which is the only way the three results can be
     compared to each other at a glance.</p></div>
  </div>
 </section>

 <section>
  <p class="kicker">How it works</p>
  <h2>Five steps, in order, every time</h2>
  <p class="sub">There is no model here and nothing is learned. It is a
   sequence of checks with a gate at the end, which is why it can always tell
   you why it said what it said.</p>
  {pipeline_svg()}
  <ol class="steps reveal">
   <li><h3>Fetch the candles</h3><p>15-minute bars from your own Zerodha
    session, with the pre-open auction bar dropped.</p></li>
   <li><h3>Read the trend</h3><p>The {_cfg("EMA_FAST", 20)}- and
    {_cfg("EMA_SLOW", 50)}-EMA have to be stacked the same way, and ADX has to
    clear {_cfg("ADX_TREND_THRESHOLD", 20)}.</p></li>
   <li><h3>Read the momentum</h3><p>MACD histogram, RSI, and VWAP each vote —
    and the votes that disagreed are shown too.</p></li>
   <li><h3>Read the option chain</h3><p>Put-call ratio and where open interest
    sits, which turns a view on the index into a specific strike.</p></li>
   <li><h3>Issue, or refuse to</h3><p>Reward-to-risk is computed from ATR
    first. A setup that does not clear {_cfg("MIN_REACH_TO_RISK", 0.6)} is
    marked <b>not worth it</b> and never becomes a ticket. Most of the day
    ends here.</p></li>
  </ol>
  <p style="margin-top:22px"><a href="/how-it-works">The whole rule set, with
   the numbers it actually runs &rarr;</a></p>
 </section>

 <section>
  <p class="kicker">The screen</p>
  <h2>It shows its working</h2>
   <p class="sub">Every image on this site is the tool itself, captured
    from a live session. None of it is a mockup.</p>
  {_figure("chart")}
  <p><a href="/screen">Every screen in the app &rarr;</a></p>
 </section>

 <section>
  <p class="kicker">Also on this account</p>
  <h2>A second, independent take: the AI desk</h2>
  <p class="sub">Not a variation on the rule set above. It reads the same
   market, on its own account, and makes its own call &mdash; paper unless
   you switch real orders on for that index.</p>
  <p>Where the rules above are a fixed sequence with a gate at the end, the
   AI desk is asked directly: enter or wait, given every section of the tool
   as a lookup &mdash; the option chain, the chart, Gann levels, order flow,
   futures build-up, and its own past decisions and how they turned out. It
   writes its reason in full sentences before every entry, argues the case
   against itself first, and gives an honest chance the trade reaches its
   target before deciding &mdash; not how good the idea feels.</p>
  <p>It is asked once a candle closes, and again the instant a real trigger
   fires between closes &mdash; an ADX crossing, momentum turning, a VWAP
   cross, an opening-range break &mdash; so a setup does not sit unconsidered
   for up to fifteen minutes. A free check runs before either ask ever reaches
   the model: no view at all from the rules, a marginal indicator reading,
   chasing a move that has mostly already run, or (on Bitcoin) order flow
   actively arguing the other way are all reasons not to ask, never reasons
   to enter.</p>
  <p>It has no backtest the way the rules above do. A backtest replays a
   fixed formula; this is a judgement made fresh by a model each time, and
   there is no way to know what it would have decided on a candle from years
   ago without actually asking it &mdash; which costs real money, and for
   most of that history would mean asking about context, such as live order
   flow, that was never recorded and does not exist to replay. What is kept
   instead is its own track record: every closed AI trade, win or lose, is
   on file and handed back to it with the next decision.</p>
  {_figure("aidesk")}
 </section>

 <section>
  <div class="callout warm reveal">
   <p class="kicker">What it measured</p>
   <h2>It has been tested, and the result is thin and unproven</h2>
   <p>This is the part a site like this normally leaves out, so it is on the
    home page instead. The current rules were run across three years of
    15-minute candles and priced as the options you would buy, with
    Zerodha&rsquo;s charges and slippage. Across Nifty, Bank Nifty and Sensex
    they came out <b>positive after costs in the first two years and slightly
    positive in the held-out final year</b> &mdash; Nifty and Sensex made
    money in both, and Bank Nifty lost about half of what they made in the final
    year. All of that year&rsquo;s profit came on expiry days. The option prices
    are <b>modelled, not real fills</b>, and several of
    today&rsquo;s rules were chosen after that held-out year had been seen.
    Before costs the raw signal averages about +0.02R a trade. Treat it as
    unproven.</p>
   {_record_figs(record)}
   <p>It is published so it can be checked, not because it is known to work.
    <a href="/results">The full measurement, and what the test did and did not
    include &rarr;</a></p>
  </div>
 </section>

 <section>
  <p class="kicker">Boundaries</p>
  <h2>What it will not do</h2>
  <div class="grid g2 reveal">
   <div><ul class="plain">
    <li><span class="x">&times;</span><span>Place an order. Not now, not with a
     confirmation, not on a schedule.</span></li>
    <li><span class="x">&times;</span><span>Give advice. It is not from a
     SEBI-registered research analyst or investment adviser.</span></li>
    <li><span class="x">&times;</span><span>Hide a losing signal. Closed trades
     go into the log whichever way they went.</span></li>
    <li><span class="x">&times;</span><span>Tune itself to whatever just
     happened. The rules are fixed in config.</span></li>
   </ul></div>
   <div><ul class="plain">
    <li><span class="t">&check;</span><span>Show its working — the votes, the
     dissent, the blocker that stopped a ticket.</span></li>
    <li><span class="t">&check;</span><span>Freeze the levels at entry, so they
     cannot drift while a trade is open.</span></li>
    <li><span class="t">&check;</span><span>Say WAIT, which is what it says for
     most of most days.</span></li>
    <li><span class="t">&check;</span><span>Use your own broker session, so your
     data and your rate limit stay yours.</span></li>
   </ul></div>
  </div>
 </section>

 <section>
  <p class="kicker">Getting in</p>
  <h2>Accounts are created by the owner</h2>
  <p class="sub">There is no public sign-up form. You are given an email and a
   password, you log in, and then you connect your own Zerodha account — which
   Zerodha makes a once-a-morning step rather than a once-ever one.</p>
  <div class="cta" style="justify-content:flex-start">{cta}
   <a class="btn ghost" href="/access">How access works</a></div>
 </section>

 {_next(("/how-it-works", "Next", "How it works"),
        ("/results", "The honest bit", "What it measured"),
        ("/security", "Your data", "Security and privacy"))}
</div>"""
    return shell(f"{BRAND} — {TAGLINE}", body, user=user, active="/",
                 description=(f"{BRAND} — a rule-based decision-support screen for "
                              "Nifty, Bank Nifty and Sensex index options. Shows its "
                              "working, places no orders unless you switch them on, "
                              "and was measured negative "
                              "after costs."))


# ===========================================================================
# HOW IT WORKS
# ===========================================================================
def how_page(user=None, record=None):
    body = _phead("How it works",
        "No model, nothing learned, nothing fitted after the fact. A fixed "
        "sequence of checks with a gate at the end — which is the only reason "
        "it can always tell you why it said what it said.") + f"""
<div class="wrap"><div class="narrow prose">

 <section class="first">
  {pipeline_svg()}
  <h2>1. The candles</h2>
  <p>15-minute bars for the index, pulled under your own Zerodha session. Two
   things happen to them before any indicator sees them.</p>
  <p>The <b>pre-open auction bar is dropped</b>. It is priced on almost no
   volume, and because it is the first bar of the day it stays the newest
   completed bar for the whole of 09:15 to 09:30 — which is exactly when the
   worst signals were firing. An EMA or an ATR fed that bar is measuring an
   auction rather than a market.</p>
  <p>Bars with no usable timestamp are left alone. Dropping data because the
   index arrived as an unexpected type would be a worse failure than the one
   being fixed.</p>
 </section>

 <section>
  <h2>2. Trend, and the gate in front of it</h2>
  <p>Direction comes from two exponential moving averages that have to be
   stacked the same way — price above both, and the fast one above the slow one
   for a long, the mirror for a short. One of the two agreeing is not a
   trend.</p>
  <table class="tbl">
   <tr><th>Setting</th><th>Value</th><th>What it is for</th></tr>
   <tr><td>Fast EMA</td><td><code>{_cfg("EMA_FAST", 20)}</code></td>
    <td>the near-term average price</td></tr>
   <tr><td>Slow EMA</td><td><code>{_cfg("EMA_SLOW", 50)}</code></td>
    <td>the one the fast average has to be on the right side of</td></tr>
   <tr><td>ADX length</td><td><code>{_cfg("ADX_LENGTH", 14)}</code></td>
    <td>how many bars the strength reading covers</td></tr>
   <tr><td>ADX floor</td><td><code>{_cfg("ADX_TREND_THRESHOLD", 20)}</code></td>
    <td>below this the signal is blocked outright, not merely marked
     low-confidence</td></tr>
  </table>
  <p>The ADX floor is a <b>gate, not a weight</b>. A direction with no strength
   behind it is how a range chops you, so a weak reading stops the signal
   instead of quietly lowering a number that still lets it through.</p>
 </section>

 <section>
  <h2>3. Momentum, as votes</h2>
  <p>Three readings vote, and all three are shown individually — including the
   ones that disagreed with the answer. A single blended score would hide
   exactly the situation you most want to see, which is two inputs agreeing
   strongly and one shouting the other way.</p>
  <table class="tbl">
   <tr><th>Input</th><th>Settings</th><th>The question it answers</th></tr>
   <tr><td>MACD</td>
    <td><code>{_cfg("MACD_FAST", 12)}/{_cfg("MACD_SLOW", 26)}/{_cfg("MACD_SIGNAL", 9)}</code></td>
    <td>is force still being <em>added</em>, or is the move merely still
     present?</td></tr>
   <tr><td>RSI</td><td><code>{_cfg("RSI_LENGTH", 14)}</code>, bull above
    <code>{_cfg("RSI_BULL_MIN", 50)}</code>, bear below
    <code>{_cfg("RSI_BEAR_MAX", 50)}</code></td>
    <td>where in its band price sits — with
     <code>{_cfg("RSI_OVERBOUGHT", 75)}</code> and
     <code>{_cfg("RSI_OVERSOLD", 25)}</code> as the extremes where a bounce is
     due</td></tr>
   <tr><td>VWAP</td><td>session, weighted by the index future&rsquo;s volume</td>
    <td>who has actually had the day, buyers or sellers. An index prints no
     volume of its own, so the weights come from the near-month future on
     Zerodha &mdash; until September 2026 this row was quietly comparing each
     candle with itself</td></tr>
  </table>
 </section>

 <section>
  <h2>4. The option chain</h2>
  <p>Everything above is a view on the <em>index</em>. The chain is what turns
   it into an instrument: put-call ratio for the balance of positioning, and
   where open interest actually sits for the strike worth looking at. Without
   this step the output would be a direction with nothing to trade.</p>
  <p>When live chain data is available the tool also tracks the real premium
   (LTP) of that strike and gives it its own three premium-based targets, so
   the number you watch is the one you would actually pay.</p>
 </section>

 <section>
  <h2>5. Targets, stop, and the reward-to-risk gate</h2>
  <p>Nothing here is a round number of points. Targets and the stop are
   multiples of ATR, so they widen on Bank Nifty and tighten on a quiet Nifty
   without anything being re-tuned per index.</p>
  <table class="tbl">
   <tr><th>Level</th><th>Derived from</th><th></th></tr>
   <tr><td>T1 / T2 / T3</td>
    <td><code>{_cfg("REACH_FRACTIONS", "[0.4, 0.7, 1.0]")}</code> of the room to run</td>
    <td>the room is how far the market can plausibly travel today &mdash; the
     option market&rsquo;s expected move, the open-interest walls and how much
     of a normal day&rsquo;s range is left, whichever is tightest. A ticket
     closes at <b>{_cfg("EXIT_AT_TARGET", "T2")}</b> or the stop; the other
     tiers tick as the move develops</td></tr>
   <tr><td>Stop</td>
    <td>clamped to <code>{_cfg("MIN_RISK_ATR_MULT", 0.5)}</code>&ndash;<code>{_cfg("MAX_RISK_ATR_MULT", 2.0)}</code> &times; ATR</td>
    <td>a floor so it is not inside the noise, a ceiling so one trade cannot
     be arbitrarily expensive</td></tr>
   <tr><td>The gate</td>
    <td>reach &divide; risk must clear <code>{_cfg("MIN_REACH_TO_RISK", 0.6)}</code></td>
    <td>below it the setup is marked <b>not worth it</b> and never becomes a
     ticket</td></tr>
   <tr><td>The ticket gate</td>
    <td>room to run &divide; stop distance must reach
     <code>{_esc(config.min_reward_risk_t3("NIFTY"))}</code> on the Indian indices,
     <code>{_esc(config.min_reward_risk_t3("BTC"))}</code> on crypto</td>
    <td>if the market cannot even travel as far as the stop, the trade is not
     worth its risk &mdash; it would have to win well over half the time just
     to stand still. The Indian figure comes from a six-year sweep of the
     rules&rsquo; own settings (4 Dec 2026), where a higher bar was the one
     setting that lost less on all four indices in both periods; crypto&rsquo;s
     is the user&rsquo;s own choice</td></tr>
  </table>
  <p>ATR length is <code>{_cfg("ATR_LENGTH", 14)}</code>. Reach is estimated
   before anything is issued, which is the point — a gate applied afterwards
   would be a report, not a brake.</p>
  <p>{_stop_plan_text()}{_early_exit_text()}{_time_breakeven_text()}</p>
 </section>

 <section>
  <h2>6. A signal is not a ticket</h2>
  <p>The screen can show a direction at full confidence and still issue
   nothing, and it names the rule that is holding it rather than asserting a
   generic reason. These are the things that sit in the gap.</p>
  <table class="tbl">
   <tr><th>Badge</th><th>What is actually happening</th></tr>
   <tr><td>CONFIRMING</td><td>the direction has to hold for
    <code>{_cfg("SIGNAL_CONFIRM_SECONDS", 120)}</code> seconds
    (<code>{_cfg("SIGNAL_CONFIRM_TICKS", 4)}</code> ticks) before anything is
    issued</td></tr>
   <tr><td>COOLDOWN</td><td>a second ticket the same way on an index waits
    <code>{_cfg("REENTRY_COOLDOWN_MIN", 20)}</code> minutes after its last entry
    or exit, so a stop-out is not bought straight back. A gap between any two
    tickets can also be set, currently
    <code>{_cfg("MIN_MINUTES_BETWEEN_TICKETS", 0)}</code> minutes.
    <b>Skip cooldown</b> on the signal card lifts the wait once &mdash; every
    other check still applies, and the ticket is marked in the trade
    log</td></tr>
   <tr><td>POSITION OPEN</td><td>a ticket is already running on this index and
    is left alone</td></tr>
   <tr><td>ALREADY TAKEN</td><td>this index was ticketed in this direction
    today and re-entry is off</td></tr>
   <tr><td>DAY LIMIT</td><td>the daily brake — at most
    <code>{_cfg("MAX_TRADES_PER_DAY", 4)}</code> trades, at most
    <code>{_cfg("MAX_LOTS", 5)}</code> lots</td></tr>
   <tr><td>LOW REWARD</td><td>the room to run is shorter than the distance to
    the stop &mdash; not enough room for the trade to pay for its risk</td></tr>
   <tr><td>WIDE SPREAD</td><td>the contract&rsquo;s bid-ask spread is more than
    <code>{_cfg("MAX_SPREAD_PCT", 3.0)}%</code> of its price &mdash; buying at
    the offer and selling at the bid would give that up before the market
    moved. Index options are typically 0.2&ndash;0.4%; near-dated BTC options
    are often 8&ndash;18%, so on crypto the tool takes the nearest expiry whose
    spread is under the limit instead of simply the nearest one</td></tr>
   <tr><td>WATCH ONLY</td><td>the index is shown and explained but not
    ticketed. {_watch_only_text()}</td></tr>
   <tr><td>LOSS LIMIT</td><td>once you enter your capital, today&rsquo;s closed
    trades may lose at most <code>{_cfg("DAILY_LOSS_LIMIT_R", 3)}</code> times
    the risk per trade you chose (<code>{_cfg("RISK_PER_TRADE_PCT", 1.0)}%</code>
    by default); after that, no new tickets until tomorrow</td></tr>
  </table>
  <p><b>Sizing.</b> Enter your trading capital on the signal card and every
   signal and open ticket shows the money between entry and stop, what share of
   the account that is, and how many lots fit inside the risk per trade you
   picked. The lots are still yours to choose &mdash; and they are the lots a
   live order uses, if you switch live orders on for that index &mdash; but the
   number is in front of you before you do. BTC sizes in
   contracts of 0.001 BTC, Delta Exchange India&rsquo;s size, so a small account is not
   forced into a whole coin.</p>
  <p><b>Review.</b> The Review page reads your own finished tickets back &mdash;
   win rate, average per lot, profit factor, by index, by entry time, by
   expiry day &mdash; beside the backtest&rsquo;s figure for each, with the
   sample size and a range, so a fortnight of results is read as what it
   is.</p>
  <p>This distinction is worth the space. The screen used to print "a ticket is
   issued when the direction changes" whichever rule was holding, and that
   sentence is true for exactly one of those rows — the least common one.
   A 100%-confidence signal waiting out a cooldown read as though the tool
   disagreed with a screen full of agreement.</p>
 </section>

 <section>
  <h2>7. Once a ticket exists</h2>
  <p><b>The levels are frozen at entry.</b> Targets and the stop are computed
   once, from the ATR at that moment, and never recomputed while the trade is
   open. A stop that drifts with a moving average is a stop you cannot plan
   around and cannot honestly measure afterwards.</p>
  <p>Auto re-arm has its own floor of
   <code>{_cfg("REARM_MIN_SECONDS", 60)}</code> seconds. It is not a churn
   brake and is not meant to be tuned — it exists because a ticket whose stop
   is already breached would otherwise close and re-arm on the next evaluation,
   several times a second, until the chain refreshed.</p>
 </section>

 <section>
  <h2>When it runs</h2>
  <p>All times IST, read from the same config the server runs on.</p>
  <table class="tbl">
   <tr><th>From</th><th>Until</th><th>What happens</th></tr>
   {_first_rows()}
   <tr><td><code>{_cas_start()}</code></td><td><code>{_session_close()}</code></td>
    <td>still analysing, but <b>no new entry</b></td></tr>
   <tr><td><code>{_session_close()}</code></td><td>next morning</td>
    <td>nothing issued; the screen holds the closing numbers</td></tr>
  </table>
  <p>That middle row is NSE's closing auction, in force since 3 August
   2026. From <code>{_cas_start()}</code> every F&amp;O-eligible stock leaves
   continuous trading, so all of an index's constituents are in the auction
   at once, nothing prints, and <b>the index stops moving</b> until the
   closing prices publish around 15:35. Options carry on trading until
   <code>{_session_close()}</code>.</p>
  <p>Every reading on this page &mdash; the EMAs, MACD, RSI, VWAP, ADX, the
   trend box, the market map &mdash; is computed from the index. While the
   index is a held value they are held with it, so anything issued in that
   window would be built on a stopped input and priced on a live one.
   Nothing new is issued there. A ticket already open is still tracked on
   its own premium, which is genuinely live, and can still be closed.</p>
 </section>

 <section>
  <div class="callout warm reveal">
   <h3>Reading this page is not the same as it working</h3>
   <p>Every rule above is defensible on its own terms, and the whole of it was
    still measured negative after costs across three years. Coherent and
    profitable are different properties.
    <a href="/results">The measurement &rarr;</a></p>
  </div>
 </section>

 {_next(("/screen", "Next", "The screen, part by part"),
        ("/results", "Then", "What it measured"))}
</div></div>"""
    return shell("How it works", body, user=user, active="/how-it-works",
                 description=("The full rule set behind TradePicker: EMA stacking, "
                              "the ADX gate, MACD/RSI/VWAP votes, the option chain, "
                              "ATR-derived targets and the reward-to-risk gate."))


# ===========================================================================
# THE SCREEN
# ===========================================================================
def screen_page(user=None, record=None):
    body = _phead("The screen",
        "Every image below is the browser tool itself, captured at 2x from a "
        "live session against a real Zerodha feed, except the journal and AI "
        "desk ones - a sanitised demo account with invented round-number "
        "trades, said plainly in their own captions, so nothing real is on "
        "a public page. Nowhere else is anything a mockup. The account name, "
        "email and Zerodha client ID are masked on the rest and the "
        "owner-only Admin menu item is hidden; those are the only edits.") + f"""
<div class="wrap">
 <section class="first">
  <div class="narrow prose" style="margin-bottom:44px">
   <p>They were taken after the close, so the header reads Market closed and
    the day's total is zero. The market map is the one exception: after the
    close every member reads flat, so it is from an earlier live session. The signal, the levels and every indicator reading
    are the real ones from that session; nothing was put into a demo mode to be
    photographed.</p>
  </div>
  {_figure("board")}
  {_figure("chart")}
  {_figure("trend")}
  {_figure("map")}
  {_figure("why")}
  {_figure("journal")}
  {_figure("aidesk")}
  {_figure("full")}
  {_figure("phone")}
 </section>

 <section>
  <div class="narrow prose">
   <h2>How it is laid out</h2>
   <p>On a computer the sections sit in a rail down the left: Home and the
    Signal, then the chart, the option chain, the market map, market pulse,
    sector scope and momentum spikes, the analysis tabs, news and your record.
    Your account and the date your access renews are at the foot of the rail.
    On a phone the rail is a drawer behind the menu button at the top, and
    Home, Signal, Chart and the option chain sit in a bar along the bottom
    within reach of a thumb.</p>
   <p>The few things that are switches rather than places — index points
    against option premium, the lot count, whether the tool keeps running when
    the page is shut — sit beside what they affect instead of behind a menu.</p>

   <h2 style="margin-top:44px">Reading the signal board</h2>
   <table class="tbl">
    <tr><th>Part</th><th>What it is telling you</th></tr>
    <tr><td>Signal ticket</td><td>the call itself — BUY CE, BUY PE, or nothing.
     <code>OPEN</code> means it is live and tracked; <code>PREVIEW</code> means
       a direction exists but no ticket was issued. When something is holding
       the entry, the badge says which: <code>CONFIRMING</code>,
       <code>COOLDOWN</code>, <code>POSITION OPEN</code>, <code>DAY LIMIT</code>,
       <code>MARKET OPENING</code>, <code>CLOSING AUCTION</code> or
       <code>MARKET CLOSED</code>.</td></tr>
    <tr><td>Entry / Now</td><td>the premium at issue, and the premium now. The
     rupee figure beside them is that difference across your chosen lots.</td></tr>
    <tr><td>Reward : risk</td><td>how far the market has room to run, divided
     by the distance to the stop. Below the floor it never became a ticket at
     all. It is not what the exit pays &mdash; that is in the Risk and reward
     panel.</td></tr>
    <tr><td>T1 / T2 / T3</td><td>the three targets, each with how far price has
     travelled toward it — a check mark and a timestamp once reached.</td></tr>
    <tr><td>Stop</td><td>with the same progress bar, which is the one you
     actually want to be watching.</td></tr>
    <tr><td>The percentage beside each level</td><td>the chance of the index
     touching it before the 15:30 close (on Bitcoin, within the next 24 hours),
     from the option chain&rsquo;s implied volatility and calibrated against
     past trades. The chances overlap &mdash; a trade can touch a target and
     still hit the stop &mdash; so they do not add up to 100 and are not a win
     rate.</td></tr>
    <tr><td>Risk and reward</td><td>under the ladder: what the stop costs and
     what each target makes, in rupees at your lot count after Zerodha&rsquo;s
     charges, how many times the risk each target is, and the win rate the
     trade needs to break even.</td></tr>
    <tr><td>Skip cooldown</td><td>appears while a cooldown is the only thing
     holding a ticket. It lifts the wait once; every other check still has to
     pass, and a ticket issued that way is marked in the trade log.</td></tr>
    <tr><td>Holding overnight</td><td>in the last hour, an open ticket shows
     what carrying the position past the close would cost in time decay
     before the next session &mdash; three nights over a weekend &mdash; and
     what buying into the close did in a three-year test. The tool closes its
     own ticket at the bell.</td></tr>
    <tr><td>What if</td><td>on an open Nifty, Bank Nifty or Sensex ticket: the
     premium and the rupee change if the index moves 0.5% either way, if
     volatility falls 2 points, a day later with nothing moving, and with all
     three against the position at once. Repriced in full with the same model
     as the chain rather than estimated from delta and vega &mdash; an
     estimate, not a quote.</td></tr>
    <tr><td>Confidence</td><td>the dial, with every input that fed it listed
     underneath. A dash means that input abstained and was ignored rather than
     counted as neutral.</td></tr>
    <tr><td>Market trend</td><td>the plain-English label — RANGE-BOUND /
     CHOPPY, MODERATE DOWNTREND — with the ADX reading and how far price has
     actually displaced in ATR terms.</td></tr>
    <tr><td>Session</td><td>everything closed today, in order, with the running
     total split into booked and open.</td></tr>
   </table>

   <h2 style="margin-top:44px">Every section, and what it tells you</h2>
   <p>The Signal is where a trade is decided. The other sections are there to
    check it against: what the rest of the market is doing, what the options are
    pricing, and what has happened before. None of them issues a ticket.</p>

   <h3>Desk</h3>
   <table class="tbl">
    <tr><th>Section</th><th>What it shows</th></tr>
    <tr><td>Signal</td><td>The call itself &mdash; BUY CE, BUY PE or no trade &mdash; with
     its levels, the chance of reaching each, what the trade risks and pays, and every
     reason behind it. Described in full above.</td></tr>
    <tr><td>Journal</td><td>Your trading journal. A year of trading days as a heatmap
     coloured by each day&rsquo;s profit or loss; a month calendar with each day&rsquo;s
     P&amp;L and number of trades; and the statistics a journal is read for &mdash; win
     rate, profit factor, average win and loss, best and worst day, deepest drawdown and
     streaks, for the month or all time. Enter the trades you actually took, beside the
     tickets the tool issued, and keep a note for each day. Charges on index options are
     yours or estimated at Zerodha&rsquo;s rates, so it shows what was kept as well as what
     was made, and the tool&rsquo;s own tickets are set against the backtest.</td></tr>
   </table>

   <h3>Market</h3>
   <table class="tbl">
    <tr><th>Section</th><th>What it shows</th></tr>
    <tr><td>Chart</td><td>Fifteen-minute candles, or five-minute and daily, with the
     20 and 50 EMAs, a VWAP weighted by the index future&rsquo;s real volume, and
     RSI and MACD each in their own pane below &mdash; pinch or scroll to zoom,
     drag to pan, on a phone or a mouse alike. A live signal&rsquo;s T1, T2, T3
     and stop are drawn as lines. Beside it, today&rsquo;s range: where price
     sits between the day&rsquo;s low and high.</td></tr>
    <tr><td>Option chain</td><td>The option clock: how open interest changed at each
     strike within a time window you choose, read from the tool&rsquo;s own
     recording of the chain. It is change within the window, not OI added today
     &mdash; positions closing count as much as positions opening. Below it, the
     chain around the money: last price, bid, ask, spread and open interest for
     calls and puts.</td></tr>
    <tr><td>Market</td><td>The index mover: how many index points each member added
     or took away today, the five pushing hardest and the five dragging most.
     Then every member with its sector, weight and move.</td></tr>
    <tr><td>Market pulse</td><td>How many members are up against down, and four
     screens across them: members breaking a 10-day high or low, a 50-day high or
     low, trading on volume well above their 20-session average, and sitting
     nearest their 50-day extreme. On Bitcoin, which has no members, it reads
     open interest across the live option chain instead.</td></tr>
    <tr><td>Screener</td><td>Build your own screen over the Nifty, Bank Nifty and
     Sensex member stocks: RSI, CCI, Williams %R, moving averages (SMA, EMA, WMA),
     MACD, ADX, ATR, Parabolic SAR, Bollinger Bands and volume, on daily, weekly or monthly candles, compared with a
     number or with another indicator, now or a set number of bars ago &mdash;
     including a line crossing another. Start from a preset, change it, save your own.
     It shows which stocks match right now and the values that decided it; it does
     not say whether trading them makes money.</td></tr>
    <tr><td>Sector scope</td><td>The market map &mdash; every member sized by its
     weight and coloured by its move, so you can see whether an index is carried
     by two heavyweights or moving as a whole &mdash; and each sector&rsquo;s
     weighted move today.</td></tr>
    <tr><td>Momentum spikes</td><td>The members that moved most over the last five
     and ten minutes, with their volume against their own average for that time
     of day. After the close it shows the session&rsquo;s final minutes, and says
     so.</td></tr>
   </table>

   <h3>Analysis <small style="font-weight:500;color:var(--ink-3)">&middot; Indian indices only</small></h3>
   <table class="tbl">
    <tr><th>Section</th><th>What it shows</th></tr>
    <tr><td>Volatility</td><td>India VIX against the volatility the index actually
     delivered over 20 sessions. When implied sits above realised, options are
     expensive for the movement they are getting &mdash; that favours the seller
     and costs the buyer, and it says nothing about direction. Also: where VIX
     sits in its year, the expected move over a day, a week and to expiry, how
     often the index really stayed inside its one-day band, and a volatility cone
     ranking each window against its own year.</td></tr>
    <tr><td>Greeks &amp; IV</td><td>Implied volatility across the strikes &mdash; puts
     usually dearer than calls, because protection costs more than upside. The
     chain priced with delta, gamma, theta per day and vega, and where the
     chain&rsquo;s gamma is concentrated once weighted by open interest. It shows
     where that gamma sits, not who holds it: that is not visible from outside the
     exchange, so it is not claimed.</td></tr>
    <tr><td>Levels</td><td>Floor pivots &mdash; S2, S1, the pivot, R1, R2 &mdash;
     from the previous session&rsquo;s high, low and close, with ATR(14): the
     distance the index typically covers in a day, which is what a stop has to
     survive. And the opening range, with whether price has closed above, below
     or inside it.</td></tr>
    <tr><td>Internals</td><td>What the index members are doing underneath the index:
     how many are above their 20- and 50-day averages, advancing against
     declining, at new highs or lows, and the advance/decline line over 20
     sessions. An index can rise while most of its members fall; a falling line
     under a steady index means fewer names are carrying it.</td></tr>
    <tr><td>Relative strength</td><td>The members leading and lagging over the last
     20 sessions. In a falling market the leader can still be down &mdash; it is
     only falling least.</td></tr>
    <tr><td>Seasonality</td><td>The average move by weekday, with how often each day
     closed up, the spread and the number of sessions behind it. The spread is
     wider than every average in the table, which is the point: these are
     tendencies, not rules. And the opening gaps &mdash; how often the index opened
     up, down or flat, and by how much.</td></tr>
   </table>

   <h3>Research</h3>
   <table class="tbl">
    <tr><th>Section</th><th>What it shows</th></tr>
    <tr><td>News</td><td>Market headlines, gathered in one place so you can check
     whether a move has a reason before you trade against it.</td></tr>
    <tr><td>Record</td><td>A position calculator that turns your capital, your risk
     per trade, the entry and the stop into a lot count; a recap of the session;
     your track record &mdash; every ticket closed, wins and losses, from the
     trade file, with nothing left out; and &ldquo;Why&rdquo;, every input behind
     the current reading in full sentences.</td></tr>
   </table>
   <p>On Bitcoin the Chart, Option chain, Market pulse, Momentum spikes, News and
    Record work the same way; the index-member and India VIX sections do not
    apply to a market of one instrument, and are hidden rather than shown
    empty.</p>
  </div>
 </section>

 {_next(("/results", "Next", "What it measured"),
        ("/how-it-works", "Back", "How it works"))}
</div>"""
    return shell("The screen", body, user=user, active="/screen",
                   description=("Every part of the TradePicker screen, "
                                "captured from a live session: the signal "
                                "board, the chart, the market map and the "
                                "reasoning."))


# ===========================================================================
# RESULTS
# ===========================================================================
def results_page(user=None, record=None):
    # Figures from backtest_intraday.py and pro_study.py on 15-minute history
    # to 11 Sep 2026, and btst_study.py. From 29 Sep 2026 the headline and by-index
    # tables include time_breakeven_study.py's exit (see that file for the BTC
    # figures and the wait-time sweep). Re-run them before changing a number.
    body = _phead("What it measured",
        "The rule set on this site has been backtested, and the result is on its "
        "own page in the main navigation, with what it rests on and what it "
        "cannot show, rather than in small type at the bottom of another one.") + f"""
<div class="wrap"><div class="narrow prose">

 <section class="first">
  <div class="callout warm reveal">
   <h2 style="margin-top:0">A modelled result after costs &mdash; positive across all three indices in both periods.</h2>
   <p>The rules the tool runs today were replayed across three years of
    15-minute candles and every trade was priced as the option you would have
    bought, with Zerodha&rsquo;s charges and slippage taken off. Across all three
    indices they came out <b>positive after costs in the first two years and
    positive again in the held-out final year</b>: Nifty, Bank Nifty and Sensex
    all made money in both periods &mdash; Bank Nifty only since a stop that
    tightens to breakeven on a stalled trade was added 29 Sep 2026; before that
    it had been losing money in the held-out year since its weekly expiry
    ended. Read the next section before reading anything into that.</p>
   {_record_figs(record)}
  </div>
 </section>

 <section>
  <h2>Why it is not proven</h2>
  <ul>
   <li><b>The option prices are modelled.</b> Each trade is priced with
    Black-Scholes from India VIX, not from recorded option quotes, and
    volatility is held constant through the trade. Real fills, a widening spread
    and implied volatility falling after you buy all make real results worse.</li>
   <li><b>Expiry days still do disproportionately well.</b> Across the three
    indices, trades on a contract&rsquo;s own expiry day made &#8377;1,89,695
    per lot in the held-out year (360 trades, profit factor 1.77); every
    other day together made &#8377;2,62,601 (2,025 trades, 1.20) &mdash; both
    positive since the breakeven-on-a-stall exit was added 29 Sep 2026, but
    expiry day still earns roughly four times as much per trade. Expiry
    day is exactly where a constant-volatility model is least
    trustworthy.</li>
   <li><b>The held-out year is no longer clean.</b> Several of today&rsquo;s
    rules were chosen after the held-out year had been looked at &mdash; the
    reward-to-risk floor on 11 Sep 2026, and on 15 Sep 2026 dropping the
    opening-range break, trading Bank Nifty again and skipping entries into an
    RSI divergence, on 16 Sep giving a trend day more room to run and
    dropping the opening-range wait, on 17 Sep a faster trend measure, on
    27 Sep an early exit on a sustained reversal, and on 29 Sep a stop that
    tightens to breakeven on a stalled trade. A test you have used to
    choose rules is no longer an independent test of them.</li>
   <li><b>The drawdowns are large.</b> The worst run in the held-out year was
    &#8377;1,29,881 per lot, with the three indices&rsquo; trades taken in the
    order they happened. An account sized so that a drawdown like that is
    survivable is the only kind this should be run with.</li>
   <li><b>There is no long live record.</b> The trades this server has logged
    are a sample of weeks, not years.</li>
   <li><b>One input was measured inside the held-out year.</b> The VWAP vote
    weights each quarter-hour by how much the index futures usually trade then,
    measured from July to September 2026. With equal weights instead &mdash; no
    measurement at all &mdash; the held-out year made &#8377;14,044 less and the
    first two years &#8377;22,387 less, measured before the trend-day rule. Every other input the backtest decides
    with was checked, candle by candle, to be known at the moment of entry.</li>
  </ul>
 </section>

 <section>
  <h2>The two measurements</h2>
  <h3>The current rules, priced as options</h3>
  <p>Per lot, after Zerodha&rsquo;s charges and 0.25% slippage a side, on the
   contract the tool would have suggested with the exchange&rsquo;s real expiry
   dates. All three indices are traded: Nifty, Bank Nifty and Sensex.</p>
  <table class="tbl">
   <tr><th></th><th>Trades</th><th>Total per lot</th><th>Per trade</th><th>Profit factor</th><th>Worst drawdown</th></tr>
   <tr><td>First two years <small>(to 15 Aug 2025)</small></td><td>3,627</td><td>+&#8377;12,30,015</td><td>+&#8377;339</td><td>1.48</td><td>&#8377;83,630</td></tr>
   <tr><td>Held-out year <small>(15 Aug 2025 to 11 Sep 2026)</small></td><td>2,385</td><td>+&#8377;4,52,296</td><td>+&#8377;190</td><td>1.29</td><td>&#8377;1,29,881</td></tr>
  </table>
  <p>A profit factor of 1.29 means about &#8377;1.29 won for every &#8377;1 lost.
   A modest increase in real costs over the modelled ones would still take a real
   bite out of it.</p>
  <h3>By index</h3>
  <table class="tbl">
   <tr><th></th><th>First two years</th><th>PF</th><th>Held-out year</th><th>PF</th></tr>
   <tr><td>Nifty</td><td>+&#8377;4,24,337</td><td>1.58</td><td>+&#8377;1,43,094</td><td>1.28</td></tr>
   <tr><td>Bank Nifty</td><td>+&#8377;3,76,614</td><td>1.37</td><td>+&#8377;1,25,323</td><td>1.21</td></tr>
   <tr><td>Sensex</td><td>+&#8377;4,29,064</td><td>1.53</td><td>+&#8377;1,83,879</td><td>1.38</td></tr>
  </table>
  <p>Bank Nifty lost money under these rules, in the held-out year, every time
   this was measured before 29 Sep 2026 &mdash; since its weekly expiry ended
   in November 2024, every earlier version of the rules lost money on it in
   that year. It is traded because that was chosen on 15 Sep 2026, before the
   test supported it; the breakeven-on-a-stall exit is the first change that
   makes the test agree.</p>

  <h3>The raw signal, in index points</h3>
  <p>Every signal the engine produced on all three indices, before the
   reward floor, measured in index points
   against the stop and <b>before any cost</b>.</p>
  <table class="tbl">
   <tr><th></th><th>Signals</th><th>Reached T1</th><th>Reached T2</th><th>Reached T3</th><th>Stopped out</th><th>Average</th></tr>
   <tr><td>Nifty</td><td>2,185</td><td>34%</td><td>17%</td><td>10%</td><td>31%</td><td>+0.078R</td></tr>
   <tr><td>Bank Nifty</td><td>2,191</td><td>33%</td><td>17%</td><td>10%</td><td>30%</td><td>+0.020R</td></tr>
   <tr><td>Sensex</td><td>2,194</td><td>31%</td><td>17%</td><td>10%</td><td>32%</td><td>+0.056R</td></tr>
  </table>
  <p>About +0.05R a trade before costs across the three: the signal on its own
   is close to nothing. What the options test measures is that signal with its
   filters, its exit at T2 and the leverage of an option on the moves that do
   come &mdash; which is why the two can differ, and why the options result
   depends so heavily on its pricing assumptions.</p>
 </section>

 <section>
  <h2>What was tested and dropped</h2>
  <ul>
   <li><b>Buy today, sell tomorrow.</b> Buying an option into the close and
    selling it at the next morning&rsquo;s open lost money on all three indices
    in both periods &mdash; about &#8377;700 to &#8377;900 a trade per lot in the
    last year, mostly time decay and charges. Of 30 setup, side and index
    combinations, three passed both periods, about what chance produces across
    30 tries. It is not offered; an open ticket in the last hour instead shows
    what holding it overnight would cost.</li>
   <li><b>Other ideas, each pre-declared and tested the same way:</b> skipping
    expiry day, skipping days when VIX is above 20, skipping big opening gaps,
    rolling to the next expiry on expiry day, a two-hour time stop, taking half
    at T1, and moving the stop to breakeven after T1. None improved both periods,
    so none is used.</li>
   <li><b>Two more indicators, at their standard settings:</b> not buying once
    price has closed beyond its Bollinger Band (20, 2), and not buying when the
    Stochastic (14, 3) is already above 80 for a call or below 20 for a put.
    The Bollinger filter made more in the held-out year and cut the drawdown,
    but made &#8377;64,909 less in the first two years; the Stochastic filter
    made far less in both. Neither beat the current rules in both periods, so
    neither is used &mdash; and neither was re-tuned to make it pass.</li>
   <li><b>Three ideas from trading-skill checklists, 15 Sep 2026:</b> a stop that
    trails 1x ATR behind the best price once T1 is reached made less in both
    periods; requiring the 1-hour trend to agree made more in the first two years
    and less in the held-out one. Neither is used. Skipping an entry that runs
    into an RSI divergence &mdash; a new closing high or low that RSI does not
    confirm &mdash; made more in both periods, and is now a rule.</li>
   <li><b>One ticket per direction across the indices.</b> Nifty, Bank Nifty and
    Sensex move together, so a second ticket the same way is close to the same bet
    twice. Holding back a new ticket while another index had one open in the same
    direction made less in both periods, so it is not used.</li>
   <li><b>More room to run on a trend day.</b> The room a trade needs is what is
    left of a normal day's range; on 15 Sep 2026 every index had used all of it by
    10:30 and went on to travel two and a half to three times it, while the tool
    held its signals for "low reward". Once a day has used its normal range and
    price is still near that day's extreme, the room that way is now one more
    normal day's range. It made more in both periods and on every index, and is
    now a rule.</li>
   <li><b>Two controls meant to cut the drawdown.</b> A circuit breaker that paper-traded
    once the strategy was &#8377;1,00,000 below its high, until it had recovered to
    within &#8377;50,000, cut the held-out year&rsquo;s worst drawdown from
    &#8377;4,80,832 to &#8377;1,80,995 &mdash; measured against the rules as they stood
    that morning, which still waited out the opening range &mdash; but in the first two years it sat out
    recoveries and made both profit and drawdown worse. Halving size when India VIX
    was in the top quarter of its year made profit per unit of drawdown worse in both
    periods. Neither is used.</li>
   <li><b>Trading from 09:15, and a lower reward floor.</b> Two changes meant to
    produce more trades. Dropping the wait for the 09:15&ndash;09:45 opening range
    made &#8377;55,233 less in the first two years and &#8377;63,905 more in the
    held-out year, with a drawdown &#8377;54,804 shallower &mdash; mixed, and worth
    only 138 extra trades out of 6,158, because the gap between entries and the
    daily cap refill the day anyway. <b>It is in use from 16 Sep 2026</b>, chosen
    knowing it fails the &ldquo;better in both periods&rdquo; test. Asking a target of
    only 0.7&times; the stop instead of 1&times; did add trades &mdash; 404 of them
    &mdash; and made &#8377;75,136 more in the first two years, but turned the
    held-out year down to &#8377;61,958 with the deepest drawdown of the four
    versions tested, &#8377;5,31,939. It is not used.</li>
   <li><b>A faster trend measure.</b> ADX averages its trend reading over 14
    fifteen-minute candles, so on 17 Sep 2026 it sat at 12&ndash;15 while Nifty
    rallied from the open. Keeping the buying and selling pressure over 14
    candles but averaging the trend reading over 3 made &#8377;1,17,292 more in the
    first two years and &#8377;42,603 more in the held-out year, on fewer trades,
    with a shallower worst drawdown in both (&#8377;4,26,028 to &#8377;3,00,843 in the
    held-out year). Most of that is Bank Nifty losing less; on Nifty and Sensex
    alone it made slightly less, with a shallower drawdown. <b>In use from 17 Sep
    2026</b>, on the Indian indices only &mdash; Bitcoin was not tested with it.
    ADX over 7 candles also beat the old measure, but on many more trades and a
    deeper drawdown in the first two years; it is not used.</li>
   <li><b>An early exit on a sustained reversal.</b> While a ticket is open,
    the opposite direction has to hold for the same confirmation a fresh entry
    itself needs before the ticket closes early, instead of riding out to its
    target or stop. Replayed on the rules&rsquo; own real entry gates rather
    than an older, stale copy of them: 328 of 6,012 trades exited earlier than
    holding to target or stop would have, for &#8377;9,266 more in the first
    two years and &#8377;27,755 more in the held-out year, with the held-out
    drawdown &#8377;14,666 shallower. <b>In use from 27 Sep 2026.</b></li>
   <li><b>Waiting before moving the stop up to T1.</b> The stop then moved
    to T1 the instant price first reached it. Delaying that
    by 15 minutes to 3 hours, so a pullback right after T1 gets some room, was
    tested against the instant version and against never moving the stop at
    all: every delay tried did worse than both. The instant version wins
    because it locks in T1 before a genuine reversal has any distance to
    travel back toward the original, farther stop; a delay only gives that
    reversal room to do so. Tested and measured 28 Sep 2026, not used &mdash;
    the stop kept moving to T1 instantly (since 4 Dec 2026 T1 moves it to the
    entry price instead; see how-it-works).</li>
   <li><b>Which target the ticket exits at.</b> Tickets exit at T2 today. Priced
    the same way, on the same entries, T3 came out ahead of T2 on every
    measure in both periods &mdash; more total, a better profit factor, and a
    shallower drawdown &mdash; while T1 alone was underwater in the held-out
    year. Measured 28 Sep 2026; the exit target has not been changed while
    this is looked at further.</li>
   <li><b>A candlestick pattern filter.</b> Requiring the entry bar to also show
    a Hammer, Shooting Star or Engulfing pattern &mdash; the standard shapes,
    not swept or re-tuned &mdash; kept only 1,614 of 6,024 entries that already
    clear today&rsquo;s real gates (27%), and the ones it kept did worse, not
    better: profit factor 1.17 to 1.03 in the first two years, and a net loss
    in the held-out year (&minus;&#8377;41,122 against the rules&rsquo; own
    +&#8377;2,24,975). Not used.</li>
   <li><b>Gann Square of Nine levels, and a volume-weighted momentum read.</b>
    Re-measured against today&rsquo;s real entry gates after an earlier run of
    this test had used an older, superseded approximation of them. Skipping an
    entry with a Gann level closer than the stop kept only 8% of entries and
    lost money outright, in both periods; only taking one with a level just
    behind the entry kept 63% and cut the held-out year&rsquo;s worst drawdown
    by a third, but still made less than the rules alone in both periods.
    Neither is used. The volume read still cannot be measured on the Indian
    indices &mdash; there is no futures volume history to read it from.</li>
   <li><b>A veto for a &ldquo;stalled&rdquo; trend.</b> The market-trend panel
    already says when ADX reads a trend but price has not actually moved
    &mdash; &ldquo;STALLED &mdash; GOING NOWHERE.&rdquo; The entry rules never
    read that: their own trend gate is a bare ADX threshold. Carrying the
    same displacement check over as an entry veto was tested at the trend
    panel&rsquo;s own threshold and swept across a wide range either side of
    it: every threshold tried, from half an ATR to twice one, lost money in
    the held-out year &mdash; most gained in the first two, the tightest
    setting lost in both. Priced the trades it would have removed on their
    own: in the first two years they were genuine losers (37.9% win rate
    against 43.7% for the rest), but in the held-out year they were
    statistically ordinary trades (44.1% against 44.3%) &mdash; the same rule
    meant something real in one period and nothing in the other. Not
    used.</li>
   <li><b>A stop that tightens to breakeven if a trade goes nowhere.</b> The
    stop already moves to breakeven once T1 is reached (see how-it-works);
    this is the untested other half &mdash; if T1 is <i>not</i> reached
    within two hours of entry, the stop tightens to breakeven and never
    loosens again, without closing the trade the way a fixed time stop
    (tested and dropped earlier) does. Priced on the same entries as the
    rules already run, only the exit differs: it roughly doubled profit and
    roughly halved the worst drawdown, in <i>both</i> periods. Swept from 30
    minutes to 10 hours to check it was not a fluke of one setting &mdash;
    every value tried beat the rules in both periods too, a smooth curve
    rather than a spike at one lucky number. Also measured on Bitcoin, with
    the same kind of gain and a drawdown cut of roughly three-quarters in
    both periods, using the technical signal as a stand-in for the AI
    desk&rsquo;s own entries &mdash; which would need real, paid model calls
    against three years of history to replay exactly. <b>In use from 29 Sep
    2026, on the Indian indices and Bitcoin alike.</b></li>
  </ul>
 </section>

 <section>
  <h2>What the test could not do</h2>
  <ul>
   <li><b>Fill you at the price on the screen.</b> Index options move in ticks
    and spreads, and the spread is where a marginal edge goes to die.</li>
   <li><b>Know your slippage.</b> Lot size, time of day and how far out of the
    money the strike sits all change it, and none of them are constant.</li>
   <li><b>Model your own behaviour.</b> A backtest takes every signal. Nobody
    does. Whether that helps or hurts is not something the test can say.</li>
   <li><b>Predict a regime it never saw.</b> Three years is three years of
    particular markets, not of all markets.</li>
  </ul>
 </section>

 <section>
  <h2>Why publish it</h2>
  <p>Because a rule set you can inspect and measure is worth more than a tip
   you cannot. Everything on <a href="/how-it-works">the how-it-works page</a>
   is checkable line by line, the code is in one place with the reasoning
   written beside it, and this page exists so that the measurement &mdash; and
   everything that weakens it &mdash; is as easy to find as the screenshots.</p>
  <p>The useful version of this tool is as a <b>second opinion you can
   interrogate</b>: a fast, consistent read of what the indicators say, and an
   explicit statement when a setup does not clear its own bar. Whether it makes
   money is not settled by a backtest on modelled prices, and it is not claimed
   here.</p>
  <p>Treat everything here as something to <b>examine</b>, never as something
   to act on. Options can lose their entire value.</p>
 </section>

 <section>
  <h2>How the live record is kept</h2>
  <p>Every ticket this server issues is written to a trade file when it closes,
   whichever way it went, with the targets and stop that were frozen at entry.
   The live figures shown with the measurement are computed from that file
   &mdash; there is no separate curated list, and nothing is excluded for having
   been a bad day.</p>
  <p>A live record of a few dozen trades is a sample. It is shown because
   hiding it would be worse, not because it settles anything.</p>
 </section>

 {_next(("/security", "Next", "Security and privacy"),
        ("/disclaimer", "Also", "The full disclaimer"))}
</div></div>"""
    return shell("What it measured", body, user=user, active="/results",
                 description=("The backtest behind TradePicker: the current rules priced "
                              "as options after costs over three years - a modelled "
                              "edge, with what it rests on and what it cannot "
                              "show."))


# ===========================================================================
# SECURITY
# ===========================================================================
def security_page(user=None, record=None):
    https = (config.WEB_PUBLIC_URL or "").startswith("https://")
    https_note = ("" if https else """
   <div class="callout warm" style="margin:26px 0">
    <h3 style="margin-top:0">This server is not currently on HTTPS</h3>
    <p>Everything below about hashing and tokens is still true, but without
     TLS the password you type travels in the clear on the way here. Do not
     use a password you use anywhere else until that is fixed, and do not use
     this over public wifi.</p></div>""")
    body = _phead("Security and privacy",
        "A password file is the one part of a project like this that can hurt "
        "people who are not its author. People reuse passwords, and a broker "
        "token can do more than read. So this page says exactly what is "
        "stored and what never leaves the server.") + f"""
<div class="wrap"><div class="narrow prose">

 <section class="first">
  {https_note}
  <h2>Your password</h2>
  <ul>
   <li>Stored as <b>PBKDF2-HMAC-SHA256 at 600,000 iterations</b> with a
    16-byte random salt per account. Slow on purpose — that is the entire
    point of a password hash.</li>
   <li>Compared with a constant-time comparison, so a timing difference cannot
    be used to guess it a byte at a time.</li>
   <li>Login says <em>the same thing</em> for "no such account" and "wrong
    password", and takes the same time either way. Different messages let
    anyone harvest a list of the real users of a site.</li>
   <li>Failed attempts are rate-limited per email <em>and</em> per IP address.</li>
   <li>Minimum length {accounts.MIN_PASSWORD} characters, because length
    beats complexity rules. A short phrase is stronger than a short
    scramble.</li>
  </ul>
  <p>There is <b>no email-based password reset</b>. That needs a mail service,
   and a half-built reset flow is a way in rather than a feature. Until one
   exists, a locked-out account is reset by the owner, by hand — which also
   signs out every session that account had.</p>
 </section>

 <section>
  <h2>Your session</h2>
  <ul>
   <li>The session token is 32 random bytes, and only its <b>hash</b> is
    stored. Someone who reads the user file still cannot impersonate a
    logged-in user with it.</li>
   <li>The cookie is <code>HttpOnly</code>, so no script can read it, and
    <code>SameSite=Lax</code>, so it is not sent from another site. Over HTTPS
    it is also marked <code>Secure</code>.</li>
   <li>Sessions expire after two weeks, and expired ones are pruned rather
    than left lying in the file.</li>
   <li>Changing a password or disabling an account kills every session that
    account had, immediately.</li>
  </ul>
 </section>

 <section>
  <h2>Your Zerodha connection</h2>
  <p>This is the part that deserves the most care, because a Kite access token
   can read positions and place orders.</p>
  <ul>
   <li><b>Orders are placed only if you switch live orders on</b>, one Indian
    index at a time &mdash; off by default. Then each ticket on that index is
    bought for you, intraday only, with a stop-loss order at Zerodha and a sell
    at the exit target or 15:20. The token can place orders, which is exactly why
    it is treated as a credential rather than as a setting.</li>
   <li>It is stored only in the server's user file — the same file as the
    password hashes, written with owner-only permissions.</li>
   <li>It is <b>never rendered into a page, never logged, and never sent to a
    browser.</b> The connect screen shows your Zerodha user id and the time you
    connected; it does not show the token.</li>
   <li>It is deleted with your account. Token and user live in the same record
    specifically so that one cannot outlive the other.</li>
   <li>You can disconnect at any time from <a href="/connect">the connect
    page</a>, and revoke this app from Zerodha's own side independently.</li>
   <li>It dies every morning regardless. Zerodha clears every access token
    between about 05:00 and 07:30 IST, whenever it was issued.</li>
  </ul>
  <p>Your session is used only for your own data. Signals are computed under
   your token, on a feed that starts when you open the page and stops a few
   minutes after you close it — so nobody else's activity touches your rate
   limit, and yours does not touch theirs.</p>
 </section>

 <section>
  <h2>What is stored, in full</h2>
  <table class="tbl">
   <tr><th>Item</th><th>Where</th><th>Note</th></tr>
   <tr><td>Email</td><td>user file</td><td>your identifier, nothing else</td></tr>
   <tr><td>Password hash</td><td>user file</td><td>PBKDF2, salted, never
    reversible</td></tr>
   <tr><td>Session hashes</td><td>user file</td><td>expire after two
    weeks</td></tr>
   <tr><td>Kite access token</td><td>user file</td><td>dies each morning;
    deleted with the account</td></tr>
   <tr><td>Kite user id</td><td>user file</td><td>so the connect page can say
    which Zerodha login this is</td></tr>
   <tr><td>Delta Exchange API key and secret</td><td>user file</td><td>only if
    you add them, for live Bitcoin orders; checked against Delta before they
    are kept; removed with one click, and with the account</td></tr>
   <tr><td>Created / last login</td><td>user file</td><td>so the owner can see
    a dormant account</td></tr>
   <tr><td>Closed trades</td><td>trade file</td><td>the tickets this server
    issued, not tied to a person</td></tr>
  </table>
  <p>There is no analytics, no third-party script, and nothing is loaded from
   another domain — with one exception you open by hand: the TradingView tab
   shows TradingView&rsquo;s own chart page in a frame, from tradingview.com,
   only when you open that tab, and nothing on it is read by this tool. The
   pages you are reading declare a content security policy that forbids
   everything else. No payment details are collected anywhere, because nothing
   here is sold.</p>
 </section>

 <section>
  <h2>What the owner can do</h2>
  <p>Being honest about this matters more than sounding reassuring. Whoever
   runs this server can create accounts, disable them, delete them, and set a
   new password on one — that last one being how a locked-out user gets back
   in, since there is no email reset. They can also read the file those things
   live in.</p>
  <p>They cannot read your password, because it is not stored. They can, in
   principle, read your stored Kite token off the server, which is the honest
   reason to treat "who runs this server" as a question worth asking before
   connecting a broker account to it — here or anywhere else.</p>
 </section>

 {_next(("/access", "Next", "How access works"),
        ("/faq", "Then", "Questions"))}
</div></div>"""
    return shell("Security and privacy", body, user=user, active="/security",
                 description=("How TradePicker stores passwords, sessions and "
                              "Zerodha tokens — and what never leaves the server."))


# ===========================================================================
# ACCESS
# ===========================================================================
def kite_form_svg(callback):
    """The Kite Connect app form, drawn as a diagram rather than photographed.

    A screenshot would be better and there is not going to be one: reaching
    that form means signing in to somebody's live broker account, and this
    guide is not worth doing that for. So it is drawn - deliberately in this
    site's own palette and labelled a diagram, because a drawing dressed up as
    a screenshot of a page it is not would be worse than either.

    The field names are the ones on the form. The value that actually matters
    is the redirect URL, which is rendered from this server's own config, so
    the page cannot drift from the address the callback is really served at.
    """
    shown = _esc(callback or "https://your-server/kite/callback")
    return f"""
<figure class="diagram reveal">
 <svg viewBox="0 0 720 300" role="img"
      aria-label="Diagram of the Kite Connect create-app form: app name, redirect
      URL, postback URL and description, with the redirect URL highlighted.">
  <rect x="8" y="8" width="704" height="284" rx="6"
        fill="var(--sunken)" stroke="var(--bd)"/>
  <text x="30" y="42" fill="var(--ink-2)" font-size="12"
        font-weight="700" letter-spacing="1.2">CREATE NEW APP &mdash; DIAGRAM, NOT A SCREENSHOT</text>

  <text x="30" y="80" fill="var(--ink-3)" font-size="12">Type</text>
  <rect x="30" y="88" width="300" height="30" rx="4"
        fill="var(--raised)" stroke="var(--bd)"/>
  <text x="42" y="108" fill="var(--ink)" font-size="13">Connect</text>

  <text x="30" y="140" fill="var(--ink-3)" font-size="12">App name</text>
  <rect x="30" y="148" width="300" height="30" rx="4"
        fill="var(--raised)" stroke="var(--bd)"/>
  <text x="42" y="168" fill="var(--ink)" font-size="13">anything you like</text>

  <text x="30" y="200" fill="var(--ink-3)" font-size="12">Redirect URL &mdash; the one that has to match</text>
  <rect x="30" y="208" width="660" height="32" rx="4"
        fill="rgba(77,148,232,.10)" stroke="var(--accent)"/>
  <text x="42" y="229" fill="var(--ink)" font-size="12.5"
        font-family="ui-monospace,SFMono-Regular,Menlo,monospace">{shown}</text>

  <text x="30" y="266" fill="var(--ink-3)" font-size="12">Postback URL</text>
  <rect x="150" y="252" width="180" height="26" rx="4"
        fill="var(--raised)" stroke="var(--bd-soft)"/>
  <text x="162" y="270" fill="var(--ink-3)" font-size="12.5">leave it empty</text>
 </svg>
 <figcaption><b>The form, as a diagram</b>Only the redirect URL has to be exact.
  Zerodha allows one per app, and if it does not match this server character for
  character the login returns you to the wrong place and the connection
  fails.</figcaption>
</figure>
"""


def kite_page(user=None, record=None):
    cta = ('<a class="btn" href="/connect">Your Zerodha connection</a>' if user
           else '<a class="btn" href="/login">Log in</a>')
    callback = config.web_callback_url()
    cb = _esc(callback or "https://your-server/kite/callback")
    body = _phead("Connecting Zerodha",
        "Two different jobs that are easy to confuse: the owner sets up one "
        "Kite Connect app, once. Everyone else connects their own Zerodha "
        "account to it, every trading day.") + f"""
<div class="wrap"><div class="narrow prose">

 <section class="first">
  <div class="callout warm reveal">
   <h3 style="margin-top:0">Which half do you need?</h3>
   <p>If you were given an account here and want to start seeing signals, you
    want <a href="#connecting">part two</a>. Part one is done once, by whoever
    runs the server, and is already done on this one.</p>
  </div>
 </section>

 <section>
  <p class="kicker">Part one &mdash; the owner, once</p>
  <h2>Creating the Kite Connect app</h2>
  <p>Kite Connect is the API side of Zerodha and is billed separately from a
   trading account.</p>

  <h3>The free plan is the wrong one</h3>
  <p>Zerodha offers two, and the split is unlucky for a tool like this one:</p>
  <table class="tbl">
   <tr><th>Plan</th><th>Includes</th><th>This tool</th></tr>
   <tr><td><b>Personal</b><br><span class="mut">free</span></td>
    <td>orders, GTT, alerts, margins, portfolio</td>
    <td>uses none of it &mdash; no order is ever placed</td></tr>
   <tr><td><b>Connect</b><br><span class="mut">&#8377;500 / month</span></td>
    <td>live streaming quotes and historical candles</td>
    <td>uses only this</td></tr>
  </table>
  <p>So the free plan gives you everything this tool never touches, and the one
   thing it needs &mdash; price data &mdash; is the paid side. On the free plan
   the tool signs in perfectly and then shows no candles, which reads like a
   broken connection rather than a missing subscription.</p>
  <p>Historical data used to be a second charge on top of that. It is bundled
   now, so one Connect subscription covers both the streaming and the
   candles.</p>
  <p class="mut" style="font-size:14px">Figures checked September 2026 against
   <span class="mono">zerodha.com/products/api</span>. They have moved twice in
   two years &mdash; &#8377;2,000 plus &#8377;2,000 for data, then &#8377;2,000
   bundled, now &#8377;500 &mdash; so read them there rather than here.</p>

  <div class="callout warm reveal">
   <h3 style="margin-top:0">Before you let anyone else connect</h3>
   <p>Kite Connect is issued for <b>personal use, one Zerodha account</b>, by
    default. Letting other people connect their own Zerodha accounts through
    your app is multi-user access, and Zerodha grants that on request rather
    than automatically &mdash; you write to
    <span class="mono">kiteconnect@zerodha.com</span>, and for anything offered
    to other clients they will talk to you about compliance and, depending on
    what you are running, a SEBI audit.</p>
   <p>Running it for yourself needs none of that. Running it for a group is a
    conversation with Zerodha first rather than afterwards. It is their rule
    and a SEBI one, and it is not something this software can grant you.</p>
  </div>

  <ol class="steps reveal">
   <li><h3>Create an app</h3>
    <p>At <span class="mono">developers.kite.trade/apps</span>, create a new
     app of type <b>Connect</b>. The name is yours to choose.</p></li>
   <li><h3>Set the redirect URL, exactly</h3>
    <p>This is the only field that has to be right to the character:</p>
    <p><span class="mono">{cb}</span></p>
    <p>Zerodha allows <b>one</b> redirect URL per app. It is where their login
     sends the browser back to, so if it does not match this server the
     connection fails at the last step with no useful message. Leave the
     postback URL empty &mdash; nothing here listens for one.</p></li>
   <li><h3>Copy the API key and secret into the server</h3>
    <p>They go in the server's environment as
     <span class="mono">KITE_API_KEY</span> and
     <span class="mono">KITE_API_SECRET</span>, and the server is restarted so
     it reads them. They belong to the app, not to any one person &mdash;
     every user connects their own Zerodha account through this same app.</p>
    <p>The secret is what lets a request token be exchanged for a session. It
     stays on the server; it is never rendered into a page.</p></li>
  </ol>
  {kite_form_svg(callback)}
 </section>

 <section id="connecting">
  <p class="kicker">Part two &mdash; you, each trading day</p>
  <h2>Connecting your account</h2>
  <ol class="steps reveal">
   <li><h3>Log in here</h3>
    <p>With the email and password the owner gave you. There is no sign-up
     form and no email reset. <a href="/access">How access works.</a></p></li>
   <li><h3>Press Connect Zerodha</h3>
    <p>In the header, or from the notice the tool shows when it has no token.
     It sends you to Zerodha's own login page.</p></li>
   <li><h3>Log in to Zerodha and approve</h3>
    <p>Your Zerodha password and 2FA are typed on Zerodha's page, not on this
     one. This site never sees them. Zerodha then sends your browser back to
     the redirect URL above with a one-time request token, which the server
     exchanges for a session using the app secret.</p></li>
   <li><h3>You land back here, connected</h3>
    <p>The connection page names the Zerodha user the session belongs to and
     when it was issued. From then on the candles and the option chain are read
     under your own Kite session.</p></li>
  </ol>
  {_figure("login")}
  {_figure("connect")}
 </section>

 <section>
  <h2>Why this is a daily step</h2>
  <p>Zerodha clears every access token early each morning, between about 05:00 and 07:30 IST,
   whenever it was issued. That is their rule, not a choice made here, and no
   amount of uptime on this server avoids it: reconnecting needs your password
   and your second factor, which only you have.</p>
  <p>So the honest shape of a trading day is: the server has been running all
   night, and you still press Connect Zerodha once before the open. Until you
   do, the tool loads and shows you nothing live &mdash; and if you have asked
   it to <b>run all session</b>, it deliberately does not start either, because
   a feed with no token is a loop logging failures.</p>
 </section>

 <section>
  <h2>What the connection allows</h2>
  <table class="tbl">
   <tr><th>It can</th><th>It cannot</th></tr>
   <tr><td>read index candles</td><td>place an order</td></tr>
   <tr><td>read the option chain</td><td>modify or cancel an order</td></tr>
   <tr><td>stream live prices</td><td>move funds</td></tr>
   <tr><td>read your Zerodha user id and name, to show you which account is
    connected</td><td>see your Zerodha password &mdash; you type it on
    Zerodha's page</td></tr>
  </table>
  <p>The token is stored on the server only, is never rendered into a page or
   written to a log, and is deleted with your account. You can disconnect at
   any time from the connection page, or revoke the app from Zerodha's side.
   <a href="/security">What is stored, in full.</a></p>
 </section>

 <section>
  <h2>When it will not connect</h2>
  <table class="tbl">
   <tr><th>What you see</th><th>Usually</th></tr>
   <tr><td>Zerodha returns you to a page that will not load</td><td>the
    redirect URL on the app does not match this server</td></tr>
   <tr><td>&ldquo;The site owner needs to set KITE_API_KEY&rdquo;</td><td>the
    server has no app credentials yet &mdash; part one is not done</td></tr>
   <tr><td>Connected yesterday, nothing today</td><td>the early-morning (about 05:00 to 07:30 IST)
    clear-out; press Connect Zerodha again</td></tr>
   <tr><td>Connects, then says the feed is down</td><td>the Kite Connect
    subscription or the historical-data permission has lapsed</td></tr>
  </table>
 </section>

 <div class="cta">{cta}
  <a class="btn ghost" href="/security">What is stored</a></div>

 {_next(("/access", "Access", "How accounts are created"),
        ("/security", "Security", "What is kept, and where"))}

</div></div>
"""
    return shell("Connecting Zerodha", body, user=user, active="/kite",
                 description="How to set up a Kite Connect app and connect a "
                             "Zerodha account to the TradePicker.")


def access_page(user=None, record=None):
    cta = ('<a class="btn" href="/app">Open the tool</a>' if user
           else '<a class="btn" href="/login">Log in</a>')
    open_signup = bool(config.WEB_ALLOW_SIGNUP)
    body = _phead("How access works",
        "Accounts here are created by the owner, not by signing up. It is a "
        "smaller, slower door on purpose." if not open_signup else
        "This server currently allows visitors to create their own "
        "accounts.") + f"""
<div class="wrap"><div class="narrow prose">

 <section class="first">
  <ol class="steps reveal">
   <li><h3>The owner creates your account</h3>
    <p>You are given an email and a password.
     {"There is no public sign-up form on this server — if you should have access and do not, ask the person running it."
      if not open_signup else
      "This server also has open registration, so you can create one yourself."}</p>
    <p>There is no email-based reset either, so a forgotten password is reset
     by the owner by hand — which signs out every session that account
     had.</p></li>
   <li><h3>You log in</h3>
    <p>Your password becomes a PBKDF2-SHA256 hash at 600,000 iterations with
     its own salt, and your session becomes a random token of which only the
     hash is kept. <a href="/security">The details are on the security
     page.</a></p></li>
   <li><h3>You connect your own Zerodha account</h3>
    <p>One click, Zerodha's own login page, and the session that comes back is
     filed against your account and used only for your data. This site never
     sees your Zerodha password — you type it on Zerodha's page, not on
     this one.</p>
    <p>Zerodha clears every access token early each morning, between about 05:00 and 07:30 IST
     regardless of when it was issued. That makes this a once-a-morning step
     rather than a once-ever one. Their rule, not this tool's.</p></li>
   <li><h3>The signals compute under your session</h3>
    <p>Your feed starts when you open the tool and stops a few minutes after
     you close it. Nobody else's activity touches your rate limit, and yours
     does not touch theirs.</p></li>
  </ol>
 </section>

 <section>
  <h2>What you need before you start</h2>
  <table class="tbl">
   <tr><th>You need</th><th>Why</th></tr>
   <tr><td>An account here</td><td>created by the owner; the login gates
    everything except these public pages</td></tr>
   <tr><td>A Zerodha account</td><td>the candles and the option chain are read
    under your own session</td></tr>
   <tr><td>Kite Connect access</td><td>the API side of Zerodha, billed apart
    from the trading account. The free personal plan carries no market data, so
    the paid one is the plan that works here —
    <a href="/kite">what it costs, and who is allowed to use it</a></td></tr>
   <tr><td>A browser</td><td>that is all; there is nothing to install to use
    the website</td></tr>
  </table>
  <p class="mut" style="font-size:14px">Zerodha's own pricing and permissions
   are between you and Zerodha, and they change. Check their current terms
   rather than taking a number from this page.</p>
 </section>

 <section>
  <h2>Losing access</h2>
  <ul>
   <li><b>Disconnect Zerodha</b> at any time from the connect page, or revoke
    this app from Zerodha's side. The account here survives; the feed
    stops.</li>
   <li><b>A disabled account</b> is signed out immediately and cannot log back
    in.</li>
   <li><b>A deleted account</b> takes its stored Kite token with it, in the
    same write. That is the whole reason they live in one record.</li>
  </ul>
 </section>

 <section>
  <div class="cta" style="justify-content:flex-start">{cta}
   <a class="btn ghost" href="/security">Security and privacy</a></div>
 </section>

 {_next(("/faq", "Next", "Questions"),
        ("/disclaimer", "Then", "The full disclaimer"))}
</div></div>"""
    return shell("How access works", body, user=user, active="/access",
                 description=("How accounts and the per-user Zerodha connection work "
                              "on TradePicker."))


# ===========================================================================
# FAQ
# ===========================================================================
FAQ = [
    ("Does it place trades?",
     "No. There is no order-placing code in this tool at all. The Zerodha token "
     "it holds could place one, which is exactly why that token is treated as a "
     "credential and never leaves the server. What the tool does is read candles "
     "and the option chain, and draw a screen."),
    ("Is this SEBI-registered investment advice?",
     "No, on both counts — it is not advice, and it is not registered. India "
     "regulates investment advice, and publishing buy/sell calls can fall under "
     "SEBI's Research Analyst and Investment Adviser rules. A disclaimer is not "
     "a licence, which is one more reason nothing here should be acted on."),
    ("Why do I have to connect Zerodha every morning?",
     "Zerodha's rule, not this tool's. They clear every Kite access token each "
     "morning, between about 05:00 and 07:30 IST, regardless of when it was issued. Connect once "
       "after that and the tool has what it needs for the rest of the day. It "
       "keeps running from 09:10 to the close whether the page "
       "is open or not \u2014 but never without a token, so the morning "
       "reconnect is the one step nobody can do for you."),
    ("Why my own Zerodha account, and not the site owner's?",
     "Because your broker relationship is yours. Serving everyone from one "
     "session would make one person's rate limit everybody's ceiling, would put "
     "your data behind somebody else's credentials, and would mean your access "
     "outliving your account here."),
    ("Does this site ever see my Zerodha password?",
     "No. You type it on Zerodha's own login page. What comes back to this "
     "server is an access token, which is stored against your account and "
     "expires the next morning."),
    ("You said it tested negative. Why would I use it?",
     "As a second opinion you can interrogate, not as a source of trades. It is "
     "good at giving a fast, consistent read of what the indicators currently "
     "say, and at stating plainly when a setup does not clear its own bar. It is "
     "not good at making money, and it has been measured saying so."),
    ("Why does it say WAIT so much?",
     "Because most of most days does not contain a setup that clears the ADX "
     "floor and the reward-to-risk floor at the same time. A tool that found a "
     "trade every hour would be telling you about its own eagerness rather than "
     "about the market."),
    ("Can I see the rules?",
     "Yes. They are in the code, in one file, with the reasoning written beside "
     "them, and the numbers on the how-it-works page are read live out of that "
     "config rather than retyped. Nothing about the strategy is hidden in a "
     "binary or behind a subscription."),
    ("Why are the targets three levels instead of one?",
     "Because a single number hides the shape of the move. T1, T2 and T3 are "
     "40%, 70% and 100% of the room the market has to run today, so they widen "
     "on a busy day and tighten on a quiet one without anything being re-tuned. "
     "A ticket closes at T2: across three years T3 was reached by only 7% of "
     "trades, and taking T2 made more in both the tested years and the "
     "held-out one."),
    ("Do the levels move once a trade is open?",
     "No, and that is deliberate. They are frozen at entry from the ATR at that "
     "moment. A stop that drifts with a moving average is one you cannot plan "
     "around and cannot honestly measure afterwards."),
    ("Is there a mobile app?",
     "No. This website works on a phone, and the desktop app is a separate "
     "program you run on a Mac, Windows or Linux machine. Both run the same "
     "signal engine — there is no second implementation of the strategy to "
     "drift out of sync with the first."),
    ("What happens if I forget my password?",
     "The owner resets it by hand. There is no email-based reset, because that "
     "needs a mail service and a half-built reset flow is a way in rather than "
     "a feature. A reset also signs out every session that account had."),
    ("Can I get an account?",
     "Accounts are created by whoever runs this server. There is no public "
     "sign-up form here, so ask them."),
]


def faq_page(user=None, record=None):
    items = "".join(f'<details><summary>{_esc(q)}</summary><p>{_esc(a)}</p></details>'
                    for q, a in FAQ)
    body = _phead("Questions",
        "The ones worth asking, including the uncomfortable one.") + f"""
<div class="wrap"><div class="narrow">
 <section class="first">{items}</section>
 <div class="prose" style="margin-top:36px">
  <p class="mut" style="font-size:14.5px">If your question is not here, it is
   probably answered on <a href="/how-it-works">how it works</a>,
   <a href="/results">what it measured</a> or
   <a href="/security">security</a>.</p>
 </div>
 {_next(("/disclaimer", "Next", "The full disclaimer"),
        ("/access", "Back", "How access works"))}
</div></div>"""
    return shell("Questions", body, user=user, active="/faq",
                 description="Common questions about TradePicker.")


# ===========================================================================
# DISCLAIMER
# ===========================================================================
def disclaimer_page(user=None, record=None):
    body = _phead("Disclaimer",
        "In full, on its own page, in the same type size as everything "
        "else.") + f"""
<div class="wrap"><div class="narrow prose">
 <section class="first">
  <div class="callout warm reveal">
   <h2 style="margin-top:0">This is not investment advice</h2>
   <p>{_esc(BRAND)} is a decision-support screen. It applies a fixed,
    published rule set to index data and displays the result. It is <b>not</b>
    the output of a SEBI-registered Research Analyst or Investment Adviser,
    <b>no</b> recommendation is being made to any person, and <b>no order is
    ever placed</b> by this software.</p>
  </div>

  <h2>The regulatory position</h2>
  <p>India regulates investment advice. Publishing buy and sell calls can fall
   under SEBI's Research Analyst Regulations or Investment Adviser Regulations,
   and that becomes considerably more likely once money changes hands anywhere
   in the picture. Nothing here is offered for sale, no fee is charged for
   access, and no personalised recommendation is made to anyone.</p>
  <p>A disclaimer is not a licence. This paragraph does not make the tool
   compliant with anything; it states what the tool is, so that nobody mistakes
   it for something regulated and supervised.</p>

  <h2>The risk</h2>
  <ul>
   <li>Index options are leveraged instruments and <b>can lose their entire
    value</b>, including on a day when your view of the direction was
    correct.</li>
   <li>Time decay works against a buyer every single day, including the days
    nothing happens.</li>
   <li>The bid-ask spread is a real cost on entry and again on exit, and it is
    widest in exactly the strikes that look cheapest.</li>
   <li>Past behaviour of any rule set, measured or not, does not indicate its
    future behaviour.</li>
  </ul>

  <h2>What was measured</h2>
  <p>The current rules were backtested across three years of 15-minute candles
   and priced as options after Zerodha&rsquo;s charges and slippage. Across all
   three indices they came out positive after costs in the first two years and
   slightly positive in the held-out year (Bank Nifty lost; Nifty and Sensex
   made money), with all of that year&rsquo;s profit on expiry days &mdash; on
   modelled option prices, with several rules chosen
   after the held-out year was seen. That is a thin result,
   not a proven one. <a href="/results">The full account is here.</a> It is
   published so that it can be checked, not because it is known to work.</p>

  <h2>Data</h2>
  <p>Market data is read under your own broker session and is subject to your
   broker's terms, accuracy and availability. Feeds are delayed, gapped or
   simply wrong sometimes. The tool marks a stale or missing feed rather than
   quietly showing you the last thing it knew, but no display can be more
   correct than the data behind it.</p>

  <h2>Your responsibility</h2>
  <p>You are responsible for anything you do with what you see here. If you are
   unsure whether a financial decision is suitable for you, consult a
   SEBI-registered investment adviser — which this is not.</p>
 </section>
 {_next(("/results", "See also", "What it measured"),
        ("/security", "See also", "Security and privacy"))}
</div></div>"""
    return shell("Disclaimer", body, user=user, active="",
                 description=("Risk, the SEBI position, and what was measured — the "
                              "full disclaimer for TradePicker."))


# ===========================================================================
# LOGIN AND CONNECT
# ===========================================================================
def login_page(error=None, email="", notice=None):
    """The login form.

    No sign-up link unless this server actually allows sign-up. A "create an
    account" link that leads to a 404 is worse than no link at all: it tells a
    stranger there is a door, and then makes them rattle it.
    """
    insecure = ""
    if not (config.WEB_PUBLIC_URL or "").startswith("https://"):
        insecure = ('<div class="warnbox"><b>This page is not using HTTPS.</b> '
                    'Do not use a password here that you use anywhere else.</div>')
    alt = ('<div class="alt"><a href="/signup">Create an account</a></div>'
           if config.WEB_ALLOW_SIGNUP else
           '<div class="alt">Accounts are created by the site owner. There is no '
           'self-service sign-up and no email reset. <a href="/access">How access '
           'works</a></div>')
    body = f"""<div class="wrap"><div class="mid">
 <div class="panel">
  <h1>Log in</h1>
  <p class="sub">To {_esc(BRAND)} — {_esc(TAGLINE)}.</p>
  {f'<div class="ok">{_esc(notice)}</div>' if notice else ''}
  {f'<div class="err">{_esc(error)}</div>' if error else ''}
  {insecure}
  <form method="post" action="/login">
   <label class="f" for="email">Email</label>
   <input id="email" type="email" name="email" value="{_esc(email)}" required
          autocomplete="email" autofocus>
   <label class="f" for="password">Password</label>
   <input id="password" type="password" name="password" required
          autocomplete="current-password">
   <button class="btn wide" type="submit">Log in</button>
  </form>
  {alt}
 </div>
 <p class="hint" style="text-align:center;max-width:430px;margin:20px auto 0">
  This site shows the output of a mechanical rule set. It is not advice, it is
  not SEBI-registered, and it was measured negative after costs —
  <a href="/results">the numbers are here</a>.</p>
</div></div>"""
    return shell("Log in", body, active="", noindex=True)


def signup_page(error=None, email=""):
    """Open registration, when a server chooses to run with it.

    The measured result is stated above the fields rather than linked from
    them. Somebody signing up cannot run the backtest — this form is the only
    place they will ever be made to read it, and leaving it to a link means
    strangers acting on numbers whose expectancy has been measured by someone
    else and not by them.
    """
    insecure = ""
    if not (config.WEB_PUBLIC_URL or "").startswith("https://"):
        insecure = ('<div class="warnbox"><b>This page is not using HTTPS.</b> '
                    'Do not use a password here that you use anywhere else.</div>')
    body = f"""<div class="wrap"><div class="mid">
 <div class="panel">
  <h1>Create an account</h1>
  <p class="sub">For {_esc(BRAND)} — {_esc(TAGLINE)}.</p>
  {f'<div class="err">{_esc(error)}</div>' if error else ''}
  <div class="callout warm" style="padding:18px 20px 15px;margin-bottom:18px">
   <h3 style="font-size:15px">Before you create an account, please read this</h3>
   <p style="font-size:14px">This site shows the output of a mechanical rule
    set applied to Nifty, Bank Nifty and Sensex. It is <b>not advice</b>, and it
    does not come from a SEBI-registered research analyst or investment
    adviser.</p>
   <p style="font-size:14px"><b>It has been tested, and the result is
    unproven.</b> Priced as options after costs, the current rules came out
    positive over three years on all three indices &mdash; but on modelled
    prices rather than real fills, with expiry days earning several times as
    much per trade as an ordinary one, and with a worst drawdown of about
    &#8377;1.30 lakh per lot in the most recent year.
    Nothing about a backtest says it will keep working.</p>
   <p style="font-size:14px">It is published so it can be checked, not because
    it is known to work. Options can lose their entire value.
    <a href="/results">The full measurement.</a></p>
  </div>
  {insecure}
  <form method="post" action="/signup">
   <label class="f" for="email">Email</label>
   <input id="email" type="email" name="email" value="{_esc(email)}" required
          autocomplete="email">
   <label class="f" for="password">Password</label>
   <input id="password" type="password" name="password" required
          autocomplete="new-password" minlength="{accounts.MIN_PASSWORD}">
   <p class="hint">At least {accounts.MIN_PASSWORD} characters. A short phrase
    beats a short scramble.</p>
   <label style="display:flex;gap:10px;font-size:13.5px;color:var(--ink-2);
                 align-items:flex-start;margin-top:16px">
    <input type="checkbox" name="understood" value="1" required
           style="width:16px;height:16px;flex:none;margin-top:3px;
                  accent-color:var(--accent)">
    <span>I have read the above and understand this rule set tested negative
     after costs.</span></label>
   <button class="btn wide" type="submit">Create account</button>
  </form>
  <div class="alt"><a href="/login">Already have an account? Log in</a></div>
 </div>
</div></div>"""
    return shell("Create an account", body, active="", noindex=True)


def market_page(user=None, markets=None, error=None):
    """The door. Which market is this session working in?

    Asked once, at login, rather than offered as a switch inside the tool,
    because the choice is not a filter over one screen - it selects a different
    feed, a different ticket book, a different day's totals and a different
    trade log. Nifty is quoted in rupees and BTC in dollars, so a screen that
    could show both at once would be adding two currencies together somewhere.
    """
    markets = markets or ["nse_index"]
    cards = []
    for m in markets:
        prof = config.MARKETS.get(m, {})
        keys = config.instruments_in(m)
        if m == "crypto":
            head, sub = "Crypto", "BTC and ETH, priced in US dollars"
            detail = ("Runs around the clock &mdash; no open, no close, no "
                      "weekend. Candles, spot and the option chain all come "
                      "from Delta Exchange India.")
        else:
            head, sub = "Indian indices", "Nifty, Bank Nifty and Sensex, in rupees"
            detail = (f"{_esc(_session_open())} to {_esc(_session_close())} IST, "
                      "weekdays, minus exchange holidays. Read under your own "
                      "Zerodha session.")
        cards.append(f"""
   <form method="post" action="/market" class="mcard">
    <input type="hidden" name="market" value="{_esc(m)}">
    <button type="submit">
     <b>{head}</b>
     <span class="msub">{sub}</span>
     <span class="mdet">{detail}</span>
     <span class="mkeys">{" &middot; ".join(_esc(k) for k in keys)}</span>
    </button>
   </form>""")
    err = (f'<div class="notice stale" style="margin-bottom:18px">{_esc(error)}</div>'
           if error else "")
    body = _phead("Which market?",
                  "The two are kept apart all the way down. You can change it "
                  "from the header at any time.") + f"""
<div class="wrap"><div class="narrow">
 {err}
 <div class="mgrid">{"".join(cards)}</div>
 <p class="mut" style="font-size:13.5px;margin-top:26px">Separate feeds,
  separate tickets, separate day totals and separate records &mdash; nothing
  from one is counted into the other.</p>
</div></div>
"""
    return shell("Which market?", body, user=user, noindex=True,
                 description="Choose which market this session works in.")


def connect_page(user, state, detail, user_id="", since="", app_ok=True,
                 app_why="", error=None, notice=None, own_app=False, app_key_tail="",
                 callback_url="", order_ip=""):
    """The Zerodha connection screen — one button and an honest status line, and the
    account's own Kite Connect app (user_kite.app_for) for anyone who is not the site owner."""
    good = state == "ok"
    label = {"ok": "Connected", "missing": "Not connected",
             "stale": "Needs reconnecting today", "expired": "Session expired",
             "unknown": "Unverified"}.get(state, state)
    pill = (f'<span class="state {"on" if good else "off"}"><span class="d"></span>'
            f'{_esc(label)}</span>')

    rows = ""
    if user_id or since:
        rows = ('<div class="rows">'
                + (f'<div class="row"><b>Zerodha user</b><span>{_esc(user_id)}</span></div>'
                   if user_id else "")
                + (f'<div class="row"><b>Connected at</b><span>{_esc(since)}</span></div>'
                   if since else "")
                + f'<div class="row"><b>Account</b><span>{_esc(user)}</span></div>'
                + "</div>")

    if not app_ok:
        action = f'<div class="warnbox">{_esc(app_why)}</div>'
    else:
        action = (f'<form method="post" action="/connect">'
                  f'<button class="btn wide" name="action" value="start">'
                  f'{"Reconnect to Zerodha" if state != "missing" else "Connect to Zerodha"}'
                  f'</button></form>')
        if state != "missing":
            action += ('<form method="post" action="/connect" '
                       'style="text-align:center;margin-top:14px">'
                       '<button class="link" name="action" value="disconnect">'
                       'Disconnect this account</button></form>')

    # The account's own Kite Connect app: Zerodha lets an app be used only by the client ID that created it (and
    # immediate family added to it) - anyone else logging in through the server's app is told "user is not enabled
    # for the app" (the user, 5 Oct 2026, connecting a friend's account).
    field = ('style="width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid var(--bd);'
             'border-radius:8px;margin:6px 0 12px;font:inherit;background:var(--sunken);color:var(--ink)"')
    if own_app:
        app_box = (f'<p style="font-size:14px;color:var(--ink-2);margin:10px 0 0">This account logs in through '
                   f'<b>your own Kite Connect app</b> (API key ending <span class="mono">{_esc(app_key_tail)}</span>).'
                   f' Its Redirect URL on developers.kite.trade must be <span class="mono">{_esc(callback_url)}</span>.</p>'
                   '<form method="post" action="/connect" style="text-align:center;margin-top:14px">'
                   '<button class="link" name="action" value="remove_app">Remove my app - use the site&rsquo;s '
                   'app again</button></form>')
    else:
        app_box = (f'<p style="font-size:14px;color:var(--ink-2);margin:10px 0 0">Zerodha lets a Kite Connect app '
                   'be used only by the person who created it (and immediate family added to it). If Zerodha says '
                   '<i>&ldquo;user is not enabled for the app&rdquo;</i>, use your own app:</p>'
                   '<ol style="font-size:14px;color:var(--ink-2);margin:8px 0 12px;padding-left:20px;line-height:1.55">'
                   '<li>On <b>developers.kite.trade</b>, open your app and set its <b>Redirect URL</b> to '
                   f'<span class="mono">{_esc(callback_url)}</span></li>'
                   '<li>Paste the app&rsquo;s API key and API secret here and save.</li>'
                   '<li>Press <b>Connect to Zerodha</b> above and log in.</li></ol>'
                   '<form method="post" action="/connect" autocomplete="off">'
                   '<label style="font-size:13px;font-weight:700">API key<input name="kite_api_key" type="text" '
                   f'autocomplete="off" spellcheck="false" required {field}></label>'
                   '<label style="font-size:13px;font-weight:700">API secret<input name="kite_api_secret" '
                   f'type="password" autocomplete="new-password" required {field}></label>'
                   '<button class="btn wide" name="action" value="save_app">Save my app</button></form>')
    if own_app and order_ip:
        app_box += (f'<p style="font-size:14px;color:var(--ink-2);margin:12px 0 0">Your live orders leave from '
                    f'<b class="mono">{_esc(order_ip)}</b>, an address only your orders use. Add it on '
                    '<b>developers.kite.trade</b> (Profile, top right &rarr; IP Whitelist) before switching live '
                    'orders on - Zerodha refuses an order from any other IP. Prices, signals and paper trades need '
                    'no IP. The secret is stored only on this server and never shown again.</p>')
    else:
        app_box += ('<p style="font-size:13px;color:var(--ink-3);margin:12px 0 0">Live orders also need a static IP '
                    'registered on <b>your</b> developer account that nobody else uses. This server&rsquo;s IP is '
                    'registered to the site owner, and Zerodha allows sharing it only with immediate family - so with '
                    'your own app keep live orders off until the site owner gives you your own IP. Prices, signals '
                    'and paper trades need no IP. The secret is stored only on this server and never shown again.</p>')

    body = f"""<div class="wrap"><div class="mid">
 <div class="panel">
  <h1>Your Zerodha connection</h1>
  <p class="sub">{pill}</p>
  {f'<div class="err">{_esc(error)}</div>' if error else ''}
  {f'<div class="ok">{_esc(notice)}</div>' if notice else ''}
  <p style="font-size:14.5px;color:var(--ink-2);margin:0">{_esc(detail)}</p>
  {rows}
  {action}
 </div>

 <div class="panel" style="margin-top:16px;box-shadow:none">
  <h1 style="font-size:16px">Your own Kite Connect app</h1>
  {app_box}
 </div>

 <div class="panel" style="margin-top:16px;box-shadow:none">
  <h1 style="font-size:16px">What this allows, and what it does not</h1>
  <p style="font-size:14px;color:var(--ink-2);margin:10px 0 0">
   Connecting lets this server read index candles and the option chain under
   your own Kite session, which is what the signals are computed from.
   <b>No order is placed unless you switch live orders on for an index</b> -
   see the steps below. The token is stored only on this server, is
   never shown in a page or written to a log, and is deleted with your
   account.</p>
  <p style="font-size:14px;color:var(--ink-2);margin:12px 0 0">
   You type your password on Zerodha's own login page — this site never sees
   it. Zerodha clears every access token early each morning, between about 05:00 and 07:30 IST,
   whenever it was issued, so this is a step you repeat each morning rather
   than one you do once. <a href="/security">More on what is stored.</a></p>
 </div>

 <div class="panel" style="margin-top:16px;box-shadow:none">
  <h1 style="font-size:16px">Live orders on Nifty, Bank Nifty and Sensex - step by step</h1>
  <ol style="font-size:14px;color:var(--ink-2);margin:10px 0 0;padding-left:20px;line-height:1.55">
   <li>Connect Zerodha above, today.</li>
   <li>Register the static IP this server connects from on
    <b>developers.kite.trade</b> (Profile, top right &rarr; IP Whitelist - it is not inside the app). Zerodha rejects
    every API order from an unregistered IP; prices and the chain still work
    without it.</li>
   <li>Switch <b>Live orders</b> on per index - on the Signal card for the rule
    tickets, on the AI trades tab for the AI desk's. Each is off by default and
    separate from the other.</li>
   <li>Before every entry the tool reads your Kite funds. If the premium plus
    charges is more than the cash available, no order is sent and the ticket
    stays on paper, and the note says by how much it fell short.</li>
   <li>Every position is intraday (MIS): a stop-loss order sits at Zerodha from
    the fill, the exit is a limit sell repriced every five seconds, and
    anything still open is closed at 15:20. No entry after 15:10.</li>
  </ol>
  <p style="font-size:14px;color:var(--ink-2);margin:12px 0 0">Bitcoin is
   separate: its prices come from Delta Exchange India and need no key, and
   its live orders use your own Delta keys - see
   <a href="/connect-delta">the Delta Exchange page</a>.</p>
 </div>
 <div class="alt" style="margin-top:20px"><a href="/app">Back to the tool</a></div>
</div></div>"""
    return shell("Zerodha connection", body, user=user, active="", noindex=True)


def delta_connect_page(user, state, detail, user_id="", since="", error=None, notice=None, wallet=None):
    """The Delta Exchange India keys screen - the crypto twin of connect_page.
    Prices need no key; the keys are only for live Bitcoin orders."""
    good = state == "ok"
    label = {"ok": "Keys accepted", "missing": "No keys yet", "invalid": "Keys refused",
             "unknown": "Unverified"}.get(state, state)
    pill = (f'<span class="state {"on" if good else "off"}"><span class="d"></span>'
            f'{_esc(label)}</span>')
    rows = ""
    if user_id or since:
        rows = ('<div class="rows">'
                + (f'<div class="row"><b>Delta user</b><span>{_esc(user_id)}</span></div>' if user_id else "")
                + (f'<div class="row"><b>Keys added</b><span>{_esc(since)}</span></div>' if since else "")
                + "".join(f'<div class="row"><b>Wallet · {_esc(w.get("asset") or "")}</b>'
                          f'<span>{w.get("available"):,.2f} available &middot; {w.get("balance"):,.2f} balance'
                          # Delta India shows the wallet in rupees at a fixed rate; its API sends dollars
                          + (f' &middot; &asymp; &#8377;{config.usd_to_inr(w.get("available")):,.0f} available'
                             if (w.get("asset") or "").upper() in ("USD", "USDT") else "")
                          + '</span></div>'
                          for w in (wallet or []) if w.get("available") is not None)
                + f'<div class="row"><b>Account</b><span>{_esc(user)}</span></div>'
                + "</div>")
    # var(--bd) and var(--sunken) are the site's own input border and fill. This said
    # var(--line), which the shell never defines, so the border was dropped and the
    # key and secret boxes were invisible on a dark page - nowhere to see where to type.
    field = ('style="width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid var(--bd);'
             'border-radius:8px;margin:6px 0 12px;font:inherit;background:var(--sunken);color:var(--ink)"')
    action = (f'<form method="post" action="/connect-delta" autocomplete="off">'
              f'<label style="font-size:13px;font-weight:700">API key<input name="api_key" type="text" '
              f'autocomplete="off" spellcheck="false" required {field}></label>'
              f'<label style="font-size:13px;font-weight:700">API secret<input name="api_secret" '
              f'type="password" autocomplete="new-password" required {field}></label>'
              f'<button class="btn wide" name="action" value="save">'
              f'{"Replace the keys" if state != "missing" else "Save the keys"}</button></form>')
    if state != "missing":
        action += ('<form method="post" action="/connect-delta" style="text-align:center;margin-top:14px">'
                   '<button class="link" name="action" value="disconnect">Remove the keys from this account'
                   '</button></form>')
    body = f"""<div class="wrap"><div class="mid">
 <div class="panel">
  <h1>Your Delta Exchange India connection</h1>
  <p class="sub">{pill}</p>
  {f'<div class="err">{_esc(error)}</div>' if error else ''}
  {f'<div class="ok">{_esc(notice)}</div>' if notice else ''}
  <p style="font-size:14.5px;color:var(--ink-2);margin:0">{_esc(detail)}</p>
  {rows}
  {action}
 </div>

 <div class="panel" style="margin-top:16px;box-shadow:none">
  <h1 style="font-size:16px">Live Bitcoin orders - step by step</h1>
  <ol style="font-size:14px;color:var(--ink-2);margin:10px 0 0;padding-left:20px;line-height:1.55">
   <li>Bitcoin prices, candles and the option chain are public on Delta
    Exchange India. Nothing here is needed to see the market or run paper
    tickets - only to place real orders.</li>
   <li>On <b>delta.exchange</b> (India), go to your account &rarr; API keys and
    create a key <b>with trading permission</b>.</li>
   <li>Whitelist the static IP this server connects from on that key - the
    same address registered with Zerodha. Delta refuses trading calls from
    any other IP and names the IP it saw, which this page shows you if the
    keys are refused for that reason.</li>
   <li>Paste the key and the secret above. They are checked against Delta
    before they are kept; the secret is never shown again.</li>
   <li>Fund the Delta account. Options there are settled in dollars and one
    contract is 0.001 BTC, so a ticket's cost is small per contract.</li>
   <li>Then switch <b>Live orders</b> on for Bitcoin - on the Signal card for
    the rule tickets, on the AI trades tab for the AI desk's - once that
    switch is offered for Bitcoin. It is off by default.</li>
  </ol>
  <p style="font-size:14px;color:var(--ink-2);margin:12px 0 0">The keys are
   stored only in this server's user file, readable by the server alone, and
   are removed with the button above or with your account. This server never
   sees your Delta password. <a href="/security">More on what is stored.</a></p>
 </div>
 <div class="alt" style="margin-top:20px"><a href="/app">Back to the tool</a></div>
</div></div>"""
    return shell("Delta Exchange connection", body, user=user, active="", noindex=True)


def exness_connect_page(user, info, error=None, notice=None, shared=None):
    """The user's own Exness accounts, through their own MetaApi (user_exness.py): balances,
    demo or real, and the form that adds them. `shared` is the server's price-feed demo
    account - passed for the admin only."""
    accts = list(info.get("accounts") or [])
    good = bool(accts)
    pill = (f'<span class="state {"on" if good else "off"}"><span class="d"></span>'
            f'{"Connected" if good else "Not connected"}</span>')

    def money(v, cur="USD"):
        return "—" if v is None else f'{"$" if cur == "USD" else cur + " "}{float(v):,.2f}'

    def row(a, title=None):
        kind = (a.get("kind") or "?").upper()
        tag = (f'<b style="color:{"#c62828" if kind == "REAL" else "var(--ink-2)"}">{_esc(kind)}</b>'
               + (" &middot; read-only" if a.get("investor") else ""))
        if not a.get("ok", True):
            body = f'<span style="color:#c62828">{_esc(a.get("detail") or "not reachable")}</span>'
        else:
            cur = a.get("currency") or "USD"
            body = (f'balance {money(a.get("balance"), cur)} &middot; equity {money(a.get("equity"), cur)} &middot; '
                    f'free margin {money(a.get("freeMargin"), cur)}'
                    + (f' &middot; 1:{int(a["leverage"])}' if a.get("leverage") else ""))
        return (f'<div class="row"><b>{title or tag} &middot; {_esc(a.get("server") or "")}</b>'
                f'<span>{body}</span></div>')

    rows = ""
    if accts or shared:
        rows = ('<div class="rows">' + "".join(row(a) for a in accts)
                + (row(shared, "Shared price feed (DEMO, only you see this)") if shared else "")
                + (f'<div class="row"><b>Added</b><span>{_esc(info.get("since"))}</span></div>' if info.get("since") else "")
                + "</div>")
    field = ('style="width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid var(--bd);'
             'border-radius:8px;margin:6px 0 12px;font:inherit;background:var(--sunken);color:var(--ink)"')
    form = (f'<form method="post" action="/connect-exness" autocomplete="off">'
            f'<label style="font-size:13px;font-weight:700">MetaApi token<input name="metaapi_token" '
            f'type="password" autocomplete="new-password" spellcheck="false" required {field}></label>'
            f'<label style="font-size:13px;font-weight:700">MetaApi account ID(s) - one per line, up to 3 '
            f'(for example your demo and your real account)<textarea name="account_ids" rows="3" '
            f'spellcheck="false" required {field}></textarea></label>'
            f'<button class="btn wide" name="action" value="save">'
            f'{"Replace the connection" if good else "Connect"}</button></form>')
    if good:
        form += ('<form method="post" action="/connect-exness" style="text-align:center;margin-top:14px">'
                 '<button class="link" name="action" value="disconnect">Remove Exness from this account'
                 '</button></form>')
    body = f"""<div class="wrap"><div class="mid">
 <div class="panel">
  <h1>Your Exness accounts</h1>
  <p class="sub">{pill}</p>
  {f'<div class="err">{_esc(error)}</div>' if error else ''}
  {f'<div class="ok">{_esc(notice)}</div>' if notice else ''}
  <p style="font-size:14.5px;color:var(--ink-2);margin:0">Bitcoin and gold prices come from the tool itself -
   nothing here is needed to see the market or run paper tickets. Connect your own Exness account to see its
   balance and, if you switch it on, to place live orders on it - on a DEMO or a REAL account, you choose each
   time.</p>
  {rows}
  {form}
 </div>

 <div class="panel" style="margin-top:16px;box-shadow:none">
  <h1 style="font-size:16px">How to connect - step by step</h1>
  <ol style="font-size:14px;color:var(--ink-2);margin:10px 0 0;padding-left:20px;line-height:1.55">
   <li>Open an MT5 account at <b>exness.com</b> (Personal Area &rarr; Open account) - a Demo account to start, a
    Real one later if you choose. Note its login number, trading password and server
    (like <i>Exness-MT5Trial11</i> or <i>Exness-MT5Real8</i>).</li>
   <li>Sign up at <b>app.metaapi.cloud</b> (MetaApi bills you for each connected account, about $9 a month).
    MT Accounts &rarr; Add account: MT5, your Exness login and server, and the password - the
    <b>trading</b> password if you want live orders, the <b>investor</b> (read-only) password if you only want
    the balance here. Deploy it and wait until it says <b>Connected</b>.</li>
   <li>Copy the account's <b>ID</b> from its card in MT Accounts, and a <b>token</b> from API Access.</li>
   <li>Paste both above. They are checked against MetaApi before they are kept.</li>
   <li>Then, on the Bitcoin page, <b>Live orders</b> asks which account - demo or real - takes the orders.</li>
  </ol>
  <p style="font-size:14px;color:var(--ink-2);margin:12px 0 0">Your Exness password goes to MetaApi, never to
   this server. The MetaApi token is stored only in this server's user file, readable by the server alone,
   never shown again, and removed with the button above or with your account.</p>
  <p style="font-size:14px;color:var(--ink-2);margin:12px 0 0">Exness is on the Reserve Bank of India's Alert
   List of unauthorised forex trading platforms. If you are in India, check the rules that apply to you before
   funding a real account.</p>
 </div>
 <div class="alt" style="margin-top:20px"><a href="/app">Back to the tool</a></div>
</div></div>"""
    return shell("Exness connection", body, user=user, active="", noindex=True)


def result_page(title, message, ok=True, user=None, back="/connect",
                back_label="Back to the connect page"):
    """A plain outcome screen — used when Zerodha sends the browser back."""
    body = f"""<div class="wrap"><div class="mid">
 <div class="panel">
  <h1>{_esc(title)}</h1>
  <div class="{'ok' if ok else 'err'}" style="margin-top:14px">{_esc(message)}</div>
  <a class="btn wide" href="{back}" style="text-align:center">{_esc(back_label)}</a>
 </div>
</div></div>"""
    return shell(title, body, user=user, active="", noindex=True)


# ===========================================================================
# ROUTING TABLE
# ===========================================================================
# web_server.py looks a path up here rather than carrying a chain of ifs for
# pages that are all the same shape: public, GET-only, and rendered from
# nothing but the logged-in user and the track record.
PAGES = {
    "/":             home_page,
    "/how-it-works": how_page,
    "/screen":       screen_page,
    "/results":      results_page,
    "/security":     security_page,
    "/access":       access_page,
    "/kite":         kite_page,
    "/faq":          faq_page,
    "/disclaimer":   disclaimer_page,
}
