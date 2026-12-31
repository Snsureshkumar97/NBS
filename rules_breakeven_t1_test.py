#!/usr/bin/env python3
"""config.RULES_EXIT "breakeven_t1" in tickets.py and the Indian reward:risk gate at 2.0 (the user, 4 Dec 2026: "change
the rules", after exit_5m_study.py and entry_sweep_study.py): a rules ticket on an Indian index moves its stop to the
ENTRY when T1 is touched - not to T1 - and nothing else moves it (no T2 step, no Supertrend trail) until it is out at
its exit target or the stop. The 2-hour breakeven before T1 stays. Frozen on the ticket, so one opened under "steps"
keeps the steps; the AI desk and the other systems keep their own exits. Paper only."""
import datetime as dt
import os
import sys
import tempfile

os.environ["TRADING_TOOL_HOME"] = tempfile.mkdtemp()
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config
import tickets

config.STEP_STOP_AT_CANDLE_CLOSE = 0          # as it ships: the step on the touch
config.TRAIL_AFTER_T1_SUPERTREND = True       # on, so section 3 shows breakeven_t1 itself turns it off

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
_now = {"t": dt.datetime(2026, 12, 7, 10, 7, 0, tzinfo=IST)}
tickets.now_ist = lambda: _now["t"]
def at(hh, mm, ss=0):
    _now["t"] = dt.datetime(2026, 12, 7, hh, mm, ss, tzinfo=IST)

