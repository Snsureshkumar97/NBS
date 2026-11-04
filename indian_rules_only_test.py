#!/usr/bin/env python3
"""The Indian market runs the rules alone (the user, 4 Nov 2026: "just remove all the strategies in indian market and keep
our current rule for change as before as soon as the target hits the target 1 stop loss will change to target 1 as before
we had it"). A real TicketBook with every strategy saved on: none is honoured or offered, the saved choices survive, the
account's own vote rule and trades a day still count, crypto keeps its systems, and T1 moves the stop on the touch. No
network."""
import datetime as dt
import json
import os
import sys
import tempfile

os.environ["TRADING_TOOL_HOME"] = tempfile.mkdtemp()
os.environ["ENABLE_CRYPTO"] = "1"             # a crypto-market book has its instruments, as the server runs
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config
import tickets

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
NOW = dt.datetime(2026, 11, 5, 10, 7, 0, tzinfo=IST)
tickets.now_ist = lambda: NOW

fails = []
def check(name, cond, extra=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {extra}")
    if not cond:
        fails.append(name)


ALL4 = ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY")
SAVED = {"systems_by": {"NIFTY": "tv_rating", "BANKNIFTY": "trend_rider", "SENSEX": "camarilla", "MIDCPNIFTY": "tv_rating"},
         "bigc_by": {k: "on" for k in ALL4}, "expiry_by": {k: "far" for k in ALL4}, "levels_by": {k: "on" for k in ALL4},
         "votes_by": {"NIFTY": "tested"}, "day_trades_by": {"SENSEX": "one"}}


def book(market="nse_index"):
    path = os.path.join(tempfile.mkdtemp(), "t.csv")
    json.dump(SAVED, open(path + ".settings.json", "w"))
    return tickets.TicketBook(owner=None, market=market, path=path)


print("1. EVERY STRATEGY SAVED ON: NONE IS HONOURED")
check("the switch ships on", config.INDIAN_RULES_ONLY is True)
b = book()
check("every index runs the rules", [b.system_for(k) for k in ALL4] == ["rules"] * 4, [b.system_for(k) for k in ALL4])
check("the big candle is off", [b.big_candle_for(k) for k in ALL4] == ["off"] * 4)
check("the nearest expiry", [b.expiry_for(k) for k in ALL4] == ["nearest"] * 4)
check("the levels check is off", [b.levels_for(k) for k in ALL4] == ["off"] * 4)
check("a ticket is not held for a far price or a level", b._far_hold({"index": "NIFTY"}) is None
      and b._levels_hold({"index": "NIFTY"}) is None)

print("2. THE ACCOUNT'S OWN RULE SETTINGS STILL COUNT")
check("the vote rule it chose", b.votes_rule_for("NIFTY") == "tested" and b.votes_rule_for("BANKNIFTY") == config.VOTES_RULE_DEFAULT)
check("the trades a day it chose", b.day_trades_for("SENSEX") == "one" and b.day_trades_for("NIFTY") == "any")

print("3. NOTHING TO PICK ON THE PAGE")
s = b.session()
for field in ("system_choices", "bigc_choices", "expiry_choices", "levels_choices"):
    check(f"{field} is empty, so its Trade settings column is not drawn", s[field] == [], s[field])
check("no index has its own system list", not s["system_choices_by"], s["system_choices_by"])
check("the vote rule and trades a day stay offered", s["votes_choices"] and s["day_trades_choices"])
src = open(os.path.join(HERE, "web_server.py")).read()
check("the big candle's explanation goes with its column", 'if(bn) bn.hidden = !bigcOn;' in src and '<span id="bigcnote">' in src)
fsrc = open(os.path.join(HERE, "feeds.py")).read()
check("the home pane's big candle block goes too", "and not self.tickets.rules_only() else None)" in fsrc)

print("4. A STALE PAGE CANNOT SET ONE, AND THE SAVED CHOICES ARE NOT ERASED")
b.configure(system="tv_rating", system_index="NIFTY")
b.configure(bigc="on", bigc_index="NIFTY")
b.configure(expiry="far", expiry_index="NIFTY")
b.configure(levels="on", levels_index="NIFTY")
check("still the rules, nearest, no levels, no big candle", (b.system_for("NIFTY"), b.expiry_for("NIFTY"), b.levels_for("NIFTY"),
      b.big_candle_for("NIFTY")) == ("rules", "nearest", "off", "off"))
b.configure(day_trades="any", day_trades_index="SENSEX")
kept = json.load(open(b.path + ".settings.json"))
check("saving another setting keeps them on disk", kept["systems_by"] == SAVED["systems_by"] and kept["expiry_by"]["NIFTY"] == "far")
config.INDIAN_RULES_ONLY = False
b2 = tickets.TicketBook(owner=None, market="nse_index", path=b.path)
check("switched back off they all return", (b2.system_for("NIFTY"), b2.expiry_for("NIFTY"), b2.levels_for("NIFTY"))
      == ("tv_rating", "far", "on"))
config.INDIAN_RULES_ONLY = True

print("5. CRYPTO IS UNTOUCHED")
c = book("crypto")
names = [k for k in config.instruments_in("crypto") if k in config.CRYPTO_SYSTEMS]
check("its instruments keep their systems to choose from", names and all(c.system_choices_for(k) for k in names)
      and c.session()["system_choices"], names)
k = names[0]
other = [x for x in c.system_choices_for(k) if x != c.system_for(k)][0]
c.configure(system=other, system_index=k)
check("and can still change them", c.system_for(k) == other, (c.system_for(k), other))

print("6. T1 MOVES THE STOP ON THE TOUCH")
check("the setting ships on the touch", config.STEP_STOP_AT_CANDLE_CLOSE == 0, config.STEP_STOP_AT_CANDLE_CLOSE)


def trade(system="rules"):
    return {"index": "NIFTY", "option_type": "CE", "strike": 24000, "entry_time": "10:00:00", "entry_spot": 24000.0,
            "entry_ts": NOW - dt.timedelta(minutes=7), "entry_ltp": 90.0, "use_premium": True, "lot_size": 65, "lots": 1,
            "exit_at": "T3", "system": system, "index_targets": [], "index_sl": None,
            "premium_targets": [105.0, 114.0, 120.0], "premium_sl": 70.0,
            "hit": {"T1": False, "T2": False, "T3": False}, "hit_time": {"T1": None, "T2": None, "T3": None},
            "sl_hit": False, "sl_hit_time": None, "time_breakeven_done": False, "status": "OPEN", "trade_id": "NIFTY-t"}


b = book()
b.books["NIFTY"].trade = trade()
b.tick_price("NIFTY", 106.0)                       # touches T1 (105) mid-candle, at 10:07
t = b.books["NIFTY"].trade
check("T1 touched at 10:07: the stop is T1 at once, not at the 10:15 close", t["hit"]["T1"] and t["premium_sl"] == 105.0
      and not t.get("stop_pending"), (t["premium_sl"], t.get("stop_pending")))
b.tick_price("NIFTY", 104.5)                       # the very next tick falls back under T1
t = b.books["NIFTY"].trade
check("a fall back under T1 then closes it at the T1 stop (the behaviour asked for, with its 13 Oct cost)",
      "T1" in str(t["status"]) and t["status"] != "OPEN", t["status"])

print()
print("FAILED: " + ", ".join(fails) if fails else "ALL OK")
sys.exit(1 if fails else 0)
