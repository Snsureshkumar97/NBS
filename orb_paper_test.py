"""Offline NIFTY 15m paper ORB fixtures, with optional local study parity."""
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile

os.environ["TRADING_TOOL_HOME"] = tempfile.mkdtemp()
os.environ["TRADING_TOOL_LOGS"] = os.path.join(os.environ["TRADING_TOOL_HOME"], "logs")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pandas as pd

import config
import orb_paper as orb
import signal_engine as se
import tickets

fails = []
def check(name, cond, extra=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}  {extra if not cond else ''}")
    if not cond:
        fails.append(name)


IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
DAY = dt.date(2026, 12, 7)


def frame(rows, d="2026-12-07", start="09:15"):
    idx = pd.date_range(f"{d} {start}", periods=len(rows), freq="15min", tz="Asia/Kolkata")
    return pd.DataFrame(rows, columns=["Open", "High", "Low", "Close"], index=idx)


# 85 earlier trading days: each 200 points high to low, opening bars 60..119 points - shares 0.30..0.595
prior = [d.date() for d in pd.bdate_range(end=DAY - dt.timedelta(days=1), periods=85)]
stats = {d: (200.0, (22500.0 + (60 + i % 60) / 2, 22500.0 - (60 + i % 60) / 2)) for i, d in enumerate(prior)}

print("1. THE SETTINGS AND THE WIDE-DAY CHECK")
check("the new paper setting for Nifty", config.ORB_PAPER == {"indices": ("NIFTY",), "range_min": 15,
      "last_close": (15, 0), "exit": (15, 15), "adr_days": 20, "width_days": 60, "safety_r": 50.0, "history_days": 150})
hist = [r for _, r in orb.ratio_history(stats)][-60:]
w = orb.width(stats, DAY, (22560.0, 22440.0))
check("a 120-point opening bar on 200-point days (0.60) is wide against the previous 60 days' median",
      w["wide"] is True and abs(w["ratio"] - 0.6) < 1e-9 and abs(w["median"] - float(pd.Series(hist).median())) < 1e-12, w)
n = orb.width(stats, DAY, (22540.0, 22480.0))
check("a 60-point one (0.30) is narrow", n["wide"] is False, n)
eq = orb.width(stats, DAY, (22500.0 + w["median"] * 100, 22500.0 - w["median"] * 100))
check("exactly the median counts as wide (the study's 'not narrow')", eq["wide"] is True, eq)
short = {d: v for d, v in list(stats.items())[-70:]}
check("fewer than 20 + 60 days of history: no answer, so no trade", orb.width(short, DAY, (22560.0, 22440.0))["wide"] is None)
fut = {**stats, DAY + dt.timedelta(days=1): (5000.0, (30000.0, 20000.0))}
check("only days before the day are read", orb.width(fut, DAY, (22560.0, 22440.0)) == w)

print("2. THE RANGE AND THE BREAKOUT")
first_hour = [(22500, 22560, 22440, 22520), (22520, 22540, 22450, 22460),      # 09:15 high 22,560, 09:15 low 22,440
              (22460, 22500, 22450, 22490), (22490, 22520, 22470, 22510)]      # 09:45, 10:00
today_rows = first_hour + [(22510, 22555, 22500, 22550),                       # 10:15 - inside
                           (22550, 22600, 22520, 22590),                       # 10:30 - closes above 22,560: THE ONE
                           (22590, 22700, 22585, 22690)]                       # 10:45
day = frame(today_rows)
check("the opening bar: 22,560 / 22,440", orb.opening_range(day) == (22560.0, 22440.0), orb.opening_range(day))
check("a day that does not open at 09:15 has no range", orb.opening_range(frame(today_rows, start="09:30")) is None)
b = orb.breakout(day, 22560.0, 22440.0)
check("the 10:30 candle's close above the range: a call, stop at its low",
      b is not None and b[0] == day.index[5] and b[1] == 1 and b[2] == 22520.0 and b[3] == 22590.0, b)
early = frame(first_hour[:3] + [(22490, 22600, 22480, 22580)] + today_rows[4:])
check("a breakout inside the old first hour now counts",
      orb.breakout(early, 22560.0, 22440.0)[0] == early.index[3])
late = frame(first_hour + [(22500, 22520, 22490, 22500)] * 19 + [(22500, 22600, 22495, 22590)])     # the 15:00 candle
check("a breakout after the 15:00 close: no trade", late.index[-1].strftime("%H:%M") == "15:00"
      and orb.breakout(late, 22560.0, 22440.0) is None)
last_ok = frame(first_hour + [(22500, 22520, 22490, 22500)] * 18 + [(22500, 22600, 22495, 22590)])  # the 14:45 candle
check("on the 15:00 close: still taken", orb.breakout(last_ok, 22560.0, 22440.0) is not None)
put = frame(first_hour + [(22450, 22460, 22400, 22410)])
check("a close below the range: a put, stop at the candle's high", orb.breakout(put, 22560.0, 22440.0)[1:3] == (-1, 22460.0))
bad = frame(first_hour + [(22600, 22620, 22570, 22570), (22560, 22565, 22420, 22430)])
check("a side whose stop is not on the right side of its close is out for the day - the other side's later close trades",
      orb.breakout(bad, 22560.0, 22440.0)[:2] == (bad.index[5], -1), orb.breakout(bad, 22560.0, 22440.0))
again = frame(today_rows + [(22690, 22700, 22300, 22320)])
check("one a day: a later close below the range changes nothing", orb.breakout(again, 22560.0, 22440.0) == b)

print("3. THE READING ON THE LAST CLOSED CANDLE")
forming = pd.concat([day.iloc[:6], frame([(22590, 22600, 22585, 22595)], start="10:45")])       # 10:45 forming
at = lambda hm: pd.Timestamp(f"2026-12-07 {hm}", tz="Asia/Kolkata")
ev = orb.evaluate("NIFTY", forming, now=at("10:45:40"), stats=stats)
check("the 10:30 candle's close: a call, stop at its low, fresh in its first two minutes",
      ev["ready"] and ev["side"] == 1 and ev["stop"] == 22520.0 and ev["fresh"] and ev["values"]["wide"] is True, ev)
ev_late = orb.evaluate("NIFTY", forming, now=at("10:50"), stats=stats)
check("five minutes on: still the reading, not fresh", ev_late["side"] == 1 and not ev_late["fresh"])
ev_nohist = orb.evaluate("NIFTY", forming, now=at("10:45:40"), stats=None)
check("no history yet: no trade, and why", ev_nohist["side"] == 0 and "Not enough history" in ev_nohist["why"], ev_nohist["why"])
narrow_day = frame([(22500, 22530, 22490, 22520), (22520, 22540, 22480, 22500), (22500, 22520, 22490, 22510),
                    (22510, 22520, 22495, 22515), (22515, 22560, 22510, 22555), (22555, 22560, 22550, 22555)])
ev_n = orb.evaluate("NIFTY", narrow_day, now=at("10:30:30"), stats=stats)
check("a narrow day: no trade, and why", ev_n["side"] == 0 and "narrow" in ev_n["why"] and ev_n["values"]["wide"] is False,
      ev_n["why"])
yday = frame([(22500, 22510, 22490, 22500)] * 25, d="2026-12-04")
ev_fh = orb.evaluate("NIFTY", pd.concat([yday, day.iloc[:1]]), now=at("09:29:59"), stats=stats)
check("inside the opening bar: building the range", ev_fh["side"] == 0 and "Building the opening range" in ev_fh["why"],
      ev_fh["why"])
