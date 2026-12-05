"""
orb_paper.py — the Nifty opening range breakout, on paper
================================================================================
The user, 5 Dec 2026, after pasting an Opening Range Breakout bot written for Delta Exchange: "can you try this for
indianmarket", "with different possible scenerio till we be profitable" (orb_sweep_study.py, 4,050 settings an index,
chosen on the years to 15 Aug 2025 and judged on the year after), then "build nifty orb on paper and restart".

THE RULE - exactly the Nifty setting that passed there (+143,009 / +10,482 per lot after costs, 9 of 13 half-years),
on 15-minute candles (config.ORB_PAPER):
  the RANGE: the high and low of the first range_min (60) minutes, 09:15-10:15 - a day without a full first hour is
  not traded
  a WIDE day only: the range as a share of the previous adr_days (20) days' average daily range (high - low) is at
  least the median of the same share on the previous width_days (60) days with a full first hour - nothing from the
  future; without that much history, no trade
  the BREAKOUT: the first 15-minute candle from the 10:15 one that CLOSES above the range (a call) or below it (a put),
  up to the 15:00 close - each side's first close beyond the range only, and a side whose stop would not sit on the
  right side of that close is out for the day; the earlier side is the trade
  stop at the breakout candle's OTHER end (a call's candle low, a put's candle high); NO target - out at 15:15; one a
  day, at the at-the-money option of the nearest expiry, bought at the candle's close (in the first two minutes after
  it, as every rule here is).
It runs on its own paper book (orb_trades.csv beside the account's trades.csv): one lot, no re-arm and NO listener -
nothing here can place a real order, and it never holds the index's slot from the rules' own tickets. The one target a
ticket must carry is put at config.ORB_PAPER["safety_r"] (50) x the risk, out of reach; the exit is the stop or 15:15.
"""
import datetime as dt
import os
import threading
import time

import numpy as np
import pandas as pd

import config
import tickets
import trade_log
import trend_rider

BAR = pd.Timedelta(minutes=15)
OPEN = dt.time(9, 15)
ENTRY_WINDOW_S = trend_rider.ENTRY_WINDOW_S
COLS = ["Open", "High", "Low", "Close"]
EXIT_STATUS = "CLOSED — out at 15:15 (no target, as tested)"
_LAST_READY = {}


def _p(key):
    return (getattr(config, "ORB_PAPER", {}) or {})[key]


def _at(hm):
    return dt.time(*hm)


