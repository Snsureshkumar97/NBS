"""
feeds.py — one analysis loop per connected user
================================================================================
The website used to run a single worker thread: one provider, one set of
candles, one answer, shared by everyone who loaded the page. That was the right
shape when the server held the only broker session. Now that each user brings
their own Zerodha connection, the fetch has to happen under their token, so the
loop has to be theirs too.

HOW MANY THREADS THIS ACTUALLY MEANS
    One per user *who is currently watching*, not one per account. A feed is
    started when a browser first polls for state and reaped after
    IDLE_SECONDS with nobody asking. Ten registered users who are all asleep
    cost nothing; the cost tracks the people actually looking at the page,
    which is the number that should scale it.

    That does mean N users is N times the calls to Zerodha. Each set of calls
    is against that user's own token and their own rate limit, which is the
    point — but it is also why this is not a design that reaches a thousand
    users without a shared cache in front of it. See CACHING, below.

CACHING
    There isn't any, deliberately. Nifty's candles are the same candles
    whoever asks, so a shared cache would be cheaper and would return
    identical numbers. It is left out because "identical numbers" stops being
    true the moment anything is per-user — a different expiry, a different
    index list, a lot size from their own account — and a cache that was
    correct when it was written is the kind of thing that goes quietly wrong
    later. If this ever needs to serve a crowd, add the cache then, with the
    per-user cases named explicitly.

A FEED IS NOT A SUBSCRIPTION
    Nothing here places an order (live_orders.py does, only where an account
    switched it on), and nothing here streams ticks. Each pass is
    a plain historical-candle fetch plus the same signal_engine call the
    desktop app makes.
"""

import copy
import datetime as dt
import sys
import threading
import time
import traceback

import pandas as pd

import accounts
import config
import cpr
import explain
import fii_dii
import kite_flow
import real_entry
import signal_checks
import taker_flow
import market_map
import stock_views
import signal_engine
import ticket_watch
import tickets
import trade_log
import user_kite
import exness_provider
from delta_provider import DeltaDataProvider, DeltaStreamer
from data_providers import (KITE_ENGINE_RESTART, DeribitDataProvider,
                            DeribitStreamer, FreeDataProvider,
                            KiteDataProvider, KiteStreamer,
                            kite_reactor_problem)
from main import drop_preopen, fetch_recommendation, is_market_open, now_ist

CRYPTO_PROVIDERS = ("delta", "deribit", "exness")


def _crypto_provider(mp):
    """The data provider for a crypto market_provider. Exness's is ONE shared
    instance (one MetaApi account behind every user); Delta and Deribit are per feed."""
    if mp == "exness":
        return exness_provider.shared()
    return DeltaDataProvider() if mp == "delta" else DeribitDataProvider()


def _crypto_streamer(mp):
    if mp == "exness":
        return exness_provider.ExnessStreamer()
    return DeltaStreamer() if mp == "delta" else DeribitStreamer()

# A feed with nobody watching it is switched off after this long. Generous
# enough to survive a user reading the explanation for a few minutes without
# the page reloading, short enough that a closed tab stops calling Zerodha.
IDLE_SECONDS = 240

# A tick socket that has delivered nothing for this long while its market is
# trading is treated as dead and rebuilt. Indices tick several times a second
# in session - and keep sending packets even through the closing auction -
# so silence this long is a broken connection, never a quiet market.
STALL_SECONDS = 45

# The option chain streamed live: this many strikes either side of the money
# (what the chain tab shows), and a tick older than this is not shown as live -
# the snapshot's own value stands instead.
CHAIN_STREAM_SPAN = 12
CHAIN_TICK_MAX_AGE = 20.0
FAR_QUOTE_S = 10.0        # a far-expiry contract's looked-up quote is reused this long (_far_quote)

# Stands in for a tick socket on a venue that has none, so the loops can
# tell "no stream yet" (None) apart from "this market never has one".
_NO_STREAM = object()
# A taker-flow reading scans the socket's recent prints once per window and once per bucket in plain Python, and the
# page's state poll, the live analysis pass and the AI desk each asked for it afresh - 16% of the server's CPU in a
# 25 Sep 2026 profile. The prints move by the second, so a reading a couple of seconds old says the same thing.
TAKER_FLOW_CACHE_S = 2.0
FRESH_MARK_MAX_AGE_S = 5.0        # a socket mark older than this is not used to freeze a ticket

# In free mode nobody has a token and the data is genuinely identical for
# everyone, so every user maps to this one shared feed.
SHARED = "*free*"

# The signal only needs enough bars to warm up the slowest indicator. A chart
# you can scroll needs considerably more than that, so a deeper window is
# fetched separately and refreshed slowly — the old bars in it do not change,
# and re-pulling sixty days every thirty seconds to append one candle would be
# rude to the data provider and pointless besides.
HISTORY_DAYS = int(getattr(config, "CHART_HISTORY_DAYS", 60))
HISTORY_TTL = 240

_lock = threading.RLock()
_feeds = {}                   # key -> Feed
_stopping = threading.Event()
_settings = {"mode": "kite", "interval": 30, "expiry": None}


# How often the supervisor checks whether an always-on user needs a feed, and
# how far before the bell it starts one. The lead is so the first REST history
# fetch and the option chain are already in when the session opens, rather than
# the first minute of the day being spent loading.
RESIDENT_POLL_SECONDS = 20
RESIDENT_LEAD_MINUTES = 5

_resident = None


def _resident_window(now, market=None):
    """True when an always-on feed should be running, for one market.

    Asking is_market_open about a moment five minutes from now gets the lead
    and the weekend and holiday rules in one go, rather than reimplementing
    the calendar here and letting the two drift. Any instrument in the market
    will do - they all share the profile that answers this.
    """
    keys = config.instruments_in(market) if market else None
    k = keys[0] if keys else None
    return (is_market_open(now, k)
            or is_market_open(now + dt.timedelta(minutes=RESIDENT_LEAD_MINUTES), k))


def _resident_loop():
    """Hold a feed open through the session for users who asked for it.

    Feeds are reaped IDLE_SECONDS after the last browser poll, which means the
    tool only ever ran while somebody had the page open: close the tab at 09:16
    and nothing was analysed or logged for the rest of the day. This touches
    those users' feeds on a timer so they stay alive from just before the open
    until the close, and then stops touching them - the existing reaper takes
    them down a few minutes later with no special path to get wrong.

    Two gates, both deliberate. Outside the session nothing is started at all,
    so this is not a thread quietly calling Zerodha overnight. And a user with
    no token is skipped rather than started, because Zerodha clears tokens
    every morning and a feed without one is a loop logging failures until
    somebody signs in.
    """
    while not _stopping.wait(RESIDENT_POLL_SECONDS):
        try:
            if _settings["mode"] != "kite":
                continue
            users = accounts.always_on_users()
            if not users:
                continue
            # Per market, because their windows do not coincide. Keyed only on
            # the Indian session, an always-on crypto feed never started at
            # all - and had it started, it would have run 09:10 to 15:40 on a
            # market that has neither an open nor a close.
            for market in config.MARKETS:
                if not config.instruments_in(market):
                    continue
                if not _resident_window(now_ist(), market):
                    continue
                _resident_market(market, users)
                # Say so the first time, and only the first time. Without a
                # line in the log there is no way to tell "the supervisor
                # started the feed and the rules issued nothing" from "the
                # supervisor never ran" - and those two look identical from
                # the outside, which is exactly the question you ask when you
                # come back to an empty ticket log.
        except Exception:
            pass


def _resident_market(market, users):
    """Keep one market's feeds alive for the users who asked for it."""
    # Crypto needs no broker token; Zerodha does, and a feed without one is a
    # loop logging failures until somebody signs in.
    needs_token = config.MARKETS[market]["market_provider"] == "kite"
    for email in users:
        if needs_token and not user_kite.token_for(email):
            continue
        try:
            with _lock:
                fresh = _key_for(email, market) not in _feeds
            for_user(email, market)
            if fresh:
                # Say so the first time, and only the first time. Without this
                # line there is no telling "the supervisor ran and the rules
                # issued nothing" from "the supervisor never ran".
                print(f"[resident] {now_ist():%Y-%m-%d %H:%M:%S} feed started "
                      f"for {email} [{market}] (nobody watching)", flush=True)
        except Exception:
            continue


def configure(mode, interval, expiry=None):
    global _resident
    _settings.update(mode=mode, interval=interval, expiry=expiry)
    if _resident is None or not _resident.is_alive():
        _resident = threading.Thread(target=_resident_loop, daemon=True,
                                     name="resident")
        _resident.start()


def _key_for(email, market=None):
    """Feeds are per user AND per market.

    Two markets in one feed would share a ticket book, a session total and a
    daily limit across instruments quoted in different currencies. Keying them
    apart means the separation costs nothing to maintain: there is no shared
    state to keep straight because there is no shared feed.
    """
    market = market or config.DEFAULT_MARKET
    base = SHARED if _settings["mode"] == "free" else (email or "").strip().lower()
    return base if market == config.DEFAULT_MARKET else f"{base}#{market}"


# ---------------------------------------------------------------------------
def _ladder_odds(rec, tech):
    """Chance of touching each rung before the 15:30 bell.

    The volatility is solved from the live option chain - the same ATM implied
    volatility the Greeks tab shows - because that is what is actually on the
    record here. An earlier version of this function read three fields that do
    not exist on any recommendation (iv_used, sigma_annual, sigma); it would
    have returned blanks for ever while looking like a working feature.

    ONE HONEST GAP. touch_model's calibration factor was fitted against
    regime_study's sigma, which is yesterday's India VIX scaled by each index's
    realised volatility. This feeds it chain-derived implied volatility instead.
    The two are close today - 14.0% against a scaled VIX near 12.3 - but the
    out-of-sample validation does not strictly cover the substitution, and it
    cannot be re-run historically because the recorder holds two days of
    chains. The screen says so rather than implying the check covered this.
    """
    blank = {"t1": None, "t2": None, "t3": None, "stop": None, "minutes": 0,
             "iv": None, "horizon": None, "year_minutes": None}
    try:
        import datetime as _dt
        import greeks as gk
        import touch_model as tm

        name = rec.get("index")
        always = bool(name) and config.market_for(name)["always_open"]
        spot = rec.get("spot") or tech.get("last_close")
        chain = rec.get("option_chain") or {}
        strikes = chain.get("strikes") or []
        expiry = str(chain.get("expiry") or "")
        now = _dt.datetime.now(_dt.timezone.utc)
        try:
            exp_day = _dt.date.fromisoformat(expiry[:10])
        except ValueError:
            exp_day = None

        if always:
            # Crypto has no bell, so "before the close" was measured to 15:30
            # IST - a time that means nothing to Bitcoin. And the contract on
            # the ticket can be weeks from settling, a horizon over which every
            # level reads near certain. The next 24 hours instead, or less when
            # the contract settles sooner (Deribit, 08:00 UTC), on the calendar
            # year its implied volatility is quoted over.
            settle = (_dt.datetime(exp_day.year, exp_day.month, exp_day.day, 8, 0,
                                   tzinfo=_dt.timezone.utc) if exp_day else None)
            to_settle = (settle - now).total_seconds() / 60.0 if settle else None
            mins = 24 * 60.0 if to_settle is None else min(24 * 60.0, to_settle)
            year = tm.CALENDAR_YEAR_MINUTES
            horizon = ("in the next 24 hours" if mins >= 24 * 60.0 - 1
                       else "before this contract settles at 13:30 IST")
        else:
            ist = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
            settle = (_dt.datetime(exp_day.year, exp_day.month, exp_day.day, 15, 30,
                                   tzinfo=ist) if exp_day else None)
            mins = tm.minutes_to_close()
            year = tm.TRADING_YEAR_MINUTES
            horizon = "before the 15:30 close"

        base = dict(blank, minutes=round(mins) if mins and mins > 0 else 0,
                    horizon=horizon, year_minutes=year)
        if not (spot and strikes and settle) or mins <= 0:
            return base

        t_yr = gk.years_to_expiry(max(0.0, (settle - now).total_seconds() / 60.0))
        atm = min(strikes, key=lambda s_: abs(s_["strike"] - spot))
        ivs = []
        for side, kind in (("call", "CE"), ("put", "PE")):
            iv = gk.implied_vol(atm.get(f"{side}_ltp"), spot, atm["strike"], t_yr, kind)
            if iv:
                ivs.append(iv)
        if not ivs:
            return base
        sigma = sum(ivs) / len(ivs)
        out = tm.ladder_odds(spot, rec.get("index_targets"),
                             rec.get("index_stop_loss"), sigma, mins, year)
        out.update(iv=round(sigma * 100, 2), horizon=horizon, year_minutes=year)
        return out
    except Exception:
        return blank

def _trade_charges(name, entry, exits, lot_size):
    """Zerodha's charges for one round trip on ONE lot, at each exit.

    Split so the page can scale them to any number of lots exactly: brokerage
    is a flat Rs 20 an order whatever the size (plus GST on it); everything
    else - STT, exchange, SEBI, stamp and the GST on those - grows with the
    quantity. Taken from regime_study.net_rupees, the cost model the backtests
    were judged on, at zero slippage: slippage is not a charge, and the page
    says it is left out. Indian index options only; Deribit's fees are
    different and are not modelled, so crypto gets None.

    exits: [T1, T2, T3, stop] option prices.
    """
    try:
        exch = (config.INSTRUMENTS.get(name) or {}).get("kite_exchange")
        if exch not in ("NSE", "BSE") or entry is None or not lot_size:
            return None
        import regime_study as rs
        flat = 2 * rs.BROKERAGE_PER_ORDER * (1 + rs.GST)
        per = {}
        for key, px in zip(("t1", "t2", "t3", "stop"), exits):
            if px is None:
                per[key] = None
                continue
            gross = (px - entry) * lot_size
            per[key] = round(gross - rs.net_rupees(entry, px, lot_size, exch, 0.0) - flat, 2)
        return {"flat": round(flat, 2), "per_lot": per, "exchange": exch}
    except Exception:
        return None


def _live_charges(name, rec, meta):
    """Charges for the live signal - only when its premium is a real quote,
    since charges on an approximated premium would be precision about a guess."""
    if rec.get("premium_source") != "live" or rec.get("live_ltp") is None:
        return None
    pt = (list(rec.get("premium_targets") or []) + [None] * 3)[:3]
    return _trade_charges(name, rec.get("live_ltp"), pt + [rec.get("premium_stop_loss")],
                          meta.get("lot_size"))


def _ticket_odds(ticket, idx):
    """The chance of reaching an open ticket's FROZEN levels from the live index.

    The live ladder is priced against the levels the engine recalculates each
    pass; an open ticket is measured against the ones fixed at entry, so its
    chances are worked out on those - with the same implied volatility, window
    and year basis the live ladder just used. A level already reached reads
    100, because it has been.
    """
    try:
        import touch_model as tm
        o = (idx or {}).get("odds") or {}
        out = {"t1": None, "t2": None, "t3": None, "stop": None,
               "minutes": o.get("minutes") or 0, "iv": o.get("iv"),
               "horizon": o.get("horizon"), "year_minutes": o.get("year_minutes")}
        spot = (idx or {}).get("spot")
        if not (ticket and ticket.get("open") and spot and o.get("iv")
                and o.get("minutes") and o.get("year_minutes")):
            return out
        got = tm.ladder_odds(spot, ticket.get("index_targets"), ticket.get("index_stop"),
                             o["iv"] / 100.0, o["minutes"], o["year_minutes"])
        hit = ticket.get("hit") or {}
        for key in ("T1", "T2", "T3"):
            out[key.lower()] = 100 if hit.get(key) else got.get(key.lower())
        out["stop"] = 100 if ticket.get("sl_hit") else got.get("stop")
        return out
    except Exception:
        return None


def _room(rec):
    reach = rec.get("reach") or {}
    spot = rec.get("spot")
    def to(d, sign):
        return None if spot is None or d is None else round(spot + sign * d, 2)
    return {
        "up": reach.get("reach_up"), "up_to": to(reach.get("reach_up"), +1),
        "up_cap": reach.get("cap_up"),
        "down": reach.get("reach_down"), "down_to": to(reach.get("reach_down"), -1),
        "down_cap": reach.get("cap_down"),
        "side": {"CE": "up", "PE": "down"}.get(rec.get("option_type")),
    }



