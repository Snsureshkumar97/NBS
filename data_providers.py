"""
data_providers.py
-------------------
Two interchangeable data sources:

  FreeDataProvider  - price via Yahoo Finance's public chart endpoint
                       (no key needed), option chain via NSE's public
                       (unofficial) option-chain API for NIFTY/BANKNIFTY.
                       SENSEX has no free public option-chain source, so
                       only technical (price-based) signals are available
                       for it in free mode.

  KiteDataProvider  - price + option chain via your own Zerodha Kite
                       Connect subscription (real-time ticks, real OI).
                       Requires KITE_API_KEY + KITE_ACCESS_TOKEN.

Both expose the same interface:
  get_ohlc(index_key, interval, lookback_days) -> pandas.DataFrame
      columns: Open, High, Low, Close, Volume ; DatetimeIndex

  get_option_chain(index_key) -> dict or None
      {
        "expiry": "YYYY-MM-DD",
        "spot": float,
        "strikes": [ {strike, call_oi, put_oi, call_ltp, put_ltp}, ... ],
        "pcr": float,
        "max_pain": float,
        "top_call_oi_strike": float,   # nearest resistance
        "top_put_oi_strike": float,    # nearest support
      }
      Returns None if unavailable (e.g. SENSEX in free mode, or fetch failed).
"""

import base64
import gzip
import json
import os
import socket
import ssl
import struct
import re
import time
import threading
import datetime as dt
from typing import Optional

import requests
import pandas as pd

# ---------------------------------------------------------------------------
# NSE/BSE trade on India Standard Time (IST), no matter where this tool is
# actually run from. Kite Connect's historical_data() interprets the
# from/to datetimes we pass it as IST wall-clock time — so if we naively
# used dt.datetime.now() here, a machine set to any other timezone (US
# Eastern, UK, etc.) would silently ask Kite for data "up to now" using the
# WRONG "now", often landing outside market hours entirely and making the
# fetched price look frozen/stale. _now_ist_naive() always converts first.
# ---------------------------------------------------------------------------
try:
    from zoneinfo import ZoneInfo
    _IST = ZoneInfo("Asia/Kolkata")
except Exception:
    _IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def _now_ist_naive() -> dt.datetime:
    """Current India time, correct regardless of this machine's own
    timezone, returned as a naive datetime (no tzinfo) since that's the
    format Kite Connect's historical_data() expects."""
    return dt.datetime.now(_IST).replace(tzinfo=None)

from config import INSTRUMENTS


# =============================================================================
# FREE DATA PROVIDER
# =============================================================================
class FreeDataProvider:
    YAHOO_INTERVAL_MAP = {
        "5m": ("5m", "5d"),
        "15m": ("15m", "1mo"),
        "1d": ("1d", "1y"),
    }

    def __init__(self):
        self._nse_session = None

    def refresh_session(self):
        """Force a fresh NSE session + cookies on the next option-chain call.
        Useful in long-running --live sessions where cookies can go stale."""
        self._nse_session = None

    # ---------------------------- PRICE ------------------------------------
    def get_ohlc(self, index_key: str, interval: str = "15m", lookback_days: Optional[int] = None) -> pd.DataFrame:
        ticker = INSTRUMENTS[index_key]["yahoo_ticker"]
        if interval not in self.YAHOO_INTERVAL_MAP:
            # Same reasoning as the Kite provider: an unknown interval used to
            # be passed straight through to Yahoo, which rejected it with a
            # raw HTTP error rather than saying what was actually wrong.
            raise ValueError(
                f"unknown interval {interval!r}; expected one of "
                f"{sorted(self.YAHOO_INTERVAL_MAP)}")
        yf_interval, default_range = self.YAHOO_INTERVAL_MAP[interval]
        rng = f"{lookback_days}d" if lookback_days else default_range

        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
        params = {"interval": yf_interval, "range": rng}
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

        resp = requests.get(url, params=params, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        result = data.get("chart", {}).get("result")
        if not result:
            raise RuntimeError(f"No chart data returned for {ticker}: {data.get('chart', {}).get('error')}")

        result = result[0]
        timestamps = result["timestamp"]
        quote = result["indicators"]["quote"][0]

        df = pd.DataFrame(
            {
                "Open": quote["open"],
                "High": quote["high"],
                "Low": quote["low"],
                "Close": quote["close"],
                "Volume": quote["volume"],
            },
            index=pd.to_datetime(timestamps, unit="s", utc=True).tz_convert("Asia/Kolkata"),
        )
        df = df.dropna(subset=["Close"])
        df["Volume"] = df["Volume"].fillna(0)
        return df

    # ---------------------------- OPTION CHAIN ------------------------------
    def _get_nse_session(self) -> requests.Session:
        if self._nse_session is not None:
            return self._nse_session

        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )
        # NSE requires a "warm up" hit on the homepage first to receive
        # cookies before the API will respond (basic anti-scraping check).
        session.get("https://www.nseindia.com", timeout=10)
        time.sleep(0.5)
        session.get("https://www.nseindia.com/option-chain", timeout=10)
        self._nse_session = session
        return session

    def _fetch_nse_option_chain_raw(self, index_key: str):
        """Hits the NSE endpoint once and returns the raw JSON (or None on
        failure). Cached per call site so get_expiry_dates() and
        get_option_chain() can share one fetch when called back-to-back."""
        meta = INSTRUMENTS[index_key]
        if not meta["has_free_option_chain"]:
            return None
        symbol = meta["nse_symbol"]
        url = "https://www.nseindia.com/api/option-chain-indices"
        try:
            session = self._get_nse_session()
            resp = session.get(url, params={"symbol": symbol}, timeout=15)
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception:
            return None

    def get_expiry_dates(self, index_key: str) -> list:
        """Returns all available expiry date strings (nearest first) for
        this index, e.g. ['14-Aug-2026', '21-Aug-2026', ...]. Empty list if
        unavailable (e.g. Sensex in free mode, or the fetch failed)."""
        data = self._fetch_nse_option_chain_raw(index_key)
        if not data:
            return []
        return data.get("records", {}).get("expiryDates", [])

    def get_option_chain(self, index_key: str, expiry: str = None):
        """`expiry` — one of the strings returned by get_expiry_dates(); if
        None (default), uses the nearest expiry."""
        data = self._fetch_nse_option_chain_raw(index_key)
        if not data:
            return None

        records = data.get("records", {})
        spot = records.get("underlyingValue")
        expiry_dates = records.get("expiryDates", [])
        if not expiry_dates:
            return None
        target_expiry = expiry if expiry in expiry_dates else expiry_dates[0]

        rows = [r for r in records.get("data", []) if r.get("expiryDate") == target_expiry]

        strikes = []
        total_call_oi = 0
        total_put_oi = 0
        for r in rows:
            ce = r.get("CE", {})
            pe = r.get("PE", {})
            call_oi = ce.get("openInterest", 0) or 0
            put_oi = pe.get("openInterest", 0) or 0
            total_call_oi += call_oi
            total_put_oi += put_oi
            strikes.append(
                {
                    "strike": r.get("strikePrice"),
                    "call_oi": call_oi,
                    "put_oi": put_oi,
                    "call_ltp": ce.get("lastPrice"),
                    "put_ltp": pe.get("lastPrice"),
                }
            )

        if not strikes:
            return None

        pcr = round(total_put_oi / total_call_oi, 3) if total_call_oi else None
        top_call = max(strikes, key=lambda x: x["call_oi"])
        top_put = max(strikes, key=lambda x: x["put_oi"])
        max_pain = _compute_max_pain(strikes)

        return {
            "expiry": target_expiry,
            "spot": spot,
            "strikes": strikes,
            "pcr": pcr,
            "max_pain": max_pain,
            "top_call_oi_strike": top_call["strike"],
            "top_put_oi_strike": top_put["strike"],
        }


def _best_bid_ask(depth):
    """(best bid, best ask) from a Kite depth block; None for an empty side.
    Kite pads empty levels with price 0, which is no price at all."""
    try:
        bid = depth["buy"][0]["price"] or None
        ask = depth["sell"][0]["price"] or None
        return bid, ask
    except Exception:
        return None, None


def _as_date(v):
    """An instrument row's expiry as a date - Kite hands back a date, a cached
    or faked row may carry the ISO string."""
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    return dt.date.fromisoformat(str(v)[:10])


def _depth_qty(depth):
    """(quantity bid, quantity offered) summed over the five levels Kite sends.
    Padded levels carry quantity 0, so they add nothing."""
    try:
        return (sum(int(x.get("quantity") or 0) for x in depth.get("buy") or []),
                sum(int(x.get("quantity") or 0) for x in depth.get("sell") or []))
    except Exception:
        return None, None