after = pd.concat([day, frame([(22690, 22700, 22680, 22695)], start="11:00")])
ev2 = orb.evaluate("NIFTY", after, now=at("11:00:20"), stats=stats)
check("the next close: no trade, and why", ev2["side"] == 0 and "Today's breakout was the 10:45 close" in ev2["why"],
      ev2["why"])

# Later bars greatly widen the first hour but never affect its opening numerator.
history = pd.concat([frame([(22500,22530,22470,22500), (22500,22600,22400,22500)]
                           + [(22500,22510,22490,22500)]*23, d=d) for d in prior])
actual = orb.day_ranges(history.tz_convert("UTC"))
check("15m median from raw history", orb.width(actual, DAY, (22560,22440))["median"] == .3)
check("hourly rows cannot supply 15m history", all(v is None for v in orb.day_ranges(history.groupby(history.index.date).nth([0,4,8,12])).values()))
short_history = history.iloc[-80*25:]
broken = pd.concat([short_history,short_history.iloc[-25:-24]]).sort_index()
check("duplicate day cannot complete baseline", orb.width(orb.day_ranges(broken), DAY, (22560,22440))["wide"] is None)
# Five surplus days make silent substitution of older dates observable.
def extra(d, time):
    return pd.concat([history, frame([first_hour[0]], d=d, start=time)]).sort_index()


for label, raw, date in [
        ("missing opening bar", history.drop(history.index[-25]), prior[-1]),
        ("missing middle bar in oldest ADR", history.drop(history.index[-80*25+6]), prior[-80]),
        ("truncated prior day", history.iloc[:-3], prior[-1]),
        ("duplicate bar", pd.concat([history, history.iloc[-26:-25]]).sort_index(), prior[-2]),
        ("pre-open bar", extra(prior[-3],"09:00"), prior[-3]),
        ("post-close bar", extra(prior[-3],"15:30"), prior[-3]),
        ("special evening session", extra(DAY-dt.timedelta(days=1),"18:00"), DAY-dt.timedelta(days=1)),
        ("full weekend session", pd.concat([history, history.iloc[-25:].shift(freq="1D")]),
         DAY-dt.timedelta(days=2))]:
    damaged = orb.day_ranges(raw)
    assert date in damaged and damaged[date] is None
    ratios = orb.ratio_history(damaged)
    assert len(ratios) == len(damaged)-20 and any(r is None for _,r in ratios[-60:])
    result = orb.evaluate("NIFTY", forming, now=at("10:45:40"), stats=damaged)
    check(label+" prevents substitution from older history",
          result["side"] == 0 and result["values"]["wide"] is None
          and orb.width(damaged, DAY, (22560,22440))["median"] is None)
outside = orb.day_ranges(history.drop(history.index[-81*25]))
check("bad date outside 20+60 does not poison the baseline", orb.width(outside, DAY, (22560,22440))["wide"])
weekend = orb.evaluate("NIFTY", forming.shift(freq="-1D"), now=at("10:45:40")-dt.timedelta(days=1), stats=actual)
check("weekend session unavailable even at regular hours", not weekend["ready"] and not weekend["side"])

fast = frame([first_hour[0], (22520,22600,22500,22590), (22590,22900,22000,22010)])
def read(data, hm):
    return orb.evaluate("NIFTY", data, now=at(hm).tz_convert("UTC"), stats=actual)

regular = frame([(22500, 22560, 22440, 22500)] * 25)
gap = regular.drop(regular.index[4])
check("15:29 still accepts the 15:15 forming marker", read(regular, "15:29")["ready"])
check("15:29 still diagnoses a missing bar", "Missing" in read(gap, "15:29")["why"])
for hm in ("15:30", "23:27"):
    for label, data in (("complete", regular), ("gap", gap), ("absent", None)):
        result = read(data, hm)
        check(f"{hm} {label} data is outside regular hours",
              "unavailable outside regular hours" in result["why"] and not result["ready"]
              and not result["fresh"] and result["side"] == 0 and not result["values"])

ready = read(fast.iloc[:2], "09:30")
check("09:30 range only, ignore forming breakout", ready["ready"] and ready["values"]["range_low"] == 22440
      and ready["side"] == 0 and read(fast.iloc[:2], "09:44:59")["side"] == 0)
entry = read(fast, "09:45")
check("09:45 first breakout, stop at 09:30 bar low", entry["side"] == 1 and entry["stop"] == 22500 and entry["fresh"])
for desc, data in [("missing",fast.iloc[1:]), ("duplicate",pd.concat([fast.iloc[:1],fast])),
                   ("misaligned",fast.rename(index={fast.index[0]:at("09:15:01")})),
                   ("missing breakout",fast.iloc[[0,2]]), ("missing marker",fast.iloc[:2]),
                   ("nonfinite",fast.replace(22560,float("inf"))), ("nan",fast.replace(22440,float("nan"))),
                   ("invalid OHLC",fast.replace(22440,22550)), ("future",day), ("old session",yday)]:
    result = read(data,"09:45")
    check(desc, not result["ready"] and not result["fresh"] and not result["side"] and not result["values"])
check("REST fetched before close cannot be promoted", not orb.evaluate("NIFTY",fast,at("09:45"),actual,
      fetched=at("09:44:59"))["ready"])

print("4. WHAT IT WRITES - A COPY")
chain = {"available": True, "spot": 22590.0, "expiry": "2026-12-09",
         "strikes": [{"strike": float(k), "call_ltp": 120.0 + (22600 - k) * 0.5, "put_ltp": 110.0 + (k - 22600) * 0.5,
                      "call_bid": 119.5, "call_ask": 120.5, "put_bid": 109.5, "put_ask": 110.5} for k in range(22400, 22850, 50)]}
oi = dict(se.compute_option_chain_signal(dict(chain, pcr=1.0, max_pain=22600, top_call_oi_strike=22800,
                                              top_put_oi_strike=22400)), available=True, strikes=chain["strikes"])
tech = {"last_close": 22590.0, "last_rsi": 50.0, "last_atr": 30.0, "ema_fast": 22600.0, "ema_slow": 22600.0, "trend_score": 0,
        "macd_score": 0, "macd_hist": 0.0, "rsi_score": 0, "vwap_score": 0, "di_score": 0, "st_score": 0, "vol_score": 0,
        "plus_di": 20.0, "minus_di": 20.0, "adx": 15.0, "adx_ok": False, "vwap": 22600.0, "vwap_gap": 10.0,
        "last_swing_low": 22560.0, "last_swing_high": 22660.0, "total_score": 0, "max_score": 4}
base = se.build_recommendation("NIFTY", tech, oi, 50)
base["candles"] = forming
before = dict(base)
out = orb.apply(base, ev, "NIFTY")
R = out["spot"] - 22520.0
check("a call at the money, stop at the candle's low, original 50R gate",
      out["option_type"] == "CE" and out["index_stop_loss"] == 22520.0 and out["target_basis"] == "rule"
      and out["index_targets"][2] == round(out["spot"] + 50 * R, 2), (out.get("index_stop_loss"), out.get("index_targets")))
check("its own system and name, no cooldown", out["rule"]["system"] == "orb" and out["rule"]["label"] == "Nifty ORB 15m"
      and out["rule"]["no_cooldown"])
check("the engine's own recommendation is untouched", set(base) == set(before) and all(base[k] is before[k] for k in base)
      and "rule" not in base, [k for k in base if base.get(k) is not before.get(k)])

print("5. A PAPER BOOK OF ITS OWN - NEVER A REAL ORDER, NEVER THE RULES' BOOK")
CLOCK = {"now": dt.datetime(2026, 12, 7, 10, 45, 40, tzinfo=IST)}
tickets.now_ist = lambda: CLOCK["now"]


