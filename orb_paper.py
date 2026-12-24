"""NIFTY 15m paper ORB. The historical 60m study and orb_trades.csv are legacy.

Use the 09:15 IST bar and compare its width / prior ADR with the median
of the preceding 60 comparable ratios. First subsequent close outside
through 15:00, stop at that candle's other end, unvalidated 1.5R premium target, fallback at 15:15.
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
from orb_records import (Journal, JournalBusy, PaperJournal, UnverifiedWrite,
                         EXIT_STATUS, STOP_STATUS, TARGET_STATUS, TARGET_R, premium_target)

BAR = pd.Timedelta(minutes=15)
OPEN = dt.time(9, 15)
REGULAR_END = dt.time(15, 30)
OUTSIDE_HOURS = "ORB unavailable outside regular hours (09:15–15:30 IST)."
ENTRY_WINDOW_S = trend_rider.ENTRY_WINDOW_S
COLS = ["Open", "High", "Low", "Close"]
VERSION = "orb_15m_1p5r"


def _p(key):
    return (getattr(config, "ORB_PAPER", {}) or {})[key]


def _at(hm):
    return dt.time(*hm)


def _first_start():
    """The first candle a breakout may close on: the one starting where the range ends (09:30 IST)."""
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


def valid_bars(frame):
    if not set(COLS).issubset(frame.columns) or not frame.columns.is_unique:
        return False
    try:
        o, h, l, c = frame[COLS].to_numpy(dtype=float).T
    except (ValueError, TypeError):
        return False
    return bool(np.isfinite([o, h, l, c]).all() and (l > 0).all()
                and (l <= np.minimum(o, c)).all() and (h >= np.maximum(o, c)).all())


def opening_range(day):
    """One exact, closed 09:15 IST bar. Callers supply start-stamped 15m data."""
    if day.empty or _p("range_min") != 15:
        return None
    start = day.index[0].normalize() + pd.Timedelta(hours=9, minutes=15)
    if day.index[0] != start or (day.index < start + BAR).sum() != 1 or not valid_bars(day.iloc[:1]):
        return None
    return float(day["High"].iloc[0]), float(day["Low"].iloc[0])


def day_ranges(df):
    """Keep every observed IST date. None marks an unusable session, never a holiday."""
    df = _ist(df)
    out = {}
    if df is None or not len(df) or df.index.hasnans:
        return out
    for d, g in df.groupby(df.index.date):
        out[d] = None
        if d.weekday() >= 5 or len(g) != 25 or not contiguous(g) or not valid_bars(g):
            continue
        opening = opening_range(g)
        daily = float(g["High"].astype(float).max() - g["Low"].astype(float).min())
        if opening is not None and daily > 0:
            out[d] = (daily, opening)
    return out


def ratio_history(stats):
    """Keep missing ratios in place, including those with an incomplete prior ADR window."""
    days = sorted(stats)
    a = _p("adr_days")
    out = []
    for i in range(a, len(days)):
        day = days[i]
        window = [stats[d] for d in days[i-a:i+1]]
        ratio = None
        if all(v and v[1] is not None and np.isfinite(v[0]) and v[0] > 0 for v in window):
            hi, lo = window[-1][1]
            adr = sum(v[0] for v in window[:-1]) / a
            if np.isfinite(hi - lo) and hi >= lo:
                ratio = (hi - lo) / adr
        out.append((day, ratio))
    return out


def width(stats, day, fh):
    """60 consecutive observed sessions, plus the preceding 20 for the oldest ADR."""
    a, w = _p("adr_days"), _p("width_days")
    days = sorted(d for d in (stats or {}) if d < day)[-(a+w):]
    unavailable = dict(wide=None, ratio=None, median=None, adr=None)
    if len(days) < a+w or any(d.weekday() >= 5 for d in days):
        return unavailable
    hist = [r for _, r in ratio_history({d: stats[d] for d in days})]
    if any(r is None for r in hist):
        return unavailable
    adr = sum(stats[d][0] for d in days[-a:]) / a
    med = float(np.median(hist))
    ratio = (fh[0] - fh[1]) / adr
    return {"wide": bool(ratio >= med), "ratio": ratio, "median": med, "adr": adr}


def breakout(day, rh, rl, upto=None):
    """The day's breakout among its candles from the 09:30 one, closing no later than last_close (and no later than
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
        if stats.get(d) is None:
            continue
        fh = stats[d][1]
        wd = width(stats, d, fh)
        if not wd["wide"]:
            continue
        b = breakout(g, fh[0], fh[1])
        if b:
            out.append(b + (wd["ratio"],))
    return out