def _first_start():
    """The first candle a breakout may close on: the one starting where the range ends (10:15 for a 60-minute range)."""
    m = 9 * 60 + 15 + 15 * -(-_p("range_min") // 15)
    return dt.time(m // 60, m % 60)


def _ist(df):
    """`df` with its index in IST - Kite's candles come with a +05:30 offset, cached ones in UTC."""
    if df is None or not len(df):
        return df
    idx = pd.DatetimeIndex(df.index)
    idx = idx.tz_localize("Asia/Kolkata") if idx.tz is None else idx.tz_convert("Asia/Kolkata")
    out = df.copy()
    out.index = idx
    return out


def first_hour(day):
    """(high, low) of a day's first range_min minutes, from its 15-minute candles - or None when the day does not open
    at 09:15 with every one of them (a special session, a gap in the data)."""
    n = _p("range_min") // 15
    if len(day) < n or day.index[0].time() != OPEN:
        return None
    end = (dt.datetime.combine(dt.date(2000, 1, 1), OPEN) + dt.timedelta(minutes=_p("range_min") - 15)).time()
    if day.index[n - 1].time() != end:
        return None
    return float(day["High"].iloc[:n].max()), float(day["Low"].iloc[:n].min())


def day_ranges(df):
    """{date: (the day's high - low, its first hour (high, low) or None)} over a frame of 15-minute candles."""
    df = _ist(df)
    out = {}
    if df is None or not len(df):
        return out
    for d, g in df.groupby(df.index.date):
        out[d] = (float(g["High"].max() - g["Low"].min()), first_hour(g))
    return out


def ratio_history(stats):
    """[(day, its first-hour range / the average daily range of the adr_days days before it)] in date order, for the
    days with a full first hour - the share the wide-day check compares against."""
    days = sorted(stats)
    rng = [stats[d][0] for d in days]
    a = _p("adr_days")
    out = []
    for i, d in enumerate(days):
        fh = stats[d][1]
        if i < a or fh is None:
            continue
        adr = sum(rng[i - a:i]) / a
        if adr > 0:
            out.append((d, (fh[0] - fh[1]) / adr))
    return out


def width(stats, day, fh):
    """Whether `day`'s first-hour range fh = (high, low) is a WIDE one: {wide (True / False / None when there is not
    enough history), ratio, median, adr}. Only days before `day` are read."""
    past = {d: v for d, v in (stats or {}).items() if d < day}
    days = sorted(past)
    a, w = _p("adr_days"), _p("width_days")
    if len(days) < a:
        return {"wide": None, "ratio": None, "median": None, "adr": None}
    adr = sum(past[d][0] for d in days[-a:]) / a
    hist = [r for _, r in ratio_history(past)][-w:]
    if adr <= 0 or len(hist) < w:
        return {"wide": None, "ratio": None, "median": None, "adr": adr}
    med = float(np.median(hist))
    ratio = (fh[0] - fh[1]) / adr
    return {"wide": bool(ratio >= med), "ratio": ratio, "median": med, "adr": adr}


def breakout(day, rh, rl, upto=None):
    """The day's breakout among its candles from the 10:15 one, closing no later than last_close (and no later than
    `upto`, a candle start, when given): (candle start, side +1 / -1, stop, close) or None. Each side's FIRST close
    beyond the range only - a side whose stop (the candle's other end) is not on the right side of its close is out
    for the day; the earlier of the two is the trade."""
    first, last = _first_start(), _at(_p("last_close"))
    o_h, o_l, o_c = (day[x].to_numpy(float) for x in ("High", "Low", "Close"))
    best = None
    for side in (1, -1):
        for n, t in enumerate(day.index):
            if t.time() < first:
                continue
            if (t + BAR).time() > last or (upto is not None and t > upto):
                break
            c = o_c[n]
            if (side > 0 and c > rh) or (side < 0 and c < rl):
                stop = float(o_l[n] if side > 0 else o_h[n])
                if (c - stop) * side > 0 and (best is None or t < best[0]):
                    best = (t, side, stop, float(c))
                break
    return best


def signals(df):
    """Every entry over a frame of CLOSED 15-minute candles: [(candle start, side, stop, close, ratio)] - the same rule
    as evaluate(), for the parity test against orb_sweep_study."""
    df = _ist(df)[COLS]
    stats = day_ranges(df)
    out = []
    for d, g in df.groupby(df.index.date):
        fh = stats[d][1]
        if fh is None:
            continue
        wd = width(stats, d, fh)
        if not wd["wide"]:
            continue
        b = breakout(g, fh[0], fh[1])
        if b:
            out.append(b + (wd["ratio"],))
    return out


def evaluate(index_key, df, now=None, stats=None):
    """The reading on the last CLOSED candle of `df` (the last row is the forming candle): {ready, side (+1/-1/0),
    stop, close, bar_close, fresh, values, why}. `stats` is day_ranges() of a longer history (the desk fetches it once
    a day) - only its days before today are read."""
    now = pd.Timestamp.now(tz="Asia/Kolkata") if now is None else pd.Timestamp(now)
    if now.tzinfo is None:
        now = now.tz_localize("Asia/Kolkata")
    df = _ist(df)
    if df is None or len(df) < 5:
        return {"ready": False, "why": "no candles yet"}
    if df.index[-1] + BAR <= now:
        prev = _LAST_READY.get(index_key)
        why = "waiting for the new 15-minute candle's first prices"
        return dict(prev, ready=False, why=why, side=0, fresh=False) if prev else {"ready": False, "why": why}
    closed = df.iloc[:-1][COLS]
    last = closed.index[-1]
    bar_close = last + BAR
    day = last.date()
    today = closed[closed.index.date == day]
    close = float(closed["Close"].iloc[-1])
    vals = {"close": close, "range_high": None, "range_low": None, "wide": None, "ratio": None, "median": None,
            "first": None}
    side, stop, why = 0, None, None
    fh = first_hour(today) if len(today) >= _p("range_min") // 15 else None
    if day != now.date():
        why = "Waiting for today's opening range (09:15-10:15)."
    elif fh is None:
        if len(today) and today.index[0].time() == OPEN:
            why = (f"Building the opening range until 10:15 - high {today['High'].max():,.2f}, "
                   f"low {today['Low'].min():,.2f} so far.")
        else:
            why = "No full first hour from 09:15 today - no ORB trade."
    else:
        vals["range_high"], vals["range_low"] = fh
        wd = width(stats, day, fh)
        vals.update(wide=wd["wide"], ratio=None if wd["ratio"] is None else round(wd["ratio"], 3),
                    median=None if wd["median"] is None else round(wd["median"], 3))
        if wd["wide"] is None:
            why = "Not enough history yet for the wide-day check (it needs about 80 trading days) - no trade."
        elif not wd["wide"]:
            why = (f"A narrow opening range today ({fh[0] - fh[1]:,.0f} points, {wd['ratio']:.2f} of the usual day "
                   f"against a median of {wd['median']:.2f}) - the ORB trades only wide days. No trade today.")
        else:
            b = breakout(today, fh[0], fh[1], upto=last)
            if b:
                vals["first"] = {"at": (b[0] + BAR).strftime("%H:%M"), "side": b[1]}
            if b and b[0] == last:
                side, stop = b[1], b[2]
            elif b:
                why = (f"Today's breakout was the {(b[0] + BAR).strftime('%H:%M')} close "
                       f"({'above the range - a call' if b[1] > 0 else 'below the range - a put'}); one a day.")
            elif bar_close.time() >= _at(_p("last_close")):
                why = f"No close beyond {fh[1]:,.2f}-{fh[0]:,.2f} by 15:00 - no ORB trade today."
            else:
                why = (f"A wide range today ({fh[1]:,.2f}-{fh[0]:,.2f}). Waiting for a 15-minute close above "
                       f"{fh[0]:,.2f} (a call) or below {fh[1]:,.2f} (a put), until 15:00.")
    out = {"ready": True, "side": side, "stop": stop, "close": close, "bar_close": bar_close.isoformat(),
           "values": vals, "why": why, "fresh": (now - bar_close).total_seconds() <= ENTRY_WINDOW_S}
    _LAST_READY[index_key] = out
    return out


def apply(rec, ev, index_key, avoid_strikes=None):
    """A COPY of the engine's recommendation with the ORB's reading written in - on the breakout candle the side, the
    strike, its premium and the stop (the candle's other end) its ticket freezes (trend_rider.place). The engine's own
    recommendation is never touched."""
    rec = dict(rec)
    v = (ev or {}).get("values") or {}
    r = _p("safety_r")
    info = {"label": "Nifty ORB", "system": "orb", "ready": bool((ev or {}).get("ready")),
            "why": (ev or {}).get("why"), "side": 0, "bar_close": (ev or {}).get("bar_close"),
            "fresh": bool((ev or {}).get("fresh")), "values": v, "votes": [], "filters": [], "no_cooldown": True,
            "target_r": r, "swing": None, "stop_atr": None, "tag": "ORB · paper",
            "note": ("Opening range breakout, on paper: the first 15-minute close beyond the 09:15-10:15 range on a "
                     "wide day, until 15:00; stop at that candle's other end, no target - out at 15:15; one a day.")}
    return trend_rider.place(rec, info, ev, {"target_r": r}, avoid_strikes, "the opening range breakout",
                             lambda side, spot, stop: _why_not(ev, side, spot, stop))


def _why_not(ev, side, spot, stop):
    if not (ev or {}).get("ready"):
        return [f"Waiting - {(ev or {}).get('why') or 'no reading yet'}."]
    if side and (spot is None or stop is None):
        return ["No price to measure the stop from yet."]
    if side:
        return [f"The breakout closed, but price has already gone past its stop ({stop:,.2f}) - no trade."]
    return [(ev or {}).get("why") or "No breakout yet."]


def past_exit(now):
    return (now.hour, now.minute) >= tuple(_p("exit"))


class PaperDesk:
    """The ORB's paper tickets for one account: a TicketBook of its own (orb_trades.csv beside the account's
    trades.csv), one lot, no re-arm, and NO listener - nothing in it can reach the live orders."""

    def __init__(self, feed):
        self.feed = feed
        base = os.path.dirname(trade_log.user_log_path(feed.email, feed.market))
        self.book = tickets.TicketBook(feed.email, feed.market, path=os.path.join(base, "orb_trades.csv"))
        self.book.auto_rearm = False
        self.book.listeners = []
        self.lock = threading.RLock()
        self.readings = {}
        self.hist = {}                       # index -> (the day it was fetched for, day_ranges before that day)
        self.hist_error = None
        self._fetching, self._fetch_at = set(), {}
        self._tok, self._tok_tried = {}, {}

    def indices(self):
        return tuple(k for k in _p("indices") if k in config.instruments_in(self.feed.market))

    def step(self, name, rec):
        """One fresh reading of the engine (Feed._live_analysis): out at 15:15, then follow the open paper ticket, and
        with none open take the day's breakout in the first two minutes after its close."""
        if name not in self.indices():
            return []
        now = tickets.now_ist()
        evs = self._time_exit(name, now)
        ev = evaluate(name, (rec or {}).get("candles"), now=now, stats=self._stats(name, now))
        orb = apply(rec or {}, ev, name)
        v = ev.get("values") or {}
        with self.lock:
            self.readings[name] = {"on": True, "ready": bool(ev.get("ready")), "side": ev.get("side", 0),
                                   "why": ev.get("why"), "bar_close": ev.get("bar_close"), "first": v.get("first"),
                                   "range_high": v.get("range_high"), "range_low": v.get("range_low"),
                                   "wide": v.get("wide"), "ratio": v.get("ratio"), "median": v.get("median")}
        return evs + self.book.update(name, orb)

    def _time_exit(self, name, now):
        if not past_exit(now) or self._open_trade(name) is None:
            return []
        ev = self.book.close_ticket(name, EXIT_STATUS)
        return [ev] if ev else []

    def _stats(self, name, now):
        """The day ranges before today, from a longer history than the chart's (the wide-day check needs about 80
        trading days) - fetched once a day off the analysis thread; None until today's has arrived."""
        today = now.date()
        with self.lock:
            got = self.hist.get(name)
            if got and got[0] == today:
                return got[1]
            if name not in self._fetching and time.time() - self._fetch_at.get(name, 0) > 300:
                self._fetch_at[name] = time.time()
                self._fetching.add(name)
                threading.Thread(target=self._fetch, args=(name, today), daemon=True).start()
        return None

    def _fetch(self, name, today):
        try:
            from main import drop_preopen
            prov, state, detail = self.feed._provider()        # the feed's own provider for this account
            if prov is None:
                self.hist_error = detail or state or "no data provider"
                return
            df = prov.get_ohlc(name, interval="15m", lookback_days=_p("history_days"))
            df = drop_preopen(df, index_key=name)
            stats = {d: v for d, v in day_ranges(df).items() if d < today}
            with self.lock:
                self.hist[name] = (today, stats)
            self.hist_error = None
        except Exception as exc:
            self.hist_error = f"{type(exc).__name__}: {exc}"
        finally:
            with self.lock:
                self._fetching.discard(name)

    def _open_trade(self, name):
        with self.book.lock:
            b = self.book.books.get(name)
            t = b.trade if b else None
            return t if t is not None and t["status"] == "OPEN" else None

    def price_tick(self):
        """The paper ticket's own contract, off the stream, on every tick - and out at 15:15."""
        now = tickets.now_ist()
        for name in self.indices():
            trade = self._open_trade(name)
            if trade is None:
                continue
            if past_exit(now):
                self.book.close_ticket(name, EXIT_STATUS)
                continue
            px = self._stream_price(trade)
            if px is not None:
                self.book.live_price(name, px)
                self.book.tick_price(name, px)

    def _stream_price(self, trade):
        tid = trade.get("trade_id")
        handle = self._tok.get(tid)
        if handle is None:
            if time.time() - self._tok_tried.get(tid, 0) < 30:
                return None
            self._tok_tried[tid] = time.time()
            handle = self._subscribe(trade)
            if handle is None:
                return None
            self._tok[tid] = handle
        st = self.feed.streamer
        return st.price(handle) if st is not None and hasattr(st, "price") else None

    def _subscribe(self, trade):
        try:
            st = self.feed.streamer
            if st is None or not hasattr(st, "subscribe"):
                return None
            prov = self.feed._provider()[0]
            if prov is None or not hasattr(prov, "option_token"):
                return None
            tok = prov.option_token(trade["index"], trade["strike"], trade["option_type"],
                                    str(trade.get("expiry") or "")[:10] or None)
            if not tok:
                return None
            st.subscribe([tok])
            return tok
        except Exception:
            return None

    def public(self):
        """For the Dashboard: each index's reading today, its open paper ticket, today's and the whole record."""
        try:
            rows = [r for r in trade_log._read_rows(self.book.path) if r.get("event") == "CLOSE"]
        except Exception:
            rows = []
        today = tickets.now_ist().strftime("%Y-%m-%d")
        done = [r for r in rows if r.get("pnl") not in (None, "")]

        def summary(sel):
            pnl = [float(r["pnl"]) for r in sel]
            return {"closed": len(pnl), "wins": sum(1 for p in pnl if p > 0), "net": round(sum(pnl), 2)}
        with self.lock:
            readings = dict(self.readings)
        by = {}
        for name in self.indices():
            pub = self.book.public(name)
            by[name] = dict(readings.get(name) or {"on": True, "why": "no reading yet"}, ticket=pub.get("ticket"))
        return {"by_index": by, "order": list(self.indices()), "record": summary(done),
                "today": summary([r for r in done if r.get("date") == today]),
                "history_error": self.hist_error,
                "last": [{k: r.get(k) for k in ("date", "time_ist", "index", "strike", "option_type", "entry", "exit",
                                                "pnl", "status")} for r in done[-5:]][::-1]}