from data_providers import KiteStreamer

TOKEN = 817
ENTRY = out["live_ltp"]


class FakeFeed:
    candles = forming
    email, market = "orb-test@example.invalid", "nse_index"

    def __init__(self):
        self.connect()

    def connect(self):
        # No socket, SDK or subscription. Exercise the real FULL packet recorder.
        st = self.streamer = KiteStreamer("", "")
        st.connected = True
        st._stock_connected_at = CLOCK["now"].timestamp() - 10
        st._full_tokens = {TOKEN, TOKEN+1}
        self.chain_toks = {"NIFTY": {"on":st, "expiry":chain["expiry"], "streamed":{TOKEN},
                                     "map":{(out["suggested_strike"], "CE"):TOKEN}}}
        self.tick()

    def tick(self, price=ENTRY, token=TOKEN, age=0):
        now = CLOCK["now"]
        packet = {"instrument_token":token, "last_price":price, "last_trade_time":now-dt.timedelta(seconds=age)}
        with self.streamer._lock:
            self.streamer._record_book([packet], now.timestamp())

    def orb_frame(self, name):
        return self.candles, CLOCK["now"]


def advance(desk, end):
    # Timely observed trades for the entire holding period, leaving the last
    # packet queued for the caller's step() or price_tick().
    while CLOCK["now"] < end:
        CLOCK["now"] = min(end, CLOCK["now"] + dt.timedelta(seconds=4))
        desk.feed.tick()
        if CLOCK["now"] < end:
            desk.price_tick()


feed = FakeFeed()
desk = orb.PaperDesk(feed)
desk.hist["NIFTY"] = (DAY, stats)
check("its own log, orb_15m_1p5r_trades.csv, beside the account's trades.csv - no listener, no re-arm, one lot",
      desk.book.path.endswith("orb_15m_1p5r_trades.csv") and desk.book.listeners == [] and desk.book.auto_rearm is False
      and desk.book.lots_for("NIFTY") == config.lot_choices("nse_index")[0])
check("Nifty only", desk.indices() == ("NIFTY",) and desk.step("SENSEX", dict(base)) == [])
fresh = dict(base)
evs = desk.step("NIFTY", fresh)
t = desk._open_trade("NIFTY")
check("the fresh breakout opens a paper ticket - its system, one stop, a plain exit (no steps, no breakeven)",
      any(e.get("kind") == "opened" for e in evs) and t is not None and t["system"] == "orb" and t["plain_exit"]
      and not tickets.rules_exit(t) and not tickets.breakeven_at_t1(t) and tickets.near_plan(t) == [], evs)
check("the engine's reading handed in is not touched", "rule" not in fresh)
check("the reading is kept for the Dashboard", desk.readings["NIFTY"]["side"] == 1
      and desk.readings["NIFTY"]["range_high"] == 22560.0 and desk.readings["NIFTY"]["wide"] is True)
advance(desk, at("11:00:30"))
feed.candles = after
check("a second breakout reading while it is open: nothing new", not any(
    e.get("kind") == "opened" for e in desk.step("NIFTY", dict(base, candles=after))))
advance(desk, at("15:15:00"))
evs = desk.step("NIFTY", dict(base, candles=after))
check("out at 15:15", desk._open_trade("NIFTY") is None and evs and evs[0].get("kind") == "closed"
      and orb.EXIT_STATUS in open(desk.book.path).read(), evs[:1])
pub = desk.public()
check("the Dashboard's figures: the reading, no open ticket, its record", pub["record"]["closed"] == 1
      and pub["order"] == ["NIFTY"] and pub["by_index"]["NIFTY"]["range_low"] is None, pub["record"])
main_path = tickets.trade_log.user_log_path(feed.email, "nse_index")
check("nothing in the account's own trade log", not os.path.exists(main_path) or "orb" not in open(main_path).read())
desk2 = orb.PaperDesk(feed)
check("after a restart it reads the same record", desk2.public()["record"]["closed"] == 1)


print("5b. READ-ONLY RESTART GUARDS")
from pathlib import Path
from unittest.mock import patch
import csv
import io

# Capture bytes from the actual 15m book and its original CSV logger. Both versions
# use that schema. A simulated tick exercises the normal in-process stop.
def account(tag):
    f = FakeFeed()
    f.email = tag+"@example.invalid"
    return f


def start(f, offset=0):
    CLOCK["now"] = at("10:45:40") + dt.timedelta(days=offset)
    f.connect()
    f.candles = forming.shift(freq=pd.Timedelta(days=offset))
    d = orb.PaperDesk(f)
    d.hist["NIFTY"] = (CLOCK["now"].date(), stats)
    assert not d.book.listeners and not d.book.auto_rearm
    return d


def paths(f):
    folder = Path(tickets.trade_log.user_log_path(f.email, f.market)).parent
    return folder/"orb_trades.csv", folder/"orb_15m_1p5r_trades.csv", folder/"orb_15m_trades.csv"


# Replay the original placement through the same ticket gates on independent books.
for low in (22520., 22519.95):
    original = start(account("original-"+str(low)))
    current = start(account("current-"+str(low)))
    bars = forming.copy()
    bars.loc[bars.index[-2], "Low"] = low
    original.feed.candles = current.feed.candles = bars
    signal = orb.evaluate("NIFTY", bars, now=CLOCK["now"], stats=stats)

    def placement(r):
        return orb.trend_rider.place(dict(base), dict(out["rule"], target_r=r), signal,
                                     {"target_r": r}, None, "the opening range breakout", lambda *_: [])

    old = placement(50.)
    new = orb.apply(base, signal, "NIFTY")
    assert old["index_targets"] == new["index_targets"]
    if low == 22519.95:
        rounded = placement(1.5)
        assert rounded["risk_points"] == 70.05 and rounded["index_targets"][2] == 22695.07
        assert current.book._reward_hold("NIFTY", rounded)[0] == "low_rr"
    assert original.book.update("NIFTY", old)[0]["kind"] == "opened"
    assert current.step("NIFTY", fresh)[0]["kind"] == "opened"
    for desk_case in (original, current):
        trade = desk_case._open_trade("NIFTY")
        assert (trade["option_type"], trade["strike"], trade["index_sl"], trade["premium_sl"]) == (
            "CE", 22600., low, old["premium_stop_loss"])
        assert trade["reward_risk"] == 1.5 and trade["premium_targets"] == [
            round(120 + 1.5 * (120 - old["premium_stop_loss"]), 2)]
    check(f"original and current entry, strike and stops agree at low {low}", True)


f = account("tick")
active = start(f)
check("absent logs allow a fresh entry", active.public()["journal_15m"]["state"] == "absent"
      and active.public()["legacy_60m"]["state"] == "absent"
      and active.step("NIFTY", fresh)[0]["kind"] == "opened")
op = active._open_trade("NIFTY")
opened = paths(f)[1].read_bytes()
assert active.public()["journal_15m"]["state"] == "valid"
f.tick(op["premium_sl"]-1)
active.price_tick()
closed = paths(f)[1].read_bytes()
check("tick stop logged and validated", not active._open_trade("NIFTY") and b"stop-loss" in closed
      and active.public()["record"]["closed"] == 1)
restart = start(f)
check("same breakout after restart cannot re-enter", not restart.step("NIFTY", fresh)
      and not restart._open_trade("NIFTY") and paths(f)[1].read_bytes() == closed)