def contiguous(day):
    return day.index.equals(pd.date_range(day.index[0], periods=len(day), freq=BAR))


def evaluate(index_key, df, now=None, stats=None, fetched=None):
    """Require a current forming marker. Never use its prices in the reading."""
    now = pd.Timestamp.now(tz="Asia/Kolkata") if now is None else pd.Timestamp(now)
    now = now.tz_localize("Asia/Kolkata") if now.tzinfo is None else now.tz_convert("Asia/Kolkata")

    def unavailable(why):
        return dict(ready=False, side=0, fresh=False, values={}, why=why)

    # The last regular bar starts at 15:15. No later forming marker is expected.
    if now.time() >= REGULAR_END:
        return unavailable(OUTSIDE_HOURS)
    if now.weekday() >= 5:
        return unavailable("Special weekend session - no ORB trade.")
    if now.time() < _first_start():
        return unavailable("Building the opening range until 09:30 IST.")
    try:
        df = _ist(df)
    except (TypeError, ValueError, OverflowError):
        return unavailable("Invalid 15m timestamps.")
    bar_close = now.floor("15min")
    if (df is None or df.empty or df.index.hasnans or (df.index > now).any()
            or (fetched is not None and not bar_close <= fetched <= now)):
        return unavailable("Opening range unavailable or waiting for refreshed 15m candles.")
    session = df[df.index.date == now.date()]
    if session.empty or session.index[-1] != bar_close or not contiguous(session):
        return unavailable("Missing, duplicate or misaligned 15m candles today.")
    today = session.iloc[:-1]
    fh = opening_range(today)
    if fh is None or not valid_bars(today):
        return unavailable("No valid 09:15 opening bar or incomplete 15m candles.")
    last = today.index[-1]
    day = last.date()
    close = float(today["Close"].iloc[-1])
    vals = {"close": close, "first": None}
    side, stop, why = 0, None, None
    vals["range_high"], vals["range_low"] = fh
    wd = width(stats, day, fh)
    vals.update(wide=wd["wide"], ratio=None if wd["ratio"] is None else round(wd["ratio"], 3),
                median=None if wd["median"] is None else round(wd["median"], 3))
    if wd["wide"] is None:
        why = "Not enough history or irregular data. Need 80 complete regular sessions for the wide-day check."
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
    return out


def apply(rec, ev, index_key, avoid_strikes=None):
    """A COPY of the engine's recommendation with the ORB's reading written in - on the breakout candle the side, the
    strike, its premium and the stop (the candle's other end) its ticket freezes (trend_rider.place). The engine's own
    recommendation is never touched."""
    rec = dict(rec)
    v = (ev or {}).get("values") or {}
    # A rounded 1.5R index T3 can fall below the shared reward gate.
    r = _p("safety_r")
    info = {"label": "Nifty ORB 15m", "system": "orb", "ready": bool((ev or {}).get("ready")),
            "why": (ev or {}).get("why"), "side": 0, "bar_close": (ev or {}).get("bar_close"),
            "fresh": bool((ev or {}).get("fresh")), "values": v, "votes": [], "filters": [], "no_cooldown": True,
            "target_r": r, "swing": None, "stop_atr": None, "tag": "ORB 15m · paper",
            "note": ("Opening range breakout, on paper: the first 15-minute close beyond the 09:15-09:30 range on a "
                     "wide day until 15:00. Estimated premium stop, experimental 1.5R premium target, fallback 15:15.")}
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


