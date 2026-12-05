#!/usr/bin/env python3
"""The Nifty opening range breakout on paper (orb_paper.py; the user, 5 Dec 2026: "build nifty orb on paper and
restart"): the rule - the 09:15-10:15 range, a wide day only (against the median of the previous 60 days' share of the
average daily range), the first 15-minute close beyond it from the 10:15 candle to the 15:00 close, stop at that
candle's other end, no target, out at 15:15, one a day; the reading on a closed candle; the recommendation it writes is
a COPY; a PAPER book of its own - no listener, never the rules' book; the time exit; the wiring; and PARITY with the
study that chose it (orb_sweep_study._build / _select, range 60, 15-minute close, candle stop, no target, wide) on six
years of 5-minute candles, when that history is on this machine."""
import datetime as dt
import os
import sys
import tempfile

os.environ["TRADING_TOOL_HOME"] = tempfile.mkdtemp()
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


# 85 earlier trading days: each 200 points high to low, first hours 60..119 points - shares 0.30..0.595
prior = [d.date() for d in pd.bdate_range(end=DAY - dt.timedelta(days=1), periods=85)]
stats = {d: (200.0, (22500.0 + (60 + i % 60) / 2, 22500.0 - (60 + i % 60) / 2)) for i, d in enumerate(prior)}

print("1. THE SETTINGS AND THE WIDE-DAY CHECK")
check("the setting that passed for Nifty", config.ORB_PAPER == {"indices": ("NIFTY",), "range_min": 60,
      "last_close": (15, 0), "exit": (15, 15), "adr_days": 20, "width_days": 60, "safety_r": 50.0, "history_days": 150})