def _compute_max_pain(strikes: list) -> Optional[float]:
    """Classic max-pain calc: for each candidate expiry strike, total option
    writers' payout if index settles there; max pain = strike with min payout."""
    candidate_strikes = [s["strike"] for s in strikes]
    best_strike, best_pain = None, None
    for candidate in candidate_strikes:
        pain = 0
        for s in strikes:
            if candidate > s["strike"]:
                pain += (candidate - s["strike"]) * s["call_oi"]
            if candidate < s["strike"]:
                pain += (s["strike"] - candidate) * s["put_oi"]
        if best_pain is None or pain < best_pain:
            best_pain, best_strike = pain, candidate
    return best_strike


# Near-month futures, per index: (date, token), and their recent volume per
# interval: (fetched_at, series, from_date). Module-level because a provider
# is rebuilt every cycle, and the instruments dump is several megabytes.
_FUT_TOKENS = {}
_FUT_VOLUME = {}
# Every futures row on an exchange, per day: (exchange, date) -> rows. The
# index futures and the heavyweights' stock futures are all looked up here.
_FUT_ROWS = {}
# The whole instrument dump, per exchange per day, and each index's own token.
# Zerodha's instrument list is several megabytes and it rate-limits the
# endpoint hard: on 21 Sep 2026 the tool lost the Indian market for the open
# because a provider is rebuilt on every failed cycle, each new one downloaded
# the list again, and Zerodha answered "Too many requests" to all of them - so
# no index token could be resolved, no candles were fetched, and the failure
# fed itself. These caches are module-level so a rebuilt provider costs
# nothing, and a refusal is remembered rather than retried at once.
_INSTR_ROWS = {}                  # (exchange, date) -> rows
_INDEX_TOKENS = {}                # (index_key, date) -> instrument_token
_INSTR_BLOCK = {}                 # exchange -> epoch until which Zerodha refused
_INSTR_BLOCK_S = 300


def _instr_cache_path(exchange, day):
    import config
    d = os.path.join(config.home_config_dir(), "cache")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"instruments-{exchange}-{day.isoformat()}.json.gz")


def _instr_from_disk(exchange, day):
    """Today's list as this machine last downloaded it, or None. A restart
    then needs no download at all - the outage on 21 Sep 2026 began with two
    restarts an hour apart, each re-fetching every exchange from cold."""
    path = _instr_cache_path(exchange, day)
    try:
        with gzip.open(path, "rt") as fh:
            rows = json.load(fh)
    except Exception:
        return None
    if not isinstance(rows, list) or not rows:
        return None
    for r in rows:                      # Kite hands back dates; JSON brought strings
        if r.get("expiry"):
            try:
                r["expiry"] = _as_date(r["expiry"])
            except Exception:
                r["expiry"] = None
    return rows


def _instr_to_disk(exchange, day, rows):
    """Keep today's copy, and drop every older one. Failure is never fatal:
    the list is still in memory, the cache is only there to save the next
    start a download."""
    path = _instr_cache_path(exchange, day)
    try:
        tmp = path + ".tmp"
        with gzip.open(tmp, "wt") as fh:
            json.dump(rows, fh, default=str)
        os.replace(tmp, path)
        d = os.path.dirname(path)
        for name in os.listdir(d):
            if name.startswith("instruments-") and not name.endswith(f"-{day.isoformat()}.json.gz"):
                try:
                    os.remove(os.path.join(d, name))
                except OSError:
                    pass
    except Exception:
        try:
            os.remove(path + ".tmp")
        except OSError:
            pass


def _instruments_cached(kite, exchange):
    """Zerodha's instrument list for one exchange, downloaded at most once a
    day per process. While Zerodha is refusing the endpoint, the refusal is
    raised again without another call."""
    key = (exchange, _now_ist_naive().date())
    rows = _INSTR_ROWS.get(key)
    if rows is not None:
        return rows
    rows = _instr_from_disk(exchange, key[1])
    if rows is not None:
        _INSTR_ROWS[key] = rows
        return rows
    until = _INSTR_BLOCK.get(exchange) or 0
    if time.time() < until:
        raise RuntimeError(f"Zerodha is refusing its instrument list for {exchange} "
                           f"(too many requests); trying again in {int(until - time.time())}s")
    try:
        rows = kite.instruments(exchange)
    except Exception as exc:
        if "too many" in str(exc).lower():
            _INSTR_BLOCK[exchange] = time.time() + _INSTR_BLOCK_S
        raise
    _INSTR_BLOCK.pop(exchange, None)
    for old in [k for k in _INSTR_ROWS if k[1] != key[1]]:
        _INSTR_ROWS.pop(old, None)
    _INSTR_ROWS[key] = rows
    _instr_to_disk(exchange, key[1], rows)
    return rows