# ---------------------------------------------------------------- the live recompute, shared
# Every crypto account's feed reads the same shared Exness candles (exness_provider.shared) and the same shared live
# bar (the one poller), and each recomputed the same BTC / gold indicators every second - three accounts, three times
# the work. With the Indian feeds in market hours that held the GIL and made every page wait (the user, 6 Oct 2026:
# "tool is slow"; py-spy: 78% of the server's time in five feeds' _live_analysis, /healthz median 50 ms). Identical
# candles now get ONE computation, each feed its own copy. An Indian feed's live bar comes from its own ticks, so it
# rarely matches another's - and then it is computed as before.
_ANALYSIS_CACHE = {}
_ANALYSIS_LOCK = threading.Lock()


def _clock():
    return time.time()


def _shared_analysis(name, df, owner=None):
    """(compute_technical_signal, compute_market_trend) for these candles, shared between feeds.

    Shared when the COMPLETED candles are the same (the instrument, the length, the first and last candle times, the
    60 completed closes and volumes before the live one) AND either the live candle is identical or the answer was
    worked out in this same second. The second rule is the user's choice, 6 Oct 2026 ("yes go ahead with the same
    second sharing"): the two Indian feeds (one per account) build their live candle from their own Zerodha ticks, so
    it never matched exactly and each computed the same three indices every second (38% of the server's time); the
    crypto feeds' shared live bar moved between their reads. A feed may now get an analysis worked out up to a second
    earlier on another feed's live candle - a few ticks apart. A feed one candle behind, a refreshed earlier candle,
    or the next second computes its own - and so does the SAME feed (`owner`) asking again with a moved live candle:
    it is sharing between feeds, never a feed reusing its own older answer."""
    hist_tail = df.iloc[-61:-1]
    last = df.iloc[-1]
    hist = (name, len(df), df.index[0], df.index[-1],
            float(hist_tail["Close"].sum()), float(hist_tail["Volume"].sum()) if "Volume" in hist_tail else 0.0)
    live = (float(last["Open"]), float(last["High"]), float(last["Low"]), float(last["Close"]),
            float(last.get("Volume", 0.0) or 0.0))
    sec = int(_clock())
    with _ANALYSIS_LOCK:
        hit = _ANALYSIS_CACHE.get(name)
    if hit is not None and hit[0] == hist and (hit[1] == live or (hit[2] == sec and hit[5] != owner)):
        return dict(hit[3]), copy.deepcopy(hit[4])
    tech = signal_engine.compute_technical_signal(df, name)
    try:
        trend = signal_engine.compute_market_trend(df, name)
    except Exception:
        trend = None
    with _ANALYSIS_LOCK:
        _ANALYSIS_CACHE[name] = (hist, live, sec, tech, trend, owner)
    return dict(tech), copy.deepcopy(trend)

# SELLERS ABOVE, SUPPORT BELOW (the user, 21 Oct 2026: "how can we know the market will go up till there and over there
# if lot of sellers are sitting ... from option chain" - Nifty topped at 23,121 under 67 lakh calls at 23,100, with
# +22 lakh more written in the 19 minutes before the top). Display only: oi_walls_study.py found neither the wall nor the
# writing a proven entry check on the few weeks of history there are. Within SELLERS_AREA of the spot, the strike with
# the most call OI above and the most put OI below, how much each changed over the last SELLERS_LOOKBACK_S, and whether
# the OI within SELLERS_NEAR of the price grew by SELLERS_ADDING or more in that time (writers piling in).
SELLERS_AREA, SELLERS_NEAR, SELLERS_ADDING, SELLERS_LOOKBACK_S = 0.015, 0.005, 0.15, 15 * 60


def _sellers_ahead(chain, spot, past=None, past_age_s=None):
    """{"call": above, "put": below, "minutes"} or None. Each side: {"levels": the two strikes with the most OI within
    SELLERS_AREA, nearest first - [{"strike", "oi", "dist", "chg" (OI change since `past`)}], "band_pct" (the change of
    the OI within SELLERS_NEAR of the price), "adding"}. Two, not one: on 21 Oct the heaviest was 23,200 (80 lakh) but
    the market stopped under the nearer 23,100 (67 lakh). `past` maps strike -> (call OI, put OI) as of `past_age_s`
    seconds ago."""
    strikes = (chain or {}).get("strikes") if isinstance(chain, dict) else None
    if not strikes or not spot:
        return None

    def side(kind):
        key, i = (f"{kind}_oi", 0 if kind == "call" else 1)
        up = kind == "call"
        area = [s for s in strikes if s.get(key) and (spot < float(s["strike"]) <= spot * (1 + SELLERS_AREA) if up
                                                    else spot * (1 - SELLERS_AREA) <= float(s["strike"]) < spot)]
        if not area:
            return None
        top = sorted(sorted(area, key=lambda s: -float(s[key]))[:2], key=lambda s: abs(float(s["strike"]) - spot))
        levels = []
        for t in top:
            k, oi = float(t["strike"]), float(t[key])
            was = (past or {}).get(k, (None, None))[i] if past else None
            levels.append({"strike": k, "oi": oi, "dist": round(abs(k - spot), 2),
                           "chg": (oi - float(was)) if was is not None else None})
        band = [s for s in area if abs(float(s["strike"]) - spot) <= spot * SELLERS_NEAR]
        b_now = sum(float(s[key]) for s in band)
        b_was = sum(float(((past or {}).get(float(s["strike"])) or (0, 0))[i] or 0) for s in band) if past else 0
        pct = (b_now - b_was) / b_was if b_was else None
        return {"levels": levels, "band_pct": round(pct, 4) if pct is not None else None,
                "adding": bool(pct is not None and pct >= SELLERS_ADDING)}
    out = {"call": side("call"), "put": side("put"),
           "minutes": int(round(past_age_s / 60)) if past_age_s else None}
    return out if out["call"] or out["put"] else None


# WHO IS MOVING, AND WHICH WAY (the user, 22 Oct 2026: "the option chain in the signal tab shows about sellers and
# support but not about buyers ... explain nicely on the diagram with live data it will easy to understand the market if
# it goes up or down"). Every open contract has a buyer and a seller, so open interest on its own cannot say who is
# pushing. Open interest and the premium moving TOGETHER over the same ~15 minutes can - the reading Indian option
# traders call build-up:
#     contracts up,   premium up    buyers in     (long build-up)
#     contracts up,   premium down  sellers in    (short build-up: writing)
#     contracts down, premium up    sellers out   (short covering: writers buying back)
#     contracts down, premium down  buyers out    (long unwinding)
# Each leans a way: call buyers in, call sellers out, put sellers in and put buyers out bet on a rise; the other four on
# a fall - weighted by the contracts that changed. Within BUILDUP_AREA of the price; a strike's side counts only when
# its open interest moved BUILDUP_MIN_OI and its premium BUILDUP_MIN_PX of where they were. Display only: it says who
# moved in the last 15 minutes, and has not been tested as a signal.
# 1% of open interest, not the 3% first set: Nifty's strikes are so large that on 22 Oct its busiest one near the price
# moved 2.4% in ten minutes around midday, so at 3% Nifty showed nothing at all ("i dont see")
BUILDUP_AREA, BUILDUP_MIN_OI, BUILDUP_MIN_PX = 0.02, 0.01, 0.02
# the readings only the per-second recompute works out, which the 30-second analysis pass carries over from it while it
# has run within LIVE_KEEP_S (Feed._run)
LIVE_ONLY, LIVE_KEEP_S = ("sellers", "buildup", "cpr"), 15
BUILDUP_LEAN = {("call", "buyers_in"): 1, ("call", "sellers_out"): 1, ("put", "sellers_in"): 1, ("put", "buyers_out"): 1,
                ("call", "sellers_in"): -1, ("call", "buyers_out"): -1, ("put", "buyers_in"): -1, ("put", "sellers_out"): -1}


def _buildup(chain, spot, past=None, past_age_s=None):
    """{"minutes", "rows": [{"strike", "call"/"put": {"what", "oi_chg", "px_chg_pct"}}], "up", "down", "lean_up"} or
    None. `past` maps strike -> (call OI, put OI, call premium, put premium) as of `past_age_s` seconds ago."""
    strikes = (chain or {}).get("strikes") if isinstance(chain, dict) else None
    if not strikes or not spot or not past:
        return None
    rows, up, down = [], 0.0, 0.0
    for s in strikes:
        k = float(s["strike"])
        was = past.get(k)
        if abs(k - spot) > spot * BUILDUP_AREA or not was or len(was) < 4:
            continue
        row = {"strike": k}
        for kind, i in (("call", 0), ("put", 1)):
            oi, px, w_oi, w_px = s.get(f"{kind}_oi"), s.get(f"{kind}_ltp"), was[i], was[2 + i]
            if not oi or not w_oi or px is None or not w_px:
                continue
            d_oi, d_px = float(oi) - float(w_oi), float(px) - float(w_px)
            if abs(d_oi) < BUILDUP_MIN_OI * float(w_oi) or abs(d_px) < BUILDUP_MIN_PX * float(w_px):
                continue
            what = ("buyers_in" if d_px > 0 else "sellers_in") if d_oi > 0 else ("sellers_out" if d_px > 0 else "buyers_out")
            row[kind] = {"what": what, "oi_chg": round(d_oi), "px_chg_pct": round(d_px / float(w_px) * 100, 1)}
            if BUILDUP_LEAN[(kind, what)] > 0:
                up += abs(d_oi)
            else:
                down += abs(d_oi)
        if len(row) > 1:
            rows.append(row)
    total = up + down
    return {"minutes": int(round(past_age_s / 60)) if past_age_s else None, "rows": rows,
            "up": round(up), "down": round(down), "lean_up": round(up / total, 3) if total else None}


def _public(rec, name=None):
    """_public_base(), and on a CFD (Exness - no options) every option field emptied:
    no strike, premium, expiry or option spread - the page shows the price levels a
    buy or a sell is tracked on, with Exness's own live spread."""
    out = _public_base(rec, name)
    if out is not None and rec.get("rule") is not None and not config.is_cfd(name or rec.get("index")):
        out["rule"] = rec.get("rule")             # the Trend Rider's conditions (trend_rider.py) on an Indian index
        if rec.get("target_basis") == "rule":
            out["exit_at"] = "T3"
    if out is not None and config.is_cfd(name or rec.get("index")):
        out["rule"] = rec.get("rule")             # an Exness entry rule's own votes (cfd_rules.py), or None
        if rec.get("target_basis") == "rule":
            out["exit_at"] = "T3"
        out.update(cfd=True, strike=None, strike_swap=None, strike_taken=None, ltp=None, spread=None,
                   contracts_per_lot=None, premium_targets=[None, None, None], premium_stop=None,
                   premium_source=None, atm_strike=None, expiry=None, expiry_today=False,
                   cfd_spread=rec.get("cfd_spread"), quote_age_s=rec.get("quote_age_s"),
                   cfd_bid=rec.get("cfd_bid"), cfd_ask=rec.get("cfd_ask"),
                   # gold's TradingView rule (cfd_rules._apply_tv): [where the trail starts, its gap], in price - the
                   # ladder shows these instead of T1-T3, which are only the far safety target Exness needs
                   rule_trail=rec.get("rule_trail"))
    return out


def _public_base(rec, name=None):
    """The parts of a recommendation a browser needs.

    Deliberately explicit — returning the whole dict would ship the candle
    DataFrame and the raw option chain to the browser on every poll, which is
    both slow and more than the page has any use for.
    """
    if not rec:
        return None
    meta = config.INSTRUMENTS.get(name or rec.get("index")) or {}
    tech = rec.get("technical") or {}
    trend = rec.get("trend") or {}
    tg_ratio, tg_need = tickets.reward_risk_t3(name or rec.get("index"), rec)
    return {
        "index": rec.get("index"),
        "bias": rec.get("bias"),
        "action": rec.get("action"),
        "confidence": rec.get("confidence"),
        "spot": rec.get("spot"),
        "strike": rec.get("suggested_strike"),
        "strike_swap": rec.get("strike_swap"),
        "strike_taken": rec.get("strike_taken"),
        "option_type": rec.get("option_type"),
        "targets": rec.get("index_targets"),
        "stop": rec.get("index_stop_loss"),
        "checks": rec.get("checks"),
        # The premium side. The engine has computed these all along — the web
        # layer simply never forwarded them, so the site showed index points
        # only and the number a buyer actually pays was missing from it.
        "ltp": rec.get("live_ltp"),
        "spread": rec.get("spread"),
        "max_spread": config.max_spread_pct(name or rec.get("index")),
        # Gold's lot is 100 contracts of 0.001 XAUT; the page says so.
        "contracts_per_lot": meta.get("contracts_per_lot"),
        "premium_targets": rec.get("premium_targets") or [None, None, None],
        "premium_stop": rec.get("premium_stop_loss"),
        "premium_source": rec.get("premium_source"),
        "atm_strike": rec.get("atm_strike"),
        # The contract multiplier, so the page can turn a premium move into
        # rupees without hard-coding a lot size that Zerodha revises.
        "lot_size": meta.get("lot_size"),
        "max_lots": getattr(config, "MAX_LOTS", 5),
        "expiry": (rec.get("option_chain") or {}).get("expiry"),
        # The contract dies today. On an index option that changes the trade:
        # the premium moves several times faster than the delta-0.5 ladder
        # assumes, both ways. pro_study.py found most of the backtest's profit
        # sits on these days - which is also where a constant-volatility model
        # is weakest - so it is flagged rather than hidden or banned. Not on
        # crypto, where Deribit lists a contract expiring every single day.
        "expiry_today": (not config.market_for(name or rec.get("index"))["always_open"]
                         and str((rec.get("option_chain") or {}).get("expiry") or "")[:10]
                         == now_ist().strftime("%Y-%m-%d")),
        "risk_points": rec.get("risk_points"),
        "reach_points": rec.get("reach_points"),
        # Both sides, with the price each reaches and what limits it. The rec
        # has always carried this; the page only ever saw one number, so
        # "606 pts of room" never said which way or to where.
        "room": _room(rec),
        "sellers": rec.get("sellers"),
        "buildup": rec.get("buildup"),
        "cpr": rec.get("cpr"),
        "opening_range": rec.get("opening_range"),
        "reach_to_risk": rec.get("reach_to_risk"),
        # A DIFFERENT gate from reach_to_risk above - tickets.py's own ticket gate
        # (room to run all the way to T3, over the stop), which used to have nowhere
        # to be seen except inside a LOW REWARD hold message. The user, 30 Sep 2026,
        # after raising crypto's own bar to 2.0, was reading reach_to_risk on the
        # Signal card and concluding the gate they had just raised was still "1x" -
        # it wasn't; that tile was always the other, unchanged gate.
        "ticket_gate_ratio": tg_ratio,
        "ticket_gate_need": tg_need,
        "reach_reason": rec.get("reach_reason"),
        "not_worth_it": rec.get("not_worth_it"),
        "adx_blocked": rec.get("adx_blocked"),
        "macd_blocked": rec.get("macd_blocked"),
        # Which rung actually ends the trade. The ticket freezes this at entry;
        # before a ticket exists the page still needs it to label the ladder.
        "exit_at": ("T3" if rec.get("target_basis") == "plain_r" else (lambda v: v if v in ("T1", "T2", "T3") else "T3")(
            str(getattr(config, "EXIT_AT_TARGET", "T3") or "T3").upper())),
        # config.RULES_EXIT "breakeven_t1" (4 Dec 2026): a rules ticket on an Indian index moves its stop to the entry at
        # T1 and nothing else moves it - the page says so before a ticket exists (tickets.breakeven_at_t1 after)
        "be_at_t1": (getattr(config, "RULES_EXIT", "steps") in ("breakeven_t1", "breakeven_t1_t2")
                     and not config.is_cfd(name or rec.get("index"))
                     and rec.get("target_basis") not in ("plain_r", "rule")
                     and ((rec.get("rule") or {}).get("system") or "rules") == "rules"),
        # "breakeven_t1_t2": and at T2 the stop moves to T1 (tickets.t1_at_t2)
        "t1_at_t2": (getattr(config, "RULES_EXIT", "steps") == "breakeven_t1_t2" and not config.is_cfd(name or rec.get("index"))
                     and rec.get("target_basis") not in ("plain_r", "rule")
                     and ((rec.get("rule") or {}).get("system") or "rules") == "rules"),
        "odds": _ladder_odds(rec, tech),
        # What the trade costs to do, so the page can show the reward and the
        # risk after charges rather than before them.
        "charges": _live_charges(name or rec.get("index"), rec, meta),
        "blockers": rec.get("blockers") or [],
        "votes": rec.get("votes") or {},
        "agree": rec.get("agree"), "dissent": rec.get("dissent"),
        "adx": tech.get("adx"), "adx_ok": tech.get("adx_ok"),
        "adx_needed": rec.get("adx_needed"),     # the ADX this reading had to reach (the Dashboard's gate tracks say it)
        # Not an entry input - drives tickets.py's post-T1 trail only (config.
        # TRAIL_AFTER_T1_SUPERTREND). The page never had anywhere to show it;
        # the user, 2 Oct 2026: "where can i see the supertrend".
        "supertrend": tech.get("supertrend"),
        "rsi": round(tech["last_rsi"], 1) if tech.get("last_rsi") is not None else None,
        "macd_hist": tech.get("macd_hist"),
        "macd_score": tech.get("macd_score"),
        "vwap_gap": tech.get("vwap_gap"),
        "trend": {
            "label": trend.get("label"), "adx": trend.get("adx"),
            "momentum": trend.get("momentum"), "direction": trend.get("direction"),
            "displacement_atr": trend.get("displacement_atr"),
            "stalled": trend.get("stalled"),
            "day_change": trend.get("day_change"), "day_change_pct": trend.get("day_change_pct"),
            "day_high": trend.get("day_high"), "day_low": trend.get("day_low"),
            "range_pos_pct": trend.get("range_pos_pct"),
        },
    }