next_day = start(f, 1)
check("clean prior close permits next day", next_day.step("NIFTY", fresh)[0]["kind"] == "opened")
spot_path = paths(account("spot"))[0]
tickets.trade_log.log_open(dict(op, use_premium=False, status="OPEN"), fresh, at("10:45:40"), path=str(spot_path))
spot = spot_path.read_bytes()


def blocked(f, field, state, offset):
    files = paths(f)
    def snapshot():
        return [p.read_bytes() if p.exists() else None for p in files]
    before = snapshot()
    d = start(f, offset)
    with patch.object(f.streamer, "orb_drain", side_effect=AssertionError("orphan quote")) as quote:
        for hm in ("10:45:40", "15:15:01"):
            CLOCK["now"] = at(hm) + dt.timedelta(days=offset)
            d.price_tick()
            assert not d.step("NIFTY", fresh)
            assert not d.book.close_all_at_bell()
            pub = d.public()
            assert pub[field]["state"] == state, pub[field]
            assert pub[field]["blocked"] and "blocked" in pub[field]["status"]
            assert pub["by_index"]["NIFTY"]["ticket"] is None
            if state not in ("unresolved","valid"):
                assert pub[field]["record"] is None
        quote.assert_not_called()
    assert snapshot() == before


for i, field in enumerate(("legacy_60m","journal_15m","legacy_15m")):
    for kind, data in (("premium", opened), ("index", spot)):
        f = account(field+kind)
        path = paths(f)[i]
        path.write_bytes(data)
        state = "malformed or inconsistent" if i == 1 and kind == "index" else "unresolved"
        blocked(f, field, state, 0)
        blocked(f, field, state, 1)
        check(field+" "+kind+" orphan survives both restarts without quotes or writes", path.read_bytes() == data)
    # An externally supplied matched close releases the hold only on later days.
    f = account(field+"resolved")
    path = paths(f)[i]
    path.write_bytes(opened)
    d = start(f, 1)
    assert d.public()[field]["state"] == "unresolved"
    path.write_bytes(closed)
    assert d.step("NIFTY", fresh)[0]["kind"] == "opened"
    if i != 1:
        check("legacy closed record separate from current open", d.public()[field]["record"]["closed"] == 1
              and d.public()["record"]["closed"] == 0 and path.read_bytes() == closed)
    rows = list(csv.reader(io.StringIO(closed.decode())))
    bad = io.StringIO()
    rows[-1][rows[0].index("pnl")] = "99999999"
    csv.writer(bad).writerows(rows)
    for tag, raw, state in [
            ("empty", b"", "truncated"), ("partial", closed[:-12], "truncated"),
            ("header", b"trade_id,event\n", "malformed or inconsistent"),
            ("duplicate", opened + opened.splitlines(keepends=True)[1], "malformed or inconsistent"),
            ("pnl", bad.getvalue().encode(), "malformed or inconsistent"),
            ("closeonly", closed.splitlines(keepends=True)[0]+closed.splitlines(keepends=True)[2],
             "malformed or inconsistent")]:
        f = account(field+tag)
        paths(f)[i].write_bytes(raw)
        blocked(f, field, state, 1)
    f = account(field+"denied")
    path = paths(f)[i]
    path.write_bytes(closed)
    real_open = open
    def denied(name, *args, **kwargs):
        if str(name) == str(path):
            raise PermissionError("fixture")
        return real_open(name, *args, **kwargs)
    with patch("builtins.open", denied):
        blocked(f, field, "unreadable", 1)
    d = start(f, 1)
    path.rename(path.with_suffix(".aside"))
    assert not d.step("NIFTY", fresh) and d.public()[field]["state"] == "missing after use"
    check(field+" rejects corrupt, unreadable and disappeared journals", not path.exists())

# Previous 15m logs used three placeholder rungs. Keep them byte-for-byte.
rows = list(csv.DictReader(io.StringIO(closed.decode())))
prior_csv = io.StringIO()
writer = csv.DictWriter(prior_csv, fieldnames=tickets.trade_log.FIELDS)
writer.writeheader()
for row in rows:
    writer.writerow(dict(row, t1=703.33, t2=1286.67, t3=1870., reward_risk=50.))
old = prior_csv.getvalue().encode()
f = account("prior-day")
paths(f)[2].write_bytes(old)
d = start(f)
assert not d.step("NIFTY", fresh) and not paths(f)[1].exists()
assert d.public()["legacy_15m"]["record"]["closed"] == 1 and not d.public()["record"]["closed"]
assert start(f, 1).step("NIFTY", fresh) and paths(f)[2].read_bytes() == old
f = account("misfiled")
paths(f)[1].write_bytes(old)
blocked(f, "journal_15m", "malformed or inconsistent", 1)
for i in (0, 2):
    f = account("race-prior-"+str(i))
    d = start(f)
    persist = d.current.persist
    def late_prior(*args):
        paths(f)[i].write_bytes(old)
        return persist(*args)
    with patch.object(d.current, "persist", late_prior):
        assert not d.step("NIFTY", fresh) and not paths(f)[1].exists()
    assert paths(f)[i].read_bytes() == old
check("prior 15m stays separate and both old logs are rechecked at OPEN", True)

f = account("legacy-closed")
paths(f)[0].write_bytes(closed)
d = start(f)
check("legacy-only close blocks a real same-day breakout", not d.step("NIFTY", fresh)
      and d.public()["legacy_60m"]["blocked"] and not paths(f)[1].exists())
check("paper range uses fetched candles", d.readings["NIFTY"]["bar_close"] == at("10:45").isoformat()
      and d.readings["NIFTY"]["source"] == "paper_rest_15m")
CLOCK["now"] = at("09:16") + dt.timedelta(days=1)
check("rollover clears reading", "range_high" not in d.public()["by_index"]["NIFTY"])

print("5c. VERIFIED JOURNAL WRITES")
real_open_log = tickets.trade_log.log_open
real_close_log = tickets.trade_log.log_close


def faulty(writer, mode):
    def write(*args, path):
        if mode == "false":
            return False
        if mode == "before":
            raise OSError("before append")
        if mode == "missing":
            return True
        if mode == "partial":
            with open(path, "ab") as stream:
                stream.write(b"NIFTY-20261207,")
            raise OSError("interrupted append")
        if mode == "wrong":
            return writer(dict(args[0], strike=22700), *args[1:], path=path)
        assert writer(*args, path=path)
        raise OSError("after append")
    return write


# Inspect both sync boundaries from inside the book lock. A reentrant
# public read must never find an OPEN before the final durability check.
f = account("sync-order")
d = start(f)
synced = []
real_sync = os.fsync


def observe_sync(fd):
    assert d._open_trade("NIFTY") is None
    assert d.public()["by_index"]["NIFTY"]["ticket"] is None
    real_sync(fd)
    synced.append(fd)


with patch("os.fsync", side_effect=observe_sync):
    accepted = d.step("NIFTY", fresh)
check("file and directory synced before publication",
      len(synced) == 2 and accepted[0]["kind"] == "opened" and d.public()["by_index"]["NIFTY"]["ticket"])
blocked(f, "journal_15m", "unresolved", 0)
blocked(f, "journal_15m", "unresolved", 1)

# The base TicketBook still handles failed logging as before, on isolated paper data.
plain = tickets.TicketBook(owner=None, market="nse_index", path=str(paths(account("generic"))[1]))
with patch.object(tickets.trade_log, "log_open", side_effect=OSError("fixture")), \
        patch.object(tickets.trade_log, "log_close", side_effect=OSError("fixture")):
    plain._open(plain.books["NIFTY"], out)
    check("generic ticket logging policy unchanged", plain.public("NIFTY")["ticket"]["status"] == "OPEN"
          and plain.close_ticket("NIFTY", "CLOSED — fixture", price=120)["kind"] == "closed")