# =============================================================================
# KITE CONNECT DATA PROVIDER (real-time, requires paid API subscription)
# =============================================================================
class KiteDataProvider:
    KITE_INTERVAL_MAP = {"5m": "5minute", "15m": "15minute", "1d": "day"}

    def __init__(self, api_key: str, access_token: str):
        try:
            from kiteconnect import KiteConnect
        except ImportError as e:
            raise ImportError(
                "kiteconnect package not installed. Run: pip install kiteconnect"
            ) from e

        self.api_key = api_key
        self.access_token = access_token
        self.kite = KiteConnect(api_key=api_key)
        self.kite.set_access_token(access_token)
        self._instrument_cache = {}
        self._option_inst_cache = {}
        self._equity_token_cache = None

    def refresh_session(self):
        """No-op for Kite — the access token is set once per day via
        kite_login_helper.py and can't be silently refreshed mid-session."""
        pass

    def _instrument_token(self, index_key: str) -> int:
        if index_key in self._instrument_cache:
            return self._instrument_cache[index_key]
        day = _now_ist_naive().date()
        hit = _INDEX_TOKENS.get((index_key, day))
        if hit:
            self._instrument_cache[index_key] = hit
            return hit

        meta = INSTRUMENTS[index_key]
        # The quote endpoint names the token itself and is a few hundred bytes,
        # so the multi-megabyte instrument dump below is only the fallback. It
        # also keeps working while Zerodha is rate-limiting that dump.
        try:
            sym = f"{meta['kite_exchange']}:{meta['kite_tradingsymbol']}"
            tok = int(self.kite.ltp([sym])[sym]["instrument_token"])
            if tok:
                self._instrument_cache[index_key] = _INDEX_TOKENS[(index_key, day)] = tok
                return tok
        except Exception:
            pass
        # NSE/BSE indices live under exchange "NSE"/"BSE" with segment INDICES
        instruments = _instruments_cached(self.kite, meta["kite_exchange"])
        for inst in instruments:
            if inst["tradingsymbol"] == meta["kite_tradingsymbol"] and inst["segment"] in (
                "INDICES",
                "BSE-INDICES",
            ):
                self._instrument_cache[index_key] = inst["instrument_token"]
                _INDEX_TOKENS[(index_key, day)] = inst["instrument_token"]
                return inst["instrument_token"]
        raise RuntimeError(f"Could not find instrument token for {index_key}")

    def get_ohlc(self, index_key: str, interval: str = "15m", lookback_days: Optional[int] = None) -> pd.DataFrame:
        token = self._instrument_token(index_key)
        if interval not in self.KITE_INTERVAL_MAP:
            # Refusing beats defaulting. A caller that asked for "5minute"
            # instead of "5m" used to get 15-minute candles back with no error
            # and no warning — an entire strategy ran on the wrong timeframe
            # while every label on screen said otherwise.
            raise ValueError(
                f"unknown interval {interval!r}; expected one of "
                f"{sorted(self.KITE_INTERVAL_MAP)}")
        kite_interval = self.KITE_INTERVAL_MAP[interval]
        days = lookback_days or (5 if interval != "1d" else 250)
        to_date = _now_ist_naive()
        from_date = to_date - dt.timedelta(days=days)

        candles = self.kite.historical_data(token, from_date, to_date, kite_interval)
        df = pd.DataFrame(candles)
        if df.empty:
            raise RuntimeError(f"No historical data returned for {index_key}")
        df = df.rename(
            columns={"date": "Date", "open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}
        )
        df = df.set_index("Date")
        df = df[["Open", "High", "Low", "Close", "Volume"]]
        if interval != "1d" and not (df["Volume"] > 0).any():
            df = self._with_future_volume(index_key, df, kite_interval, from_date, to_date)
        return df

    # ------------------------------------------------------- futures volume
    # An index prints no volume, so Kite's index candles carry 0 on every bar
    # and a VWAP computed on them is not a VWAP. The traded quantity lives in
    # the index FUTURE: this attaches the near-month contract's volume to the
    # index's own candles, bar for bar, so the VWAP vote is weighted by real
    # participation. Prices stay the index's - only the weights come from the
    # future. Any failure leaves the zeros, and indicators.vwap then weights
    # by the measured intraday profile instead, which agrees with this 97% of
    # the time: a missing future costs precision, never the signal.
    _FUT_EXCH = {"NSE": "NFO", "BSE": "BFO"}

    def _near_future_token(self, index_key):
        meta = INSTRUMENTS[index_key]
        exch = self._FUT_EXCH.get(meta.get("kite_exchange") or "")
        name = meta.get("nse_symbol") or index_key
        if not exch:
            return None
        today = _now_ist_naive().date()
        hit = _FUT_TOKENS.get(index_key)
        if hit and hit[0] == today:
            return hit[1]
        futs = [i for i in _instruments_cached(self.kite, exch)
                if i.get("instrument_type") == "FUT" and i.get("name") == name
                and i.get("expiry") and _as_date(i["expiry"]) >= today]
        if not futs:
            return None
        tok = min(futs, key=lambda i: _as_date(i["expiry"]))["instrument_token"]
        _FUT_TOKENS[index_key] = (today, tok)
        return tok

    def near_future(self, exch, name):
        """The near-month future on `exch` (NFO or BFO) whose underlying is
        `name` - an index such as NIFTY or a stock such as RELIANCE - as its
        instrument row, or None. One download of each exchange's list a day,
        kept only to its futures, which is a few hundred rows of several MB."""
        today = _now_ist_naive().date()
        key = (exch, today)
        rows = _FUT_ROWS.get(key)
        if rows is None:
            rows = [i for i in _instruments_cached(self.kite, exch) if i.get("instrument_type") == "FUT"]
            for old in [k for k in _FUT_ROWS if k[1] != today]:
                _FUT_ROWS.pop(old, None)
            _FUT_ROWS[key] = rows
        futs = [i for i in rows if i.get("name") == name and i.get("expiry")
                and _as_date(i["expiry"]) >= today]
        return min(futs, key=lambda i: _as_date(i["expiry"])) if futs else None

    def futures_oi_history(self, token, days=7):
        """Fifteen-minute candles WITH open interest for one futures contract,
        the last `days` calendar days: the previous session's last bar gives
        yesterday's closing OI, today's bars give the OI through the day."""
        to_date = _now_ist_naive()
        return self.kite.historical_data(token, to_date - dt.timedelta(days=days), to_date,
                                         "15minute", oi=True) or []

    def _with_future_volume(self, index_key, df, kite_interval, from_date, to_date):
        try:
            tok = self._near_future_token(index_key)
            if tok is None:
                return df
            key = (index_key, kite_interval)
            hit = _FUT_VOLUME.get(key)
            if hit and time.time() - hit[0] < 60 and hit[2] <= from_date:
                vol = hit[1]
            else:
                c = self.kite.historical_data(tok, from_date, to_date, kite_interval)
                vol = pd.DataFrame(c).set_index("date")["volume"] if c else pd.Series(dtype=float)
                _FUT_VOLUME[key] = (time.time(), vol, from_date)
            if len(vol):
                df = df.copy()
                df["Volume"] = vol.reindex(df.index).fillna(0).astype(float).to_numpy()
        except Exception:
            pass
        return df

    def index_token(self, index_key: str):
        """Public accessor for the index's instrument token — needed to
        subscribe to it on the live WebSocket feed."""
        try:
            return self._instrument_token(index_key)
        except Exception:
            return None

    def equity_tokens(self, symbols):
        """tradingsymbol -> instrument_token for NSE equities, used by the
        market heat map to stream every index constituent at once."""
        wanted = set(symbols)
        if self._equity_token_cache is None:
            rows = _instruments_cached(self.kite, "NSE")
            self._equity_token_cache = {
                r["tradingsymbol"]: r["instrument_token"]
                for r in rows if r.get("segment") == "NSE" and r.get("instrument_type") == "EQ"
            }
        return {s: t for s, t in self._equity_token_cache.items() if s in wanted}

    def candles_for_token(self, token, interval="day", days=90):
        """Candles for one instrument token, for the constituent screeners.

        get_ohlc() resolves its token from an index name, so it cannot fetch a
        stock. This takes the token directly and returns lower-case columns -
        the screeners work in ohlcv, not the chart's capitalised frame.

        The interval is passed through to Kite unchanged and an unknown one
        raises, for the reason get_ohlc gives: a silent fallback once ran a
        whole strategy on the wrong timeframe.
        """
        if interval not in ("minute", "3minute", "5minute", "10minute",
                            "15minute", "30minute", "60minute", "day"):
            raise ValueError(f"unknown interval {interval!r}")
        to_date = _now_ist_naive()
        from_date = to_date - dt.timedelta(days=days)
        candles = self.kite.historical_data(token, from_date, to_date, interval)
        df = pd.DataFrame(candles)
        if df.empty:
            return df
        return df.rename(columns={"date": "ts"})[
            ["ts", "open", "high", "low", "close", "volume"]]

    def _option_pick(self, index_key: str, strike, option_type: str, expiry=None):
        """One option contract's row from the instrument list: that strike and side, at that expiry when it is
        listed, else the nearest. None when there is no such contract."""
        exchange, opts = self._all_option_instruments(index_key)
        cands = [i for i in opts
                 if int(i.get("strike") or 0) == int(strike)
                 and i.get("instrument_type") == option_type]
        if not cands:
            return None
        if expiry:
            exact = [i for i in cands if str(i.get("expiry")) == str(expiry)]
            if exact:
                cands = exact
        cands.sort(key=lambda i: str(i.get("expiry")))
        return dict(cands[0], _exchange=exchange)

    def option_token(self, index_key: str, strike, option_type: str, expiry=None):
        """Instrument token for one specific option contract, so the live
        feed can stream that exact strike's price tick by tick."""
        try:
            inst = self._option_pick(index_key, strike, option_type, expiry)
        except Exception:
            return None
        return inst.get("instrument_token") if inst else None

    def option_instrument(self, index_key: str, strike, option_type: str, expiry=None):
        """One option contract's segment, trading symbol and token - what a link to Zerodha's own chart of it
        needs (8 Oct 2026). None when there is no such contract."""
        try:
            inst = self._option_pick(index_key, strike, option_type, expiry)
        except Exception:
            return None
        if not inst or not inst.get("tradingsymbol") or not inst.get("instrument_token"):
            return None
        return {"segment": inst.get("segment") or f"{inst['_exchange']}-OPT",
                "tradingsymbol": inst["tradingsymbol"], "token": int(inst["instrument_token"])}

    def chain_tokens(self, index_key: str, expiry):
        """Every option contract of one expiry, as {(strike, "CE"/"PE"): token}.

        One pass over the cached instrument list, so the option chain's strikes
        can go on the live feed without a lookup per strike."""
        _, opts = self._all_option_instruments(index_key)
        out = {}
        for i in opts:
            if str(i.get("expiry")) != str(expiry):
                continue
            kind, tok = i.get("instrument_type"), i.get("instrument_token")
            if kind in ("CE", "PE") and tok:
                out[(float(i.get("strike") or 0), kind)] = int(tok)
        return out

    def _all_option_instruments(self, index_key: str):
        meta = INSTRUMENTS[index_key]
        exchange = "BFO" if meta["kite_exchange"] == "BSE" else "NFO"
        # The options' underlying name on NFO/BFO: NIFTY, BANKNIFTY, MIDCPNIFTY (nse_symbol), SENSEX (its own key).
        # Was a fixed three-entry map, which raised for any index added to INSTRUMENTS (MIDCPNIFTY, 7 Oct 2026).
        underlying_prefix = meta.get("nse_symbol") or index_key
        # The full instrument dump is a multi-megabyte download and the list
        # only changes when contracts are added — cache it for the session
        # rather than re-fetching on every option-token lookup.
        cached = self._option_inst_cache.get(index_key)
        if cached is not None:
            return exchange, cached
        instruments = _instruments_cached(self.kite, exchange)
        # Zerodha's own daily dump does not always drop a contract the day it
        # expires - NIFTY's Tuesday expiry was still listed, with zero OI and
        # no quotes, on the Wednesday morning after (23 Sep 2026). Without
        # this, that dead contract sorted first as "the nearest expiry" and
        # every reading off it - PCR, targets, spread, the lot - was for an
        # instrument that had already settled. Expiry day itself still
        # trades, so today counts; only what is strictly in the past is cut.
        today = _now_ist_naive().date()
        filtered = [
            i
            for i in instruments
            if i["name"] == underlying_prefix and i["instrument_type"] in ("CE", "PE")
            and i["expiry"] >= today
        ]
        self._option_inst_cache[index_key] = filtered
        return exchange, filtered

    def get_expiry_dates(self, index_key: str) -> list:
        """Returns all available expiry dates (as ISO strings, nearest
        first) for this index from the live Kite instruments list."""
        _, opts = self._all_option_instruments(index_key)
        if not opts:
            return []
        dates = sorted({i["expiry"] for i in opts})
        return [str(d) for d in dates]

    def far_contract(self, index_key: str, strike, option_type: str, min_days: int, today=None):
        """The contract a far-expiry ticket buys (config.EXPIRY_CHOICES "far"): this strike and side at the first expiry
        with at least `min_days` calendar days to run, and its live quote - {"expiry", "ltp", "bid", "ask",
        "tradingsymbol"} - or None when there is no such contract or no price."""
        import datetime as _dt
        today = today or _dt.datetime.now(_IST).date()
        far = [d for d in self.get_expiry_dates(index_key) if (_dt.date.fromisoformat(d[:10]) - today).days >= min_days]
        if not far:
            return None
        inst = self._option_pick(index_key, strike, option_type, far[0])
        if not inst or str(inst.get("expiry"))[:10] != far[0][:10]:
            return None
        sym = f"{inst['_exchange']}:{inst['tradingsymbol']}"
        q = (self.kite.quote([sym]) or {}).get(sym) or {}
        ltp = q.get("last_price")
        if not ltp or ltp <= 0:
            return None
        bid, ask = _best_bid_ask(q.get("depth"))
        return {"expiry": far[0][:10], "ltp": float(ltp), "bid": bid, "ask": ask, "tradingsymbol": inst["tradingsymbol"]}

    def get_option_chain(self, index_key: str, expiry: str = None):
        """`expiry` — one of the ISO date strings from get_expiry_dates();
        if None (default), uses the nearest expiry."""
        meta = INSTRUMENTS[index_key]
        exchange, opts = self._all_option_instruments(index_key)
        if not opts:
            return None

        available_expiries = sorted({i["expiry"] for i in opts})
        if expiry:
            matching = [d for d in available_expiries if str(d) == expiry]
            target_expiry = matching[0] if matching else available_expiries[0]
        else:
            target_expiry = available_expiries[0]
        opts = [i for i in opts if i["expiry"] == target_expiry]

        # Batch quote fetch (Kite allows up to 500 instruments per call)
        symbols = [f"{exchange}:{i['tradingsymbol']}" for i in opts]
        quotes = {}
        for i in range(0, len(symbols), 200):
            batch = symbols[i : i + 200]
            quotes.update(self.kite.quote(batch))

        by_strike = {}
        for inst in opts:
            key = f"{exchange}:{inst['tradingsymbol']}"
            q = quotes.get(key, {})
            oi = q.get("oi", 0) or 0
            ltp = q.get("last_price")
            # Best bid and offer from the depth that the full quote already
            # carries - the spread is what a market order pays on the way in
            # and again on the way out, and it was being thrown away.
            bid, ask = _best_bid_ask(q.get("depth"))
            strike = inst["strike"]
            entry = by_strike.setdefault(strike, {"strike": strike, "call_oi": 0, "put_oi": 0, "call_ltp": None, "put_ltp": None})
            side = "call" if inst["instrument_type"] == "CE" else "put"
            entry[side + "_oi"] = oi
            entry[side + "_ltp"] = ltp
            entry[side + "_bid"] = bid
            entry[side + "_ask"] = ask

        strikes = sorted(by_strike.values(), key=lambda x: x["strike"])
        total_call_oi = sum(s["call_oi"] for s in strikes)
        total_put_oi = sum(s["put_oi"] for s in strikes)
        pcr = round(total_put_oi / total_call_oi, 3) if total_call_oi else None
        top_call = max(strikes, key=lambda x: x["call_oi"])
        top_put = max(strikes, key=lambda x: x["put_oi"])
        max_pain = _compute_max_pain(strikes)

        ltp_data = self.kite.ltp([f"{meta['kite_exchange']}:{meta['kite_tradingsymbol']}"])
        spot = list(ltp_data.values())[0]["last_price"] if ltp_data else None

        return {
            "expiry": str(target_expiry),
            "spot": spot,
            "strikes": strikes,
            "pcr": pcr,
            "max_pain": max_pain,
            "top_call_oi_strike": top_call["strike"],
            "top_put_oi_strike": top_put["strike"],
        }


# =============================================================================
# CRYPTO (Deribit)
# =============================================================================
class DeribitDataProvider:
    """BTC and ETH, from one venue.

    Deribit is used for all three things the engine needs rather than stitching
    together a candle source and a chain source: the perpetual gives OHLC with
    real volume, a published index gives spot, and it carries the only BTC/ETH
    option chain with enough open interest to compute a put/call ratio from.

    Binance would be the obvious source for candles and is geo-blocked from
    here, which is worth knowing before someone "simplifies" this back to it.

    No key and no account: every endpoint used is public.
    """

    BASE = "https://www.deribit.com/api/v2/public"
    QUOTES_IN_COIN = True            # an option's mark is in the coin, not in dollars

    # Deribit takes chart resolution in minutes as a bare string.
    RESOLUTION = {"1m": "1", "3m": "3", "5m": "5", "15m": "15", "30m": "30",
                  "1h": "60", "2h": "120", "1d": "1D"}

    def __init__(self, timeout: int = 15):
        self.timeout = timeout
        self._chain_cache = {}

    # ------------------------------------------------------------------
    def _get(self, path, **params):
        r = requests.get(f"{self.BASE}/{path}", params=params, timeout=self.timeout)
        r.raise_for_status()
        body = r.json()
        if "error" in body:
            raise RuntimeError(f"deribit {path}: {body['error']}")
        return body["result"]

    def refresh_session(self):
        return None

    # ------------------------------------------------------------------
    def get_ohlc(self, index_key: str, interval: str = "15m",
                 lookback_days: Optional[int] = None) -> pd.DataFrame:
        meta = INSTRUMENTS[index_key]
        if interval not in self.RESOLUTION:
            raise ValueError(f"unknown interval {interval!r}; expected one of "
                             f"{sorted(self.RESOLUTION)}")
        days = lookback_days or 5
        end = int(time.time() * 1000)
        start = end - days * 86400 * 1000
        r = self._get("get_tradingview_chart_data",
                      instrument_name=meta["deribit_instrument"],
                      start_timestamp=start, end_timestamp=end,
                      resolution=self.RESOLUTION[interval])
        if r.get("status") != "ok" or not r.get("ticks"):
            raise RuntimeError(f"deribit returned no candles for {index_key}")
        idx = pd.to_datetime(r["ticks"], unit="ms", utc=True).tz_convert("Asia/Kolkata")
        df = pd.DataFrame({"Open": r["open"], "High": r["high"],
                           "Low": r["low"], "Close": r["close"],
                           "Volume": r["volume"]}, index=idx)
        # Indices carry no volume and the engine's VWAP treats zero as unknown.
        # A perpetual has genuine traded volume, so VWAP here is the real thing
        # rather than a price average standing in for one.
        df.index.name = "Date"
        return df

    def spot(self, index_key: str):
        meta = INSTRUMENTS[index_key]
        return self._get("get_index_price",
                         index_name=meta["deribit_index"])["index_price"]

    def index_token(self, index_key: str):
        """No numeric instrument tokens here; the streamer keys on the name."""
        return INSTRUMENTS[index_key].get("deribit_instrument")

    def equity_tokens(self, symbols):
        return {}                      # no constituents: there is no heat map

    # ------------------------------------------------------------------
    def _chain_rows(self, index_key: str):
        meta = INSTRUMENTS[index_key]
        ccy = meta["deribit_currency"]
        hit = self._chain_cache.get(ccy)
        if hit and time.time() - hit[0] < 30:
            return hit[1]
        rows = self._get("get_book_summary_by_currency", currency=ccy, kind="option")
        parsed = []
        for x in rows:
            m = _DERIBIT_OPT.match(x.get("instrument_name", ""))
            if not m:
                continue
            parsed.append({
                "expiry": m.group(2), "strike": int(m.group(3)),
                "kind": m.group(4),
                "oi": float(x.get("open_interest") or 0),
                # mark_price is quoted in the coin, not in dollars.
                "mark_coin": x.get("mark_price"),
                "bid_coin": x.get("bid_price") or None,
                "ask_coin": x.get("ask_price") or None,
            })
        self._chain_cache[ccy] = (time.time(), parsed)
        return parsed

    def get_expiry_dates(self, index_key: str) -> list:
        rows = self._chain_rows(index_key)
        seen = {r["expiry"] for r in rows}
        return sorted(seen, key=_deribit_expiry_date)

    # ------------------------------------------------------- expiry choice
    # The nearest BTC expiry is a daily, and its options are quoted 8-18% wide
    # around the money (measured 11 Sep 2026) - a loss that size on entry and
    # exit before the price has moved. Weeklies further out are 2-5%. So the
    # chain is taken from the NEAREST expiry whose at-the-money spread is under
    # MAX_SPREAD_PCT, not simply the nearest: the shortest-dated contract that
    # can actually be bought at a fair price. If none qualifies, the nearest is
    # used and the spread gate holds the ticket, saying why.
    def _atm_spread(self, rows, tag, spot):
        """Median bid-ask spread, % of mid, of the three strikes nearest the
        money, calls and puts both. Median so one stale quote cannot decide."""
        mine = [r for r in rows if r["expiry"] == tag]
        strikes = sorted({r["strike"] for r in mine}, key=lambda k: abs(k - spot))[:3]
        pcts = []
        for r in mine:
            if r["strike"] in strikes and r.get("bid_coin") and r.get("ask_coin"):
                b, a = r["bid_coin"], r["ask_coin"]
                if a >= b:
                    pcts.append((a - b) / ((a + b) / 2) * 100)
        if len(pcts) < 3:
            return None
        pcts.sort()
        return pcts[len(pcts) // 2]

    def pick_expiry(self, index_key: str):
        """The expiry tag the chain, the stream and a new ticket all use."""
        rows = self._chain_rows(index_key)
        if not rows:
            return None
        tags = sorted({r["expiry"] for r in rows}, key=_deribit_expiry_date)
        cap = float(getattr(__import__("config"), "MAX_SPREAD_PCT", 0) or 0)
        if not cap:
            return tags[0]
        ccy = INSTRUMENTS[index_key]["deribit_currency"]
        # Asked on every tick by the stream loop; the chain it reads is only
        # refreshed every 30s, so the answer cannot change faster than that.
        hit = _DERIBIT_PICK_AT.get(ccy)
        if hit and time.time() - hit < 30 and _DERIBIT_PICK.get(ccy) in tags:
            return _DERIBIT_PICK[ccy]
        _DERIBIT_PICK_AT[ccy] = time.time()
        try:
            spot = self.spot(index_key)
        except Exception:
            return _DERIBIT_PICK.get(ccy) or tags[0]
        # STICKY. It used to move the moment a nearer expiry's spread dipped
        # under the limit, and in half an hour on 11 Sep the suggestion went
        # 30 Oct -> 2 Oct -> 25 Sep -> 2 Oct. Now, once chosen, an expiry is kept:
        #   * while its spread stays under 1.5x the limit - leaving only after
        #     four checks in a row (two minutes) above that, not on one wide quote;
        #   * until it is within a day of settling, when it is rolled;
        #   * and it is swapped for a NEARER expiry only after two hours, and
        #     only if that one is comfortably tight (under 0.75x the limit).
        # Tickets are unaffected either way: each keeps the expiry it opened on.
        now = time.time()
        live = [t for t in tags if _deribit_hours_left(t) > 24]
        prev = _DERIBIT_PICK.get(ccy)
        if prev in live:
            sp = self._atm_spread(rows, prev, spot)
            if sp is None or sp > cap * 1.5:
                _DERIBIT_BAD[ccy] = _DERIBIT_BAD.get(ccy, 0) + 1
                if _DERIBIT_BAD[ccy] < 4:
                    return prev
            else:
                _DERIBIT_BAD[ccy] = 0
                held = now - _DERIBIT_SINCE.get(ccy, now)
                if held >= 2 * 3600:
                    for t in live[:live.index(prev)]:
                        nsp = self._atm_spread(rows, t, spot)
                        if nsp is not None and nsp <= cap * 0.75:
                            return self._set_pick(ccy, t)
                return prev
        for t in live[:8]:
            sp = self._atm_spread(rows, t, spot)
            if sp is not None and sp <= cap:
                return self._set_pick(ccy, t)
        return self._set_pick(ccy, live[0] if live else tags[0])

    def _set_pick(self, ccy, tag):
        if _DERIBIT_PICK.get(ccy) != tag:
            _DERIBIT_SINCE[ccy] = time.time()
        _DERIBIT_PICK[ccy] = tag
        _DERIBIT_BAD[ccy] = 0
        return tag

    def option_instrument(self, index_key: str, strike, option_type: str,
                          expiry: str = None):
        """Deribit's name for one contract, e.g. BTC-11SEP26-77000-P.

        The engine says CE and PE; Deribit says C and P. Nearest expiry unless
        one is named, matching how the chain picks its own default.
        """
        meta = INSTRUMENTS[index_key]
        rows = self._chain_rows(index_key)
        if not rows:
            return None
        tag = _deribit_tag(expiry) if expiry else self.pick_expiry(index_key)
        kind = "C" if str(option_type).upper().startswith("C") else "P"
        want = int(strike)
        if not any(r["expiry"] == tag and r["strike"] == want and r["kind"] == kind
                   for r in rows):
            return None
        return f"{meta['deribit_currency']}-{tag}-{want}-{kind}"

    def get_option_chain(self, index_key: str, expiry: str = None):
        """The same shape the NSE and Kite providers return, so the engine does
        not learn that a second kind of chain exists."""
        try:
            rows = self._chain_rows(index_key)
            spot = self.spot(index_key)
        except Exception:
            return None
        if not rows:
            return None
        target = _deribit_tag(expiry) if expiry else self.pick_expiry(index_key)
        by_strike = {}
        for r in rows:
            if r["expiry"] != target:
                continue
            e = by_strike.setdefault(r["strike"], {
                "strike": r["strike"], "call_oi": 0, "put_oi": 0,
                "call_ltp": None, "put_ltp": None})
            # Deribit prices an option in coin; the engine works in the quote
            # currency, the same units as the strike and the spot.
            ltp = (r["mark_coin"] * spot) if r["mark_coin"] is not None else None
            side = "call" if r["kind"] == "C" else "put"
            e[side + "_oi"] = r["oi"]
            e[side + "_ltp"] = ltp
            e[side + "_bid"] = r["bid_coin"] * spot if r.get("bid_coin") else None
            e[side + "_ask"] = r["ask_coin"] * spot if r.get("ask_coin") else None
        strikes = sorted(by_strike.values(), key=lambda x: x["strike"])
        if not strikes:
            return None
        tot_c = sum(x["call_oi"] for x in strikes)
        tot_p = sum(x["put_oi"] for x in strikes)
        return {
            "expiry": str(_deribit_expiry_date(target)),
            "spot": spot,
            "strikes": strikes,
            "pcr": round(tot_p / tot_c, 3) if tot_c else None,
            "max_pain": _compute_max_pain(strikes),
            "top_call_oi_strike": max(strikes, key=lambda x: x["call_oi"])["strike"],
            "top_put_oi_strike": max(strikes, key=lambda x: x["put_oi"])["strike"],
        }


_DERIBIT_OPT = re.compile(r"^([A-Z]+)-(\d{1,2}[A-Z]{3}\d{2})-(\d+)-([CP])$")
_DERIBIT_MONTHS = {m: i + 1 for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}


_DERIBIT_PICK = {}       # currency -> expiry tag currently in use
_DERIBIT_PICK_AT = {}    # currency -> when it was last worked out
_DERIBIT_SINCE = {}      # currency -> when the current pick was chosen
_DERIBIT_BAD = {}        # currency -> checks in a row the pick has been too wide


def _deribit_hours_left(tag):
    """Hours until a Deribit expiry settles (08:00 UTC on the day)."""
    d = _deribit_expiry_date(tag)
    if d == dt.date.max:
        return 1e9
    settle = dt.datetime(d.year, d.month, d.day, 8, 0, tzinfo=dt.timezone.utc)
    return (settle - dt.datetime.now(dt.timezone.utc)).total_seconds() / 3600.0


def _deribit_tag(expiry):
    """Accept either Deribit's tag ("25SEP26") or an ISO date ("2026-09-25").
    Tickets store the ISO form the chain reports; Deribit names use the tag."""
    s = str(expiry)
    try:
        d = dt.date.fromisoformat(s[:10])
    except ValueError:
        return s
    months = {v: k for k, v in _DERIBIT_MONTHS.items()}
    return f"{d.day}{months[d.month]}{d.year % 100:02d}"


def _deribit_expiry_date(tag: str):
    """"25SEP26" -> date(2026, 9, 25). Sorting the raw tag would put 12SEP
    before 5OCT and pick the wrong nearest expiry."""
    m = re.match(r"^(\d{1,2})([A-Z]{3})(\d{2})$", tag)
    if not m:
        return dt.date.max
    return dt.date(2000 + int(m.group(3)), _DERIBIT_MONTHS[m.group(2)], int(m.group(1)))


# =============================================================================
# LIVE STREAMING (Deribit WebSocket)
# =============================================================================
class _WSClient:
    """A minimal RFC6455 client, because the alternatives both cost more.

    autobahn and twisted are installed - kiteconnect brings them - but twisted
    has one global reactor per process and KiteTicker already runs it. Sharing
    it would couple the crypto feed's liveness to the Zerodha ticker's
    lifecycle, which is a subtle failure waiting to happen. This owns nothing
    but its own socket and thread.

    Text frames, continuations and ping/pong are handled; extensions and
    compression are not negotiated, so they cannot arrive.
    """

    def __init__(self, host, path, port=443):
        self.host, self.path, self.port = host, path, port
        self.sock = None
        self._buf = b""

    def connect(self, timeout=15):
        raw = socket.create_connection((self.host, self.port), timeout=timeout)
        # This Python has no system CA bundle wired in - plain
        # create_default_context() fails to verify. requests works because it
        # ships certifi, so use the same store rather than turning verification
        # off, which is the tempting and wrong fix.
        try:
            import certifi
            ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            ctx = ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            (f"GET {self.path} HTTP/1.1\r\nHost: {self.host}\r\n"
             "Upgrade: websocket\r\nConnection: Upgrade\r\n"
             f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
             ).encode())
        hdr = b""
        while b"\r\n\r\n" not in hdr:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed during handshake")
            hdr += chunk
        head, _, rest = hdr.partition(b"\r\n\r\n")
        if b"101" not in head.split(b"\r\n")[0]:
            raise ConnectionError(head.split(b"\r\n")[0].decode(errors="replace"))
        self._buf = rest
        return True

    def send(self, text):
        payload = text.encode()
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x81, 0x80 | n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x81, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
        mask = os.urandom(4)
        self.sock.sendall(head + mask
                          + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _read(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv(self):
        parts = []
        while True:
            b1, b2 = self._read(2)
            fin, op, ln = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._read(8))[0]
            data = self._read(ln) if ln else b""
            if op == 0x9:                                   # ping -> pong
                m = os.urandom(4)
                self.sock.sendall(
                    struct.pack("!BB", 0x8A, 0x80 | len(data)) + m
                    + bytes(c ^ m[i % 4] for i, c in enumerate(data)))
                continue
            if op == 0x8:
                raise ConnectionError("server closed")
            if op == 0xA:
                continue
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class DeribitStreamer:
    """Live index prices and option marks, pushed rather than polled.

    Polling the REST index once a second was smooth enough to watch, but the
    premium - the number a buyer actually pays - only moved when the analysis
    ran. This carries both at the rate Deribit publishes them.

    Marks arrive quoted in the coin. They are converted here using the index
    from the same socket, so the premium and the spot it is derived from can
    never be a second apart.
    """

    HOST, PATH = "www.deribit.com", "/ws/api/v2"
    QUOTES_IN_COIN = True

    def __init__(self):
        self._ws = None
        self._lock = threading.Lock()
        self._index = {}          # "btc_usd" -> price
        self._mark = {}           # instrument -> mark in coin
        self._tick = {}           # instrument -> {mark, bid, ask, last, oi, at}, all in coin
        self._bars = {}           # "btc_usd" -> the 15-minute bar being built
        self._subs = set()
        self._pending = []
        self._stop = threading.Event()
        self.connected = False
        self.last_error = None
        self.last_tick_at = None
        self._id = 0

    # ------------------------------------------------------------------
    def start(self):
        """Connect, and keep trying if that fails.

        A failed first connect used to be final: start() returned False, no
        reader thread was ever launched, and the feed sat with no crypto prices
        for the rest of the process's life. That is exactly what happened when
        the Mac half-woke before the open with its network not yet up - the
        socket failed on a DNS lookup and nothing ever asked again. The reader
        loop already reconnects with backoff and replays subscriptions on
        connect, so it is started either way and simply begins by retrying.
        """
        try:
            self._open()
        except Exception as exc:
            self.last_error = f"connect failed, retrying: {exc}"
            self._ws = None
            self.connected = False
        threading.Thread(target=self._run, daemon=True,
                         name="deribit-ws").start()
        return True

    def _open(self):
        ws = _WSClient(self.HOST, self.PATH)
        ws.connect()
        self._ws = ws
        self.connected = True
        with self._lock:
            chans = sorted(self._subs)
        if chans:
            self._send_subscribe(chans)

    def _send_subscribe(self, channels):
        self._id += 1
        self._ws.send(json.dumps({"jsonrpc": "2.0", "id": self._id,
                                  "method": "public/subscribe",
                                  "params": {"channels": list(channels)}}))

    def subscribe(self, channels):
        """Add channels. Safe before the socket is up: they are replayed on
        connect, which is also what makes a reconnect self-healing."""
        fresh = []
        with self._lock:
            for c in channels:
                if c not in self._subs:
                    self._subs.add(c)
                    fresh.append(c)
        if fresh and self.connected and self._ws is not None:
            try:
                self._send_subscribe(fresh)
            except Exception as exc:
                self.last_error = f"subscribe failed: {exc}"

    def subscribe_index(self, index_name):
        """The shared surface with DeltaStreamer: the index by its own name."""
        self.subscribe([f"deribit_price_index.{index_name}"])

    def subscribe_ticker(self, instrument):
        self.subscribe([f"ticker.{instrument}.100ms"])

    def subscribe_tickers(self, instruments):
        self.subscribe([f"ticker.{i}.100ms" for i in instruments])

    # ------------------------------------------------------------------
    def _run(self):
        backoff = 1.0
        while not self._stop.is_set():
            try:
                if self._ws is None:
                    self._open()
                msg = json.loads(self._ws.recv())
                backoff = 1.0
                if msg.get("method") != "subscription":
                    continue
                params = msg.get("params") or {}
                chan, data = params.get("channel", ""), params.get("data") or {}
                if chan.startswith("deribit_price_index."):
                    name, px = data.get("index_name"), data.get("price")
                    if name and px is not None:
                        px = float(px)
                        # IST is offset from UTC by exactly 22 whole 900-second
                        # blocks, so bucketing on plain epoch time lands on the
                        # same boundaries the candles use.
                        bucket = int(time.time() // 900) * 900
                        with self._lock:
                            self._index[name] = px
                            bar = self._bars.get(name)
                            if bar is None or bar["start"] != bucket:
                                self._bars[name] = {"start": bucket, "o": px,
                                                    "h": px, "l": px, "c": px}
                            else:
                                bar["h"] = max(bar["h"], px)
                                bar["l"] = min(bar["l"], px)
                                bar["c"] = px
                        self.last_tick_at = time.time()
                elif chan.startswith("ticker."):
                    if self.on_ticker(data):
                        self.last_tick_at = time.time()
            except Exception as exc:
                self.last_error = str(exc)
                self.connected = False
                try:
                    if self._ws:
                        self._ws.close()
                except Exception:
                    pass
                self._ws = None
                if self._stop.wait(backoff):
                    return
                backoff = min(backoff * 2, 30.0)

    # ------------------------------------------------------------------
    def index_price(self, index_name):
        with self._lock:
            return self._index.get(index_name)

    def mark_usd(self, instrument, index_name):
        """An option's mark in the quote currency, or None."""
        with self._lock:
            mk = self._mark.get(instrument)
            idx = self._index.get(index_name)
        return None if mk is None or idx is None else mk * idx

    def on_ticker(self, data):
        """One ticker packet. The whole quote is kept, not just the mark: the
        option chain wants the bid, the ask and open interest, and they arrive
        in the same packet. Prices are in the COIN."""
        inst, mk = (data or {}).get("instrument_name"), (data or {}).get("mark_price")
        if not inst or mk is None:
            return False

        def _f(v):
            try:
                return None if v in (None, "") else float(v)
            except (TypeError, ValueError):
                return None
        with self._lock:
            self._mark[inst] = float(mk)
            self._tick[inst] = {"mark": float(mk), "bid": _f(data.get("best_bid_price")),
                                "ask": _f(data.get("best_ask_price")), "last": _f(data.get("last_price")),
                                "oi": _f(data.get("open_interest")), "at": time.time()}
        return True

    def book(self, instrument, max_age=None):
        """One contract's streamed quote in the COIN, or None if it is missing
        or older than max_age seconds."""
        with self._lock:
            b = self._tick.get(instrument)
        if not b:
            return None
        if max_age is not None and time.time() - b["at"] > max_age:
            return None
        return dict(b)

    def forming_bar(self, index_name):
        """The candle being built from live ticks, or None.

        Appending this to the completed candles is what lets the chart's right
        edge move before the bar closes, and what lets EMA, MACD, RSI, VWAP and
        ADX be recomputed on a price that has not finished happening yet.
        """
        with self._lock:
            bar = self._bars.get(index_name)
            return dict(bar) if bar else None

    def age_seconds(self):
        return None if self.last_tick_at is None else time.time() - self.last_tick_at

    def stop(self):
        self._stop.set()
        self.connected = False
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass
        self._ws = None


# =============================================================================
# LIVE STREAMING (Kite WebSocket)
# =============================================================================
# KiteTicker runs on twisted, whose reactor is one per process and is not
# thread-safe. KiteTicker.connect() schedules its socket with reactor.callLater
# and starts the reactor only if it is not already running - so called from
# any other thread once it IS running, the socket goes onto a list the reactor
# thread reads only when something wakes it. A reactor with no socket open and
# no timer pending sleeps in select() with no timeout at all, and callLater
# does not wake it.
#
# That is what happened on 15 Sep. The day's first socket closed before the
# open, the reactor went to sleep, and every socket made after it - the feed's
# own and four watchdog rebuilds from 09:15 - never so much as opened a TCP
# connection. Nothing was logged, because nothing ran. A restart fixed it
# because a new process schedules its first socket before the reactor starts.
#
# reactor.callFromThread is the one call twisted makes safe from another
# thread, and it writes the reactor's wake-up pipe. So the reactor is started
# here, once, and everything that touches a ticker from outside it - connect,
# subscribe, close - is handed over through that.
_REACTOR_LOCK = threading.Lock()
_reactor_thread = None

KITE_ENGINE_RESTART = ("restart the server to get live prices back - "
                       "a restart closes open tickets")


def _run_reactor(ready):
    from twisted.internet import reactor
    reactor.callWhenRunning(ready.set)
    reactor.run(installSignalHandlers=False)   # signals belong to the main thread


def kite_reactor_problem(timeout=2.0, start=False):
    """None while twisted's reactor is running and answering, else what is wrong.

    A reactor that has stopped cannot be started again in the same process -
    twisted forbids it - so anything this returns means no Zerodha socket will
    work until the process is restarted. start=True brings the reactor up if
    nothing has yet; the default only looks, so the operator page asking never
    starts one on a server that has not opened a socket."""
    global _reactor_thread
    from twisted.internet import reactor
    with _REACTOR_LOCK:
        if _reactor_thread is None:
            if not start:
                return None
            ready = threading.Event()
            _reactor_thread = threading.Thread(target=_run_reactor, args=(ready,),
                                               daemon=True, name="kite-reactor")
            _reactor_thread.start()
            if not ready.wait(10):
                return "the Zerodha tick engine did not start"
        thread = _reactor_thread
    if not thread.is_alive() or not reactor.running:
        return "the Zerodha tick engine has stopped"
    if threading.current_thread() is thread:
        return None
    answered = threading.Event()
    reactor.callFromThread(answered.set)
    if not answered.wait(timeout):
        return f"the Zerodha tick engine has not answered for {timeout:g}s"
    return None


def _on_reactor(fn, wait=None):
    """Run fn on the reactor thread, waking it. wait=None hands it over and
    returns; a number blocks up to that long and says whether fn finished.
    fn catches its own exceptions - twisted would only log them, silently."""
    from twisted.internet import reactor
    if _reactor_thread is None or threading.current_thread() is _reactor_thread:
        # No reactor in this process yet, so nothing of twisted's to race -
        # or already on its thread.
        fn()
        return True
    if wait is None:
        reactor.callFromThread(fn)
        return True
    done = threading.Event()

    def run():
        try:
            fn()
        finally:
            done.set()
    reactor.callFromThread(run)
    return done.wait(wait)


class KiteStreamer:
    """Real-time price feed over Zerodha's WebSocket — the same mechanism the
    Kite app itself uses.

    Polling a REST endpoint every N seconds can only ever show you a snapshot
    that is up to N seconds stale, and hammering it faster gets you
    rate-limited. A WebSocket instead PUSHES every tick as the exchange
    publishes it, so prices move continuously and cost nothing extra.

    Ticks arrive on the library's own background thread and are stored in a
    plain dict under a lock. The GUI just reads that dict a few times a
    second — a local memory read, no network — so the numbers on screen
    update smoothly without any polling at all.

    Only prices stream. Indicators are computed from 15-minute candles and
    the option chain comes from REST, so those still refresh on a slower
    timer; they genuinely cannot change faster than their underlying data.
    """

    def __init__(self, api_key: str, access_token: str, bar_seconds: int = 900):
        self.api_key = api_key
        self.access_token = access_token
        self.bar_seconds = bar_seconds   # 900 = the 15-minute candle
        self._prices = {}          # instrument_token -> last traded price
        self._price_at = {}        # instrument_token -> time.time() of ITS last tick (price_age)
        self._bars = {}            # instrument_token -> in-progress candle
        self._change = {}          # instrument_token -> % change vs prev close
        self._lock = threading.Lock()
        self._kws = None
        self._subscribed = set()
        self._quote_tokens = set()
        # FULL mode: open interest and the order book, which QUOTE mode does not
        # carry for an F&O contract - wanted for the option chain's strikes.
        self._full_tokens = set()
        self._orb_latest = {}
        self._orb_watch = None
        self._book = {}            # instrument_token -> {ltp, oi, bid, ask, at}
        self.connected = False
        self.last_error = None
        self.last_tick_at = None   # time.time() of the most recent tick
        self.tick_count = 0

    # ------------------------------------------------------------------
    def start(self):
        """Open the socket. Safe to call once; reconnects are handled by the
        kiteconnect library itself."""
        try:
            from kiteconnect import KiteTicker
        except ImportError as e:
            self.last_error = f"kiteconnect not installed ({e})"
            return False

        # A reactor that cannot run gets a plain answer here, rather than a
        # socket handed back that will never connect.
        problem = kite_reactor_problem(start=True)
        if problem:
            self.last_error = f"{problem} - {KITE_ENGINE_RESTART}"
            return False

        try:
            kws = KiteTicker(self.api_key, self.access_token)
        except Exception as e:
            self.last_error = f"could not create ticker: {e}"
            return False

        def on_ticks(ws, ticks):
            now = time.time()
            # Which 15-minute candle are we inside? IST is offset from UTC by
            # exactly 22 whole 900-second blocks, so bucketing on plain epoch
            # time lands on the same boundaries the exchange uses (09:15,
            # 09:30, 09:45 ...) with no timezone arithmetic needed.
            bucket = int(now // self.bar_seconds) * self.bar_seconds
            with self._lock:
                for t in ticks:
                    tok = t.get("instrument_token")
                    lp = t.get("last_price")
                    if tok is None or lp is None:
                        continue
                    tok = int(tok)
                    lp = float(lp)
                    self._prices[tok] = lp
                    self._price_at[tok] = now
                    # Quote/full mode carries the day's % change directly.
                    # If only LTP mode is active, derive it from the previous
                    # close in the tick's OHLC block when that's present.
                    ch = t.get("change")
                    if ch is None:
                        prev = (t.get("ohlc") or {}).get("close")
                        if prev:
                            try:
                                ch = (lp - float(prev)) / float(prev) * 100.0
                            except (TypeError, ZeroDivisionError):
                                ch = None
                    if ch is not None:
                        self._change[tok] = float(ch)
                    # Build the in-progress candle from the ticks themselves,
                    # so indicators can be recomputed live instead of waiting
                    # for the candle to close and be fetched over REST.
                    bar = self._bars.get(tok)
                    if bar is None or bar["start"] != bucket:
                        self._bars[tok] = {"start": bucket, "o": lp, "h": lp, "l": lp, "c": lp}
                    else:
                        if lp > bar["h"]:
                            bar["h"] = lp
                        if lp < bar["l"]:
                            bar["l"] = lp
                        bar["c"] = lp
                self._record_book(ticks, now)
                self.last_tick_at = now
                self.tick_count += len(ticks)

        def on_connect(ws, response):
            if ws is not self._kws:
                # Stopped, or given up on, before its handshake finished. There
                # was no open socket then for stop() to close, so it closes
                # itself now rather than live on as one of Zerodha's three
                # connections per token.
                try:
                    ws.close()
                except Exception:
                    pass
                return
            self.last_error = None
            with self._lock:
                self._orb_latest.clear()
                self._orb_watch = None
                self._stock_connected_at = time.time()
                self.connected = True
                toks = list(self._subscribed)
                full_toks = [t for t in toks if t in self._full_tokens]
                quote_toks = [t for t in toks
                              if t in self._quote_tokens and t not in self._full_tokens]
                ltp_toks = [t for t in toks
                            if t not in self._quote_tokens and t not in self._full_tokens]
            if toks:
                try:
                    ws.subscribe(toks)
                    if ltp_toks:
                        ws.set_mode(ws.MODE_LTP, ltp_toks)
                    if quote_toks:
                        ws.set_mode(ws.MODE_QUOTE, quote_toks)
                    if full_toks:
                        ws.set_mode(ws.MODE_FULL, full_toks)
                except Exception as e:
                    self.last_error = f"subscribe failed: {e}"

        def on_close(ws, code, reason):
            with self._lock:
                self.connected = False
                self._orb_watch = None
                self._orb_latest.clear()

        def on_error(ws, code, reason):
            on_close(ws, code, reason)
            self.last_error = f"{code}: {reason}"

        kws.on_ticks = on_ticks
        kws.on_connect = on_connect
        kws.on_close = on_close
        kws.on_error = on_error

        self._kws = kws
        failed = []

        def connect():
            try:
                # On the reactor's own thread, where it is already running, so
                # this only schedules the socket - see _on_reactor.
                kws.connect(threaded=True)
            except Exception as e:
                failed.append(e)

        if not _on_reactor(connect, wait=10):
            self._kws = None             # should it connect later, on_connect closes it
            self.last_error = ("the Zerodha tick engine did not take the new socket - "
                               + KITE_ENGINE_RESTART)
            return False
        if failed:
            self._kws = None
            self.last_error = f"connect failed: {failed[0]}"
            return False
        return True

    # ------------------------------------------------------------------
    def subscribe(self, tokens, quote: bool = False, full: bool = False):
        """Add instrument tokens to the feed.

        quote=True asks for QUOTE mode, which includes the day's % change and
        OHLC — needed for the market heat map. LTP mode is lighter and is all
        the index/option tracking needs. full=True asks for FULL mode, the only
        one that carries an F&O contract's open interest and order book - the
        option chain's streamed strikes. A token already in FULL mode is never
        stepped down by a later LTP or QUOTE request for the same contract."""
        tokens = [int(t) for t in tokens if t]
        if not tokens:
            return
        with self._lock:
            fresh = [t for t in tokens if t not in self._subscribed]
            upgrade = [t for t in tokens
                       if full and t in self._subscribed and t not in self._full_tokens]
            self._subscribed.update(tokens)
            if quote:
                self._quote_tokens.update(tokens)
            if full:
                self._full_tokens.update(tokens)
        # The wire goes through the reactor thread, like everything else that
        # touches the ticker - which also orders it against on_connect, since
        # that runs there too. connect() returns before the socket is open, and
        # on_connect used to be able to read _subscribed a moment before these
        # tokens landed in it, leaving them unsubscribed silently and for good.
        # Now a send that arrives before the socket is open is skipped, and
        # on_connect's replay already holds the tokens in their modes; one that
        # arrives after goes straight out. A send that fails is safe as well:
        # the tokens stay in _subscribed and the next on_connect replays them.
        kws = self._kws
        if kws is None or not (fresh or upgrade):
            return

        def send():
            # A real ticker's ws stays None until its socket opens.
            if kws is not self._kws or (hasattr(kws, "ws") and kws.ws is None):
                return
            try:
                if fresh:
                    kws.subscribe(fresh)
                    if full:
                        kws.set_mode(kws.MODE_FULL, fresh)
                    else:
                        kws.set_mode(kws.MODE_QUOTE if quote else kws.MODE_LTP, fresh)
                if upgrade:
                    kws.set_mode(kws.MODE_FULL, upgrade)
            except Exception as e:
                self.last_error = f"subscribe failed: {e}"
        _on_reactor(send)

    def _record_book(self, ticks, now):
        """Keep the latest price, open interest and best bid/ask of every
        FULL-mode token. Called from on_ticks with the lock already held."""
        for t in ticks:
            tok = t.get("instrument_token")
            if tok is None or int(tok) not in self._full_tokens:
                continue
            tok = int(tok)
            # ORB alone needs the ordered observations between feed polls.
            # Keep the trade timestamp separate from packet receipt. A depth
            # refresh may carry an old last price even on a healthy socket.
            if self.connected:
                obs = (tok, now, t.get("last_trade_time"), t.get("last_price"))
                self._orb_latest[tok] = obs
                watch = self._orb_watch
                if watch is not None and watch[0] == tok:
                    if len(watch[2]) >= 512:
                        self._orb_watch = None   # overflow breaks observation continuity
                    else:
                        watch[2].append(obs)
            b = self._book.get(tok) or {}
            if t.get("last_price") is not None:
                b["ltp"] = float(t["last_price"])
            if t.get("oi") is not None:
                b["oi"] = int(t["oi"])
            if t.get("depth"):
                b["bid"], b["ask"] = _best_bid_ask(t["depth"])
                b["depth_bid_qty"], b["depth_ask_qty"] = _depth_qty(t["depth"])
            # The traded side, for the bot's order-flow reading: the day's
            # volume-weighted price, volume, and the quantity waiting to buy
            # and to sell across the whole book.
            for src, dst, kind in (("average_traded_price", "vwap", float),
                                   ("volume_traded", "volume", int),
                                   ("total_buy_quantity", "buy_qty", int),
                                   ("total_sell_quantity", "sell_qty", int),
                                   ("oi_day_high", "oi_high", int),
                                   ("oi_day_low", "oi_low", int)):
                if t.get(src) is not None:
                    b[dst] = kind(t[src])
            prev = (t.get("ohlc") or {}).get("close")
            if prev:
                b["prev_close"] = float(prev)
            b["at"] = now
            self._book[tok] = b

    def orb_begin(self, token):
        """Arm a single paper watch atomically with its entry observation."""
        with self._lock:
            latest = self._orb_latest.get(token)
            if (not self.connected or token not in self._full_tokens or not latest
                    or latest[1] <= self._stock_connected_at):
                raise ValueError("No current full quote")
            self._orb_watch = (token, self._stock_connected_at, [])
            return self._orb_watch, latest

    def orb_drain(self, watch):
        with self._lock:
            if (not self.connected or self._orb_watch is not watch or
                    watch[1] != self._stock_connected_at or watch[0] not in self._full_tokens):
                raise ValueError("Paper watch interrupted")
            batch = watch[2][:]
            watch[2].clear()
            return batch

    def book(self, token, max_age=None):
        """Latest streamed price, OI, best bid/ask and order flow (vwap, volume,
        buy_qty/sell_qty, depth_bid_qty/depth_ask_qty, prev_close) of a
        FULL-mode token, or None when nothing has arrived - or when it is
        older than max_age."""
        if token is None:
            return None
        with self._lock:
            b = self._book.get(int(token))
            b = dict(b) if b else None
        if b is None or (max_age is not None and time.time() - b.get("at", 0) > max_age):
            return None
        return b

    def price(self, token):
        """Latest streamed price for a token, or None if no tick yet."""
        if token is None:
            return None
        with self._lock:
            return self._prices.get(int(token))

    def stock_tick(self, token):
        """Only ticks received on the current connection."""
        with self._lock:
            at = self._price_at.get(token)
            if self.connected and at and at > getattr(self, "_stock_connected_at", float("inf")):
                return token, self._prices.get(token), at

    def chart_snapshot(self, token):
        """Read one index tick and its candle atomically. at is socket receipt time."""
        if token is None:
            return None
        token = int(token)
        with self._lock:
            at = self._price_at.get(token)
            if at is None:
                return None
            return {"at": at, "price": self._prices.get(token),
                    "bar": dict(self._bars.get(token) or {})}

    def price_age(self, token):
        """Seconds since this token's OWN last tick, or None before its first - a token's last price can sit in
        _prices long after its stream moved on (feeds._fresh_premium)."""
        if token is None:
            return None
        with self._lock:
            at = self._price_at.get(int(token))
        return None if at is None else time.time() - at

    def change_pct(self, token):
        """Day's % change for a token, or None if not seen yet."""
        if token is None:
            return None
        with self._lock:
            return self._change.get(int(token))

    def forming_bar(self, token):
        """The candle currently being built from live ticks:
        {start (epoch), o, h, l, c}. None until a tick has arrived.

        Appending this to the completed candles fetched over REST is what
        lets EMA/MACD/RSI/ADX/VWAP move continuously — the same way a
        charting platform updates an indicator before the bar closes."""
        if token is None:
            return None
        with self._lock:
            bar = self._bars.get(int(token))
            return dict(bar) if bar else None

    def age_seconds(self):
        """How long since the last tick — used to show whether the feed is
        genuinely live or has quietly gone stale."""
        if self.last_tick_at is None:
            return None
        return time.time() - self.last_tick_at

    def stop(self):
        """Close the socket and stop the library retrying it, on the reactor
        thread. A socket still mid-handshake has nothing to close yet; letting
        go of _kws first is what makes on_connect close it when it arrives."""
        self.connected = False
        kws, self._kws = self._kws, None
        if kws is None:
            return

        def close():
            try:
                kws.close()              # stop_retry, then the close handshake
            except Exception:
                pass
        try:
            _on_reactor(close)
        except Exception:
            pass