# ---------------------------------------------------------------------------
class Feed:
    """One user's rolling analysis of all three indices."""

    def __init__(self, key, email, market=None):
        self.key = key
        self.email = email
        self.market = market or config.DEFAULT_MARKET
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.last_touch = time.time()
        self.thread = None
        self.hist = {}            # name -> DataFrame, the deep chart window
        self._ohlc_cache = {}     # (name, interval) -> (fetched_at, DataFrame)
        self._hist_cache = {}     # interval -> (fetched_at, {symbol: DataFrame}, days)
        self.stock_refresh = stock_views.Refresh()
        self._hist_refreshing = set()
        self._hist_refresh_lock = threading.Lock()
        self._hist_warmed = False
        self.hist_at = 0.0
        # This user's own tickets, with their own trade log. A book per user
        # rather than one per server: the daily limits, the session total and
        # the history are all personal, and sharing them would mean one
        # person's fourth ticket capping everybody else's day.
        self.tickets = tickets.TicketBook(
            email if key != SHARED else None, market=self.market)
        self.events = []          # what just happened, newest first
        self.bell_closed = False  # whether today's tickets were squared up
        # The Market Bot's automatic updates on an open ticket - off until the
        # account switches them on, and never on the shared free-mode feed.
        self.watch = (ticket_watch.Watch(self.tickets.path + ".botwatch.json")
                      if self.tickets.path else None)
        # Real Zerodha orders that follow this account's tickets, per index,
        # only where switched on. One executor per account for the whole
        # process, handed to whichever feed is current.
        self.live = None
        if self.tickets.path and self.market == "nse_index":
            import live_orders
            self.live = live_orders.for_account(email, self.tickets.path,
                                                close_ticket=self.tickets.close_ticket)
            self.tickets.listeners.append(self.live.on_ticket_event)
        elif self.tickets.path and config.MARKETS[self.market]["market_provider"] == "delta":
            # Bitcoin's twin, on Delta Exchange India under the account's own
            # keys. Its stop rests at Delta (24 Sep 2026) and is ALSO watched here on
            # the streamed mark, as the backup if Delta refuses or drops it - so the
            # executor reads this feed's socket first and Delta's ticker only when
            # the socket has nothing.
            import delta_orders
            self.live = delta_orders.for_account(email, self.tickets.path,
                                                 close_ticket=self.tickets.close_ticket,
                                                 mark=self._crypto_mark)
            self.tickets.listeners.append(self.live.on_ticket_event)
        elif self.tickets.path and config.MARKETS[self.market]["market_provider"] == "exness":
            # Bitcoin and gold on the user's OWN Exness account (exness_orders.py): off until switched
            # on per instrument, with a demo or a real account chosen; stop-loss and take-profit rest
            # at Exness itself.
            import exness_orders
            self.live = exness_orders.for_account(email, self.tickets.path, close_ticket=self.tickets.close_ticket)
            self.tickets.listeners.append(self.live.on_ticket_event)
        self.tickets.fill_source = self.live
        self.tickets.fresh_price = self._fresh_premium
        self.tickets.far_quote = self._far_quote
        # The AI desk's paper tickets, in a book of their own - never given a
        # listener, so they can never reach live orders.
        self.ai = None
        if self.tickets.path:
            import ai_desk
            self.ai = ai_desk.AIDesk(self, start=False)
            self.ai.book.fill_source = self.live
            if self.live is not None:
                # The AI desk's tickets are paper unless their OWN live switch
                # is on - a second switch per index, apart from the rule
                # tickets' one. The executor decides by the source it is told.
                self.ai.book.listeners.append(
                    lambda kind, trade: self.live.on_ticket_event(kind, trade, source="ai"))
        # The big candle's reading per index (big_candle.py), for the home pane - its tickets are this book's own
        self.bc_readings = {}
        # The Nifty opening range breakout on paper (orb_paper.py; the user, 5 Dec 2026: "build nifty orb on paper"), in a
        # book of its own with no listener at all - it can never reach live orders, and never holds an index's slot.
        self.orb = None
        if self.tickets.path and self.market == "nse_index":
            try:
                import orb_paper
                self.orb = orb_paper.PaperDesk(self)
                # No fresh_price hook: the feed's (_fresh_premium) answers only for the contract the ENGINE suggests, so
                # an ORB on another strike or side would wait for a price that never comes. Frozen from the chain.
            except Exception as exc:
                self.orb = None
                print(f"[feeds] ORB paper desk not started: {type(exc).__name__}: {exc}", file=sys.stderr)

        # The live price feed. Polling REST every thirty seconds can only ever
        # show a snapshot up to thirty seconds stale, and asking faster gets
        # you rate-limited. The WebSocket pushes every tick instead, which is
        # what the desktop app has always used and why its numbers moved and
        # the website's did not.
        self.streamer = None
        self.tokens = {}          # index name -> instrument token
        self.opt_tokens = {}      # index name -> the open ticket's contract
        self.far_cache = {}       # (index, strike, side) -> (when, the far-expiry contract and quote, or None)
        self.opt_for = {}         # index name -> the trade_id that contract is for
        self.sug_tokens = {}      # index name -> (strike, type, token) suggested
        self.sug_px = {}          # index name -> that contract's live premium
        self.orb_fetch_start = {}
        self.base_df = {}         # index name -> the completed REST candles
        self.base_oi = {}         # index name -> the last option-chain snapshot
        self.oi_hist = {}         # index name -> [(epoch, {strike: (call OI, put OI, call premium, put premium)})], a sample a minute, ~20 minutes
        self._cpr_cache = {}      # index name -> ((day, after the close), cpr.levels) - built once a session
        self.chain_toks = {}      # index name -> {expiry, map (strike, CE/PE) -> token, streamed, on}
        self._chain_tried = {}    # index name -> (expiry, when) of a lookup that has not succeeded
        self._last_live = 0.0     # when the live recompute last ran
        self.eq_tokens = {}       # tradingsymbol -> token, for the heat map
        self._eq_tried = False
        self._idx_tried = 0.0     # when the index tokens were last looked up
        self._stream_born = 0.0   # when the current Zerodha socket was made
        self._last_rebuild = 0.0  # when the watchdog last rebuilt it
        self._rebuild_gap = STALL_SECONDS   # backoff between rebuilds
        self._crypto = None       # built on demand, only if crypto is enabled
        self.dstream = None       # Deribit socket, for crypto feeds
        self._crypto_at = 0.0     # when the crypto price poll last ran
        self._crypto_seen = 0.0   # when it last actually got a price
        self.ticker = None        # the fast loop that reads it
        self._ticker_lock = threading.Lock()   # one tick loop per feed, however it is started
        self.live_at = 0.0        # when the live recompute last updated an index
        self.live_errors = {}     # "tick loop" or index name -> (what went wrong, when)
        self._fault_said = {}     # (where, what) -> when it was last written to the log
        self.spots = {}           # index name -> newest streamed spot
        # The index futures and the heavyweights' futures, for the bot: open
        # interest, build-up, basis and order flow. Zerodha only.
        self.flow = (kite_flow.Flow(config.instruments_in("nse_index"), self._flow_provider)
                     if self.market == "nse_index" else None)
        self.stream_error = None  # why the tick socket is not up, if it is not
        self.stage = "starting"   # where the analysis loop currently is
        self.state = {
            "indices": {},
            "market_open": False,
            "updated": None,
            "feed": "starting",
            "error": None,
            "started": now_ist().isoformat(),
        }

    # -- lifecycle ----------------------------------------------------------
    def touch(self):
        self.last_touch = time.time()
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._run, daemon=True,
                                           name=f"feed:{self.key}")
            self.thread.start()
            self.warm_history()
        # And the tick loop, the same way. Belt and braces: whatever stops it,
        # the next poll or supervisor pass brings the live prices back.
        if self.streamer is not None:
            self._ensure_ticker()
        if self.ai is not None:
            self.ai.ensure_running()

    def instruments(self):
        """Only this feed's market. A crypto feed must never reach for NIFTY."""
        return config.instruments_in(self.market)

    def _idle(self):
        return time.time() - self.last_touch > IDLE_SECONDS

    def _set(self, **fields):
        with self.lock:
            self.state.update(fields)

    # -- the loop -----------------------------------------------------------
    _OHLC_TTL = {"5m": 60, "15m": 60, "1d": 600}

    def ohlc(self, name, interval="15m", days=None):
        """Candles at another timeframe, fetched when asked for and cached.

        The loop keeps one deep 15-minute window because that is the series
        the signal is computed on. A chart that also offers 5-minute and daily
        views needs two more series nothing else wants, so they are pulled on
        demand and held for a minute (ten for daily) rather than fetched on
        every pass - the alternative is three times the calls to Zerodha for
        two views most sessions never open.
        """
        key = (name, interval)
        hit = self._ohlc_cache.get(key)
        if hit and time.time() - hit[0] < self._OHLC_TTL.get(interval, 60):
            return hit[1]
        provider, state, _ = self._provider()
        if provider is None:
            return None
        df = self._provider_for(name, provider).get_ohlc(
            name, interval=interval,
            lookback_days=days or (250 if interval == "1d" else 5))
        df = drop_preopen(df, index_key=name)
        self._ohlc_cache[key] = (time.time(), df)
        return df

    # Daily candles have a longer TTL. Five-minute history is paced across
    # feeds, so 56 symbols take at least a minute even without contention.
    _HIST_TTL = {"day": 900, "5minute": 180, "minute": 120}
    # How long past that a cached set may still be served, while a fresh one
    # loads in the background, when the market is SHUT - the candles cannot
    # change then, and a cold read is about twenty seconds of Zerodha calls.
    # While it trades, the allowance is only twice the refresh time.
    _HIST_STALE_OK = {"day": 6 * 3600, "5minute": 20 * 60, "minute": 10 * 60}

    def constituent_history(self, interval="day", days=90, *, background=False):
        """Candles for every index constituent, cached.

        Reuses eq_tokens - the same dict the heat map streams from - rather
        than resolving the symbols a second time. Two rules for the same thing
        in one codebase is what put a 7px width on a labelled chip.
        """
        # Constituents are an Indian-market idea. Deribit has no index
        # members and no sectors - its equity_tokens() returns {} for exactly
        # that reason - so asking this of a crypto feed is a bug in the
        # caller, and it must say so rather than quietly answering with
        # another market's stocks.
        if self.market != "nse_index":
            raise RuntimeError(f"no index constituents in the {self.market} market")
        hit = self._hist_cache.get(interval)
        # A cached set only answers a request it covers: the cache is keyed by
        # interval, and one caller wants 120 days while another wants 400 - so
        # whichever asked first used to decide how far back the other's
        # 52-week highs could see.
        if hit and hit[2] >= days:
            age, ttl = time.time() - hit[0], self._HIST_TTL.get(interval, 300)
            if age < ttl:
                return hit[1]
            shut = not is_market_open(now_ist(), self._ref())
            if age < (self._HIST_STALE_OK.get(interval, 0) if shut else 2 * ttl):
                if interval == "5minute":
                    return self.stock_refresh.request(self, hit[2], True, hit)
                self._refresh_history_later(interval, hit[2])
                return hit[1]
        if interval == "5minute":
            return self.stock_refresh.request(self, days, background, hit)
        return self._load_history(interval, days)

    def _refresh_history_later(self, interval, days):
        """Fetch a fresh set in the background, at most one per interval."""
        with self._hist_refresh_lock:
            if interval in self._hist_refreshing:
                return
            self._hist_refreshing.add(interval)

        def run():
            try:
                self._load_history(interval, days)
            except Exception:
                pass
            finally:
                with self._hist_refresh_lock:
                    self._hist_refreshing.discard(interval)
        threading.Thread(target=run, daemon=True, name=f"hist:{interval}:{self.key}").start()

    def warm_history(self):
        """Warm the longest requested windows once per feed in the background.
        Five-minute history shares admission with Momentum and stock views."""
        if self.market != "nse_index" or self._hist_warmed:
            return
        self._hist_warmed = True

        def run():
            time.sleep(15)                   # let the analysis loop get going first
            for interval, days in (("day", 400), ("5minute", 5)):
                if _stopping.is_set():
                    return
                try:
                    self.constituent_history(interval, days=days)
                except Exception:
                    pass
        threading.Thread(target=run, daemon=True, name=f"warm:{self.key}").start()

    def _load_history(self, interval, days, *, batch=False):
        token = user_kite.token_for(self.email)
        if not token:
            raise RuntimeError("no Zerodha token on this account")
        try:
            provider = KiteDataProvider(user_kite.api_key_for(self.email), token)
        except Exception as exc:
            raise RuntimeError(f"could not reach Zerodha: {exc}")
        tokens = self.eq_tokens
        if not tokens:
            # Not the streamer's dict: that one is only filled once a socket
            # is up, and this endpoint is asked for by a page whether or not
            # anything is streaming.
            symbols = sorted({row[0] for rows in market_map.CONSTITUENTS.values()
                              for row in rows})
            tokens = provider.equity_tokens(symbols)
            self.eq_tokens = tokens or self.eq_tokens
        if not tokens:
            raise RuntimeError("no constituent tokens resolved")
        out, failed, first_error = {}, 0, None
        for sym, tok in list(tokens.items()):
            if interval == "5minute" and not stock_views.PACER.take(_stopping):
                return ({}, True) if batch else {}
            try:
                requested = time.time()
                df = provider.candles_for_token(tok, interval=interval, days=days)
            except Exception as exc:
                if interval == "5minute" and (getattr(exc, "code", None) == 429
                        or any(k in str(exc).lower() for k in ("429", "too many", "rate limit"))):
                    stock_views.PACER.throttle()
                    raise RuntimeError("Constituent rate limit") from exc
                if interval == "5minute" and failed >= 2:
                    raise RuntimeError("Constituent refresh paused") from exc
                failed += 1
                if first_error is None:
                    first_error = f"{type(exc).__name__}: {exc}"
                continue
            if df is not None and len(df):
                if interval == "5minute":
                    df.attrs["requested"] = requested
                out[sym] = df
        # A symbol with no candles and a call that cannot work are different
        # problems. Swallowing both as an empty dict is what let an empty Home
        # screen look like "no data yet" for two rounds.
        if failed and not out:
            raise RuntimeError(f"constituent history failed for all "
                               f"{failed} symbols - {first_error}")
        self._hist_last_error = first_error if failed else None
        self._hist_missing = failed
        if out:
            self._hist_cache[interval] = (time.time(), out, days)
        return (out, len(out) < len(tokens)) if batch else out

    def crypto_pulse(self, name="BTC"):
        """The only "breadth" a one-instrument market has: where open interest
        sits across the live chain, and what the coin itself just did.

        Deribit publishes open interest per contract in the book summary, so
        the walls and the put/call ratio are real numbers, not a stand-in for
        the equity screens this market has no members for.
        """
        out = {"market": self.market, "index": name}
        ch = self.chain(name) or {}
        strikes = ch.get("strikes") or []
        spot = ch.get("spot")
        if strikes:
            ce = sum(s.get("call_oi") or 0 for s in strikes)
            pe = sum(s.get("put_oi") or 0 for s in strikes)
            top_c = max(strikes, key=lambda s: s.get("call_oi") or 0)
            top_p = max(strikes, key=lambda s: s.get("put_oi") or 0)
            near = sorted(strikes, key=lambda s: abs(s["strike"] - (spot or 0)))[:9]
            out.update({
                "expiry": ch.get("expiry"), "spot": spot,
                "call_oi": round(ce, 1), "put_oi": round(pe, 1),
                "pcr": round(pe / ce, 3) if ce else None,
                "call_wall": top_c["strike"], "put_wall": top_p["strike"],
                "strikes": [{"strike": s["strike"],
                             "ce": round(s.get("call_oi") or 0, 1),
                             "pe": round(s.get("put_oi") or 0, 1)}
                            for s in sorted(near, key=lambda s: s["strike"])]})
        return out

    def crypto_moves(self, name="BTC"):
        """What the coin did over the last five and ten minutes, on its own
        volume - the honest version of a spike screen for a market with one
        instrument rather than fifty."""
        out = {"market": self.market, "index": name}
        try:
            df = self.ohlc(name, "5m")
        except Exception as exc:
            return dict(out, error=str(exc)[:160])
        if df is None or len(df) < 6:
            return dict(out, note="Not enough five-minute candles yet.")
        c, v = df["Close"], df["Volume"]
        av = float(v.iloc[:-2].tail(20).mean() or 0)
        last = float(c.iloc[-1])
        rows = []
        for label, back in (("5 minutes", 2), ("10 minutes", 3), ("30 minutes", 7),
                            ("1 hour", 13)):
            if len(c) > back:
                rows.append({"window": label,
                             "move": round((last / float(c.iloc[-back]) - 1) * 100, 2)})
        out.update({
            "close": round(last, 2),
            "vx": round(float(v.iloc[-1]) / av, 2) if av else None,
            "high": round(float(df["High"].tail(288).max()), 2),
            "low": round(float(df["Low"].tail(288).min()), 2),
            "rows": rows})
        return out

    def chain(self, name):
        """The option chain for one instrument, or None, with its open interest
        brought up to the second (see live_chain).

        Fetched every cycle for the signal itself - the strike ladder, the PCR
        and the walls all come out of it. The screen can show it for the price
        of handing it over.
        """
        return self.live_chain(name)

    def live_chain(self, name):
        """The last chain snapshot with the streamed open interest laid over it,
        and PCR recomputed from the result - so PCR moves every second, not
        once per REST pass.

        Asked for by the user on 18 Sep 2026: the snapshot's PCR sat still for
        30-40 seconds at a time. The strikes around the money stream their open
        interest; the far strikes keep the snapshot's figures - they barely move
        and are not streamed - so the ratio still covers the whole expiry. The
        PCR vote is rebuilt from the RAW chain: compute_option_chain_signal
        spreads its input over its result, and a processed chain would carry its
        old oi_score straight back over the new one.
        """
        with self.lock:
            base = self.base_oi.get(name)
        if not isinstance(base, dict) or not base.get("strikes"):
            return base
        live = self.chain_live(name)
        if not live:
            return base
        strikes, n = [], 0
        for s in base["strikes"]:
            c = live.get((float(s["strike"]), "CE")) or {}
            p = live.get((float(s["strike"]), "PE")) or {}
            if c.get("oi") is not None or p.get("oi") is not None:
                s = dict(s)
                if c.get("oi") is not None:
                    s["call_oi"] = c["oi"]
                    n += 1
                if p.get("oi") is not None:
                    s["put_oi"] = p["oi"]
                    n += 1
            strikes.append(s)
        ce = sum(s.get("call_oi") or 0 for s in strikes)
        pe = sum(s.get("put_oi") or 0 for s in strikes)
        if not ce or not n:
            return base
        raw = {k: v for k, v in base.items() if k not in ("available", "oi_score", "notes")}
        raw.update(strikes=strikes, pcr=round(pe / ce, 3), pcr_live=n, pcr_at=round(time.time(), 1))
        return signal_engine.compute_option_chain_signal(raw)

    def _ref(self):
        """Any instrument of this feed's market - they share its session."""
        keys = self.instruments()
        return keys[0] if keys else None

    def _ticket_contract_ok(self, name):
        """True when opt_tokens[name] belongs to the ticket open NOW.

        It was cleared only when a ticket closed on a streamed tick. Closed any
        other way - cleared, the bell, the analysis pass - the next ticket
        inherited the old contract's stream, and its targets and stop would
        have been checked against a different option's price.
        """
        book = self.tickets.books.get(name)
        trade = book.trade if book else None
        if trade is None or trade["status"] != "OPEN":
            self.opt_tokens.pop(name, None)
            self.opt_for.pop(name, None)
            return False
        if self.opt_for.get(name) != trade.get("trade_id"):
            self.opt_tokens.pop(name, None)
            self.opt_for.pop(name, None)
        return True

    def _provider_for(self, name, kite_provider):
        """The right venue for one instrument.

        Crypto does not come from Zerodha and never will, so the feed holds one
        provider per market rather than one per user. Handing BTC to the Kite
        provider fails on every pass with an error about an instrument token
        that was never going to exist.
        """
        mp = config.market_for(name)["market_provider"]
        if mp in CRYPTO_PROVIDERS:
            if self._crypto is None:
                self._crypto = _crypto_provider(mp)
            return self._crypto
        return kite_provider

    def _provider(self):
        """Build this user's provider, or explain why we can't.

        Returns (provider, state, detail). A missing or dead token is not an
        error to retry loudly — it is a thing the user has to go and fix, so
        it is reported as feed state and the loop simply waits.
        """
        if _settings["mode"] == "free":
            return FreeDataProvider(), "ok", ""
        if config.MARKETS[self.market]["market_provider"] != "kite":
            # This market does not come from Zerodha, so a Zerodha token is not
            # a precondition for it. Checking one anyway is why a crypto feed
            # sat at feed="unknown" reporting "Insufficient permission for that
            # call" and analysed nothing: it was waiting on a credential it
            # never uses, for a venue that needs no credential at all.
            if self._crypto is None:
                self._crypto = _crypto_provider(config.MARKETS[self.market]["market_provider"])
            return self._crypto, "ok", ""
        state, detail = user_kite.status(self.email)
        if state != "ok":
            return None, state, detail
        token = user_kite.token_for(self.email)
        if not token:
            return None, "missing", "Not connected to Zerodha yet."
        return KiteDataProvider(user_kite.api_key_for(self.email), token), "ok", ""

    def _run(self):
        provider = None
        while not _stopping.is_set() and not self._idle():
            try:
                if provider is None:
                    provider, fstate, detail = self._provider()
                    if provider is None:
                        self._set(feed=fstate, error=detail)
                        self._sleep(20)
                        continue
                # `now` is required and must be IST — passing nothing raised a
                # TypeError that the outer handler swallowed, so the loop used
                # to fail silently on every pass and the page never updated.
                self.stage = "stream"
                self._start_stream()
                self.stage = "market-check"
                # THIS feed's market. Asked with no instrument, it answered for
                # the NSE session - so the crypto feed rang the 15:40 bell on an
                # open BTC ticket and reported "market closed" every evening.
                open_now = is_market_open(now_ist(), self._ref())
                for name in self.instruments():
                    if _stopping.is_set() or self._idle():
                        break
                    try:
                        self.stage = f"analyse:{name}"
                        fetch_start = now_ist() if self.market == "nse_index" and name == "NIFTY" else None
                        rec, notes = fetch_recommendation(
                            self._provider_for(name, provider),
                            name, "15m",
                            # Enough sessions to warm the indicators and feed the
                            # per-second recompute after any holiday break;
                            # crypto trades every day, so its default is plenty.
                            (getattr(config, "INTRADAY_LOOKBACK_DAYS", None)
                             if self.market == "nse_index" else None),
                            quiet=True,
                            expiry=_settings["expiry"],
                            avoid_strikes=self._avoid_strikes(name))
                        # The ticket engine sees every fresh reading — it is
                        # what decides whether this one becomes a ticket, and
                        # what checks any open ticket against its frozen
                        # levels. Fed before the snapshot is published so the
                        # page never shows a reading the tickets have not
                        # seen yet.
                        rec["checks"] = self._signal_checks(name, rec)
                        self._cfd_stamp(name, rec)
                        self._cfd_rule(name, rec)
                        self._trend_rider(name, rec)
                        try:
                            evs = self.tickets.update(name, rec)
                        except Exception:
                            evs = []
                        with self.lock:
                            self.base_df[name] = rec.get("candles")
                            if fetch_start is not None:
                                self.orb_fetch_start[name] = fetch_start
                            self.base_oi[name] = rec.get("option_chain")
                            prev = self.state["indices"].get(name) or {}
                            # Sellers, who moved and the CPR come from the per-second recompute only. Published
                            # without them, this reading emptied the Signal page's chain drawing until that recompute
                            # put them back a second later - every 30 seconds the page shrank by ~1,100px on a phone
                            # and threw the reader up it (the user, 25 Oct 2026: "keeps loading ... i could not
                            # scroll"). Its last ones are kept while it is running.
                            if time.time() - self.live_at <= LIVE_KEEP_S:
                                for k in LIVE_ONLY:
                                    if rec.get(k) is None:
                                        rec[k] = (prev.get("rec") or {}).get(k)
                            self.state["indices"][name] = {
                                "rec": rec,
                                "public": _public(rec, name),
                                "why": explain.explain(rec),
                                "df": rec.get("candles"),
                                "notes": notes,
                                "at": now_ist().strftime("%H:%M:%S"),
                                "seq": prev.get("seq", 0) + 1,
                            }
                            self.state["error"] = None
                            for ev in evs:
                                ev["at"] = now_ist().strftime("%H:%M:%S")
                                self.events.insert(0, ev)
                            del self.events[30:]
                    except Exception as exc:
                        self._set(error=f"{name}: {exc}")
                    time.sleep(1.0)
                self._set(market_open=open_now, feed="ok",
                          updated=now_ist().strftime("%H:%M:%S"))
                self._bot_watch()
                # An intraday ticket does not survive the session. Squaring up
                # once at the close, rather than leaving rows marked OPEN
                # forever, is the difference between a record and a gap.
                if not open_now and not self.bell_closed:
                    try:
                        for ev in self.tickets.close_all_at_bell():
                            ev["at"] = now_ist().strftime("%H:%M:%S")
                            with self.lock:
                                self.events.insert(0, ev)
                    except Exception:
                        pass
                    if self.ai is not None:
                        try:
                            self.ai.book.close_all_at_bell()
                        except Exception:
                            pass
                    if self.orb is not None:          # it leaves at 15:15 itself; this only catches a missed one
                        try:
                            self.orb.book.close_all_at_bell()
                        except Exception:
                            pass
                    self.bell_closed = True
                elif open_now:
                    self.bell_closed = False
                self.stage = "history"
                self._refresh_history(provider)
                self.stage = "idle"
            except Exception:
                self._set(error=traceback.format_exc(limit=2), feed="unknown")
                provider = None
                self._sleep(10)
                continue
            self._sleep(_settings["interval"])
        self._set(feed="idle")
        # A socket left open for a tab nobody has looked at in four minutes is
        # a subscription Zerodha is still counting.
        self.stop_stream()
        with _lock:
            if _feeds.get(self.key) is self:
                del _feeds[self.key]

    def _refresh_history(self, provider):
        """Pull the deep chart window, occasionally.

        Failures here are swallowed on purpose. The chart is a nicety; the
        signal is not, and a provider that rate-limits the extra call should
        cost you a scrollable chart rather than the thing you came for.
        """
        if time.time() - self.hist_at < HISTORY_TTL:
            return
        for name in self.instruments():
            if _stopping.is_set() or self._idle():
                return
            try:
                df = self._provider_for(name, provider).get_ohlc(
                    name, interval="15m", lookback_days=HISTORY_DAYS)
                # Dropped for the same reason the signal drops them: the
                # pre-open auction bar is priced on almost no volume, and a
                # chart that shows it puts a spike on every single morning.
                df = drop_preopen(df, index_key=name)
                if df is not None and len(df) > 1:
                    with self.lock:
                        self.hist[name] = df
            except Exception:
                pass
            time.sleep(0.5)
        self.hist_at = time.time()

    # ------------------------------------------------------------ streaming
    def _start_stream(self):
        """Open the tick socket for this user, once, and subscribe the three
        indices.

        Failures are not fatal. Streaming makes the numbers move; the analysis
        underneath it works without one, so a socket that will not open costs
        you smoothness rather than the tool.
        """
        if self.streamer is not None or _settings["mode"] != "kite":
            return
        if config.MARKETS[self.market]["market_provider"] != "kite":
            # Not a Zerodha market. Opening a KiteStreamer here subscribed the
            # three NSE indices to a crypto feed, so /api/tick answered a crypto
            # screen with NIFTY, BANKNIFTY and SENSEX and nothing at all for
            # BTC. Crypto gets its own price loop below instead.
            # Mark the venue BEFORE the thread starts. The loop's first act is
            # to read self.streamer, and setting it afterwards meant the thread
            # saw None, returned immediately, and the price was whatever the
            # single call below had fetched - frozen, with the age climbing.
            self.streamer = _NO_STREAM
            self._start_crypto_stream()
            self._ensure_ticker()
            return
        token = user_kite.token_for(self.email)
        if not token:
            self.stream_error = "no Zerodha token on this account"
            return
        try:
            st = KiteStreamer(user_kite.api_key_for(self.email), token)
            if not st.start():
                self.stream_error = f"ticker would not start: {st.last_error}"
                return
        except Exception as exc:
            self.stream_error = f"ticker failed: {exc}"
            return
        # There was a REST provider built here purely to prove the token, and
        # a failure tore the socket back down. Now that the token lookup
        # retries on its own that check does more harm than good: it would
        # throw away a socket that had already connected - proof enough that
        # the token is good - over something the next pass would have fixed.
        self.streamer = st
        self._stream_born = time.time()
        self.stream_error = None
        self._subscribe_indices()
        self._ensure_ticker()

    def _ensure_ticker(self):
        """Start the tick loop unless one is already running.

        It is started from three places - the first stream, the crypto branch,
        and a page poll through touch() - and touch() could see the socket set
        a moment before _start_stream made its thread, start one of its own,
        and have it overwritten: two loops on one feed, both reading the same
        socket and checking the same ticket targets. Seen on 15 Sep 2026.
        """
        with self._ticker_lock:
            if self.ticker is not None and self.ticker.is_alive():
                return
            self.ticker = threading.Thread(target=self._tick_loop, daemon=True,
                                           name=f"ticks:{self.key}")
            self.ticker.start()

    def _note_fault(self, where, text):
        """Remember what stopped the fast loop or the live recompute, and write
        it to the log - once every five minutes for each distinct fault.

        Both used to swallow every exception, so on 15 Sep 2026 the live
        recompute stopped updating the page mid-session and nothing said why.
        """
        now = time.time()
        self.live_errors[where] = (text, now)
        key = (where, text)
        if now - self._fault_said.get(key, 0.0) < 300.0:
            return
        self._fault_said[key] = now
        import traceback as _tb
        tb = _tb.format_exc()
        print(f"[live] {now_ist():%Y-%m-%d %H:%M:%S} {self.market} {where}: {text}", flush=True)
        if tb and not tb.startswith("NoneType: None"):
            print(tb.rstrip(), flush=True)

    def _live_status(self):
        """How long since the live recompute last updated an index, and what
        has recently stopped it - for /api/tick and for anyone checking."""
        now = time.time()
        return {"age": round(now - self.live_at, 1) if self.live_at else None,
                "errors": {k: {"what": v[0], "age": round(now - v[1], 1)}
                           for k, v in list(self.live_errors.items()) if now - v[1] < 600}}

    def _start_crypto_stream(self):
        """Open the crypto venue's socket (Delta Exchange India; Deribit before
        20 Sep 2026) and take the index for every instrument.

        Replaces a once-a-second REST poll. The index alone was smooth enough
        to watch, but the premium only moved when the analysis ran - and the
        premium is the number a buyer actually pays.
        """
        if self.dstream is not None:
            return
        mp = config.MARKETS[self.market]["market_provider"]
        st = _crypto_streamer(mp)
        if not st.start():
            self.stream_error = f"{mp} socket: {st.last_error}"
            return
        self.dstream = st
        self.stream_error = None
        for n in self.instruments():
            st.subscribe_index(config.crypto_index(n))
            meta = config.INSTRUMENTS.get(n) or {}
            if meta.get("taker_flow") and hasattr(st, "subscribe_trades") and meta.get("delta_perpetual"):
                st.subscribe_trades(meta["delta_perpetual"])

    def _crypto_suggested(self, name):
        """Stream the premium of the strike currently being suggested.

        The crypto twin of _subscribe_suggested: most of the day there is no
        ticket, only a suggestion, and that is exactly when someone is deciding
        whether to take it.
        """
        st = self.dstream
        if st is None:
            return
        with self.lock:
            entry = self.state["indices"].get(name)
            pub = (entry or {}).get("public") or {}
        strike, opt = pub.get("strike"), pub.get("option_type")
        if not strike or not opt:
            # No suggestion any more, so no suggested premium. Keeping the last
            # one left the price of a contract nobody is being shown - after a
            # PE signal went neutral, its put kept feeding the tick endpoint.
            with self.lock:
                self.sug_px.pop(name, None)
            self.sug_tokens.pop(name, None)
            return
        try:
            inst = self._provider_for(name, None).option_instrument(name, strike, opt)
        except Exception:
            inst = None
        if not inst:
            return
        have = self.sug_tokens.get(name)
        # Compared on the full contract name, not strike and side: the expiry
        # is chosen by spread and can change while the strike stays the same.
        if have and have[2] == inst:
            return                            # already streaming this one
        self.sug_tokens[name] = (strike, opt, inst)
        st.subscribe_ticker(inst)

    def _crypto_ticket(self, name):
        """Stream the contract an OPEN ticket is actually tracked on.

        Its strike is frozen at entry and drifts away from whatever is being
        suggested now, so the suggested-strike subscription is not enough - the
        crypto twin of _subscribe_ticket.
        """
        st = self.dstream
        if st is None or not self._ticket_contract_ok(name) or self.opt_tokens.get(name) is not None:
            return
        book = self.tickets.books.get(name)
        trade = book.trade if book else None
        if trade is None or trade["status"] != "OPEN" or not trade.get("use_premium"):
            return
        try:
            inst = self._provider_for(name, None).option_instrument(
                name, trade["strike"], trade["option_type"], trade.get("expiry"))
        except Exception:
            inst = None
        if not inst:
            return
        self.opt_tokens[name] = inst
        self.opt_for[name] = trade.get("trade_id")
        st.subscribe_ticker(inst)

    def _crypto_track(self):
        """Price an open ticket and check its levels, on the tick.

        This was missing entirely. A ticket's live price and its targets were
        only ever touched by the analysis pass, so NOW crawled behind a premium
        arriving several times a second - and, worse, a stop could be blown
        through between passes and stamped with whatever price it had by the
        time anyone looked.
        """
        st = self.dstream
        if st is None:
            return
        for name in self.instruments():
            if config.is_cfd(name):
                # Exness: no contract to stream - the ticket IS the instrument, so its
                # price is the instrument's own, checked on every poll like a premium.
                px = st.index_price(config.crypto_index(name))
                if px is None:
                    continue
                self.tickets.live_price(name, px)
                for ev in self.tickets.tick_price(name, px):
                    ev["at"] = now_ist().strftime("%H:%M:%S")
                    with self.lock:
                        self.events.insert(0, ev)
                        del self.events[30:]
                continue
            self._crypto_ticket(name)
            inst = self.opt_tokens.get(name)
            if not inst:
                continue
            px = st.mark_usd(inst, config.crypto_index(name))
            if px is None:
                continue
            self.tickets.live_price(name, px)
            for ev in self.tickets.tick_price(name, px):
                ev["at"] = now_ist().strftime("%H:%M:%S")
                with self.lock:
                    self.events.insert(0, ev)
                    del self.events[30:]
                if ev.get("kind") == "closed":
                    self.opt_tokens.pop(name, None)

    def _far_quote(self, name, strike, side):
        """The far-expiry contract a ticket on `name` would buy and its live quote (tickets.far_quote, for an index this
        account trades on config.EXPIRY_CHOICES "far"), off the analysis provider - kept FAR_QUOTE_S so a held signal
        does not ask every pass. None when the provider cannot say (not Kite) or has no price."""
        try:
            key = (name, float(strike), side)
        except (TypeError, ValueError):
            return None
        now = time.time()
        hit = self.far_cache.get(key)
        if hit and now - hit[0] < FAR_QUOTE_S:
            return hit[1]
        got = None
        try:
            prov = self._provider_for(name, None)
            if hasattr(prov, "far_contract"):
                got = prov.far_contract(name, strike, side, int(getattr(config, "FAR_EXPIRY_DAYS", 14)))
        except Exception as exc:
            self._note_fault(f"{name} far expiry", f"{type(exc).__name__}: {exc}")
        self.far_cache[key] = (now, got)
        return got

    def _fresh_premium(self, name, rec):
        """The mark of the contract `rec` suggests, off the socket, if it arrived in the last few seconds - else None.

        For a ticket's freeze (tickets.fresh_price). Crypto: its chain price is a REST snapshot up to
        delta_provider.CHAIN_CACHE_S old. Indian: the chain is streamed only for some strikes, so a suggestion that has just
        moved to a new strike can carry a price seconds old (5 Oct 2026: a Nifty ticket froze 115.5 while that minute traded
        120.95-128.9 and the real buy filled 123.5) - the suggested contract's own tick off the Kite socket is used, and the
        ticket waits for it (tickets._price_hold). Compared on the strike AND the side, and read with an age limit, so a
        stalled socket or another contract's price is never used.
        """
        if self.market == "nse_index":
            st, ent = self.streamer, self.sug_tokens.get(name)
            if (st is None or not hasattr(st, "price_age") or not ent
                    or ent[0] != rec.get("suggested_strike") or ent[1] != rec.get("option_type")):
                return None
            age = st.price_age(ent[2])
            if age is None or age > FRESH_MARK_MAX_AGE_S:
                return None
            return st.price(ent[2])
        ds, ent = self.dstream, self.sug_tokens.get(name)
        if ds is None or not ent or ent[0] != rec.get("suggested_strike") or ent[1] != rec.get("option_type"):
            return None
        b = ds.book(ent[2], max_age=FRESH_MARK_MAX_AGE_S)
        return (b or {}).get("mark")

    def _crypto_mark(self, symbol):
        """A contract's live mark off this feed's socket, for the executor."""
        ds = self.dstream
        return ds.mark_usd(symbol) if ds is not None else None

    def _crypto_prices(self):
        """Read the socket's memory into this feed's price maps."""
        st = self.dstream
        if st is None:
            return
        self._crypto_at = time.time()
        self._crypto_track()
        for name in self.instruments():
            try:
                self._subscribe_chain_crypto(name)
            except Exception as exc:
                self._note_fault(f"{name} chain stream", f"{type(exc).__name__}: {exc}")
            px = st.index_price(config.crypto_index(name))
            if px is not None:
                with self.lock:
                    self.spots[name] = float(px)
                self._crypto_seen = time.time()
            self._crypto_suggested(name)
            ent = self.sug_tokens.get(name)
            if ent:
                mk = st.mark_usd(ent[2], config.crypto_index(name))
                if mk is not None:
                    with self.lock:
                        self.sug_px[name] = float(mk)

    def _kite_watchdog(self, st):
        """Rebuild the Zerodha socket if it has gone silent during the session.

        KiteTicker reconnects on its own, but not from everything. This morning
        the Mac half-woke at 09:19 with its network not yet usable, the socket
        failed its opening handshake, and no tick arrived for the next sixteen
        minutes of a trading session while the page looked healthy - the
        analysis kept refreshing every thirty seconds, so the numbers did change,
        just never live. Silence during the session is now treated as a fault.
        """
        if st is None or st is _NO_STREAM:
            return
        now = time.time()
        age = st.age_seconds()
        if age is not None and age < STALL_SECONDS:
            # Healthy again: forget the backoff and any stale complaint.
            self._rebuild_gap = STALL_SECONDS
            if self.stream_error and self.stream_error.startswith("tick socket"):
                self.stream_error = None
            return
        if now - self._stream_born < STALL_SECONDS:
            return                                # still connecting
        keys = self.instruments()
        if not keys or not is_market_open(now_ist(), keys[0]):
            return                                # no ticks expected
        if now - self._last_rebuild < self._rebuild_gap:
            return
        self._last_rebuild = now
        self._rebuild_gap = min(self._rebuild_gap * 2, 300)
        self._rebuild_kite_stream(st)

    def _rebuild_kite_stream(self, old):
        """Swap in a fresh socket carrying every token the old one had.

        Resubscribing from the feed's own token maps rather than re-resolving
        them keeps this to one connection and no instrument-dump downloads.
        """
        # There is no rebuilding out of a reactor that has died or stopped
        # answering - each new socket would be one more that never connects -
        # so say plainly that it takes a restart, once in the log and on the
        # feed, where the page and the operator card can show it.
        problem = kite_reactor_problem()
        if problem:
            msg = f"tick socket silent: {problem} - {KITE_ENGINE_RESTART}"
            if self.stream_error != msg:
                print(f"[stream] {now_ist():%Y-%m-%d %H:%M:%S} {msg}", flush=True)
            self.stream_error = msg
            return
        token = user_kite.token_for(self.email)
        if not token:
            self.stream_error = "tick socket silent and no Zerodha token to rebuild it"
            return
        try:
            new = KiteStreamer(user_kite.api_key_for(self.email), token)
            if not new.start():
                self.stream_error = f"tick socket rebuild failed: {new.last_error}"
                return
        except Exception as exc:
            self.stream_error = f"tick socket rebuild failed: {exc}"
            return
        toks = list(self.tokens.values()) + list(self.eq_tokens.values())
        # The contracts whose order flow the bot reads go back in FULL mode -
        # the tickets', the suggestion's, and the AI desk's own open tickets,
        # which were not carried across at all before, so an AI ticket lost its
        # streamed premium at the first rebuild. The chain's strikes and the
        # futures re-stream themselves when they see a new socket.
        full = (list(self.opt_tokens.values()) + [v[2] for v in self.sug_tokens.values()]
                + list(getattr(getattr(self, "ai", None), "_tok", {}).values()))
        new.subscribe([t for t in toks if t], quote=True)
        new.subscribe([t for t in full if isinstance(t, int)], full=True)
        self.streamer = new
        self._stream_born = time.time()
        self.stream_error = (f"tick socket rebuilt at {now_ist():%H:%M:%S} "
                             "after it went silent")
        # Stop the old one retrying in the background, or Zerodha's limit of
        # three connections per token fills up with zombies. stop() does both
        # the retry and the close, on the reactor thread; reaching into its
        # ticker from here was one more twisted call made off that thread.
        try:
            old.stop()
        except Exception:
            pass
        print(f"[stream] {now_ist():%Y-%m-%d %H:%M:%S} rebuilt the Zerodha tick "
              f"socket for {self.email} ({len(toks)} tokens)", flush=True)

    def _subscribe_indices(self):
        """Resolve the three index tokens and put them on the feed, retrying
        until every one of them is known.

        This used to happen once, inline in _start_stream. Resolving a token
        means downloading Zerodha's entire instrument dump, and on the morning
        that call failed - a timeout, a rate limit, one slow response - the map
        stayed empty for the whole life of the process with nothing anywhere to
        try it again. The failure was silent and its blast radius was most of
        the tool: no streamed spot, no forming candle, and every indicator left
        recomputing on closed fifteen-minute bars. That is the whole of "the
        numbers aren't live", out of one unretried lookup.
        """
        st = self.streamer
        if st is None:
            return
        missing = [n for n in config.instruments_in('nse_index') if not self.tokens.get(n)]
        if not missing:
            return                     # the ordinary case, and it costs nothing
        # The dump is heavy, so a failure waits instead of retrying at tick rate.
        if time.time() - self._idx_tried < 30.0:
            return
        self._idx_tried = time.time()
        token = user_kite.token_for(self.email)
        if not token:
            return
        try:
            provider = KiteDataProvider(user_kite.api_key_for(self.email), token)
        except Exception:
            return
        toks = []
        for name in missing:
            try:
                t = provider.index_token(name)
            except Exception:
                t = None
            if t:
                with self.lock:
                    self.tokens[name] = t
                toks.append(t)
        if toks:
            try:
                st.subscribe(toks, quote=True)
            except Exception:
                pass

    def _subscribe_chain(self, name):
        """Put the option chain's strikes around the money on the live feed.

        The chain is a snapshot taken with each analysis pass - about every
        forty seconds - so its prices stood still between passes while the
        index moved under them. Its contracts are ordinary instruments on the
        same socket: streamed in FULL mode, the one carrying open interest and
        the order book, they move tick by tick like the index does.

        Tokens come from one pass over the instrument list per expiry. The
        window follows the money as spot drifts; a strike that falls out of it
        keeps streaming, a few tokens against Zerodha's 3,000 a socket. A new
        socket - a rebuild or a restart of the stream - is subscribed afresh.
        """
        st = self.streamer
        if st is None or st is _NO_STREAM:
            return
        if config.market_for(name)["market_provider"] != "kite":
            return
        with self.lock:
            chain = self.base_oi.get(name)
        if not chain or not chain.get("strikes") or not chain.get("expiry"):
            return
        expiry = str(chain["expiry"])
        have = self.chain_toks.get(name)
        if not have or have.get("expiry") != expiry:
            tried = self._chain_tried.get(name)
            if tried and tried[0] == expiry and time.time() - tried[1] < 60.0:
                return                  # this expiry's lookup failed a moment ago
            self._chain_tried[name] = (expiry, time.time())
            token = user_kite.token_for(self.email)
            if not token:
                return
            try:
                mp = KiteDataProvider(user_kite.api_key_for(self.email), token).chain_tokens(name, expiry)
            except Exception:
                mp = {}
            if not mp:
                return
            self._chain_tried.pop(name, None)   # the wait is for failures only
            have = {"expiry": expiry, "map": mp, "streamed": set(), "on": st}
            self.chain_toks[name] = have
        if have.get("on") is not st:
            have["streamed"], have["on"] = set(), st
        spot = chain.get("spot")
        if spot is None:
            return
        strikes = sorted(float(x["strike"]) for x in chain["strikes"])
        step = (config.INSTRUMENTS.get(name) or {}).get("strike_step") or 50
        atm = min(strikes, key=lambda k: abs(k - spot))
        want = [have["map"].get((k, kind)) for k in strikes
                if abs(k - atm) <= CHAIN_STREAM_SPAN * step for kind in ("CE", "PE")]
        fresh = [t for t in want if t and t not in have["streamed"]]
        if not fresh:
            return
        try:
            st.subscribe(fresh, full=True)
        except Exception:
            return
        have["streamed"].update(fresh)

    def _cpr(self, name, df, spot):
        """The Central Pivot Range for this Indian index (cpr.levels, from its own 15-minute candles), and where the price
        is against it - display only (the user, 21 Oct 2026: "show it and give simple explanation"). In the session it is
        today's, built from the last finished session; after 15:30 (and on a closed day) the next session's. "for":
        "today" or "next". None for a market that never closes."""
        try:
            if config.is_cfd(name) or config.market_for(name).get("always_open"):
                return None
            from main import is_nse_holiday
            now = now_ist()
            today = now.date()
            trading = now.weekday() < 5 and not is_nse_holiday(today)
            after = (now.hour, now.minute) >= (15, 30)
            key = (today, after)
            hit = self._cpr_cache.get(name)
            if not hit or hit[0] != key:
                sess = cpr.sessions_from(df, before=None if (after or not trading) else today)
                self._cpr_cache[name] = (key, cpr.levels(sess))
            lv = self._cpr_cache[name][1]
            if not lv:
                return None
            out = dict(lv)
            out["where"] = "above" if spot > lv["tc"] else "below" if spot < lv["bc"] else "inside"
            out["for"] = "today" if trading and not after and lv["session"] != str(today) else "next"
            return out
        except Exception:
            return None

    def _sellers(self, name, chain, spot):
        """The chain's heaviest call strike above and put strike below, and how they changed over ~15 minutes
        (_sellers_ahead). Samples the chain's OI once a minute and keeps about 20 minutes of it."""
        try:
            strikes = (chain or {}).get("strikes") if isinstance(chain, dict) else None
            if not strikes:
                return None
            now = time.time()
            hist = self.oi_hist.setdefault(name, [])
            if not hist or now - hist[-1][0] >= 60:
                # the premiums too, for who is moving (_buildup)
                hist.append((now, {float(s["strike"]): (s.get("call_oi"), s.get("put_oi"), s.get("call_ltp"), s.get("put_ltp"))
                                   for s in strikes}))
                while hist and now - hist[0][0] > SELLERS_LOOKBACK_S + 300:
                    hist.pop(0)
            # the sample nearest to SELLERS_LOOKBACK_S ago - or the oldest there is, said as its own age
            past = min(hist, key=lambda h: abs((now - h[0]) - SELLERS_LOOKBACK_S)) if len(hist) > 1 else None
            age = (now - past[0]) if past else None
            return _sellers_ahead(chain, spot, past[1] if past and age >= 60 else None,
                                  age if past and age >= 60 else None)
        except Exception:
            return None

    def _who(self, name, chain, spot):
        """Who is moving at the strikes near the price over ~15 minutes (_buildup), from the samples _sellers keeps."""
        try:
            hist = self.oi_hist.get(name) or []
            if len(hist) < 2:
                return None
            now = time.time()
            past = min(hist, key=lambda h: abs((now - h[0]) - SELLERS_LOOKBACK_S))
            age = now - past[0]
            return _buildup(chain, spot, past[1], age) if age >= 60 else None
        except Exception:
            return None

    def chain_live(self, name):
        """{(strike, "CE"/"PE"): {ltp, oi, bid, ask, at}} for the chain's streamed
        strikes that have a recent tick. Empty outside the session: after the
        bell a socket keeps sending packets whose prices no longer move, and a
        chain marked live over them would say something untrue."""
        if self.streamer is _NO_STREAM:
            return self._chain_live_crypto(name)
        st = self.streamer
        have = self.chain_toks.get(name)
        if (st is None or st is _NO_STREAM or not have or have.get("on") is not st
                or not hasattr(st, "book")):
            return {}
        if not is_market_open(now_ist(), name):
            return {}
        out = {}
        for key, tok in list(have["map"].items()):
            if tok in have["streamed"]:
                b = st.book(tok, max_age=CHAIN_TICK_MAX_AGE)
                if b:
                    out[key] = b
        return out

    def contract_quote(self, name, strike, side, expiry=None):
        """The live quote of ONE contract off this feed's own socket -
        {ltp, bid, ask, oi, at, source} - or None when it is not being streamed.

        For the strike chart's per-second updates, and for the bot's option-chart
        lookup. The chain's window around the money streams already, and an
        open ticket's own contract streams even after it has left that window;
        anything else is not on a socket and is not guessed at. Nothing is
        subscribed here."""
        kind = "CE" if str(side).upper().startswith("C") else "PE"
        want = (str(expiry or "")[:10]) or None
        try:
            k = float(strike)
        except (TypeError, ValueError):
            return None
        have = self.chain_toks.get(name)
        if have and (want is None or str(have.get("expiry"))[:10] == want):
            b = self.chain_live(name).get((k, kind))
            if b and b.get("ltp") is not None:
                return {"ltp": b["ltp"], "bid": b.get("bid"), "ask": b.get("ask"), "oi": b.get("oi"),
                        "at": b.get("at"), "source": "chain"}
        try:
            book = self.tickets.books.get(name)
            t = book.trade if book else None
            tok = self.opt_tokens.get(name)
            if (t and t.get("status") == "OPEN" and tok is not None and float(t.get("strike")) == k
                    and (t.get("option_type") or "").upper() == kind
                    and (want is None or str(t.get("expiry") or "")[:10] == want)):
                st = self.streamer
                if st is _NO_STREAM:
                    ds = self.dstream
                    b = ds.book(tok, max_age=CHAIN_TICK_MAX_AGE) if ds is not None else None
                    px = ds.mark_usd(tok, config.crypto_index(name)) if ds is not None else None
                    if b and px is not None:
                        coin = bool(getattr(ds, "QUOTES_IN_COIN", True))
                        return {"ltp": px, "bid": None if coin else b.get("bid"), "ask": None if coin else b.get("ask"),
                                "oi": b.get("oi"), "at": b.get("at"), "source": "ticket"}
                elif st is not None and hasattr(st, "book"):
                    b = st.book(tok, max_age=CHAIN_TICK_MAX_AGE)
                    if b and b.get("ltp") is not None:
                        return {"ltp": b["ltp"], "bid": b.get("bid"), "ask": b.get("ask"), "oi": b.get("oi"),
                                "at": b.get("at"), "source": "ticket"}
        except (TypeError, ValueError, AttributeError):
            return None
        return None

    def _chain_live_crypto(self, name):
        """The same, off the Deribit socket. Deribit quotes an option in the
        COIN, so every price is multiplied by the index to reach dollars - the
        chain itself is in dollars, and mixing the two would read as a crash."""
        ds, have = self.dstream, self.chain_toks.get(name)
        if ds is None or not have or have.get("on") is not ds:
            return {}
        spot = ds.index_price(config.crypto_index(name))
        if not spot:
            return {}
        # Deribit quotes in the coin and is converted at the index; Delta
        # quotes in dollars already and is not.
        coin = bool(getattr(ds, "QUOTES_IN_COIN", True))
        out = {}
        for key, inst in list(have["map"].items()):
            b = ds.book(inst, max_age=CHAIN_TICK_MAX_AGE)
            if not b:
                continue
            def usd(v):
                return None if v in (None, 0) else round(v * spot if coin else v, 2)
            ltp = (b.get("last") or b.get("mark")) if coin else b.get("mark")
            out[key] = {"ltp": usd(ltp), "bid": usd(b.get("bid")),
                        "ask": usd(b.get("ask")), "oi": b.get("oi"), "at": b["at"]}
        return out

    def _subscribe_chain_crypto(self, name):
        """Stream the strikes around the money, so the option chain moves with
        the coin instead of stepping once every REST pass."""
        ds = self.dstream
        if ds is None:
            return
        with self.lock:
            oi = self.base_oi.get(name)
        strikes = (oi or {}).get("strikes") or []
        expiry = str((oi or {}).get("expiry") or "")
        spot = self.spots.get(name) or (oi or {}).get("spot")
        if not strikes or not expiry or not spot:
            return
        have = self.chain_toks.get(name)
        if have and have.get("expiry") == expiry and have.get("on") is ds and have.get("atm") == round(spot / 500):
            return                      # same expiry, same neighbourhood: already streaming
        ks = sorted(s["strike"] for s in strikes)
        atm = min(range(len(ks)), key=lambda i: abs(ks[i] - spot))
        want = ks[max(0, atm - CHAIN_STREAM_SPAN):atm + CHAIN_STREAM_SPAN + 1]
        try:
            provider = self._provider_for(name, None)
        except Exception:
            return
        mapping = {}
        for k in want:
            for kind in ("CE", "PE"):
                try:
                    inst = provider.option_instrument(name, k, kind, expiry)
                except Exception:
                    inst = None
                if inst:
                    mapping[(float(k), kind)] = inst
        if not mapping:
            return
        try:
            ds.subscribe_tickers(list(mapping.values()))     # one frame for the whole window
        except Exception:
            return
        self.chain_toks[name] = {"expiry": expiry, "map": mapping, "streamed": set(mapping.values()),
                                 "on": ds, "atm": round(spot / 500)}

    def _subscribe_ticket(self, name):
        """Add an open ticket's own contract to the feed.

        The index token is not enough: a ticket is tracked on the premium of
        one specific strike, and that contract has its own price, which is the
        one the P&L is actually made of.
        """
        if (self.streamer is None or not self._ticket_contract_ok(name)
                or self.opt_tokens.get(name) is not None):
            return
        book = self.tickets.books.get(name)
        trade = book.trade if book else None
        if trade is None or trade["status"] != "OPEN" or not trade.get("use_premium"):
            return
        token = user_kite.token_for(self.email)
        if not token:
            return
        try:
            provider = KiteDataProvider(user_kite.api_key_for(self.email), token)
            # the ticket's OWN expiry - a far-expiry ticket (config.EXPIRY_CHOICES) is not the nearest contract
            tok = provider.option_token(trade["index"], trade["strike"],
                                        trade["option_type"], trade.get("expiry"))
        except Exception:
            tok = None
        if not tok:
            return
        self.opt_tokens[name] = tok
        self.opt_for[name] = trade.get("trade_id")
        try:
            self.streamer.subscribe([tok], full=True)     # with its order flow, for the bot
        except Exception:
            pass

    def _subscribe_suggested(self, name):
        """Stream the premium of the strike currently being SUGGESTED.

        An open ticket has its contract subscribed already, but most of the
        day there is no ticket — only a suggestion — and that is exactly when
        someone is deciding whether to take it. Leaving its premium to the
        thirty-second analysis meant the one number a buyer actually pays sat
        still while everything around it moved.

        The suggestion changes as spot drifts across strikes, so this
        re-resolves when it does and keeps the handful of tokens it has seen.
        """
        if self.streamer is None:
            return
        with self.lock:
            entry = self.state["indices"].get(name)
            pub = (entry or {}).get("public") or {}
        strike, opt = pub.get("strike"), pub.get("option_type")
        if not strike or not opt:
            # No suggestion any more, so no suggested premium. Keeping the last
            # one left the price of a contract nobody is being shown - after a
            # PE signal went neutral, its put kept feeding the tick endpoint.
            with self.lock:
                self.sug_px.pop(name, None)
            self.sug_tokens.pop(name, None)
            return
        have = self.sug_tokens.get(name)
        if have and have[0] == strike and have[1] == opt:
            return                     # already streaming this one
        token = user_kite.token_for(self.email)
        if not token:
            return
        try:
            provider = KiteDataProvider(user_kite.api_key_for(self.email), token)
            tok = provider.option_token(name, strike, opt)
        except Exception:
            tok = None
        if not tok:
            return
        self.sug_tokens[name] = (strike, opt, tok)
        try:
            # FULL, not QUOTE: the bot reads this contract's own order flow -
            # its VWAP, buy and sell quantity and five-level book.
            self.streamer.subscribe([tok], full=True)
        except Exception:
            pass

    # ------------------------------------------------- futures and order flow
    def _flow_provider(self):
        token = user_kite.token_for(self.email)
        return KiteDataProvider(user_kite.api_key_for(self.email), token) if token else None

    def _flow_tick(self, st):
        """Find and stream the futures kite_flow reads, and sample them. Cheap:
        the lookup runs once a day on a thread of its own."""
        if self.flow is None or st is None or st is _NO_STREAM or not hasattr(st, "book"):
            return
        self.flow.ensure(st)
        self.flow.sample(st, market_open=lambda: is_market_open(now_ist(), self._ref()))

    def _signal_checks(self, name, rec):
        """The checklist beside the rule signal (signal_checks.py), from what the
        feed already holds. Never raises and never changes the reading's action:
        a failure here is a missing checklist, nothing else."""
        try:
            if (rec or {}).get("option_type") not in ("CE", "PE") \
                    and str((rec or {}).get("raw_bias") or "").upper() not in ("BULLISH", "BEARISH"):
                return None
            g = None
            try:
                import gann
                g = gann.report(name, rec.get("spot"), rec.get("candles"))
            except Exception:
                g = None
            flow = (self.flow_readings() or {}).get(name)
            return signal_checks.evaluate(rec, g, flow, self.market, name, fii_dii=self._fii_dii(),
                                          daily_trend=self._daily_trend(name))
        except Exception as exc:
            self._note_fault(f"{name} signal checks", f"{type(exc).__name__}: {exc}")
            return None

    def _trend_rider(self, name, rec):
        """An Indian index set to the Trend Rider (TicketBook.system_for, config.SYSTEM_DEFAULTS): its reading on the
        last CLOSED 15-minute candle replaces the engine's call (trend_rider.py). Never raises - a failure is a reading
        that waits, with the reason."""
        if rec is None or self.market != "nse_index":
            return rec
        system = self.tickets.system_for(name)
        if system not in ("trend_rider", "tv_rating", "camarilla"):
            return rec
        # The TradingView rating (tv_rating.py) enters its own way and leaves the Trend Rider's way; its 200-candle
        # averages read the deeper chart window (self.hist) behind the signal's candles when the feed holds it. The
        # Camarilla breakout (camarilla.py, Sensex) has its own entry and a plain exit - one stop, one target.
        import camarilla
        import trend_rider
        import tv_rating
        mod, label = ((tv_rating, "TradingView rating") if system == "tv_rating" else
                      (camarilla, "Camarilla breakout") if system == "camarilla" else (trend_rider, "Trend Rider"))
        try:
            ev = (tv_rating.evaluate(name, rec.get("candles"), history=self.hist.get(name)) if mod is tv_rating
                  else mod.evaluate(name, rec.get("candles")))
        except Exception as exc:
            ev = {"ready": False, "why": f"no reading: {type(exc).__name__}: {str(exc)[:160]}"}
            print(f"feeds: {name} {label} - {ev['why']}", file=sys.stderr, flush=True)
        try:
            return mod.apply(rec, ev, name, avoid_strikes=self._avoid_strikes(name))
        except Exception as exc:
            print(f"feeds: {name} {label} apply - {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            rec.update(bias="NEUTRAL", option_type=None, index_stop_loss=None, index_targets=[None, None, None],
                       premium_targets=[None, None, None], premium_stop_loss=None, target_basis="rule",
                       action=f"NO TRADE - WAIT ({label}: {type(exc).__name__})")
            rec["rule"] = {"label": label, "system": system, "ready": False, "side": 0,
                           "why": f"{type(exc).__name__}: {exc}", "votes": [], "filters": []}
            return rec

    def _cfd_rule(self, name, rec):
        """An Exness instrument with an entry rule (config.CFD_RULES): its reading on the last CLOSED
        15-minute candle replaces the engine's call (cfd_rules.py). Never raises - a failure is a
        reading that waits, with the reason."""
        # the rule THIS account trades the instrument on (its Dashboard System choice - config.CRYPTO_SYSTEMS, 14 Oct
        # 2026); none - the engine's own votes - leaves the reading as it is
        plan = self.tickets.cfd_plan(name) if getattr(self, "tickets", None) is not None else config.cfd_rule(name)
        if rec is None or not plan:
            return rec
        import cfd_rules
        try:
            df = self._provider_for(name, None).get_ohlc(name, "15m", lookback_days=cfd_rules.HISTORY_DAYS)
            ev = cfd_rules.evaluate(name, df, plan=plan)
        except Exception as exc:
            # The message itself, not only its type ("RuntimeError" told nobody anything - 4 Oct 2026); the token is
            # never in these messages (exness_provider builds them without it).
            ev = {"ready": False, "why": f"no candles for the rule: {type(exc).__name__}: {str(exc)[:160]}"}
            print(f"feeds: {name} rule - {ev['why']}", file=sys.stderr, flush=True)
        return cfd_rules.apply(rec, ev, name, plan=plan)

    def _cfd_stamp(self, name, rec):
        """On a CFD (Exness), stamp the reading with the live spread - the cost a ticket
        freezes at entry - and how long since the instrument last really ticked
        (tickets._closed_hold: no new ticket on a closed market's last price)."""
        if rec is None or not config.is_cfd(name):
            return rec
        ds, sym = self.dstream, config.crypto_index(name)
        q = ds.quote(sym) if ds is not None and hasattr(ds, "quote") else None
        rec["cfd_spread"] = (q or {}).get("spread")
        # Exness's own two prices - what its terminal shows (its chart draws the Sell / bid side);
        # every level here is worked on the middle of them.
        rec["cfd_bid"], rec["cfd_ask"] = (q or {}).get("bid"), (q or {}).get("ask")
        rec["quote_age_s"] = ds.price_age(sym) if ds is not None and hasattr(ds, "price_age") else None
        return rec

    def _avoid_strikes(self, name):
        """{(strike, "CE"/"PE")} already traded today on this instrument, by the
        rule tickets or by the AI desk - what the next reading must not name
        again (signal_engine._next_free_strike). Read off each book's own log,
        so it survives a restart. Never raises: a failure here is a reading that
        may name the same strike, which the ticket engine's own guard still stops.
        Empty on a CFD (Exness), which has no strikes to avoid."""
        if config.is_cfd(name):
            return set()
        out = set()
        try:
            books = [self.tickets, getattr(getattr(self, "ai", None), "book", None)]
            for book in books:
                if book is not None:
                    out |= {(k, t) for i, k, t in book.contracts_today() if i == name}
        except Exception as exc:
            self._note_fault(f"{name} strikes traded today", f"{type(exc).__name__}: {exc}")
        return out

    def _daily_trend(self, name):
        """Price vs its own N-day daily moving average (signal_engine.
        compute_daily_trend), for the checklist. self.ohlc() caches daily
        candles for ten minutes, so this is cheap to call on every pass."""
        try:
            return signal_engine.compute_daily_trend(self.ohlc(name, interval="1d"))
        except Exception as exc:
            self._note_fault(f"{name} daily trend", f"{type(exc).__name__}: {exc}")
            return None

    def taker_flow(self, name):
        """One crypto instrument's taker flow (taker_flow.py), or None: not an
        instrument that reads it, no socket yet, or no print has arrived."""
        meta = config.INSTRUMENTS.get(name) or {}
        st = self.dstream
        if not meta.get("taker_flow") or st is None or not hasattr(st, "tape_for"):
            return None
        cache = self.__dict__.setdefault("_taker_flow_cache", {})
        hit = cache.get(name)
        now = time.time()
        if hit is not None and now - hit[0] < TAKER_FLOW_CACHE_S:
            return copy.deepcopy(hit[1])         # a copy: what a caller does to its reading must not reach the next caller
        try:
            r = taker_flow.reading(st.tape_for(meta.get("delta_perpetual")), unit=meta.get("delta_asset") or "BTC",
                                   unit_per_contract=float(meta.get("flow_unit_per_contract") or 0.001),
                                   symbol=meta.get("delta_perpetual") or "")
            if r is not None:                 # "no print yet" is cheap to ask again, and must show up the moment one arrives
                cache[name] = (now, copy.deepcopy(r))
            return r
        except Exception as exc:
            self._note_fault(f"{name} taker flow", f"{type(exc).__name__}: {exc}")
            return None

    def flow_readings(self):
        """Per Indian index, for the bot: the index future's open interest,
        build-up, basis and order flow, the heavyweights' build-up, and the
        order flow of the suggested contract and the open ticket's contract.
        On the crypto market: each instrument's taker flow."""
        if self.market != "nse_index":
            return {n: r for n in self.instruments() for r in [self.taker_flow(n)] if r}
        st = self.streamer
        if st is None or st is _NO_STREAM or not hasattr(st, "book"):
            return {}
        out = {}
        for name in self.instruments():
            try:
                r = dict((self.flow.reading(name, st, self.spots.get(name)) if self.flow else None) or {})
                sug = self.sug_tokens.get(name)
                if sug:
                    f = kite_flow.order_flow(st.book(sug[2], max_age=kite_flow.MAX_AGE_S))
                    if f:
                        r["suggested_contract"] = {"contract": f"{sug[0]} {sug[1]}", **f}
                tok = self.opt_tokens.get(name)
                if tok:
                    f = kite_flow.order_flow(st.book(tok, max_age=kite_flow.MAX_AGE_S))
                    if f:
                        r["open_ticket_contract"] = f
            except Exception as exc:
                self._note_fault(f"{name} flow", f"{type(exc).__name__}: {exc}")
                continue
            if r:
                out[name] = r
        return out

    # ------------------------------------------------- the live recompute
    def _df_with_live_bar(self, name):
        """The completed REST candles with the in-progress one, assembled from
        the tick stream, appended on the end.

        This is what makes the indicators live. Without it EMA, MACD, RSI, ADX
        and VWAP can only move when a whole fifteen-minute candle closes and
        gets fetched — which is exactly why the website's gauges sat still
        while the desktop's moved.
        """
        with self.lock:
            df = self.base_df.get(name)
        if df is None or df.empty:
            return None
        st = self.streamer
        if st is _NO_STREAM:
            # Same idea, different venue. Without this the crypto indicators
            # only moved when the candles were refetched, which on a market
            # that never closes is the one place you would notice.
            ds = self.dstream
            bar = ds.forming_bar(config.crypto_index(name)) if ds else None
            if not bar:
                return df
        else:
            tok = self.tokens.get(name)
            if st is None or not tok:
                return df
            bar = st.forming_bar(tok)
            if not bar:
                return df
        try:
            ts = pd.Timestamp(bar["start"], unit="s", tz="UTC").tz_convert(
                df.index.tz or "Asia/Kolkata")
            # REST usually hands back the current, incomplete candle too — drop
            # it so the streamed one replaces it rather than duplicating it.
            if len(df) and df.index[-1] >= ts:
                df = df.iloc[:-1]
            if df.empty:
                return None
            # Indices carry no real volume, and VWAP treats 0 as "unknown" and
            # forward-fills. Carrying the previous bar's figure keeps the
            # forming bar behaving like every other one rather than punching a
            # hole in it. An estimate, and it only affects VWAP.
            vol = float(df["Volume"].iloc[-1]) if "Volume" in df.columns else 0.0
            row = pd.DataFrame(
                {"Open": [bar["o"]], "High": [bar["h"]], "Low": [bar["l"]],
                 "Close": [bar["c"]], "Volume": [vol]}, index=[ts])
            return pd.concat([df, row])
        except Exception:
            return df

    def _live_analysis(self):
        """Recompute every index on its live candle, about once a second.

        The option chain is NOT re-fetched — it comes over REST and cannot
        change faster than the poll that gets it. What is recomputed is
        everything derived from price, which is the part that moves.
        """
        for name in self.instruments():
            df = self._df_with_live_bar(name)
            if df is None or len(df) < 60:
                if self.base_df.get(name) is not None:
                    self._note_fault(name, f"only {0 if df is None else len(df)} candles "
                                           "for the live recompute")
                continue
            # The chain with its open interest as of this second, so the PCR
            # vote moves with the market rather than with the REST pass.
            oi = self.live_chain(name)
            if not isinstance(oi, dict) or "available" not in oi:
                oi = signal_engine.compute_option_chain_signal(None)
            try:
                tech, trend = _shared_analysis(name, df, owner=id(self))
                spot = float(df["Close"].iloc[-1])
                step = config.INSTRUMENTS[name]["strike_step"]
                try:
                    # ADX is already in tech — passing it stops reachability
                    # recomputing it once per index per second.
                    reach = signal_engine.compute_reachability(
                        spot, oi, df, now_ist(), adx=tech.get("adx"),
                        index_key=name)
                except Exception:
                    reach = None
                rec = signal_engine.build_recommendation(name, tech, oi, step,
                                                          reach=reach,
                                                          avoid_strikes=self._avoid_strikes(name))
                rec["sellers"] = self._sellers(name, oi, spot)
                rec["buildup"] = self._who(name, oi, spot)
                rec["cpr"] = self._cpr(name, df, spot)
                rec["trend"] = trend
                rec["candles"] = df
                rec["opening_range"] = signal_engine.opening_range(df)
            except Exception as exc:
                self._note_fault(name, f"{type(exc).__name__}: {exc}")
                continue

            rec["checks"] = self._signal_checks(name, rec)
            self._cfd_stamp(name, rec)
            self._cfd_rule(name, rec)
            self._trend_rider(name, rec)
            try:
                evs = self.tickets.update(name, rec)
            except Exception as exc:
                self._note_fault(f"{name} tickets", f"{type(exc).__name__}: {exc}")
                evs = []
            # The day's first big candle (big_candle.py; the user, 26 Oct 2026: "add the big candle in our rules with
            # live orders"): one of this book's own tickets, on an index switched on for it, only when it holds nothing.
            if self.market == "nse_index" and self.tickets.big_candle_for(name) == "on":
                try:
                    import big_candle
                    bev = big_candle.evaluate(name, rec.get("candles"), now=now_ist())
                    self.bc_readings[name] = {"ready": bool(bev.get("ready")), "side": bev.get("side", 0),
                                              "why": bev.get("why"), "first": (bev.get("values") or {}).get("first")}
                    evs = list(evs) + self.tickets.consider_big_candle(
                        name, big_candle.apply(rec, bev, name, avoid_strikes=self._avoid_strikes(name)))
                except Exception as exc:
                    self._note_fault(f"{name} big candle", f"{type(exc).__name__}: {exc}")
            if self.ai is not None:
                try:
                    self.ai.track(name, rec)
                except Exception as exc:
                    self._note_fault(f"{name} ai tickets", f"{type(exc).__name__}: {exc}")
            # The Nifty ORB on paper (orb_paper.py): its own book, a copy of the reading - never this book's slot.
            if self.orb is not None:
                try:
                    self.orb.step(name, rec)
                except Exception as exc:
                    self._note_fault(f"{name} orb paper", f"{type(exc).__name__}: {exc}")
            with self.lock:
                entry = self.state["indices"].get(name)
                if entry is None:
                    continue
                entry["rec"] = rec
                entry["public"] = _public(rec, name)
                entry["why"] = explain.explain(rec)
                entry["at"] = now_ist().strftime("%H:%M:%S")
                entry["seq"] = entry.get("seq", 0) + 1
                self.live_at = time.time()
                self.live_errors.pop(name, None)
                for ev in evs:
                    ev["at"] = entry["at"]
                    self.events.insert(0, ev)
                del self.events[30:]
        self._bot_watch()

    def _ai_prices(self):
        """The AI desk's open paper tickets, priced on the tick like any other - and the ORB's paper ticket."""
        if self.ai is not None:
            try:
                self.ai.price_tick()
            except Exception as exc:
                self._note_fault("ai prices", f"{type(exc).__name__}: {exc}")
        if getattr(self, "orb", None) is not None:
            try:
                self.orb.price_tick()
            except Exception as exc:
                self._note_fault("orb prices", f"{type(exc).__name__}: {exc}")

    def _bot_watch(self):
        """Check open tickets for the events the Market Bot reports on, and
        start writing an update when one is due. Free unless one is due."""
        w = self.watch
        if w is None or not w.on:
            return
        try:
            import market_bot
            now = time.time()
            gate = config.strictness().get("adx")
            open_ids = set()
            for name in self.instruments():
                with self.tickets.lock:
                    book = self.tickets.books.get(name)
                    trade = book.trade if book else None
                    if trade is None or trade["status"] != "OPEN":
                        continue
                    tid = trade.get("trade_id")
                    pub = self.tickets.public(name).get("ticket")
                with self.lock:
                    idx = (self.state["indices"].get(name) or {}).get("public")
                open_ids.add(tid)
                w.observe(name, tid, pub, idx, gate, now)
            w.forget_except(open_ids)
            if not w.has_pending() or not market_bot.key_present():
                return
            due = w.take_due(now)
            if due:
                threading.Thread(target=self._bot_write, args=(due,), daemon=True,
                                 name=f"botwatch:{self.key}").start()
        except Exception as exc:
            self._note_fault("bot watch", f"{type(exc).__name__}: {exc}")

    def _bot_write(self, due):
        import market_bot
        try:
            ctx = market_bot.build_context(self.snapshot(), self.market, due["index"],
                                           user=self.email)
            text, _meta = market_bot.auto_update(due["index"], ctx, due["watch"])
            self.watch.finish(due, text=text)
        except market_bot.BotError as exc:
            self.watch.finish(due, error=str(exc))
        except Exception as exc:
            self.watch.finish(due, error=f"Unexpected error: {type(exc).__name__}")

    def forming(self):
        """The in-progress candle per index, so the chart's last bar can move
        instead of waiting for the next fetch."""
        st = self.streamer
        if st is _NO_STREAM:
            ds = self.dstream
            if ds is None:
                return {}
            out = {}
            for name in self.instruments():
                bar = ds.forming_bar(config.crypto_index(name))
                if bar:
                    out[name] = {"t": int(bar["start"]), "o": bar["o"],
                                 "h": bar["h"], "l": bar["l"], "c": bar["c"]}
            return out
        if st is None:
            return {}
        out = {}
        for name, tok in list(self.tokens.items()):
            bar = st.forming_bar(tok)
            if bar:
                out[name] = {"t": int(bar["start"]), "o": bar["o"], "h": bar["h"],
                             "l": bar["l"], "c": bar["c"]}
        return out

    def _subscribe_constituents(self):
        """Stream every index constituent, for the heat map.

        Fifty-seven symbols across the three indices, subscribed in QUOTE mode
        so each tick carries the day's percentage change directly rather than
        making us remember yesterday's close for all of them.

        Tried once. If the instrument dump fails there is no point retrying it
        every second — the map goes without, and everything else is unaffected.
        """
        if self._eq_tried or self.streamer is None:
            return
        self._eq_tried = True
        symbols = sorted({row[0] for rows in market_map.CONSTITUENTS.values()
                          for row in rows})
        token = user_kite.token_for(self.email)
        if not token:
            self._eq_tried = False        # no token yet; worth trying again
            return
        try:
            provider = KiteDataProvider(user_kite.api_key_for(self.email), token)
            found = provider.equity_tokens(symbols)
        except Exception:
            return
        if not found:
            return
        self.eq_tokens = found
        try:
            self.streamer.subscribe(list(found.values()), quote=True)
        except Exception:
            pass

    def heat_map(self, name, width=900, height=460):
        """The treemap for one index, laid out at the size the browser asked
        for.

        The layout is computed here rather than in the page because squarify()
        already exists and is tested — porting it to JavaScript would mean two
        implementations of the same arithmetic, and the one in the browser
        would be the untested one.
        """
        rows = market_map.rows_for(name, self.eq_tokens, self.streamer)
        rows = [r for r in rows if (r.get("weight") or 0) > 0]
        if not rows:
            return {"tiles": [], "breadth": None, "ready": bool(self.eq_tokens)}
        # Biggest first, which is what makes a squarified treemap readable.
        rows.sort(key=lambda r: -r["weight"])
        rects = market_map.squarify([r["weight"] for r in rows],
                                    0, 0, float(width), float(height))
        tiles = []
        for r, rect in zip(rows, rects):
            x, y, w, h = rect
            tiles.append({"sym": r["sym"], "sector": r["sector"],
                          "weight": r["weight"], "pct": r["pct"],
                          "x": round(x, 1), "y": round(y, 1),
                          "w": round(w, 1), "h": round(h, 1)})
        known = [r for r in rows if r.get("pct") is not None]
        breadth = None
        if known:
            wsum = sum(r["weight"] for r in known) or 1
            breadth = {
                "up": sum(1 for r in known if r["pct"] > 0),
                "down": sum(1 for r in known if r["pct"] < 0),
                "flat": sum(1 for r in known if r["pct"] == 0),
                "known": len(known), "total": len(rows),
                "weighted": round(sum(r["pct"] * r["weight"]
                                      for r in known) / wsum, 2),
            }
        return {"tiles": tiles, "breadth": breadth,
                "ready": bool(self.eq_tokens)}

    def _tick_loop(self):
        """Read the socket's memory a few times a second and act on it.

        No network happens here — the kiteconnect library fills a dict on its
        own background thread and this only reads it, which is why it can run
        at this rate without costing anything.
        """
        # Runs until the feed is actually shut down (stop_stream sets streamer
        # to None), NOT merely until it looks idle. It used to exit on _idle(),
        # and when the Mac slept and woke the clock jumped past the idle limit
        # for a moment: this loop quit, the main loop carried on once the
        # supervisor touched it again, and nothing restarted this one. On
        # 11 Sep the BTC price then sat frozen for over an hour while charts
        # and signals kept updating from the slower analysis pass.
        while not _stopping.is_set():
            st = self.streamer
            if st is None:
                return
            if st is _NO_STREAM:
                # No push socket for this venue, so the price is polled. Deribit
                # publishes an index over REST and answers in tens of
                # milliseconds; once a second is smooth enough to watch and
                # gentle enough not to get rate-limited, which four times a
                # second would not be.
                try:
                    # Reading the socket's dict is a memory read, so this runs
                    # at the loop rate rather than on a timer of its own.
                    self._crypto_prices()
                    self._ai_prices()
                    if time.time() - self._last_live > 1.0:
                        self._last_live = time.time()
                        self._live_analysis()
                except Exception as exc:
                    self._note_fault("tick loop", f"{type(exc).__name__}: {exc}")
                time.sleep(0.25)
                continue
            try:
                self._kite_watchdog(st)
                st = self.streamer
                self._subscribe_indices()
                self._subscribe_constituents()
                self._flow_tick(st)
                for name, tok in list(self.tokens.items()):
                    px = st.price(tok)
                    if px is not None:
                        with self.lock:
                            self.spots[name] = px
                for name in list(self.instruments()):
                    self._subscribe_suggested(name)
                    sug = self.sug_tokens.get(name)
                    if sug:
                        px = st.price(sug[2])
                        if px is not None:
                            with self.lock:
                                self.sug_px[name] = px
                    self._subscribe_ticket(name)
                    self._subscribe_chain(name)
                    tok = self.opt_tokens.get(name)
                    if not tok:
                        continue
                    px = st.price(tok)
                    if px is None:
                        continue
                    self.tickets.live_price(name, px)
                    # Targets are checked on the tick, so one reached at
                    # 11:44:09 is stamped 11:44:09 rather than at the next
                    # poll with whatever price it had by then.
                    for ev in self.tickets.tick_price(name, px):
                        ev["at"] = now_ist().strftime("%H:%M:%S")
                        with self.lock:
                            self.events.insert(0, ev)
                            del self.events[30:]
                        if ev.get("kind") == "closed":
                            self.opt_tokens.pop(name, None)
                self._ai_prices()
                # Everything derived from price, recomputed on the forming
                # candle — the same thing the desktop does every second, and
                # the reason its gauges move and the website's did not.
                if time.time() - self._last_live > 1.0:
                    self._last_live = time.time()
                    self._live_analysis()
            except Exception as exc:
                self._note_fault("tick loop", f"{type(exc).__name__}: {exc}")
            # A target reached is stamped at the moment this loop sees the
            # price, so this interval is also the worst-case error on every
            # "T1 hit at 11:44:09" written into the log.
            time.sleep(0.25)

    def ticks(self):
        """The newest streamed prices, for the page's fast poll.

        Read straight out of the socket rather than out of the copies the
        half-second loop leaves behind. Those copies were up to half a second
        old before the page had even asked for them, and the page then held
        them for its own poll interval on top - so a price could be a second
        and a half behind the exchange while every layer looked healthy. The
        socket's own dict is filled on the library's thread as ticks land, and
        reading it is a dict lookup, so there is nothing to pay for freshness.
        """
        st = self.streamer
        with self.lock:
            spots = dict(self.spots)
            sug = dict(self.sug_px)
        if st is _NO_STREAM:
            # Polled, not pushed. "Live" still has to mean live, so it is
            # measured the same way - how long since a price actually arrived -
            # just against the poll instead of a socket.
            age = (time.time() - self._crypto_seen) if self._crypto_seen else None
            prem = {}
            if self.dstream is not None:
                for nm, inst in list(self.opt_tokens.items()):
                    v = self.dstream.mark_usd(
                        inst, config.INSTRUMENTS[nm]["deribit_index"])
                    if v is not None:
                        prem[nm] = v
            return {"spots": spots, "ltp": sug, "premium": prem,
                    "live": bool(age is not None and age < 15.0),
                    "age": round(age, 1) if age is not None else None,
                    "bar": self.forming(),
                    "stream_error": (self.stream_error or
                                     (self.dstream.last_error
                                      if self.dstream and not self.dstream.connected
                                      else None)),
                    # Exness: MetaApi has asked for a pause - said on the Live tag, so a frozen price
                    # reads as a pause with an end, not a broken tool (4 Oct 2026).
                    "price_note": (self.dstream.price_note()
                                   if self.dstream is not None and hasattr(self.dstream, "price_note")
                                   else None),
                    "stage": self.stage,
                    "live_analysis": self._live_status(),
                    "streamed": True}
        if st is not None:
            for name, tok in list(self.tokens.items()):
                px = st.price(tok)
                if px is not None:
                    spots[name] = px
            for name, ent in list(self.sug_tokens.items()):
                px = st.price(ent[2])
                if px is not None:
                    sug[name] = px
        age = None
        if st is not None:
            try:
                age = st.age_seconds()
            except Exception:
                age = None
        # "Live" has to mean live, and it takes all three of these.
        #
        # A socket can stay open and stop delivering, so connected alone is not
        # enough - hence the age. But Zerodha also keeps pushing tick packets
        # long after the bell with last_price unchanged: measured at 16:00,
        # twenty minutes past the close, age was still 0.1s while every index
        # sat on its closing value. Packets arriving is not the same as prices
        # moving, and without the session check the badge read LIVE in green
        # over numbers that were done for the day - the precise claim it exists
        # to prevent. The auction still counts as open: options trade to 15:40.
        out = {"spots": spots,
               "live": bool(st is not None and st.connected
                            and age is not None and age < 15.0
                            and is_market_open(now_ist(), self._ref())),
               "age": round(age, 1) if age is not None else None,
               "premium": {}, "ltp": sug, "bar": self.forming(),
               "stream_error": self.stream_error, "stage": self.stage,
               "live_analysis": self._live_status()}
        if st is not None:
            for name, tok in list(self.opt_tokens.items()):
                px = st.price(tok)
                if px is not None:
                    out["premium"][name] = px
        return out

    def reading(self, name, since=None):
        """One index's newest indicator reading - what the page renders the
        signal card and gauges from - or None if `since` is already it."""
        with self.lock:
            entry = self.state["indices"].get(name)
            if not entry or not entry.get("public") or (since and str(entry.get("seq")) == str(since)):
                return None
            return {"index": name, "at": str(entry.get("seq")), "public": entry["public"],
                    "why": entry.get("why")}

    def stop_stream(self):
        st, self.streamer = self.streamer, None
        if st is not None and st is not _NO_STREAM:
            try:
                st.stop()
            except Exception:
                pass
        # The crypto socket is a separate object and was being left open when a
        # feed was reaped - a reaped-and-restarted feed would have leaked one
        # connection to Deribit per cycle.
        ds, self.dstream = self.dstream, None
        if ds is not None:
            try:
                ds.stop()
            except Exception:
                pass

    def _sleep(self, seconds):
        """Wait, but come back early if we're stopping or something woke us."""
        if _stopping.wait(0):
            return
        if self.wake.wait(seconds):
            self.wake.clear()

    # -- reading ------------------------------------------------------------
    def _tickets_with_odds(self):
        """Each index's ticket state, an open ticket carrying the chance of
        reaching its own frozen levels from where the index is now."""
        out = {}
        for k, v in self.state["indices"].items():
            pub = self.tickets.public(k)
            t = pub.get("ticket")
            if t and t.get("open"):
                real_entry.apply(getattr(self, "live", None), t)       # the price the broker filled at, if a live order did
                t["odds"] = _ticket_odds(t, v.get("public"))
                if t.get("tracked_on") == "premium":
                    t["charges"] = _trade_charges(
                        k, t.get("entry"),
                        (list(t.get("targets") or []) + [None] * 3)[:3] + [t.get("stop")],
                        t.get("lot_size"))
            out[k] = pub
        return out

    def _live_pnl(self, pubs):
        return self._pnl_split(pubs)[0]

    def _pnl_split(self, pubs):
        """(live, paper, positions): today's real-money trades and paper trades as two figures, never one (the user, 7 Oct 2026: "can
        you make in the dashboard live trades and paper trades separate it shows in same"). One read of each log and one
        look at the AI desk's tickets serve both.

        live (None when there was no live order today, so a page with none shows nothing): what the LIVE orders have
        made - booked: today's closed live trades (rule tickets and the AI desk's), worked from the prices the broker
        filled at; open: every open ticket that has a real position, worked from its fill. `open` is the RULE tickets'
        part and `ai_open` the AI desk's, so the page can keep the first moving with its own fast tick and add the second.
        paper (always given, so the page can say "no paper trade" too): every other trade of the rule book and the AI
        desk, at the tool's own prices, in the same shape - plus live_ids, the trade_ids that closed live today.
        """
        today = now_ist().strftime("%Y-%m-%d")
        book = getattr(self.ai, "book", None)
        lb, lc, pb, pc, ids, closed = 0.0, 0, 0.0, 0, set(), []
        for source, path in (("rule", self.tickets.path), ("ai", getattr(book, "path", None))):
            if not path:
                continue
            try:
                sp = trade_log.booked_split_today(today, path)
            except Exception:
                continue
            lb += sp["live"][0]; lc += sp["live"][1]
            pb += sp["paper"][0]; pc += sp["paper"][1]
            ids |= sp["live_ids"]
            closed += [dict(c, source=source) for c in sp.get("closed", [])]
        lo, lo_n, po, po_n, venue = 0.0, 0, 0.0, 0, None
        for pub in pubs.values():
            t = (pub or {}).get("ticket")
            if not (t and t.get("open")):
                continue
            if t.get("entry_real"):
                lo += t.get("pnl") or 0.0
                lo_n += 1
                venue = t.get("entry_venue")
            else:
                po += t.get("pnl") or 0.0
                po_n += 1
        la, la_n, pa, pa_n, ai_rows = 0.0, 0, 0.0, 0, []
        if book is not None:
            for name in self.instruments():
                try:
                    t = book.public(name).get("ticket")
                except Exception:
                    t = None
                if not (t and t.get("open")):
                    continue
                real = self.live is not None and real_entry.apply(self.live, t)
                if real:
                    la += t.get("pnl") or 0.0
                    la_n += 1
                    venue = venue or t.get("entry_venue")
                else:
                    pa += t.get("pnl") or 0.0
                    pa_n += 1
                ai_rows.append({"index": t.get("index") or name, "strike": t.get("strike"), "option_type": t.get("option_type"),
                                "lots": t.get("lots"), "lot_size": t.get("lot_size"), "cfd": t.get("cfd"),
                                "entry": t.get("entry"), "now": t.get("now"), "pnl": t.get("pnl"), "entry_real": bool(real)})
        live = None
        if self.live is not None and (lc or lo_n or la_n):
            live = {"booked": round(lb, 2), "closed": lc, "open": round(lo, 2), "open_n": lo_n,
                    "ai_open": round(la, 2), "ai_open_n": la_n, "venue": venue, "net": round(lb + lo + la, 2)}
        paper = {"booked": round(pb, 2), "closed": pc, "open": round(po, 2), "open_n": po_n,
                 "ai_open": round(pa, 2), "ai_open_n": pa_n, "net": round(pb + po + pa, 2),
                 "live_ids": sorted(i for i in ids if i)}
        # The Dashboard's Positions table: today's closed trades (newest first) and the AI desk's open ones - the rule
        # tickets' open ones the page takes from the tickets themselves, which its fast tick keeps moving.
        closed.sort(key=lambda c: c.get("closed") or "", reverse=True)
        return live, paper, {"closed": closed, "ai_open": ai_rows}

    def _fii_dii(self):
        """FII/DII net cash flow (fii_dii.py), Indian indices only - the module
        caches it market-wide, so this is cheap to call on every snapshot."""
        if self.market != "nse_index":
            return None
        try:
            return fii_dii.reading()
        except Exception as exc:
            self._note_fault("fii/dii", f"{type(exc).__name__}: {exc}")
            return None

    def snapshot(self):
        flow = self.flow_readings()            # off the feed lock: it reads the socket's
        fd = self._fii_dii()
        with self.lock:
            pubs = self._tickets_with_odds()
            snap = {
                "market_open": self.state["market_open"],
                # Computed here rather than stored, so it is right the moment
                # it is read instead of at the last analysis pass.
                "closing_auction": config.in_closing_auction(now_ist()),
                "updated": self.state["updated"],
                "feed": self.state["feed"],
                "error": self.state["error"],
                # Why the tick socket is not live, when it is not - including a
                # reactor that only a restart brings back.
                "stream_error": self.stream_error,
                "indices": {k: v["public"] for k, v in self.state["indices"].items()},
                "why": {k: v["why"] for k, v in self.state["indices"].items()},
                "tickets": pubs,
                "session": self.tickets.session(),
                "events": list(self.events[:8]),
                "flow": flow,
                "fii_dii": fd,
            }
        # off the feed lock: it reads the trade logs and asks the AI desk's book (which has a lock of its own)
        snap["live_pnl"], snap["paper_pnl"], snap["positions_today"] = self._pnl_split(pubs)
        try:
            import big_candle
            snap["big_candle"] = (big_candle.summary(self.bc_readings, self.tickets)
                                  if self.market == "nse_index" and self.tickets.path
                                  and not self.tickets.rules_only() else None)
        except Exception:
            snap["big_candle"] = None
        try:
            snap["orb"] = self.orb.public() if getattr(self, "orb", None) is not None else None
        except Exception:
            snap["orb"] = None
        # Each of the session's recently closed tickets says whether it was a real order.
        live_ids = set(snap["paper_pnl"].get("live_ids") or ())
        ses = snap.get("session")
        if isinstance(ses, dict) and ses.get("recent"):
            ses["recent"] = [dict(r, live=r.get("trade_id") in live_ids) for r in ses["recent"]]
        return snap

    def orb_frame(self, name):
        """Atomic REST snapshot. A socket rollover cannot finalize a partial REST row."""
        with self.lock:
            return self.base_df.get(name), self.orb_fetch_start.get(name)

    def candles(self, name):
        """(DataFrame, recommendation) for the chart, or (None, None).

        The deep window when there is one, so the chart can be scrolled back —
        falling back to the signal's own bars, which are the same series, just
        shorter. Either way the levels come from the same recommendation.
        """
        with self.lock:
            entry = self.state["indices"].get(name)
            if not entry:
                return None, None
            live = entry["df"]
            deep = self.hist.get(name)
            # Explicit None checks: a DataFrame in a boolean context raises
            # rather than being falsy, so `deep or live` would blow up here.
            n_live = 0 if live is None else len(live)
            n_deep = 0 if deep is None else len(deep)
            return (deep if n_deep > n_live else live), entry["rec"]