for mode in ("before", "false", "missing", "partial", "after", "wrong", "sync"):
    f = account("entry-"+mode)
    d = start(f)
    path = paths(f)[1]
    fault = (patch("os.fsync", side_effect=OSError("sync")) if mode == "sync" else
             patch.object(tickets.trade_log, "log_open", faulty(real_open_log, mode)))
    with fault, patch.object(d.book, "_emit") as emit:
        assert not d.step("NIFTY", fresh)
        emit.assert_not_called()
    pub = d.public()
    assert pub["journal_15m"]["blocked"] and "OPEN write unverified" in pub["journal_15m"]["status"]
    assert pub["by_index"]["NIFTY"]["ticket"] is None and d._open_trade("NIFTY") is None
    with patch.object(f.streamer, "orb_drain", side_effect=AssertionError("no accepted entry")):
        d.price_tick()
        assert not d.step("NIFTY", fresh)
        CLOCK["now"] = at("15:16")
        assert not d.step("NIFTY", fresh)
    if mode in ("before","false","missing"):
        assert not path.exists()
        # No accepted ticket and no bytes: a clean restart may try once.
        assert start(f).step("NIFTY", fresh)[0]["kind"] == "opened"
        assert path.read_bytes() == opened
    blocked(f, "journal_15m", "truncated" if mode == "partial" else "unresolved", 0)
    if mode != "partial":
        assert len(path.read_bytes().splitlines()) == 2
    check("no publication on "+mode+" OPEN failure", True)


for exit_path in ("stop", "time", "target"):
    for mode in ("before", "false", "partial", "after", "sync"):
        f = account(exit_path+"-"+mode)
        d = start(f)
        assert d.step("NIFTY", fresh)[0]["kind"] == "opened"
        trade = d._open_trade("NIFTY")
        fault = (patch("os.fsync", side_effect=OSError("sync")) if mode == "sync" else
                 patch.object(tickets.trade_log, "log_close", faulty(real_close_log, mode)))
        with fault, patch.object(d.book, "_emit") as emit:
            if exit_path == "time":
                advance(d, at("15:15:00"))
                events = d.step("NIFTY", fresh)
                assert not any(e["kind"] == "closed" for e in events)
            else:
                f.tick(trade["premium_sl"] - 1 if exit_path == "stop" else trade["premium_targets"][0]+1)
                d.price_tick()
            emit.assert_not_called()
        pub = d.public()
        assert pub["record"] is None and "CLOSE write unverified" in pub["journal_15m"]["status"]
        assert d.book.session_net == 0 and not d.book.closed and not d._open_trade("NIFTY")
        raw = paths(f)[1].read_bytes()
        again = orb.PaperDesk(f)
        again.hist["NIFTY"] = (DAY, stats)
        state = again.public()["journal_15m"]
        expected = {"after":"valid", "sync":"valid", "partial":"truncated"}.get(mode, "unresolved")
        assert state["state"] == expected and state["blocked"], state
        assert not again.step("NIFTY", fresh) and paths(f)[1].read_bytes() == raw
        check(exit_path+" CLOSE "+mode+" failure has no synthetic outcome", True)


print("5d. OBSERVED PAPER EXITS")


def running(tag):
    f = account("obs-"+tag)
    d = start(f)
    assert d.step("NIFTY", fresh)[0]["kind"] == "opened"
    return d, f, d._open_trade("NIFTY")["premium_sl"]