fails = []
def check(name, cond, extra=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {extra}")
    if not cond:
        fails.append(name)


def book():
    return tickets.TicketBook(owner=None, market="nse_index", path=os.path.join(tempfile.mkdtemp(), "t.csv"))


def mk(plan="breakeven_t1", premium=True, option_type="CE", **kw):
    if premium:
        lv = dict(entry_ltp=90.0, use_premium=True, index_targets=[], index_sl=None,
                  premium_targets=[105.0, 114.0, 120.0], premium_sl=70.0)
    elif option_type == "CE":
        lv = dict(entry_ltp=None, use_premium=False, index_targets=[25100.0, 25140.0, 25200.0], index_sl=24900.0,
                  premium_targets=[], premium_sl=None)
    else:
        lv = dict(entry_ltp=None, use_premium=False, index_targets=[24900.0, 24860.0, 24800.0], index_sl=25100.0,
                  premium_targets=[], premium_sl=None)
    t = {"index": "NIFTY", "option_type": option_type, "strike": 25000, "entry_time": "10:00:00",
         "entry_spot": 25000.0, "entry_ts": _now["t"] - dt.timedelta(minutes=7), "lot_size": 65, "lots": 1,
         "exit_at": "T3", "hit": {"T1": False, "T2": False, "T3": False},
         "hit_time": {"T1": None, "T2": None, "T3": None}, "sl_hit": False, "sl_hit_time": None,
         "time_breakeven_done": False, "status": "OPEN", "trade_id": "NIFTY-be1test", "system": "rules", **lv}
    if plan is not None:
        t["rules_exit"] = plan
    t.update(kw)
    return t


def run(trade, *prices, st=None):
    b = book()
    b.books["NIFTY"].trade = trade
    b.books["NIFTY"].last_rec = {"supertrend": st} if st is not None else None
    for p in prices:
        b.tick_price("NIFTY", p)
    return b, b.books["NIFTY"].trade


print("1. AS IT SHIPS")
check("config.RULES_EXIT is 'breakeven_t1_t2' (4 Dec 2026, exit_t2_ladder_study.py)", config.RULES_EXIT == "breakeven_t1_t2",
      config.RULES_EXIT)
for k in ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"):
    check(f"{k}: the reward:risk gate needs 1.8", config.min_reward_risk_t3(k) == 1.8, config.min_reward_risk_t3(k))
check("crypto's gate is untouched at 1.0", config.MIN_REWARD_RISK_T3["crypto"] == 1.0, config.MIN_REWARD_RISK_T3)
src = open(os.path.join(HERE, "tickets.py")).read()
check("a new Indian ticket freezes config.RULES_EXIT", '"rules_exit": _cfg("RULES_EXIT", "steps") if self.market == '
      '"nse_index" else "steps"' in src)

print("2. T1 TOUCHED: THE STOP GOES TO THE ENTRY, NOT TO T1")
at(10, 7)
b, t = run(mk(), 106.0)
check("T1 marked as touched", t["hit"]["T1"] is True)
check("the stop is the entry price (90), not T1 (105)", t["premium_sl"] == 90.0, t["premium_sl"])
check("recorded as the T1 step", t.get("stepped") == ["T1"], t.get("stepped"))
check("still open", t["status"] == "OPEN", t["status"])
pub = b._public_trade(t)
check("the page is told this ticket's plan (be_at_t1)", pub.get("be_at_t1") is True, pub.get("be_at_t1"))
check("...and the step, so the label reads 'at entry (T1 reached)'", pub.get("stepped") == ["T1"], pub.get("stepped"))
check("...a 'steps' ticket is not", b._public_trade(mk(plan="steps")).get("be_at_t1") is False)

print("3. T2 TOUCHED AFTERWARDS: NOTHING MOVES; AND NO SUPERTREND TRAIL")
b, t = run(mk(), 106.0, 115.0)
check("T2 marked as touched", t["hit"]["T2"] is True)
check("the stop is still the entry (no T2 step)", t["premium_sl"] == 90.0, t["premium_sl"])
check("only T1 recorded as a step", t.get("stepped") == ["T1"], t.get("stepped"))
b, t = run(mk(premium=False), 25110.0, 25120.0, st=25080.0)        # a Supertrend line above the entry, after T1
check("index ticket: the stop is the entry (25000), Supertrend 25080 ignored", t["index_sl"] == 25000.0, t["index_sl"])
b, t = run(mk(premium=False, plan="steps"), 25110.0, 25120.0, st=25080.0)
check("...where a 'steps' ticket goes to T1 (25100) - Supertrend below it changes nothing", t["index_sl"] == 25100.0,
      t["index_sl"])

print("4. A REVERSAL AFTER T1 CLOSES AT THE ENTRY")
b, t = run(mk(), 106.0, 115.0, 89.5)
check("closed by the stop at the entry", t["sl_hit"] is True and t["status"] == "CLOSED — stop-loss hit (at entry, after T1)",
      t["status"])
b, t = run(mk(premium=False, option_type="PE"), 24890.0, 25001.0)
check("a PE index ticket: T1 (24900) touched, stop to the entry (25000), closed above it",
      t["index_sl"] == 25000.0 and t["status"] == "CLOSED — stop-loss hit (at entry, after T1)", (t["index_sl"], t["status"]))

print("5. T3 STILL CLOSES IT IN FULL")
b, t = run(mk(), 106.0, 121.0)
check("out at T3", t["status"].startswith("CLOSED — T3 hit"), t["status"])
b, t = run(mk(), 121.0)
check("T1, T2 and T3 in one tick: out at T3, not at the stop", t["status"].startswith("CLOSED — T3 hit") and not t["sl_hit"],
      t["status"])

print("6. BEFORE T1: THE ORIGINAL STOP, AND THE 2-HOUR BREAKEVEN STILL APPLIES")
b, t = run(mk(), 80.0)
check("no T1 yet: the stop is the original 70", t["premium_sl"] == 70.0, t["premium_sl"])
b, t = run(mk(), 69.0)
check("a fall through it closes the ticket, not called 'at entry'", t["status"] == "CLOSED — stop-loss hit", t["status"])
b, t = run(mk(entry_ts=_now["t"] - dt.timedelta(minutes=125)), 95.0)
check("2 hours without T1: the stop tightens to the entry", t["premium_sl"] == 90.0 and t["time_breakeven_done"],
      (t["premium_sl"], t["time_breakeven_done"]))
b, t = run(mk(entry_ts=_now["t"] - dt.timedelta(minutes=125)), 95.0, 106.0, 89.0)
check("...then T1, then a reversal: closed at the entry", t["status"] == "CLOSED — stop-loss hit (at entry, after T1)",
      t["status"])

print("7. FROZEN ON THE TICKET; OTHER EXITS UNCHANGED")
b, t = run(mk(plan="steps"), 106.0, 115.0)
check("a 'steps' ticket (opened before the switch) steps to T1 then T2", t["premium_sl"] == 114.0
      and t.get("stepped") == ["T1", "T2"], (t["premium_sl"], t.get("stepped")))
b, t = run(mk(plan=None), 106.0)
check("a ticket with no plan recorded (older) keeps the steps", t["premium_sl"] == 105.0, t["premium_sl"])
b, t = run(mk(ai_reason="the desk's reason"), 106.0)
check("an AI desk ticket keeps its own exit (steps to T1)", t["premium_sl"] == 105.0, t["premium_sl"])
b, t = run(mk(system="trend_rider"), 106.0)
check("another system's ticket is not breakeven_t1", tickets.breakeven_at_t1(t) is False)
check("a rules ticket is", tickets.breakeven_at_t1(mk()) is True)
check("a plain-exit ticket is not", tickets.breakeven_at_t1(mk(plain_exit=True)) is False)

print("8. THE REWARD:RISK GATE AT 1.8 ON AN INDIAN INDEX")
b = book()
rec = lambda t3: {"index": "NIFTY", "spot": 25000.0, "risk_points": 50.0, "index_targets": [25040.0, 25070.0, t3]}
for t3, ratio in ((25074.5, 1.49), (25075.0, 1.5), (25080.0, 1.6), (25089.5, 1.79)):
    h = b._reward_hold("NIFTY", rec(t3))
    check(f"{ratio} to 1 is held - LOW REWARD", h is not None and h[0] == "low_rr" and "at least 1.8x" in h[2], h)
check("exactly 1.8 to 1 passes", b._reward_hold("NIFTY", rec(25090.0)) is None)
check("1.81 to 1 passes", b._reward_hold("NIFTY", rec(25090.5)) is None)

print("9. THE PAGE")
web = open(os.path.join(HERE, "web_server.py")).read()
check("the Signal ladder names the stop 'at entry (T1 reached)'", '" · at entry (T1 reached)"' in web and "tk.be_at_t1 ?" in web)
check("the ticket note says the stop moved to the entry", "so the stop has moved to the entry price" in web)
check("the reading's note and the reward:risk box say so before a ticket exists",
      "r.be_at_t1 && exitIdx0 > 0" in web and "(open ? tk.be_at_t1 : r.be_at_t1)" in web)
import feeds
fsrc = open(os.path.join(HERE, "feeds.py")).read()
check("the reading carries be_at_t1", '"be_at_t1": (getattr(config, "RULES_EXIT", "steps") in ("breakeven_t1", "breakeven_t1_t2")' in fsrc)
import nbs_site
html = nbs_site.how_page()
check("how-it-works describes the new plan", "when T1 is reached the stop moves to the entry price" in html
      and "when T2 is reached it moves up to T1" in html)
check("how-it-works shows 1.8 on the Indian indices", "1.8</code> on the Indian indices" in html)

print("10. \"breakeven_t1_t2\" (the user, 4 Dec 2026): AT T1 THE STOP TO ENTRY, AT T2 UP TO T1, OUT AT T3")
L = "breakeven_t1_t2"
check("both plans are breakeven_at_t1; only the ladder steps at T2",
      tickets.breakeven_at_t1(mk(plan=L)) and tickets.t1_at_t2(mk(plan=L)) and not tickets.t1_at_t2(mk()))
check("not for an AI desk ticket", tickets.t1_at_t2(mk(plan=L, ai_reason="x")) is False)
b, t = run(mk(plan=L), 106.0)
check("T1: the stop to the entry (90)", t["premium_sl"] == 90.0 and t.get("stepped") == ["T1"], (t["premium_sl"], t.get("stepped")))
b, t = run(mk(plan=L), 106.0, 115.0)
check("T2: the stop up to T1 (105)", t["premium_sl"] == 105.0 and t.get("stepped") == ["T1", "T2"],
      (t["premium_sl"], t.get("stepped")))
pub = b._public_trade(t)
check("the page is told: be_at_t1 and t1_at_t2", pub.get("be_at_t1") is True and pub.get("t1_at_t2") is True,
      (pub.get("be_at_t1"), pub.get("t1_at_t2")))
b, t = run(mk(plan=L), 106.0, 115.0, 104.5)
check("a reversal after T2 closes at T1", t["status"] == "CLOSED — stop-loss hit (at T1, after T2)", t["status"])
b, t = run(mk(plan=L), 106.0, 89.0)
check("a reversal after T1 only closes at the entry", t["status"] == "CLOSED — stop-loss hit (at entry, after T1)", t["status"])
b, t = run(mk(plan=L), 115.0)
check("T1 and T2 in one tick: the stop is T1", t["premium_sl"] == 105.0 and t["status"] == "OPEN", (t["premium_sl"], t["status"]))
b, t = run(mk(plan=L), 106.0, 115.0, 121.0)
check("T3: out in full", t["status"].startswith("CLOSED — T3 hit"), t["status"])
b, t = run(mk(plan=L, premium=False), 25150.0, 25160.0, st=25130.0)
check("index ticket: at T2 the stop is T1 (25100) - the Supertrend 25130 still ignored", t["index_sl"] == 25100.0, t["index_sl"])
b, t = run(mk(plan=L, premium=False, option_type="PE"), 24850.0, 24901.0)
check("a PE index ticket: T2 (24860) touched, stop to T1 (24900), closed above it",
      t["index_sl"] == 24900.0 and t["status"] == "CLOSED — stop-loss hit (at T1, after T2)", (t["index_sl"], t["status"]))
b, t = run(mk(plan="breakeven_t1"), 106.0, 115.0)
check("the plain breakeven_t1 still does nothing at T2", t["premium_sl"] == 90.0, t["premium_sl"])
check("the reading flags the ladder", '"t1_at_t2": (getattr(config, "RULES_EXIT", "steps") == "breakeven_t1_t2"' in fsrc)
check("the Signal ladder names a T2 step 'at T1 (T2 reached)'", '" · at T1 (T2 reached)"' in web)
_was = config.RULES_EXIT
config.RULES_EXIT = L
check("how-it-works describes the ladder when it is on", "when T2 is reached it moves up to T1" in nbs_site.how_page())
config.RULES_EXIT = _was

print()
print("FAILED:" if fails else "ALL PASSED", *fails, sep="\n  " if fails else "")
sys.exit(1 if fails else 0)