# Receipt and last-trade clocks must both advance. This bounds gaps in
# observed data; the upstream feed does not supply an exchange sequence.
MAX_GAP = 5.0


class _Observation:
    def __init__(self, feed, trade, now):
        self.stream = feed.streamer
        self.token = self._contract(feed, trade)
        self.watch, initial = self.stream.orb_begin(self.token)
        self.day = now.date()
        self.deadline = dt.datetime.combine(self.day, _at(_p("exit")), now.tzinfo).timestamp()
        self.receipt = self.traded = None
        self.outcome = None
        self._sample(initial, now.timestamp())
        if self.price != trade["entry_ltp"] or self.price <= trade["premium_sl"]:
            raise ValueError("Entry premium mismatch")

    def _contract(self, feed, trade):
        chain = feed.chain_toks[trade["index"]]
        token = chain["map"][(trade["strike"], trade["option_type"])]
        if (not trade["use_premium"] or not trade.get("expiry") or
                str(chain["expiry"]) != str(trade["expiry"]) or
                dt.date.fromisoformat(str(trade["expiry"])) < trade["entry_ts"].date() or
                feed.streamer is not self.stream or chain["on"] is not self.stream or
                not token or token not in chain["streamed"]):
            raise ValueError("Unverified contract")
        return token

    def _sample(self, obs, now):
        token, receipt, last_trade, price = obs
        # Require a timestamped trade. Never substitute socket time for it.
        traded = last_trade.timestamp()
        if (token != self.token or not np.isfinite(price) or price <= 0 or
                not 0 <= now - receipt <= MAX_GAP or not 0 <= now - traded <= MAX_GAP or
                traded > receipt or (self.receipt is not None and
                (not 0 <= receipt - self.receipt <= MAX_GAP or not 0 <= traded - self.traded <= MAX_GAP))):
            raise ValueError("Unverified trade or gap")
        self.receipt, self.traded, self.price = receipt, traded, float(price)

    def poll(self, feed, trade, now):
        if now.date() != self.day or self._contract(feed, trade) != self.token:
            raise ValueError("Session or contract changed")
        clock = now.timestamp()
        for obs in self.stream.orb_drain(self.watch):
            if self.outcome:
                break
            self._sample(obs, clock)
            if self.traded >= self.deadline:
                self.outcome = EXIT_STATUS
            elif self.price <= trade["premium_sl"] or self.price >= trade["premium_targets"][0]:
                if self.traded < trade["entry_ts"].timestamp():
                    raise ValueError("Exit observation predates entry")
                self.outcome = STOP_STATUS if self.price <= trade["premium_sl"] else TARGET_STATUS
        if not 0 <= clock - self.traded <= MAX_GAP or clock - self.deadline > MAX_GAP:
            raise ValueError("Trade observations expired")