hist = [r for _, r in orb.ratio_history(stats)][-60:]
w = orb.width(stats, DAY, (22560.0, 22440.0))
check("a 120-point first hour on 200-point days (0.60) is wide against the previous 60 days' median",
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
first_hour = [(22500, 22560, 22480, 22520), (22520, 22540, 22440, 22460),      # 09:15 high 22,560, 09:30 low 22,440
              (22460, 22500, 22450, 22490), (22490, 22520, 22470, 22510)]      # 09:45, 10:00
today_rows = first_hour + [(22510, 22555, 22500, 22550),                       # 10:15 - inside
                           (22550, 22600, 22520, 22590),                       # 10:30 - closes above 22,560: THE ONE
                           (22590, 22700, 22585, 22690)]                       # 10:45
day = frame(today_rows)
check("the first hour: 22,560 / 22,440", orb.first_hour(day) == (22560.0, 22440.0), orb.first_hour(day))
check("a day that does not open at 09:15 has no range", orb.first_hour(frame(today_rows, start="09:30")) is None)
b = orb.breakout(day, 22560.0, 22440.0)
check("the 10:30 candle's close above the range: a call, stop at its low",
      b is not None and b[0] == day.index[5] and b[1] == 1 and b[2] == 22520.0 and b[3] == 22590.0, b)
early = frame(first_hour[:3] + [(22490, 22600, 22480, 22580)] + today_rows[4:])
check("a close beyond the range inside the first hour is not a breakout - the range is still forming",
      orb.breakout(early, 22560.0, 22440.0)[0] == early.index[5])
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
ev_fh = orb.evaluate("NIFTY", pd.concat([yday, day.iloc[:3]]), now=at("09:45:30"), stats=stats)
check("inside the first hour: building the range", ev_fh["side"] == 0 and "Building the opening range" in ev_fh["why"],
      ev_fh["why"])
after = pd.concat([day, frame([(22690, 22700, 22680, 22695)], start="11:00")])
ev2 = orb.evaluate("NIFTY", after, now=at("11:00:20"), stats=stats)
check("the next close: no trade, and why", ev2["side"] == 0 and "Today's breakout was the 10:45 close" in ev2["why"],
      ev2["why"])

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
check("a call at the money, stop at the candle's low, the one required target out of reach (50 x the risk)",
      out["option_type"] == "CE" and out["index_stop_loss"] == 22520.0 and out["target_basis"] == "rule"
      and out["index_targets"][2] == round(out["spot"] + 50 * R, 2), (out.get("index_stop_loss"), out.get("index_targets")))
check("its own system and name, no cooldown", out["rule"]["system"] == "orb" and out["rule"]["label"] == "Nifty ORB"
      and out["rule"]["no_cooldown"])
check("the engine's own recommendation is untouched", set(base) == set(before) and all(base[k] is before[k] for k in base)
      and "rule" not in base, [k for k in base if base.get(k) is not before.get(k)])

print("5. A PAPER BOOK OF ITS OWN - NEVER A REAL ORDER, NEVER THE RULES' BOOK")
CLOCK = {"now": dt.datetime(2026, 12, 7, 10, 45, 40, tzinfo=IST)}
tickets.now_ist = lambda: CLOCK["now"]


class FakeFeed:
    email, market, streamer = "orb-test@example.invalid", "nse_index", None


feed = FakeFeed()
desk = orb.PaperDesk(feed)
desk.hist["NIFTY"] = (DAY, stats)
check("its own log, orb_trades.csv, beside the account's trades.csv - no listener, no re-arm, one lot",
      desk.book.path.endswith("orb_trades.csv") and desk.book.listeners == [] and desk.book.auto_rearm is False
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
CLOCK["now"] = dt.datetime(2026, 12, 7, 11, 0, 30, tzinfo=IST)
check("a second breakout reading while it is open: nothing new", not any(
    e.get("kind") == "opened" for e in desk.step("NIFTY", dict(base, candles=after))))
CLOCK["now"] = dt.datetime(2026, 12, 7, 15, 16, tzinfo=IST)
evs = desk.step("NIFTY", dict(base, candles=after))
check("out at 15:15, as tested", desk._open_trade("NIFTY") is None and evs and evs[0].get("kind") == "closed"
      and orb.EXIT_STATUS in open(desk.book.path).read(), evs[:1])
pub = desk.public()
check("the Dashboard's figures: the reading, no open ticket, its record", pub["record"]["closed"] == 1
      and pub["order"] == ["NIFTY"] and pub["by_index"]["NIFTY"]["range_low"] == 22440.0, pub["record"])
main_path = tickets.trade_log.user_log_path(feed.email, "nse_index")
check("nothing in the account's own trade log", not os.path.exists(main_path) or "orb" not in open(main_path).read())
desk2 = orb.PaperDesk(feed)
check("after a restart it reads the same record", desk2.public()["record"]["closed"] == 1)


class FakeProv:
    def get_ohlc(self, name, interval="15m", lookback_days=None):
        assert interval == "15m" and lookback_days == 150
        return pd.concat([yday, frame(first_hour)])          # a past day and today's first hour


feed._provider = lambda: (FakeProv(), "ok", "")
desk2._fetch("NIFTY", DAY)
check("the once-a-day history: through the feed's own provider, only the days before today kept",
      desk2.hist["NIFTY"][0] == DAY and set(desk2.hist["NIFTY"][1]) == {dt.date(2026, 12, 4)}
      and desk2.hist_error is None and not desk2._fetching, desk2.hist.get("NIFTY"))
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

print("7. PARITY WITH THE STUDY THAT CHOSE IT (six years)")
f5 = os.path.expanduser("~/trading-tool-logs/history/NIFTY_5m_6y.csv")
if not os.path.exists(f5):
    print(f"  skip - no six-year 5-minute history here ({f5}); run with HOME pointed at it")
else:
    import numpy as np
    import indian_strategies_study as iss
    import orb_sweep_study as oss
    iss.opt_net = lambda *a, **k: 0.0                  # the entries only - no pricing
    oss.RANGES, oss.TFS, oss.STOPS, oss.TARGETS = (60,), (15,), ("candle",), (0.0,)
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