# Pass actual JSON snapshots through the dashboard without a server or browser.
d, f, _ = running("dashboard")
f.tick(132.25)
f.tick(999., token=TOKEN+1)
d.step("NIFTY", dict(fresh, spot=23000., live_ltp=888.))
marked = d.public()
assert marked["by_index"]["NIFTY"]["ticket"]["now"] == 132.25
CLOCK["now"] += dt.timedelta(seconds=6)
f.tick(140.)
lost = d.public()
assert lost["journal_15m"]["state"] == "unresolved" and lost["by_index"]["NIFTY"]["ticket"] is None
assert not d.book.closed
page = Path(HERE, "web_server.py").read_text()
js = ("const CCY = 'INR';\n"
      + page[page.index("const num=(v,d=2)=>"):page.index("\n", page.index("const esc=s=>"))]
      + page[page.index("function ccySym("):page.index("function money2(")]
      + page[page.index("function orbLegacy("):page.index("// GATE TRACKS")]
      + "const snapshots = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        "console.log(JSON.stringify(snapshots.map(orb => orbDash({orb}))));")
node = shutil.which("node") or "/opt/homebrew/bin/node"
rendered = subprocess.run([node, "-e", js], input=json.dumps([marked, lost], allow_nan=False),
                          text=True, stdout=subprocess.PIPE, check=True, timeout=15)
opened_html, gap_html = json.loads(rendered.stdout)
assert all(part in opened_html for part in ("22600 CE", "Frozen option entry 120.00", "Premium stop ≤ 85.00",
                                           "Premium target ≥ 172.50", "Last premium 132.25",
                                           "Index reference only 22,520.00"))
assert "Observation gap" in gap_html and "no trade open" in gap_html
assert all(part not in gap_html for part in ("Last premium", "Frozen option entry", "Index reference only"))
check("dashboard uses frozen index stop and exact contract mark, clears both after a gap", True)

# The put's floor-clipped stop makes the generic delta projection wrong.
f = account("target-put")
d = start(f)
f.candles = frame(today_rows[:5] + [(22450, 22460, 22400, 22410), (22410, 22420, 22400, 22415)])
f.chain_toks["NIFTY"]["map"] = {(22400, "PE"): TOKEN}
f.tick(10.)
assert d.step("NIFTY", dict(fresh, spot=22410., atm_strike=22400))[0]["kind"] == "opened"
put_open = d.public()
tk = d.public()["by_index"]["NIFTY"]["ticket"]
assert (tk["option_type"], tk["index_stop"], tk["entry"], tk["stop"], tk["targets"]) == (
    "PE", 22460., 10., .05, [24.92]), tk
tk["targets"][0] = 20.  # a dashboard snapshot cannot change the trigger
f.tick(24.91)
d.price_tick()
assert d._open_trade("NIFTY")
f.tick(24.92)
d.price_tick()
check("PE exact rounded target after stop floor", d.book.closed[0]["status"] == orb.TARGET_STATUS)

# Exercise the assembled India chart with the desk's actual wire shape, including a retained close.
import web_server

def chart_bars(df):
    return [[int(t.timestamp()), *row] for t, *row in df.itertuples(name=None)]

chart_page = web_server.PAGE
chart_js = "\n".join(next(line for line in chart_page.splitlines() if line.startswith(prefix))
                     for prefix in ("const IST_S =", "const OC_STEP =")) + "\n"
chart_js += chart_page[chart_page.index("const num=(v,d=2)=>"):chart_page.index("const esc=s=>")]
chart_js += chart_page[chart_page.index("function chPaperRange("):chart_page.index("function chCpr(")]
fixtures = [marked, lost, put_open, d.public(), chart_bars(forming), chart_bars(f.candles)]
chart_js += r"""
const assert = require("assert");
const [call, lost, put, closed, bars, putBars] = JSON.parse(require("fs").readFileSync(0,"utf8"));
const now = call.by_index.NIFTY.asof, market = "nse_index";
Date.now = () => now*1000;
const CH = {key:"NIFTY", tf:"15m", at:Date.now(), data:{index:"NIFTY",market,interval:"15m",candles:bars}};
const LAST = {market,feed:"ok",market_open:true,stale:false};
const box = {}, $ = () => box;
const series = () => ({setData(rows){this.rows = rows}});
const LWC = {s:{orbHigh:series(),orbLow:series()},orbMarkers:{setMarkers(rows){this.rows = rows}}};
function draw(orb=call, marker=false){
  LAST.orb = orb;
  chOrb();
  assert.equal(LWC.orbMarkers.rows.length, marker ? 1 : 0, box.textContent);
  if(marker){
    assert.equal(LWC.orbMarkers.rows[0].time,bars.at(-1)[0]+IST_S);
    assert.match(LWC.orbMarkers.rows[0].text,/Paper book-stamp candle 10:45:40/);
    assert.equal(LWC.orbMarkers.rows[0].position,"aboveBar");
    assert(!("price" in LWC.orbMarkers.rows[0]));
  }
  return box.textContent;
}
assert.match(draw(call,true),/Open paper .*22600 CE.*₹120.00.*1.5R.*₹172.50.*Paper book stamp 10:45:40 IST.*Recorded NIFTY spot 22,590.00 points/);
assert(LWC.s.orbHigh.rows.every(x=>x.value===22560) && LWC.s.orbLow.rows.every(x=>x.value===22440));
assert.match(draw(lost),/Unresolved/);
CH.data.candles = putBars;
assert.match(draw(put,true),/22400 PE.*₹10.00.*₹24.92/);
assert.match(draw(closed,true),/Closed paper .*22400 PE.*₹24.92/);
const clone = o => JSON.parse(JSON.stringify(o));
const restart = clone(closed);
restart.by_index.NIFTY.ticket = null;
assert.match(draw(restart),/closed .*unavailable/);
CH.tf = CH.data.interval = "5m";
CH.data.candles = bars.flatMap((b,i)=>i===bars.length-1 ? [b] : [0,300,600].map(s=>[b[0]+s,...b.slice(1)]));
assert.match(draw(call,true),/₹172.50/);
CH.tf = "15m";
assert.doesNotMatch(draw(),/₹/);
CH.data.interval = "15m";
CH.data.candles = bars;
function patch(reading={}, ticket={}, top={}){
  draw(call,true); // Every rejection must remove an existing marker.
  const o = clone(call), r = o.by_index.NIFTY;
  Object.assign(r.ticket,ticket);
  Object.assign(r,reading);
  return draw(Object.assign(o,top));
}
for(const k of ["entry","stop","targets","expiry","strike","index","option_type","open","status","tracked_on",
                "system","reward_risk","trade_id","index_targets","exit_at","cfd"])
  assert.doesNotMatch(patch({},{[k]:undefined}),/₹/);
for(const p of [{entry:NaN},{entry:"120"},{stop:120},{stop:-1},{targets:[Infinity]},{targets:[171]},{targets:[172.501]},
                {targets:[172.5,200]},{targets:[]},{targets:null},{strike:0},{expiry:"2026-02-30"},
                {expiry:"2026-12-06"},{index:"SENSEX"},{option_type:"PE"},{status:"CLOSED"},{open:false},
                {tracked_on:"index"},{system:"rules"},{trade_id:"NIFTY-20261206-104540"},{reward_risk:2}])
  assert.doesNotMatch(patch({},p),/₹/);
for(const p of [{entry_time:null},{entry_time:"10:45:41"},{entry_time:"10:44:00"},{entry_time:"bad"},
                {entry_spot:null},{entry_spot:120},{entry_spot:Infinity}])
  assert.match(patch({},p),/₹172.50.*location unavailable/);
for(const p of [{asof:now-100},{asof:now+1},{range_high:1},{bar_close:null},{first:null},{ready:false},
                {source:"other"},{wide:false},{session:"2026-12-06"},{ticket:null}])
  assert.doesNotMatch(patch(p),/₹/);
for(const p of [{version:"orb_15m"},{journal_15m:null},{legacy_15m:{blocked:true}},{today:null}])
  assert.doesNotMatch(patch({},{},p),/₹/);
for(const [obj,key,value] of [[LAST,"stale",true],[LAST,"market_open",false],[LAST,"feed","unknown"],
    [CH,"at",0],[CH,"failed",true],[CH,"key","SENSEX"],[CH,"tf","1d"],[CH.data,"index","BANKNIFTY"],
    [CH.data,"candles",[]],[CH.data,"market","crypto"]]){
  const old = obj[key];
  draw(call,true);
  obj[key] = value;
  assert.doesNotMatch(draw(),/₹/);
  obj[key] = old;
}
const pending = clone(call), r = pending.by_index.NIFTY;
pending.journal_15m = {state:"absent",blocked:false};
r.ticket = null;
assert.match(draw(pending),/breakout close .*no confirmed/);
r.first = null;
assert.match(draw(pending),/15m close .*above 22,560.00 .*below 22,440.00 .*no confirmed/);
r.wide = false;
assert.match(draw(pending),/Narrow day/);
r.wide = null;
assert.match(draw(pending),/check unavailable/);
draw(call,true);
assert.doesNotMatch(draw(null),/₹/);
draw(call,true);
Date.now = () => (now+18000)*1000;
assert.doesNotMatch(draw(),/₹/);
"""
subprocess.run([node, "-e", chart_js], input=json.dumps(fixtures, allow_nan=False), text=True, check=True, timeout=15)
check("PaperDesk to chart, 5m and 15m, retained close, gaps and invalid snapshots", True)

for case in ("jump", "stop-first", "before-cutoff", "at-cutoff"):
    d, f, stop = running(case)
    target = 172.5
    f.tick(target+10, token=TOKEN+1)
    f.tick(target-.01)
    d.step("NIFTY", dict(fresh, spot=23000., live_ltp=999.))
    tk = d.public()["by_index"]["NIFTY"]["ticket"]
    assert (tk["entry"], tk["stop"], tk["targets"], tk["exit_at"], tk["index_targets"]) == (
        120., 85., [target], "T1", None)
    if "cutoff" in case:
        advance(d, at("15:14:59"))
        d.price_tick()
        if case == "at-cutoff":
            CLOCK["now"] = at("15:15:00")
    if case == "stop-first":
        f.tick(stop)
    f.tick(target+3)
    if case == "before-cutoff":
        CLOCK["now"] = at("15:15:00")
    f.tick(stop-1)
    d.public()
    d.price_tick()
    expected = {"stop-first":orb.STOP_STATUS, "at-cutoff":orb.EXIT_STATUS}.get(case, orb.TARGET_STATUS)
    row = d.book.closed[0]
    assert row["status"] == expected and row["exit"] == (stop if case == "stop-first" else target+3)
    with paths(f)[1].open(newline="") as stream:
        first, last = csv.DictReader(stream)
    assert first["reward_risk"] == last["reward_risk"] == "1.5"
    assert first["t1"] == last["t1"] == str(target) and not last["t2"] and not last["t3"]
    assert last["t1_hit"] == str(expected == orb.TARGET_STATUS) and last["sl_hit"] == str(expected == orb.STOP_STATUS)
    again = orb.PaperDesk(f)
    assert again.public()["record"]["net"] == row["pnl"] and again.public()["journal_15m"]["blocked"]
    check("CE frozen premium and first observed exit "+case, True)

for case in ("predates", "stale", "gap", "disconnect", "expiry"):
    f = account("target-"+case)
    d = start(f)
    f.tick(age=2)
    assert d.step("NIFTY", fresh)
    if case == "gap":
        CLOCK["now"] += dt.timedelta(seconds=6)
    f.tick(200, age={"predates":1, "stale":6}.get(case, 0))
    if case == "disconnect":
        f.streamer.connected = False
    if case == "expiry":
        f.chain_toks["NIFTY"]["expiry"] = "2026-12-16"
    d.price_tick()
    assert not d.book.closed and d.public()["journal_15m"]["state"] == "unresolved"
    check("unsafe target remains unresolved "+case, True)

d, f, _ = running("altered-open")
path = paths(f)[1]
with path.open(newline="") as stream:
    original, = csv.DictReader(stream)
with path.open("w", newline="") as stream:
    writer = csv.DictWriter(stream, fieldnames=tickets.trade_log.FIELDS)
    writer.writeheader()
    writer.writerow(dict(original, strike=22800))
before_edit = path.read_bytes()
assert not d.public()["by_index"]["NIFTY"]["ticket"]
f.tick(200.)
d.price_tick()
check("same ID with changed contract blocks publication and close",
      not d.book.closed and path.read_bytes() == before_edit)

f = account("after-hours")
d = start(f)
f.candles = gap
CLOCK["now"] = at("15:29")
assert not d.step("NIFTY", fresh)
assert "Missing" in d.public()["by_index"]["NIFTY"]["why"]
CLOCK["now"] = at("15:30")
check("dashboard expires the cached diagnosis without another step",
      d.public()["by_index"]["NIFTY"]["why"] == orb.OUTSIDE_HOURS)
CLOCK["now"] = at("23:27")
f.candles = regular
assert not d.step("NIFTY", fresh)
check("late dashboard shows no signal or ticket", d.readings["NIFTY"]["why"] == orb.OUTSIDE_HOURS
      and not d.public()["by_index"]["NIFTY"]["ready"] and not paths(f)[1].exists())

d, f, _ = running("after-hours-active")
assert d.public()["by_index"]["NIFTY"]["ticket"]["open"]
before_gap = paths(f)[1].read_bytes()
CLOCK["now"] = at("23:27")
f.candles = None
assert not d.step("NIFTY", fresh)
late = d.public()
check("after-hours status preserves the unresolved ticket warning and OPEN row",
      late["by_index"]["NIFTY"]["why"] == orb.OUTSIDE_HOURS
      and late["journal_15m"]["state"] == "unresolved" and late["journal_15m"]["blocked"]
      and paths(f)[1].read_bytes() == before_gap)


# A dashboard poll can drain the whole batch before the feed loop runs.
# Preserve the first stop, including its timestamp, across repeated public reads.
for case in ("fresh", "expired", "contended"):
    d, f, stop = running("public-first-"+case)
    path = paths(f)[1]
    original = path.read_bytes()
    f.tick(stop-1)
    f.tick(ENTRY+2)
    with patch.object(d.book, "_emit", wraps=d.book._emit) as emit:
        for _ in range(2):
            snapshot = d.public()
            assert snapshot["by_index"]["NIFTY"]["ticket"]["status"] == "OPEN"
            assert not d.book.closed and path.read_bytes() == original
        emit.assert_not_called()
        CLOCK["now"] += dt.timedelta(seconds=orb.MAX_GAP+1 if case == "expired" else 1)
        f.tick(ENTRY+4)
        if case == "contended":
            with patch("fcntl.flock", side_effect=BlockingIOError) as flock:
                d.price_tick()
                flock.assert_called_once()
        else:
            d.price_tick()
        d.price_tick()
        assert not d.step("NIFTY", fresh)
        snapshot = d.public()
        if case == "fresh":
            emit.assert_called_once()
            assert emit.call_args.args[0] == "closed"
            assert len(d.book.closed) == 1 and d.book.closed[0]["exit"] == stop-1
            assert snapshot["record"]["closed"] == 1
            with path.open(newline="") as stream:
                rows = list(csv.DictReader(stream))
            assert [row["event"] for row in rows] == ["OPEN", "CLOSE"]
            assert float(rows[-1]["exit"]) == stop-1 and rows[-1]["sl_hit"] == "True"
        else:
            emit.assert_not_called()
            assert not d.book.closed and not d.book.session_net and path.read_bytes() == original
            assert snapshot["journal_15m"]["blocked"] and not snapshot["by_index"]["NIFTY"]["ticket"]
            assert start(f, 1).public()["journal_15m"]["state"] == "unresolved"
    check("public before price_tick, "+case+" stop", True)

# Only pre-write contention permits the entry gate to reconsider the same bar.
for case in ("still-fresh", "expired", "other-writer"):
    f = account("busy-entry-"+case)
    d = start(f)
    path = paths(f)[1]
    with patch("fcntl.flock", side_effect=BlockingIOError) as flock:
        assert not d.step("NIFTY", fresh) and not path.exists()
        flock.assert_called_once()
    CLOCK["now"] += dt.timedelta(seconds=orb.ENTRY_WINDOW_S+1 if case == "expired" else 1)
    f.tick()
    if case == "other-writer":
        path.write_bytes(opened)
    events = d.step("NIFTY", fresh)
    if case == "still-fresh":
        assert len(events) == 1 and events[0]["kind"] == "opened"
    else:
        assert not events and d._open_trade("NIFTY") is None
        assert path.read_bytes() == opened if case == "other-writer" else not path.exists()
    check("busy OPEN reconsidered on a later feed pass, "+case, True)


# Exercise the real callback wiring with no reactor or socket. Reconnect
# between desk polls, even with the same object, must invalidate the watch.
import data_providers as dp
import types


class SocketFixture:
    MODE_FULL = "full"

    def __init__(self, *args):
        pass

    def connect(self, threaded):
        pass

    def subscribe(self, tokens):
        pass

    def set_mode(self, mode, tokens):
        pass


f = account("callbacks")
d = start(f)
st = f.streamer
with patch.dict(sys.modules, {"kiteconnect":types.SimpleNamespace(KiteTicker=SocketFixture)}), \
        patch.object(dp, "kite_reactor_problem", return_value=None), \
        patch.object(dp, "_on_reactor", side_effect=lambda fn, wait: (fn(), True)[1]):
    assert st.start()
ws = st._kws
with patch.object(dp.time, "time", side_effect=lambda: CLOCK["now"].timestamp()):
    ws.on_connect(ws, {})
    CLOCK["now"] += dt.timedelta(seconds=1)
    ws.on_ticks(ws, [dict(instrument_token=TOKEN, last_price=ENTRY, last_trade_time=CLOCK["now"])])
    assert d.step("NIFTY", fresh)[0]["kind"] == "opened"
    ws.on_close(ws, 1006, "fixture")
    ws.on_connect(ws, {})
    CLOCK["now"] += dt.timedelta(seconds=1)
    ws.on_ticks(ws, [dict(instrument_token=TOKEN, last_price=1., last_trade_time=CLOCK["now"])])
    d.price_tick()
check("socket reconnect between polls invalidates the watch", d.public()["journal_15m"]["state"] == "unresolved"
      and len(paths(f)[1].read_bytes().splitlines()) == 2)


for case in ("outage", "reconnected", "replaced", "lost-gap", "stale-trade", "future", "stale-cache",
             "wrong-token", "remapped", "wrong-expiry", "rollover", "bell", "overflow", "timed-gap"):
    d, f, stop = running(case)
    path = paths(f)[1]
    before = path.read_bytes()
    st = f.streamer
    # Neither a cached live premium nor the last recommendation is evidence.
    d.book.live_price("NIFTY", stop-1)
    st._prices[TOKEN] = stop-1
    if case == "outage":
        st.connected = False
    elif case == "reconnected":
        st._stock_connected_at = CLOCK["now"].timestamp()
        f.tick(stop-1)
    elif case == "replaced":
        f.connect()
        f.tick(stop-1)
    elif case == "lost-gap":
        CLOCK["now"] += dt.timedelta(seconds=6)
        f.tick(stop-1)
    elif case == "stale-trade":
        f.tick(stop-1, age=60)
    elif case == "future":
        f.tick(stop-1, age=-1)
    elif case == "stale-cache":
        CLOCK["now"] = at("15:15:00")
    elif case == "wrong-token":
        CLOCK["now"] += dt.timedelta(seconds=6)
        f.tick(stop-1, token=TOKEN+1)
    elif case == "remapped":
        f.chain_toks["NIFTY"]["map"][(out["suggested_strike"],"CE")] = TOKEN+1
        f.tick(stop-1)
    elif case == "wrong-expiry":
        f.chain_toks["NIFTY"]["expiry"] = "2026-12-16"
        f.tick(stop-1)
    elif case == "rollover":
        CLOCK["now"] += dt.timedelta(days=1)
        f.tick(stop-1)
    elif case == "bell":
        assert not d.book.close_all_at_bell()
    elif case == "overflow":
        for _ in range(513):
            f.tick()
    elif case == "timed-gap":
        advance(d, at("15:14:59"))
        d.price_tick()
        CLOCK["now"] = at("15:15:05")
        f.tick()
    d.price_tick()
    f.connect()
    f.tick(stop-1)
    d.price_tick()
    d.hist["NIFTY"] = (CLOCK["now"].date(), stats)
    assert not d.step("NIFTY", fresh)
    state = d.public()
    assert state["journal_15m"]["state"] == "unresolved", case
    assert state["journal_15m"]["blocked"] and "Observation gap" in state["journal_15m"]["status"]
    assert not d.book.closed and not d.book.session_net and not state["by_index"]["NIFTY"]["ticket"]
    assert path.read_bytes() == before
    check(case+" leaves one unresolved OPEN across restart", start(f,1).public()["journal_15m"]["blocked"])

d,f,stop = running("rebound")
f.tick(stop-1, token=TOKEN+1)
d.price_tick()
assert d._open_trade("NIFTY")
f.tick(stop-1)
f.tick(ENTRY)
d.step("NIFTY", fresh)
check("first observed stop survives a rebound before poll", d.book.closed[0]["exit"] == stop-1
      and d.public()["record"]["closed"] == 1)

d,f,stop = running("boundary")
advance(d, at("15:14:59"))
d.price_tick()
CLOCK["now"] = at("15:15:00")
d.price_tick()
assert not d.book.closed
f.tick(age=1)  # preceding last-trade time on a newly received packet
d.price_tick()
assert not d.book.closed
CLOCK["now"] = at("15:15:01")
f.tick(ENTRY+3)
d.price_tick()
check("time exit uses first fresh post-boundary trade", d.book.closed[0]["exit"] == ENTRY+3
      and d.book.closed[0]["status"] == orb.EXIT_STATUS and d.public()["record"]["closed"] == 1)

for case in ("disconnected", "wrong-expiry", "stale", "no-trade-time"):
    f = account("pre-"+case)
    d = start(f)
    if case == "disconnected":
        f.streamer.connected = False
    elif case == "wrong-expiry":
        f.chain_toks["NIFTY"]["expiry"] = "2026-12-16"
    elif case == "stale":
        f.tick(age=30)
    else:
        f.streamer._record_book([dict(instrument_token=TOKEN,last_price=ENTRY)],CLOCK["now"].timestamp())
    check("no entry on "+case, not d.step("NIFTY", fresh) and not paths(f)[1].exists())


class FakeProv:
    def get_ohlc(self, name, interval="15m", lookback_days=None):
        assert interval == "15m" and lookback_days == 150
        return pd.concat([yday, frame(first_hour)])          # a past day and today's first hour


feed._provider = lambda: (FakeProv(), "ok", "")
desk2._fetch("NIFTY", DAY)
check("the once-a-day history: through the feed's own provider, only the days before today kept",
      desk2.hist["NIFTY"][0] == DAY and set(desk2.hist["NIFTY"][1]) == {dt.date(2026, 12, 4)}
      and desk2.hist_error is None and not desk2._fetching, desk2.hist.get("NIFTY"))
with patch.object(FakeProv, "get_ohlc", return_value=extra(prior[-1], "09:00")):
    desk2._fetch("NIFTY", DAY)
    check("history fetch preserves evidence of extra opening rows", desk2.hist["NIFTY"][1][prior[-1]] is None)
feed._provider = lambda: (None, "missing", "Not connected to Zerodha yet.")
desk3 = orb.PaperDesk(feed)
desk3._fetch("NIFTY", DAY)
check("not connected: no history (so no trade), and the page is told why",
      "NIFTY" not in desk3.hist and desk3.public()["history_error"] == "Not connected to Zerodha yet.")

print("6. WIRED IN")
src = open(os.path.join(HERE, "feeds.py")).read()
web = open(os.path.join(HERE, "web_server.py")).read()
check("the feed: its own desk on the Indian market, every reading stepped, priced on the tick, closed at the bell, published",
      "self.orb = orb_paper.PaperDesk(self)" in src and "self.orb.step(name, rec)" in src
      and "self.orb.price_tick()" in src and "self.orb.book.close_all_at_bell()" in src
      and 'snap["orb"] = self.orb.public()' in src)
check("no listener is ever added to it", "self.orb.book.listeners" not in src)
check("the page: its own slot on the home pane (outside #kdash, so a phone shows it), the state",
      '<div class="bcdash" id="bcdash"></div>\n  <div class="bcdash" id="orbdash"></div>' in web
      and "function orbDash(s)" in web and '"orb": snap.get("orb")' in web and "Paper only - never a real order" in web)

print("7. OPTIONAL PARITY WITH 15m STUDY SETTINGS (six years)")
f5 = os.path.expanduser("~/trading-tool-logs/history/NIFTY_5m_6y.csv")
if not os.environ.get("ORB_STUDY_PARITY") or not os.path.exists(f5):
    print(f"  skip - optional study requires ORB_STUDY_PARITY and {f5}")
else:
    import numpy as np
    import indian_strategies_study as iss
    import orb_sweep_study as oss
    iss.opt_net = lambda *a, **k: 0.0                  # the entries only - no pricing
    oss.RANGES, oss.TFS, oss.STOPS, oss.TARGETS = (15,), (15,), ("candle",), (0.0,)
    _, rows = oss._build("NIFTY")
    study = oss._select(rows, "15:00", "any", "wide")
    sset = {(r.day, r.side, r.end_m) for r in study.itertuples()}
    x = pd.read_csv(f5, index_col=0)
    x.index = pd.DatetimeIndex(pd.to_datetime(x.index, utc=True)).tz_convert("Asia/Kolkata")
    x15 = x[["Open", "High", "Low", "Close"]].resample("15min").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    live = {(t.date(), "CE" if s > 0 else "PE", (t + orb.BAR).hour * 60 + (t + orb.BAR).minute)
            for t, s, _, _, _ in orb.signals(x15)}
    both = sset & live
    check(f"the study's {len(sset)} trades: at least 97% are live-rule entries, same day, side and close ({len(both)})",
          len(both) >= 0.97 * len(sset), sorted(sset - live)[:5])
    check(f"and the live rule adds at most 3% of its own ({len(live - sset)} of {len(live)}; the study skips the days "
          "it could not price and leaves them out of its median)", len(live - sset) <= 0.03 * max(1, len(live)),
          sorted(live - sset)[:5])

print()
print("ORB PAPER TEST PASSED" if not fails else f"ORB PAPER TEST FAILED: {fails}")
sys.exit(1 if fails else 0)