class _PaperBook(tickets.TicketBook):
    def __init__(self, owner, market, journal, feed):
        self.feed = feed
        self.watch = None
        self.loss = None
        self.journal = journal
        super().__init__(owner, market, path=journal.path)

    def _commit_open(self, book, trade, rec, stamp):
        try:
            # Discard the generic entry gate's projected index ladder. Both
            # long options use the actual frozen risk after the stop floor.
            target = premium_target(trade["entry_ltp"], trade["premium_sl"])
            trade.update(premium_targets=[target], index_targets=None, exit_at="T1", reward_risk=TARGET_R)
            watch = _Observation(self.feed, trade, stamp)
        except Exception as exc:
            raise UnverifiedWrite("15m entry held. No verified fresh trade for this exact contract.") from exc
        try:
            self.journal.persist(trade, dict(rec, reach_to_risk=TARGET_R), stamp)
        except JournalBusy:
            # The shared entry gate marks the bar before calling _commit_open.
            # Let a later feed pass re-evaluate freshness and all journals.
            book.last_rule_bar = None
            raise
        self.watch = watch
        self.loss = None
        self._remember_open(book, trade, stamp)

    def _price_for(self, trade, rec):
        return None  # Never use a recommendation or REST chain as a mark or fill.

    def _track(self, book, rec):
        return []  # Only observed contract trades can trigger an exit.

    def abandon(self, book):
        self.loss = "Observation gap or unverified contract. No exit or P&L recorded."
        book.trade = book.live = self.watch = None

    def close_all_at_bell(self):
        with self.lock:
            for book in self.books.values():
                if book.trade and book.trade["status"] == "OPEN":
                    self.abandon(book)
        return []

    def observe(self, name, publish=True):
        with self.lock:
            book = self.books[name]
            trade = book.trade
            if not trade or trade["status"] != "OPEN":
                return []
            try:
                self.watch.poll(self.feed, trade, tickets.now_ist())
            except Exception:
                self.abandon(book)
                return []
            book.live = self.watch.price
            if not publish or not self.watch.outcome:
                return []
            trade["status"] = self.watch.outcome
            hit_time = dt.datetime.fromtimestamp(self.watch.traded, trade["entry_ts"].tzinfo).strftime("%H:%M:%S")
            if trade["status"] == TARGET_STATUS:
                trade["hit"]["T1"] = True
                trade["hit_time"]["T1"] = hit_time
            elif trade["status"] == STOP_STATUS:
                trade["sl_hit"] = True
                trade["sl_hit_time"] = hit_time
            return [self._close(book, trade, self.watch.price, book.last_rec)]

    def _record_close(self, trade, rec, price, realized):
        self.journal.persist(trade, dict(rec, reach_to_risk=TARGET_R), tickets.now_ist(),
                             close=(price, realized))

    def _close(self, book, trade, price, rec):
        if not self.watch or not self.watch.outcome or trade["status"] != self.watch.outcome or price != self.watch.price:
            self.abandon(book)
            return {"kind": "unresolved", "index": book.name, "why": self.loss}
        net = self.session_net
        try:
            return super()._close(book, trade, price, rec)
        except UnverifiedWrite:
            self.session_net = net
            book.trade = None
            return {"kind": "unresolved", "index": book.name, "why": self.journal.failure}

    def _reconcile(self):
        # The generic startup policy writes an unpriced CLOSE for every orphan.
        # Leave the evidence intact. Journal.inspect guards every new entry.
        pass

    def _restore_memory(self):
        # ORB never re-arms. Its daily guard comes from the strictly
        # validated journals, not the generic best-effort cooldown reader.
        pass