# ---------------------------------------------------------------------------
def for_user(email, market=None, start=True):
    """This user's feed for one market, started if it isn't running. None if
    `start` is off and there is nothing running — used by callers that want to
    read without bringing a feed to life, such as the operator page."""
    market = market or config.DEFAULT_MARKET
    key = _key_for(email, market)
    with _lock:
        feed = _feeds.get(key)
        if feed is None:
            if not start:
                return None
            feed = _feeds[key] = Feed(key, email, market)
    if start:
        feed.touch()
    return feed


def wake(email):
    """Pick up a token that has just been connected, instead of sitting out
    the rest of the back-off. Without this you finish the Zerodha login and
    the page keeps saying 'not connected' for another twenty seconds, which
    reads exactly like the login having failed."""
    feed = for_user(email, start=False)
    if feed:
        feed.wake.set()


def active():
    with _lock:
        return sorted(_feeds)


def stream_problems():
    """Every running feed whose tick socket is in trouble, for the operator
    page - a user's own page shows only their own."""
    with _lock:
        running = list(_feeds.values())
    return [{"email": f.email, "market": f.market, "error": f.stream_error}
            for f in running if getattr(f, "stream_error", None)]


def tick_engine_problem():
    """Why no Zerodha tick socket can work in this process, or None. Only
    looks: it never starts the reactor."""
    return kite_reactor_problem(timeout=1.0)


def stop_all():
    _stopping.set()
    with _lock:
        for feed in _feeds.values():
            feed.wake.set()
            feed.stop_stream()