class PaperDesk:
    """The ORB's paper tickets for one account: a TicketBook of its own (orb_15m_1p5r_trades.csv beside the account's
    trades.csv), one lot, no re-arm, and NO listener - nothing in it can reach the live orders."""

    def __init__(self, feed):
        self.feed = feed
        base = os.path.dirname(trade_log.user_log_path(feed.email, feed.market))
        self.legacy_path = os.path.join(base, "orb_trades.csv")
        self.legacy = Journal(self.legacy_path, "Legacy 60m")
        self.no_target = Journal(os.path.join(base, "orb_15m_trades.csv"), "15m without target")
        self.current = PaperJournal(os.path.join(base, VERSION + "_trades.csv"), "15m 1.5R ORB",
                                    self.legacy, self.no_target)
        self.book = _PaperBook(feed.email, feed.market, self.current, feed)
        self._journals(tickets.now_ist())
        self.book.auto_rearm = False
        self.book.listeners = []
        self.lock = threading.RLock()
        self.readings = {}
        self.hist = {}                       # index -> (the day it was fetched for, day_ranges before that day)
        self.hist_error = None
        self._fetching, self._fetch_at = set(), {}

    def _journals(self, now):
        with self.book.lock:
            legacy, _ = self.legacy.inspect(now)
            current, rows = self.current.inspect(now, self._open_trade("NIFTY"))
            if self.book.loss and current["state"] == "unresolved":
                current["status"] += " " + self.book.loss
            return legacy, self.no_target.inspect(now)[0], current, rows

    def indices(self):
        return tuple(k for k in _p("indices") if k in config.instruments_in(self.feed.market))

    def step(self, name, rec):
        """One fresh reading of the engine (Feed._live_analysis): out at 15:15, then follow the open paper ticket, and
        with none open take the day's breakout in the first two minutes after its close."""
        if name not in self.indices():
            return []
        evs = self.book.observe(name)
        now = tickets.now_ist()
        df, fetched = self.feed.orb_frame(name)
        ev = evaluate(name, df if fetched else None, now=now, stats=self._stats(name, now), fetched=fetched)
        # Across restarts and a mid-session change of version, never enter twice.
        legacy, previous, current, _ = self._journals(now)
        blocked = any(j["blocked"] for j in (legacy, previous, current))
        if blocked:
            ev.update(side=0, fresh=False, why=legacy["status"] or previous["status"] or current["status"] or ev.get("why"))
        orb = apply(rec or {}, ev, name)
        v = ev.get("values") or {}
        with self.lock:
            self.readings[name] = {"session": now.date().isoformat(), "asof": fetched.timestamp() if fetched else None,
                                   "source": "paper_rest_15m", "on": True, "ready": bool(ev.get("ready")), "side": ev.get("side", 0),
                                   "why": ev.get("why"), "bar_close": ev.get("bar_close"), "first": v.get("first"),
                                   "range_high": v.get("range_high"), "range_low": v.get("range_low"),
                                   "wide": v.get("wide"), "ratio": v.get("ratio"), "median": v.get("median")}
        if blocked:
            return evs
        try:
            return evs + self.book.update(name, orb)
        except UnverifiedWrite as exc:
            with self.lock:
                self.readings[name].update(side=0, ready=False, why=str(exc))
            return evs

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
            prov, state, detail = self.feed._provider()        # the feed's own provider for this account
            if prov is None:
                self.hist_error = detail or state or "no data provider"
                return
            df = prov.get_ohlc(name, interval="15m", lookback_days=_p("history_days"))
            # Keep extra bars visible to the session validator, including pre-open rows.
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
        for name in self.indices():
            self.book.observe(name)

    def public(self):
        """For the Dashboard: each index's reading today, its open paper ticket, today's and the whole record."""
        for name in self.indices():
            self.book.observe(name, publish=False)
        now = tickets.now_ist()
        legacy, previous, current, rows = self._journals(now)
        today = now.date().isoformat()
        done = [r for r in rows if r.get("pnl") not in (None, "")]

        def summary(sel):
            pnl = [float(r["pnl"]) for r in sel]
            return {"closed": len(pnl), "wins": sum(1 for p in pnl if p > 0), "net": round(sum(pnl), 2)}
        with self.lock:
            readings = dict(self.readings)
        by = {}
        for name in self.indices():
            pub = self.book.public(name)
            reading = readings.get(name) or {}
            if now.time() >= REGULAR_END:
                # Polls can outlast the last analysis pass. Keep ticket and journal status separate.
                reading = dict(on=True, session=today, ready=False, side=0, why=OUTSIDE_HOURS,
                               first=None, range_high=None, range_low=None)
            elif reading.get("session") != today:
                reading = {"on": True, "why": "No reading for today yet."}
            ticket = pub.get("ticket") if current["state"] == "valid" else None
            if ticket:
                # Do not expose the book's mutable trigger list through a snapshot.
                ticket["targets"] = list(ticket["targets"])
            by[name] = dict(reading, ticket=ticket)
        readable = current["state"] in ("absent", "valid", "unresolved")
        return {"legacy_60m": legacy, "legacy_15m": previous, "journal_15m": current, "version": VERSION, "by_index": by,
                "order": list(self.indices()), "record": summary(done) if readable else None,
                "today": summary([r for r in done if r.get("date") == today]) if readable else None,
                "history_error": self.hist_error,
                "last": [{k: r.get(k) for k in ("date", "time_ist", "index", "strike", "option_type", "entry", "exit",
                                                "pnl", "status")} for r in done[-5:]][::-1]}
