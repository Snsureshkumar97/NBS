"""
config.py
----------
Central place for instrument definitions and settings. Edit strike step /
lot sizes here if the exchange changes them.
"""

import os


def _read_dotenv_file(path: str) -> None:
    """Load one .env file into os.environ. Does NOT override a variable
    you've already set for real in your shell (a manual `export` always
    wins), and never overrides a value an earlier file already supplied."""
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                # An EMPTY variable must not count as "already set". A stray
                # `export KITE_API_KEY=` in a shell profile — or any launcher
                # that passes blanks through — would otherwise silently shadow
                # the saved credentials, and the tool would insist it had no
                # API key while the key sat right there in the file.
                if key and not os.environ.get(key):
                    os.environ[key] = value
    except OSError:
        pass


_home_config_dir_cache = {}     # TRADING_TOOL_HOME override string -> resolved dir


def home_config_dir() -> str:
    """A folder that survives every future download of this tool.

    Storing .env beside the code was a mistake. You unzip a new copy into a
    new folder each time the tool is updated, which strands the old .env in
    the previous folder — so the tool asks for your API key again, and again,
    and it looks like it never remembers anything.

    Anything kept here is found by every copy of the tool, forever, no matter
    where you unzip it or which directory you launch from. Same reasoning as
    the trade log, and for the same reason: the things you'd hate to lose must
    not live next to code you replace.

    Memoized per TRADING_TOOL_HOME value once resolved. This is on
    accounts.py's own hot path (_path(), called from _load() on every single
    request) and used to redo os.makedirs()+os.chmod() every time even
    though the directory does not move while that override stays the same -
    real filesystem syscalls, made worse by running under accounts._lock, the
    same global lock session_user(), session_market(), get_user() and
    account_summary() all take on every request. Under enough concurrent
    traffic (30 Sep 2026: several accounts' crypto feeds ticking at once)
    that queued 210+ of 226 threads behind it - the same shape of slowdown
    as the 29 Sep session-lock incident, this time from a syscall under the
    lock rather than a JSON re-parse. Keyed by the override rather than one
    unconditional slot so a process that changes TRADING_TOOL_HOME mid-run
    (market_bot_test.py switches it and switches it back) still gets a
    correct, freshly-verified answer for each value, not a stale one.
    """
    # On a host like Render the home directory is wiped on every deploy, so
    # accounts and broker tokens have to live on a mounted disk instead.
    # TRADING_TOOL_HOME points at it. Unset — which is every desktop install —
    # behaves exactly as before.
    override = os.environ.get("TRADING_TOOL_HOME", "").strip()
    cached = _home_config_dir_cache.get(override)
    if cached is not None:
        return cached
    if override:
        try:
            os.makedirs(override, exist_ok=True)
            try:
                os.chmod(override, 0o700)      # it holds credentials
            except OSError:
                pass
            _home_config_dir_cache[override] = override
            return override
        except OSError:
            pass
    try:
        d = os.path.join(os.path.expanduser("~"), ".trading-tool")
        os.makedirs(d, exist_ok=True)
        try:
            os.chmod(d, 0o700)      # it holds credentials
        except OSError:
            pass
        _home_config_dir_cache[override] = d
        return d
    except OSError:
        return os.path.dirname(os.path.abspath(__file__))


def dotenv_search_paths() -> list:
    """Every location we look for a .env file, in priority order.

    The home folder is checked LAST so an explicit .env you drop beside the
    code (or in the folder you launched from) still wins — useful for running
    two configurations — while the home copy is the one that quietly keeps
    working across upgrades.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(os.getcwd(), ".env"),          # where you launched from
        os.path.join(here, ".env"),                 # next to the code itself
        os.path.join(home_config_dir(), ".env"),    # survives every re-download
    ]
    seen, out = set(), []
    for p in candidates:
        rp = os.path.realpath(p)
        if rp not in seen:
            seen.add(rp)
            out.append(p)
    return out


def _load_dotenv() -> None:
    """Tiny built-in .env loader (no extra dependency) — so the access
    token that kite_login_helper.py saves gets picked up automatically the
    next time you run gui.py/main.py, even in a brand-new terminal window
    where you haven't re-typed `export ...`."""
    for path in dotenv_search_paths():
        if os.path.exists(path):
            _read_dotenv_file(path)


_load_dotenv()

# ---------------------------------------------------------------------------
# Instrument definitions
# ---------------------------------------------------------------------------
INSTRUMENTS = {
    "NIFTY": {
        "yahoo_ticker": "^NSEI",
        "nse_symbol": "NIFTY",          # used for NSE option-chain-indices API
        "kite_exchange": "NSE",
        "kite_tradingsymbol": "NIFTY 50",
        "market": "nse_index",
        "strike_step": 50,
        "lot_size": 65,                 # Zerodha's instrument list, checked 17 Sep 2026 (was 75)
        "has_free_option_chain": True,
    },
    "BANKNIFTY": {
        "yahoo_ticker": "^NSEBANK",
        "nse_symbol": "BANKNIFTY",
        "kite_exchange": "NSE",
        "kite_tradingsymbol": "NIFTY BANK",
        "market": "nse_index",
        "strike_step": 100,
        "lot_size": 30,                  # verify current lot size on Zerodha before trading
        "has_free_option_chain": True,
        "supertrend_mult": 3.0,          # wider band — matches supertrend_trail_study.py / the
                                          # GitHub strategy comparison's own verified Bank Nifty config
    },
    "SENSEX": {
        "yahoo_ticker": "^BSESN",
        "nse_symbol": None,              # no free public BSE option-chain API
        "kite_exchange": "BSE",
        "kite_tradingsymbol": "SENSEX",
        "market": "nse_index",
        "strike_step": 100,
        "lot_size": 20,                   # verify current lot size on Zerodha before trading
        "has_free_option_chain": False,
    },
    # Added 7 Oct 2026 on paper (the user, after index_candidates_study.py: "add midcap i will check paper trades").
    # It beat Bank Nifty in both periods on 3 years - but its options are thin (~5k lots a day at the money against
    # Bank Nifty's ~110k) and its edge is gone by 0.75% slippage a side. LIVE ORDERS ALLOWED from 11 Oct 2026 (the
    # user: "can you add live trades for midcpnifty as well") - in live_orders.INDICES, its switch OFF until turned on.
    # Still kept out of the AI desk (AI_DESK_SKIP). Monthly options only. Lot and strike step from Kite's instrument
    # list, 7 Oct 2026.
    "MIDCPNIFTY": {
        "yahoo_ticker": "NIFTY_MID_SELECT.NS",
        "nse_symbol": "MIDCPNIFTY",       # the options' underlying name on NFO
        "kite_exchange": "NSE",
        "kite_tradingsymbol": "NIFTY MID SELECT",
        "market": "nse_index",
        "strike_step": 25,
        "lot_size": 120,
        "has_free_option_chain": False,
    },
    # ---- crypto -----------------------------------------------------------
    # Priced and charted off Deribit, which carries the perpetual for candles,
    # a published index for spot, and the only BTC/ETH option chain with enough
    # open interest to compute a PCR from. Binance would have been the obvious
    # source for candles and is geo-blocked from here, which is why this is one
    # venue rather than two.
    #
    # lot_size is 1 because a Deribit option contract IS one coin, so "lots" and
    # "contracts" are the same number - unlike an index, where a lot is 65.
    "BTC": {
        "yahoo_ticker": "BTC-USD",
        "nse_symbol": None,
        "kite_exchange": None,
        "kite_tradingsymbol": None,
        "market": "crypto",
        # Delta Exchange India since 20 Sep 2026 (the user's choice): the
        # venue the live orders go through, so a ticket and a real order are
        # the same contract. Prices are in dollars per 1 BTC of underlying and
        # one contract is 0.001 BTC - so lot_size is 0.001 and "lots" are
        # contracts. The Deribit names stay for the provider that came before.
        "provider": "delta",
        "delta_perpetual": "BTCUSD",
        "delta_index": ".DEXBTUSD",
        "delta_asset": "BTC",
        "deribit_instrument": "BTC-PERPETUAL",
        "deribit_index": "btc_usd",
        "deribit_currency": "BTC",
        "quote_ccy": "USD",
        # Delta lists strikes 200 and 400 apart near the money; the engine's
        # suggested strike is snapped to a listed one (signal_engine).
        "strike_step": 400,
        "lot_size": 0.001,
        "qty_step": 1,
        "lot_choices": [10, 25, 50, 100, 250, 500],
        "settle_hour_utc": 12,               # its options settle at 12:00 UTC (17:30 IST)
        # Taker flow (taker_flow.py) is read on the perpetual's prints, in
        # contracts of this many BTC. Bitcoin only: gold's perpetual is thin.
        "taker_flow": True, "flow_unit_per_contract": 0.001,
        "has_free_option_chain": False,
    },
    # Gold, from Delta Exchange India - added 21 Sep 2026 at the user's request,
    # PAPER ONLY (no real order is ever sent for it: delta_orders.INDICES is
    # BTC alone). It is XAUT, Tether's tokenised gold (about one troy ounce),
    # priced ~ $4,370: a perpetual (XAUTUSD, for candles), the .DEXAUTUSD index,
    # and dollar-settled European options in daily/weekly expiries, $10 apart
    # near the money. Three differences from Bitcoin drive the settings here:
    #   * its at-the-money spreads are 5.8-7.8% (Bitcoin's 1-2.7%), so it has its
    #     own limit, max_spread_pct 8 - the price of trading it is the spread,
    #     and paper entries do not pay it, so paper results will flatter it;
    #   * its options settle at 16:00 UTC (21:30 IST), not 12:00;
    #   * a contract is 0.001 XAUT, worth ~ $0.017 of premium - so a "lot" here is
    #     100 contracts (0.1 XAUT, ~ $1.74 of premium), which makes the same lots
    #     selector (10..500) mean a comparable amount of money as Bitcoin's.
    #     contracts_per_lot carries that for the page; lot_size is the money
    #     multiplier per lot, as everywhere else.
    "GOLD": {
        # Its own ADX entry gate, 25 (the user, 3 Oct 2026: "gold do it 25") - BTC and the
        # Indian indices stay at 20. exness_adx_study.py on Exness gold: 25 was the best
        # in-sample with the 2h breakeven in place; without it (live for crypto since 3 Oct)
        # 20 did better held-out (+151,687 vs +91,793 per lot) - both profitable in both
        # periods. Read through config.vote_overrides().
        "vote_overrides": {"adx": 25},
        # SWITCHED OFF on 22 Sep 2026 at the user's request ("remove gold, I am
        # losing on that market"). Everything else here is kept exactly as it was
        # so that turning it back on is this one line - `enabled` is read by
        # instruments_in(), which is what every market, feed, desk and page asks.
        "enabled": False,
        "yahoo_ticker": "GC=F",
        "nse_symbol": None,
        "kite_exchange": None,
        "kite_tradingsymbol": None,
        "market": "crypto",
        "provider": "delta",
        "delta_perpetual": "XAUTUSD",
        "delta_index": ".DEXAUTUSD",
        "delta_asset": "XAUT",
        "quote_ccy": "USD",
        "strike_step": 10,
        "lot_size": 0.1,
        "contracts_per_lot": 100,
        "qty_step": 1,
        "settle_hour_utc": 16,
        "max_spread_pct": 8.0,
        "has_free_option_chain": False,
    },
}

# ---------------------------------------------------------------------------
# Signal engine settings
# ---------------------------------------------------------------------------
EMA_FAST = 20
EMA_SLOW = 50

# The daily-candle moving average signal_engine.compute_daily_trend() reads -
# asked for by the user on 22 Sep 2026 as a second, genuinely different
# timeframe from EMA_FAST/EMA_SLOW above, which only ever see today's 15-min
# chop. 50 daily candles is about ten trading weeks, one of the two most
# commonly watched moving-average lengths (with 200) and, unlike EMA_FAST/
# EMA_SLOW, unbacktested - it feeds signal_checks.py's non-gating checklist,
# not a vote the rule engine's bias math counts (see that module's own note
# on why checks it cannot validate inform the AI desk rather than gate entries).
DAILY_MA_PERIOD = 50

# How many calendar days of 15-minute candles the live feed fetches for the
# Indian indices on each analysis pass. It was Zerodha's default of five: on
# Tue 15 Sep 2026, after a weekend and a Monday holiday, that left 50 candles -
# fewer than the 55 the indicators warn at (EMA_SLOW + 5), so the 50-candle EMA
# was computed on 50 candles, and fewer than the 60 the per-second live
# recompute needs, so it skipped every second and the page only moved once a
# pass. Fifteen calendar days is at least eight sessions across any holiday
# break in the NSE calendar - about 190 candles - so both always have enough.
INTRADAY_LOOKBACK_DAYS = 15
RSI_LENGTH = 14
RSI_BULL_MIN = 50
RSI_BEAR_MAX = 50
RSI_OVERBOUGHT = 75
RSI_OVERSOLD = 25
ATR_LENGTH = 14

# MACD (momentum) — replaces Supertrend as a scoring vote. Supertrend and
# the EMA20/50 trend check are both fundamentally "is price above/below a
# moving reference," so they were nearly always agreeing with each other —
# counting that agreement as "2 independent votes" overstated confidence.
# MACD's histogram measures whether momentum is accelerating/decelerating,
# which is a genuinely different signal and can diverge from raw trend
# near turning points.
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9

# ADX — trend-STRENGTH gate (not a vote). Below this, the market is
# considered too choppy/directionless to trade even if every scoring
# indicator happens to agree on a side — that "agreement" is much more
# likely to whipsaw when ADX is low. Common convention: <20 weak/no trend,
# 20-25 developing, 25+ trending. Kept at the more permissive end (20) so
# this filters out only clearly range-bound conditions, not every quiet day.
ADX_LENGTH = 14
# How many candles ADX averages its directional reading (DX) over; +DI/-DI stay
# over ADX_LENGTH. None is Wilder's ADX (DX over ADX_LENGTH too).
# 3 from 17 Sep 2026, at the user's choice, after trend_speed_study.py (pre-
# declared; live rules otherwise; per lot after costs; first two years | held-out):
#   ADX(14), DX over 14   +573,879 PF 1.14 DD 196k | +207,933 PF 1.07 DD 426k
#   DX over 3 (this)      +691,171 PF 1.17 DD 170k | +250,536 PF 1.09 DD 301k
# More money on fewer trades with a shallower worst drawdown in both periods. Most
# of the gain is Bank Nifty losing less; on Nifty + Sensex alone it makes slightly
# less (-15k | -12k) with a shallower drawdown. Prompted by that morning: Nifty
# rallied from the open while ADX(14) sat at 12.6-15.5; DX over 3 cleared 20 on
# the 09:45 candle. Also used by the trend-day range expansion, as tested.
# Per market. Tested on the three Indian indices only: BTC keeps Wilder's ADX
# (None) until it has been measured with it - a rule is not switched onto a
# market it was never tested on.
# 6 from 14 Oct 2026, the user's choice ("yes switch to 6 and restart") after
# adx_speed_sweep_study.py, on the rules as they run from 15 Oct (T3 exit, steps at
# the candle close, T1-exit re-entry, the room from the day's range alone). Sensex +
# Midcap, per lot after costs, first two years | held-out:
#   DX over 3 (until now)  +489,948 PF 1.34 DD 38k | +204,688 PF 1.25 DD 49k
#   DX over 6 (this)       +649,069 PF 1.47 DD 37k | +320,345 PF 1.42 DD 32k
# Sensex on 5-minute candles +210,022 | +109,993 against +199,733 | +63,091. Every
# speed from 4 to 10 beat 3 in both periods (12 and 14 fell back): 3 was the edge of
# a plateau, 6 its middle. Chosen after the sweep (its pre-declared rule, about 7,
# kept 3) - the whole 4-10 band is what makes it more than a lucky point.
# BACK TO 3 the same evening, 14 Oct 2026 - the user: "make the adx gate as before fast adx for all and reset back
# to its original". The 6 figures above stay on record (adx_speed_sweep_study.py); 3 is what runs.
ADX_DX_SMOOTHING = {"nse_index": 3, "crypto": None}


def adx_dx_smoothing(index_key=None):
    """ADX_DX_SMOOTHING for this instrument's market. No key means the default
    market - the desktop app and main.py's single-index runs, which are NSE."""
    market = (INSTRUMENTS.get(index_key) or {}).get("market") if index_key else None
    return ADX_DX_SMOOTHING.get(market or DEFAULT_MARKET)
ADX_TREND_THRESHOLD = 20

# ---------------------------------------------------------------------------
# "STRONG DOWNTREND" while the day is FLAT — the displacement check
# ---------------------------------------------------------------------------
# The market-trend headline used to be built from ADX (strength) and the EMA
# stack (direction) alone. Neither of those asks the obvious question: has price
# actually GONE anywhere?
#
# It can't, and that produced a genuinely silly reading, seen live: BankNifty
# labelled STRONG DOWNTREND with a day move of -7.55 points, or -0.01%. ADX is
# a lagging 14-bar average — a real move can finish, price can flatten, and ADX
# stays elevated for hours afterwards. The panel was even printing "momentum
# fading" beside it, which is the same fact said quietly.
#
# So the label now also measures how far price has NET travelled over the ADX
# window, in ATR units so it means the same thing on Nifty and BankNifty. Under
# TREND_MIN_DISPLACEMENT_ATR the market gets called what it is — going nowhere —
# no matter what ADX says. Between that and the STRONG figure it can be a trend,
# but not a strong one.
TREND_MIN_DISPLACEMENT_ATR = 1.0     # below this over 14 bars: not a trend at all
TREND_STRONG_DISPLACEMENT_ATR = 2.0  # below this: at most MODERATE

# 3-tier index-level targets, in units of ATR. SL is single-tier.
# Still used as the FALLBACK model (see SWING_LOOKBACK below) for when no
# clear recent swing point exists to anchor a structural stop to.
TARGET_ATR_MULTS = [0.75, 1.5, 2.5]   # T1, T2, T3
SL_ATR_MULT = 0.75

# Swing-based stop-loss: the PRIMARY model. Stop-loss is placed just beyond
# the lowest low / highest high of the last SWING_LOOKBACK candles (a
# simple, robust proxy for "the nearest real support/resistance"), with a
# small ATR buffer so price doesn't get stopped out by sitting exactly on
# the pivot. Falls back to the ATR-multiple model above only if that recent
# swing point is on the wrong side of the current spot (e.g. right after a
# sharp move, when there's no usable recent low/high yet).
# ---------------------------------------------------------------------------
# TREND-DAY RANGE EXPANSION
# ---------------------------------------------------------------------------
# "How much of a normal day's range is left" is one of the three limits on how
# far the market can still travel. Measured plainly — average prior daily range
# minus what today has used — it is a decent estimate on an average day and a
# systematic UNDER-estimate on a trending one, because a trend day is by
# definition a range-expansion day.
#
# That failure mode is the worst possible one: the tool goes blindest on
# exactly the days worth trading, vetoing unanimous signals for "no room" while
# the market runs. Seen live on BankNifty with ADX 30.9 and a -5 of 5 score.
#
# So the typical range is scaled up according to how strong the trend is.
# Read as: at ADX >= 35, expect a normal day's range to be exceeded by 2x.
# Run `python3 backtest.py --measure-expansion` to check these against real
# history for your indices rather than taking them on faith.
TREND_RANGE_EXPANSION = True
RANGE_EXPANSION_BY_ADX = [(35, 2.0), (25, 1.6), (20, 1.25), (0, 1.0)]


def range_expansion(adx):
    """Multiplier on the typical daily range, given current trend strength."""
    if not TREND_RANGE_EXPANSION or adx is None:
        return 1.0
    for threshold, mult in RANGE_EXPANSION_BY_ADX:
        if adx >= threshold:
            return mult
    return 1.0


# ---------------------------------------------------------------------------
# How WIDE the stop is allowed to get
# ---------------------------------------------------------------------------
# The stop is anchored to the last swing high/low, which is the right idea:
# it puts the stop where the chart actually turned. But in a fast move that
# swing can be a very long way off — 480 points on BankNifty, seen live — and
# there was no upper bound at all.
#
# That matters twice over. A stop 4x ATR away is not a stop anyone would
# actually take intraday, AND it is the denominator of the reward:risk test,
# so an over-wide stop can veto a perfectly good trade on its own.
#
# Beyond this multiple of ATR the swing is treated as unusable and the stop is
# placed here instead. MIN_RISK_ATR_MULT below is the same idea at the other
# end — too close is as bad as too far.
MAX_RISK_ATR_MULT = 2.0

SWING_LOOKBACK = 12
SL_BUFFER_ATR_MULT = 0.15

# If the nearest swing point happens to sit unrealistically close to entry,
# the resulting risk (R) is tiny and the R-multiple targets below stretch
# out to unrealistic distances. Floor the risk at this many ATRs so a
# too-close swing point falls back to the ATR-based stop instead (same
# fallback path used when there's no usable swing point at all).
MIN_RISK_ATR_MULT = 0.5

# Once the stop-loss is set (swing-based or ATR-fallback), targets are
# defined as multiples of the ACTUAL risk (entry-to-stop distance) rather
# than a fixed ATR distance independent of where the stop is. This keeps
# reward:risk coherent — T2 is always exactly a 2R target, whatever the
# stop distance worked out to be that trade.
RR_MULTS = [1.0, 2.0, 3.0]   # T1, T2, T3 as multiples of risk (R)

# ---------------------------------------------------------------------------
# How targets are chosen
# ---------------------------------------------------------------------------
#   "market" (default) — targets are built from how far the market can
#       REALISTICALLY travel before the session ends, measured three ways:
#       the option market's own expected move (the ATM straddle price), the
#       heaviest open-interest strikes acting as walls, and how much of a
#       normal day's range is still unused. The tightest limit wins, and the
#       three targets are placed inside that reachable distance. If there
#       isn't enough room to make the trade worthwhile, it says so instead
#       of printing targets the market has no chance of reaching.
#   "risk" — the older model: targets are fixed multiples of the stop
#       distance (RR_MULTS above). Simple and always produces numbers, but
#       those numbers are not connected to anything the market is doing.
TARGET_MODE = "market"

# Where the three targets sit inside the reachable distance. T3 sits at the
# realistic limit; T1 and T2 are partial exits on the way there.
REACH_FRACTIONS = [0.4, 0.7, 1.0]

# The room-to-run check needs option-chain data (the ATM straddle for the
# expected move, and the OI walls). When the chain is missing — NSE hiccups,
# a Kite session that has not warmed up, an index with no chain published yet
# — that check simply cannot run.
#
# The old behaviour was to fall through and issue the ticket anyway, with
# targets built from a multiple of the stop instead. That is exactly the
# trade nobody checked: of six stop-outs in the reviewed log, five came from
# tickets issued while the chain was unavailable. A target chosen without
# knowing whether the market can reach it is a guess wearing a number.
#
# True  = no chain, no ticket. Say why, and wait for the chain to come back.
# False = old behaviour (issue anyway on risk-multiple targets).
REQUIRE_REACHABILITY = True

# Which palette the window starts in: "dark" or "light".
# Both were validated the same way — see theme.py and validate_palette.py.
# Switch it live with the half-moon icon at the bottom of the left rail.
THEME = "dark"

# How many lots/contracts the selector offers, and what a fresh ticket
# defaults to. Drives the rupee figures on the tool's own ticket and, once
# live orders are switched on for an index, the real Zerodha order quantity -
# funds_check() (live_orders.py) still refuses any single order the account
# cannot actually cover, independently of this cap.
#
# Whatever is selected when a ticket is issued is frozen INTO that ticket, so
# changing the selector mid-session cannot retroactively rewrite what an
# already-open trade is sized at.
#
# Raised 5 -> 50 on 1 Oct 2026 at the user's request. Indian indices only:
# crypto (BTC, GOLD) names its own lot_choices in INSTRUMENTS and never
# falls through to this cap - see config.lot_choices().
DEFAULT_LOTS = 1
MAX_LOTS = 50



# ---------------------------------------------------------------------------
# DAILY LIMITS — the two rules that stop a good day being handed back
# ---------------------------------------------------------------------------
#
# Stop taking NEW trades once this many have run all the way to T3 today.
# Signals keep being shown and explained; the tool just stops issuing tickets.
#
# The reasoning: the edge here is thin (measured at roughly break-even after
# costs), so results are dominated by variance. Two full winners is a good day
# pulled out of a thin edge, and continuing to trade after it has no positive
# expectancy to draw on — it just gives the day's profit more chances to leave.
# Anything already OPEN is untouched; this only blocks new entries.
#
# ---- the master switch -----------------------------------------------------
# False = no daily caps at all. Every qualifying signal becomes a ticket,
#         however many that turns out to be. The quality gates below (chain
#         data, room-to-run, the opening window) still apply — those decide
#         whether a trade is WORTH taking, which is a different question from
#         how many you have already had.
# True  = the two caps underneath are enforced.
#
# Flip it on screen with the "Daily limits" tick box; this is only the value
# it starts with.
DAILY_LIMITS_ON = False

# 0 disables the limit.
DAILY_TARGET_WINS = 2

# A hard ceiling on tickets issued per day, whatever the outcomes. This is the
# over-trading brake proper: the win limit only engages once you are winning,
# and a run of small losses can otherwise churn all session.
#
# 0 disables the limit.
MAX_TRADES_PER_DAY = 4

# ---------------------------------------------------------------------------
# INTRADAY VOLUME PROFILE — what VWAP is weighted by on an index
# ---------------------------------------------------------------------------
# An index has no volume of its own, so the VWAP vote used to be computed on
# nothing (see indicators.vwap). This is the average share of a session's
# volume each 15-minute slot carries in the Nifty near-month future, 52 full
# sessions from 1 Jul to 10 Sep 2026, via Zerodha's historical API; mean = 1.
# Bank Nifty's and Sensex's futures show the same U-shape (correlation 0.98
# and 0.91), so one profile serves all three. Live, the near-month future's
# actual volume is attached to the index candles and this only fills the bar
# that is still forming. Re-measure it once a year or so - the shape is
# structural (heavy open, quiet lunch, closing pick-up) and moves slowly.
INTRADAY_VOLUME_PROFILE = {
    "09:15": 3.68, "09:30": 1.74, "09:45": 1.28, "10:00": 1.11, "10:15": 1.10,
    "10:30": 0.94, "10:45": 0.74, "11:00": 0.86, "11:15": 0.68, "11:30": 0.67,
    "11:45": 0.64, "12:00": 0.79, "12:15": 0.68, "12:30": 0.83, "12:45": 0.75,
    "13:00": 0.65, "13:15": 0.57, "13:30": 0.69, "13:45": 0.69, "14:00": 0.65,
    "14:15": 0.81, "14:30": 0.75, "14:45": 0.88, "15:00": 1.21, "15:15": 1.65,
    "15:30": 0.97,
}

# ---------------------------------------------------------------------------
# ACCOUNT RISK — sizing from the account, not from a lots dropdown
# ---------------------------------------------------------------------------
# The first thing a professional asks of any setup is "what does one trade
# risk, as a share of the account?" The answer used to be nowhere on screen:
# lots were picked from a dropdown, so the same signal risked 0.5% of one
# account and 6% of another without either person being told.
#
# Enter your trading capital on the signal card and the tool shows, for every
# signal and every open ticket, the money between entry and stop, what share
# of the account that is, and how many lots fit inside RISK_PER_TRADE_PCT.
# Nothing is enforced on the lots you pick - and they are what a live order
# uses, where live orders are switched on - but the number is in front of you
# before you do.
#
# The daily loss limit IS enforced on tickets: once today's closed trades have
# lost DAILY_LOSS_LIMIT_R full-risk trades' worth of capital (3 x 1% = 3% at
# the default), no new tickets that day. Only active
# once a capital figure is entered, since a percentage of nothing is nothing.
#
# Why it is not tied to DAILY_LIMITS_ON: those caps shape how much you trade;
# this one bounds how much a bad day can cost, and has no business being off
# by default once you have told the tool how big the account is.
#
# pro_study.py tested a "stop after two losing trades" rule on real expiries:
# it lifted the held-out year by about ₹62k per lot and cut its worst drawdown
# by ₹27k, but cost ₹95k in-sample - so it is kept as a limit on the downside,
# not sold as an edge. Expressed in R so it scales with the risk you choose.
RISK_PER_TRADE_PCT = 1.0
RISK_PCT_CHOICES = (0.5, 1.0, 1.5, 2.0)
DAILY_LOSS_LIMIT_R = 3
# Markets whose daily loss limit counts each instrument's OWN closed trades. On the crypto market BTC and
# gold are separate rules on separate instruments: one BTC stop at 0.25 lot (~$175) was past the whole
# $120 limit ($2,000 at 2%) and held gold's SELL for the rest of the day (the user, 5 Oct 2026: "remove
# btc loss and let gold take the trade"). Now BTC's loss stops BTC; gold answers to its own. The Indian
# indices keep one limit for the day across all three (not listed here).
DAILY_LOSS_LIMIT_PER_INSTRUMENT = ("crypto",)
# Markets with NO daily loss limit. The Indian indices since 7 Oct 2026 - the user, after three stops tripped it at
# 10:18: "does indian market have loss limit remove it because if there is room no recover the loss it can". (Their
# capital box left the screen on 25 Sep, but the figure stored behind it kept the limit on, unseen: Rs 2,00,000 at
# 2% = Rs 12,000, tripped by two PAPER losses.) Crypto keeps its per-instrument limit. The live-order hard cap
# (live_orders.MAX_ENTRIES_PER_DAY) and the AI desk's own entry caps are separate and unchanged.
DAILY_LOSS_LIMIT_OFF = ("nse_index",)
# Instruments the AI desk does not ask the model about. Midcap Select, added PAPER-ONLY on 7 Oct 2026 for the user to watch
# the rule tickets: every AI entry question is a model call billed to the user's key, so it stays out until asked for.
AI_DESK_SKIP = ("MIDCPNIFTY",)

# ONLY THE RULES ON THE INDIAN INDICES (the user, 4 Nov 2026: "just remove all the strategies in indian market and keep
# our current rule"). True: every Indian index runs the tool's own rules at the nearest expiry - no Trend Rider, TradingView
# rating, Camarilla or big candle tickets, no far expiry, no levels check - and none of them is offered in Trade settings.
# An account's saved choices for them are ignored, not erased. The vote rule and trades a day stay the account's. The
# strategy files stay because the studies import them; crypto is untouched. False puts all of it back. For the record,
# what the user was told first: honest_retest.py (six years, per lot, to 15 Aug 2025 / held out, the nearest expiry) has
# the rules at -696,430 / -188,741, and the rating with the levels + the big candle at +182,678 / +140,522.
INDIAN_RULES_ONLY = True

# Which SYSTEM trades each Indian index (the user, 7 Oct 2026: "so apply for which index best apply for that"). "rules"
# = the tool's own engine; "trend_rider" = trend_rider.py, the pasted Structural Trend Rider. Chosen per index on the
# Dashboard (TicketBook.system_for); these are the starting choices, from mix_study.py's per-index 3-year results
# (in-sample / held-out per lot, the tool vs the Trend Rider at 2.75R): Nifty 154,936 / 30,386 vs 180,232 / 69,814;
# Bank Nifty 172,293 / -5,376 vs 147,747 / 23,664; Sensex 110,280 / 100,217 vs 190,961 / 54,879; Midcap 141,945 /
# 86,451 vs 95,338 / -8,054. Picking per index from those same figures flatters the result - a starting point to watch.
SYSTEMS = ("rules", "trend_rider", "tv_rating", "camarilla")
SYSTEM_DEFAULTS = {"NIFTY": "trend_rider", "BANKNIFTY": "trend_rider", "SENSEX": "rules", "MIDCPNIFTY": "rules"}
# A system offered on only some indices: "tv_rating" (tv_rating.py - TradingView's Technical Ratings for the entry, the
# Trend Rider's exit; the user, 13 Oct 2026, "okay" to building it after tv_ratings_study.py) only where it measured
# better than the Trend Rider in both periods: Nifty +267,670 / +143,011 vs +157,331 / +70,163, Bank Nifty +181,285 /
# +76,234 vs +118,299 / +50,859 (per lot after costs, first two years / held-out), with a deeper worst drop. Sensex
# was mixed and Midcap worse, so it is not offered there. No index starts on it (SYSTEM_DEFAULTS): the user picks it.
# "camarilla" (camarilla.py - the Camarilla H4/L4 breakout; the user, 22 Oct 2026, "yes build camarilla for sensex") only on
# Sensex, the one index where it beat the tool's own system and held up (indian_strategies_robustness.py: +215,988 /
# +75,447 per lot against the rules' +78,098 / +55,603, better in 5 of 7 half-years and at double slippage, with a
# deeper Monte Carlo worst drop). Not a default: the user picks it.
# 28 Oct 2026, honest_retest.py (stops filled honestly, six years, per lot, to 15 Aug 2025 / held out): the rating makes
# money on all four - Nifty +372,208 / +134,754, Bank Nifty +451,200 / +33,674, Sensex +384,473 / +85,684, Midcap
# +50,998 / +103,763 - where the rules are about break-even; the user: "switch all four to tv rating". Offered on all four.
SYSTEM_INDICES = {"tv_rating": ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"), "camarilla": ("SENSEX",)}
# EVERY VOTE MUST AGREE before a rules ticket on an Indian index (the user, 21 Oct 2026, after the live Nifty and Sensex
# calls bought at 09:22 on MACD, RSI and VWAP with Trend and PCR not voting stopped out: "i want all 7 votes for the
# trade" - the Signal page's seven rows; the ADX gate and room to run already had to pass). "all": Trend, MACD, RSI and
# VWAP all vote the trade's way, and PCR too when it votes (VOTES_WHEN_CAST below). "tested": the rule the 3-year
# studies measure, 3 agreeing and at most 1 against (strictness()). Each account sets it per index in Trade settings
# (TicketBook.votes_rule_for); this is the default. A hold at the ticket (tickets._votes_hold), not a change to the
# reading: the analysis, the Signal page's votes and every backtest are untouched - and PCR has no history, so "all"
# cannot be backtested. all_votes_study.py measured the nearest testable form (Trend, MACD, RSI, VWAP all agreeing) on
# Nifty + Sensex + Midcap, per lot: +168,522 / +69,903 against the tested rule's +348,446 / +194,328, better in none of
# 7 half-years - told to the user before they chose it. Only the rules system: the Trend Rider and the TradingView
# rating keep their own entry rule.
VOTES_RULE_CHOICES = ("all", "tested")
VOTES_RULE_DEFAULT = "all"
VOTES_ALL_NAMES = ("Trend", "MACD", "RSI", "VWAP")
# PCR, the exception (the user, 21 Oct 2026 evening: "if PCR vote does make difference we can make as an exception just
# to show when it counts"): it votes only outside 0.80-1.20, which is rare, so under "all" it counts only when it votes -
# against the trade it holds it, neutral or missing it does not.
VOTES_WHEN_CAST = ("PCR",)

# The seller limit (room capped at the heaviest option-seller level, 21 Oct 2026; oi_room_study.py: not proven) was a
# switch in Trade settings until the user removed it on 26 Oct 2026 ("remove the seller limit in trade settings").

# THE BIG CANDLE (big_candle.py; the user, 26 Oct 2026: "add the big candle in our rules with live orders"): the day's
# first 15-minute candle with a body of at least k x ATR(14) that closes at a new day high (a call) or low (a put), from
# the 09:45 close to the 14:30 close, one a day; stop at the candle's other end, one target at target_r x the risk - the
# "K1.5 end 2R" of big_candle_robustness.py / big_candle_6y_study.py, which held up ADDED to the rules (Nifty, Bank
# Nifty, Sensex). One of the index's own tickets when nothing is open (TicketBook.consider_big_candle) - live orders
# follow it like any ticket; switched on per index in Trade settings, off unless the user turns it on.
BIG_CANDLE = {"k": 1.5, "target_r": 2.0, "first_close": (9, 45), "last_close": (14, 30)}
BIG_CANDLE_CHOICES = ("off", "on")
BIG_CANDLE_DEFAULT = "off"

# THE NIFTY OPENING RANGE BREAKOUT, ON PAPER (orb_paper.py; the user, 5 Dec 2026: "build nifty orb on paper and
# restart", after orb_sweep_study.py). Exactly the setting that passed there for Nifty: the range is the first
# range_min minutes (09:15-10:15); the first 15-minute candle from the 10:15 one that CLOSES beyond it, up to the
# last_close close - a call above, a put below; only on a WIDE day (the range, as a share of the previous adr_days
# days' average daily range, at least the median of the previous width_days days' same share); stop at the breakout
# candle's other end; no target - out at `exit`; one a day. Its own paper book (orb_trades.csv), one lot, NO listener:
# never a real order, never the index's slot. safety_r only puts the ticket's one required target out of reach (50 x
# the risk) - the exit is the stop or `exit`, as tested. Always on for the indices listed, paper only.
ORB_PAPER = {"indices": ("NIFTY",), "range_min": 60, "last_close": (15, 0), "exit": (15, 15), "adr_days": 20,
             "width_days": 60, "safety_r": 50.0, "history_days": 150}

# WHICH EXPIRY A TICKET BUYS on an Indian index (the user, 28 Oct 2026: "build it, off by default, paper only").
# expiry_study.py: with option prices corrected to real ones (pricing.py) every system made more the further out the
# expiry - at least 14 days to run turned the weekly indices from losing to making money in both periods - but the
# real price evidence that far out is thin (record_options.py keeps every expiry within 35 days from 29 Oct). "far":
# the at-the-money contract of the first expiry at least FAR_EXPIRY_DAYS calendar days out, bought instead of the
# nearest; the signal (and its chain: votes, room, sellers) is unchanged. Per account and index in Trade settings,
# "nearest" unless the user picks it. PAPER ONLY: live_orders places no real order for a far-expiry ticket while
# FAR_EXPIRY_LIVE_ORDERS is False.
# YESTERDAY'S LEVELS IN THE WAY (levels.py; the user, 28 Oct 2026: "yes build it"). "on": a ticket on that index is held
# when yesterday's high, low or a floor pivot lies closer than LEVELS_ROOM_R x the trade's risk in the trade's direction
# (the TradingView rating, the Trend Rider and the rules; not the big candle, never tested with it). sr_study.py: the
# TradingView rating -69 -> +46 a trade over five years, +33 -> +193 the year after, at 1.5x. Per account and index in
# Trade settings, "off" unless the user turns it on. It only ever holds a ticket - it never places one.
# ONE TRADE A DAY PER INDEX (oneperday_study.py; the user, 29 Oct 2026: "yes add the one trade a day switch"). "one":
# once a ticket has opened on that index today (any system, the big candle too; the trade log is read, so a restart
# forgets nothing), the next waits until tomorrow. The day's first trade is the better one: at the nearest expiry the
# TradingView rating -69 -> -1 a trade over five years, +33 -> +123 the year after; on the recorder's real prices the
# rating with the levels + the big candle -2,996 -> +21,816. Per account and index in Trade settings; "any" unless the
# user picks it. It only ever holds a ticket.
DAY_TRADES_CHOICES = ("any", "one")
DAY_TRADES_DEFAULT = "any"

LEVELS_CHOICES = ("off", "on")
LEVELS_DEFAULT = "off"
LEVELS_ROOM_R = 1.5

EXPIRY_CHOICES = ("nearest", "far")
EXPIRY_DEFAULT = "nearest"
FAR_EXPIRY_DAYS = 14
FAR_EXPIRY_LIVE_ORDERS = False

# The Trend Rider's settings: the middle of the block of settings that beat the tool's own system in both test periods
# (trend_rider_sweep.py: 12 of 60, stop on the last 5-6 candles x 2.5-3.0R x ADX 18-20).
TREND_RIDER = {"adx_min": 20.0, "swing": 5, "target_r": 2.75}

# THE STOP STEPS UP NEAR A TARGET, per system (the user, 8 Oct 2026: "after it getting close to t2 make stop loss as t1" and
# "when it get close to t3 make stop loss at t2 if it reach t3 it will exit if not it will touch the t2 stop loss in
# profit"). Each step: (share of the way from the entry to `toward`, the target it is measured to, the target the stop
# moves to) - once, and only ever tightening. The Trend Rider's own T1/T2/T3 are a third, two thirds and all of its
# 2.75R target. trend_rider_t1_study.py: Nifty + Bank Nifty, per lot after costs, 5-minute candles - 90%/90% +9,797
# in-sample, +21,051 held-out against the plain Trend Rider (+329,283 / +93,981); "near" read as T2 itself or 80% also
# better in both periods, and on 15-minute candles too. The tool's own rules need none: their stop already moves to T1
# AT T1 (earlier than near T2) and they exit at T2.
NEAR_TARGET_STEPS = {"trend_rider": [(0.9, "T2", "T1"), (0.9, "T3", "T2")]}

# THE TREND RIDER'S EXIT. "ladder": the near-target steps above, nothing else moves. "rules": the rules' own exit -
# the stop to T1 when T1 is touched and to T2 when T2 is, each once that 15-minute candle has closed
# (STEP_STOP_AT_CANDLE_CLOSE), the Supertrend trail after T1 and the 2-hour breakeven; out at T3 (2.75 x the risk) as
# before. The user, 13 Oct 2026, chose "rules" after trend_rider_rules_stop_study.py: Nifty + Bank Nifty, per lot after
# costs, first two years / held-out - ladder +339,081 / +115,033, rules +275,631 / +121,022: about the same held-out
# profit with a much smaller worst drop (63,489 -> 42,588) and worst single day (-32,218 -> -13,522), but 63,450 less in
# the first two years - a steadier ride, not more money. "ladder" puts back what ran 8-13 Oct.
TREND_RIDER_EXIT = "rules"

# How a live Zerodha entry is priced (live_orders.py). "ltp_buffer" (unchanged, the default): one limit at the live price
# + 2%, which fills at the ask. "mid_chase": start at the middle of the best bid and ask, step toward the ask every 5 s,
# never above that same limit, cancelled at 20 s as before - may save part of the spread, may miss a fast entry. The
# user, 6 Oct 2026: "yes build the mid price entry". Bid and ask are logged on every entry in both modes
# (<trades.csv>.live.fills.jsonl), so the two can be compared on real fills.
ENTRY_PRICE_MODE = "ltp_buffer"

# No NEW tickets before this time, whatever the signal says. 09:15-09:20 is
# the opening auction settling: spreads are wide, the first 15m candle barely
# exists, and every indicator is reading a bar with almost nothing in it.
# Signals are still shown during this window — only entry is held.
NO_NEW_TRADES_BEFORE = (9, 20)

# ---------------------------------------------------------------------------
# THE TRADING SESSION
# ---------------------------------------------------------------------------
# Defined here, once, because it used to be defined twice — main.py and
# signal_engine.py each carried their own copy, and when NSE moved the close
# only one of them would have been found and fixed. The other decides how much
# trading time is left today, which feeds reachability and therefore the
# reward-to-risk gate, so a stale copy there is not cosmetic.
#
# 15:40, not 15:30: NSE extended EQUITY DERIVATIVES to 15:40 on 3 August 2026,
# so derivatives traders can react to the Closing Auction Session (15:15-15:35)
# that now sets the cash market's closing price. The cash market still ends at
# 15:30. This tool trades index options, so 15:40 is the number that applies.
MARKET_OPEN_TIME = (9, 15)
MARKET_CLOSE_TIME = (15, 40)

# When the index stops being a live price.
#
# NSE's Closing Auction Session, in force since 3 August 2026, pulls every
# F&O-eligible stock out of continuous trading at 15:15. All fifty Nifty
# constituents are in the auction from that moment, so no trade prints and
# the index simply stops: it holds one value to the paise until the auction
# matches and the closing prices publish around 15:35.
#
# The options carry on trading until 15:40, and this is the trap. For those
# twenty-five minutes the premium moves while the index behind it is a
# photograph, so every reading taken from the index - RSI, MACD, ADX, VWAP,
# trend, the market map - is frozen too, and nothing about the screen says so.
# A signal computed then is built on a dead input and priced on a live one.
CAS_START_TIME = (15, 15)


# ---------------------------------------------------------------------------
# Market profiles
#
# Everything above describes one market: an NSE index, 09:15 to 15:40, shut at
# weekends and on a published holiday list, with a closing auction near the end.
# All of that was global, which was fine while every instrument was an NSE
# index and wrong the moment one is not. A market is a property of the
# instrument now, and the session rules are looked up per instrument rather
# than assumed.
# ---------------------------------------------------------------------------
# Delta Exchange India holds every balance in rupees and converts at ONE fixed rate,
# whatever the market does: "The USD-INR rate on the platform is fixed at 85"
# (guides.delta.exchange/delta-exchange-india-user-guide/account-setup/usd-inr-rate).
# Its contracts are quoted and settled in dollars and its API answers in dollars,
# but its own screens show the wallet in rupees - so the tool shows both.
DELTA_USD_INR = 85.0


def usd_to_inr(usd):
    """The rupee figure Delta India shows for a dollar amount (its fixed rate)."""
    return None if usd is None else round(float(usd) * DELTA_USD_INR, 2)


MARKETS = {
    "nse_index": {
        "label": "NSE / BSE index",
        "currency": "INR",
        "market_provider": "kite",
        "always_open": False,
        "weekends": False,
        "holidays": True,          # consult the NSE calendar in main.py
        "open": MARKET_OPEN_TIME,
        "close": MARKET_CLOSE_TIME,
        "cas": CAS_START_TIME,
    },
    "crypto": {
        # No open, no close, no weekend, no holiday and no closing auction.
        # Every session rule below simply does not apply, which is the whole
        # reason a market had to stop being a global.
        "label": "crypto, 24/7",
        "currency": "USD",
        "market_provider": "delta",
        "always_open": True,
        "weekends": True,
        "holidays": False,
        "open": None,
        "close": None,
        "cas": None,
    },
}

DEFAULT_MARKET = "nse_index"


# ---------------------------------------------------------------------------
# WHERE BITCOIN AND GOLD COME FROM - "exness" since 3 Oct 2026, "delta" before.
# ---------------------------------------------------------------------------
# The user, 3 Oct 2026: "i want exness ... bitcoin and gold from exness and all the
# data should be from exness not delta exchange if something is not available remove
# it". Exness is reached through MetaApi (exness_provider.py; METAAPI_TOKEN,
# METAAPI_ACCOUNT_ID and METAAPI_REGION in the server's .env) on a DEMO account, and
# it is a CFD broker: BTCUSD and XAUUSD themselves, bought or sold, with NO options -
# so no option chain, Greeks, contract charts, option seller, Delta order flow or
# Delta orders. A ticket on a CFD follows the instrument's own price (index targets,
# index stop - the engine's no-chain path, the one exness_adx_study.py backtested) and
# its P&L is dollars: the move x lot_size x lots, less the spread paid (tickets.py).
# Paper only: nothing here can place an Exness order.
#
# Exness's own units: one BTCUSD lot is 1 BTC, one XAUUSD lot is 100 troy ounces, the
# smallest order 0.01 lot. Gold comes back on with it (it was switched off on 22 Sep
# 2026 while it traded as XAUT options on Delta) at its own ADX gate of 25.
#
# Rolling back is this one word: "delta" restores every Delta setting above untouched -
# here, or NBS_CRYPTO_VENUE=delta in the environment (which is also how the Delta tests
# keep checking the Delta path).
CRYPTO_VENUE = (os.environ.get("NBS_CRYPTO_VENUE") or "exness").strip().lower()

_EXNESS_INSTRUMENTS = {
    "BTC": {"provider": "exness", "exness_symbol": "BTCUSD", "cfd": True,
            "lot_size": 1.0, "qty_step": 0.01, "lot_choices": [0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1],
            "taker_flow": False, "contracts_per_lot": None, "max_spread_pct": None},
    "GOLD": {"enabled": True, "provider": "exness", "exness_symbol": "XAUUSD", "cfd": True,
             "lot_size": 100.0, "qty_step": 0.01,
             "taker_flow": False, "contracts_per_lot": None, "max_spread_pct": None},
}

if CRYPTO_VENUE == "exness":
    for _k, _over in _EXNESS_INSTRUMENTS.items():
        INSTRUMENTS[_k].update(_over)
    MARKETS["crypto"].update(market_provider="exness", label="Exness: Bitcoin + gold, 24/7")


# A CFD whose last real tick is older than this is a closed market (tickets._closed_hold):
# gold stops from Friday night to Sunday night and pauses daily. Ten minutes - longer than
# any quiet spell in an open market, far shorter than any closure.
CFD_STALE_QUOTE_S = 600


# A CFD's own exit plan (cfd_tick_study.py - the exits judged on Exness's REAL ticks, 3 Oct 2026).
# Not listed = the engine's own ladder (T1 moves the stop up, the Supertrend trail, the exit at
# EXIT_AT_TARGET). {"plain_r": 3.0} = ONE target at 3 x the stop distance and nothing in between:
# no T1 step and no trail - the stop stays where it was set until the target or the stop (or the
# reversal exit) ends the trade. The entry gates still read the market-reach ladder, so exactly
# the signals the study tested qualify.
#
# 5R for both, 3 Oct 2026 - the user: "use the best strategy that works in exness". On 3 years of
# Exness's REAL ticks, after the spread and the overnight swap ($ per lot; in-sample / held-out):
#   GOLD  today's ladder   +20,906 / -28,813     plain 5R  +56,790 / +63,541 (PF 1.13 / 1.09)
#         every plain target 2.5R-6R was profitable in both periods; 5R the peak (6R falls away).
#   BTC   today's ladder   -59,118 /  +5,623     plain 5R  -20,876 / +10,687
#         better than today in BOTH periods, but still a LOSS in-sample: no exit tested makes the
#         Bitcoin signals profitable on Exness. Same plan as gold so the two read alike.
# Closer targets win more often (T1 0.3R / T2 0.6R: 76%) and LOSE more: the small wins do not pay
# for the losses and the spread. The candle backtests said otherwise only because they let T1 and
# the T2 exit both happen inside one 15-minute bar (cfd_tick_check.py).
# 1:1 since 6 Oct 2026 (the user: "room to run with risk reward back to 1:1" -> "One target at 1:1"): one target at the
# stop's own distance. Was 5x since 3 Oct (cfd_tick_study.py).
CFD_EXIT_PLAN = {"BTC": {"plain_r": 1.0}, "GOLD": {"plain_r": 1.0}}

# The ENTRY RULE per Exness instrument (cfd_rules.py; cfd_vote_search.py, 4 Oct 2026 - the user chose
# the "accuracy-first" rule for both). When set, it replaces the engine's own call AND exit for that
# instrument: decided once on each closed 15-minute candle, one target at target_r x the stop,
# the stop at stop_atr x ATR(14), nothing moved on the way. Real-tick results, after spread and swap:
#   BTC   in-sample 59% won +77,886 / held-out 59% won +18,644 (per BTC)
#   GOLD  in-sample 62% won +108,722 / held-out 59% won +47,774 (per lot) - LESS held-out profit than
#         the 5R exit it replaces (+79,344): the user chose the higher win rate knowing it.
# Not listed = the engine and CFD_EXIT_PLAN, as before.
#
# BTC REPLACED 4 Oct 2026 - a FORWARD TEST on the demo account (the user: "run the forward test on demo
# with RSI-2"). The candle rule above failed a coin-flip check: the same bars with the direction by coin
# flip did as well in the held-out year 1 time in 5, and over EVERY one of its signals it lost -$25 per
# BTC in-sample. cfd_strict_search.py (chosen on every signal, 10 finalists fixed before the held-out
# year, against 2,000 coin flips): NOTHING passed; the closest family was RSI-2, and this is its #1,
# ranked before the held-out year was looked at - RSI(2) at an extreme WITH the 200-candle trend (buy a
# sharp dip above the SMA200, sell a sharp spike below it), the stochastic agreeing; stop 3 x ATR,
# target 1 x the stop. Real ticks, spread, swap, one at a time (per BTC):
#   in-sample 656 trades, 55% won, +33,017 (+$50 a trade);  held-out 384 trades, 53% won, +22,498
#   (+$59 a trade) - coin flips did as well 4.6% of the time: NOT PROVEN. ~30 trades a month at ~$900
#   per trade either way, so a few months of results cannot prove it either (~1,000 trades would);
#   what they can show is whether the real fills match the test and whether it is plainly failing.
#
# SWITCHED the same day to the 87% version (the user: "you didnt find anything that can make the win rate
# above 80% even it can give only one target to exit" -> "yes switch to the 87% version"). Close targets
# (cfd_outcomes.py --close) through the same strict search, only exits winning 80%+ in-sample: nothing
# passed; the closest of every search so far is RSI-2 with ADX >= 25 (a strong trend), stop 3 x ATR, ONE
# target at 0.2 x the stop (per BTC, real ticks, spread, swap, one at a time):
#   in-sample 1,213 trades, 87% won, +24,271, PF 1.18;  held-out 759 trades, 87% won, +25,122, PF 1.33
#   coin flips did as well 1.2% of the time (the bar was 0.5%): NOT PROVEN. ~55 trades a month (7 on the
#   busiest day). Random entries win 80%+ at targets this close too, and LOSE after the spread: a loss
#   costs ~6 wins and ~86% is needed to break even - the edge is about a point of win rate.
#
# AND the spread check (cfd_rsi2_loss_study.py, the user: "look for the why loss and work on that how to reduce
# that and make profits with the high win rate"): losses do not cluster in any market condition (11-15% lost in
# every bucket), and cutting them by time, break-even or a tighter stop always cost more winners than it saved.
# The one change better in BOTH periods: no trade when Exness's spread is 20% or more of the (small) target -
# quiet moments, where the spread eats the win. Picked on in-sample only (1 of 3 candidates), then: in-sample
# 994 trades 87% +25,363; held-out 741 trades 87% +25,473; coin flips as good 1.0% (that check's bar 1.7%).
# Still better in both when every trade is charged the demo account's own $10 spread (the archive has $7 since
# mid-2026): +25,729 / +25,228 vs +24,096 / +24,546. At $10, it skips while ATR is under ~$83.
#
# REMOVED 6 Oct 2026 - the user: "for the crypto market votes i want to remove them and add EMA 20/50 vwap macd and adx
# gate above 25 only these and room to run with risk reward back to 1:1" (chose "switch now", backtest after). BTC and
# gold go back to the engine: the Trend vote (price and EMA 20 against EMA 50), MACD and VWAP, all three agreeing
# (VOTE_OVERRIDES["crypto"] drops RSI), ADX 25 or more, the room-to-run check with reward:risk at least 1:1
# (MIN_REWARD_RISK_T3["crypto"]), out at one target at 1:1 (CFD_EXIT_PLAN). The rules are kept below, unused, for a
# rollback: CFD_RULES = CFD_RULES_RETIRED.
#
# GOLD SINCE 14 OCT 2026 - the user, after crypto_tv_ratings_study.py: "change gold to trading view moving averages".
# TradingView's own Technical Ratings strategy on its 15 moving-average votes (cfd_rules._apply_tv, tv_rating.ratings):
# Strong Buy -> buy, Strong Sell -> sell, at a 15-minute close with nothing open; stop 3 x ATR; once 5 x ATR in profit
# the stop trails 2 x ATR behind the best price; an opposite Strong reading reverses; no wait after an exit; 24 hours at
# most; a far target - 30 x ATR until 14 Oct 2026, then 10 x ATR (below). On Exness's real ticks, per gold lot
# after spread and swap, first two years / held-out: +48,403 / +145,212 (worst drop 29,508 / 74,577) against the engine
# it replaces -30,347 / -33,445 - but its first-two-years profit was the buys in gold's rally (its sells lost 21,560);
# in the held-out year both sides made money. No coin-flip test. BTC stays on the engine.
# The target 10 x ATR from 14 Oct 2026 evening (was 30), the user: "switch to 10 atr and restart", after
# gold_tp_study.py - per gold lot, first two years / held-out: 30 x ATR +48,403 / +145,212, 10 x ATR +49,499 / +156,633
# (about level - most trades end on an opposite reading or the trail); 3 and 5 x ATR lost, 8 x ATR mixed.
# The target 3 x ATR - 1:1 with the 3 x ATR stop - from 15 Oct 2026, the user: "i want to make gold target 1:1 risk and
# reward", told first what gold_tp_study.py measured for exactly this (3 x ATR, the trail unchanged), per gold lot:
# +2,174 / +55,620 against 10 x ATR's +49,499 / +156,633 - still a profit, much smaller. The trail (from 5 x ATR) now
# never starts: the target closes the trade first. BTC's TradingView MA option keeps 10 x ATR (CRYPTO_SYSTEMS).
CFD_RULES = {
    "GOLD": {"label": "TradingView MA rating", "kind": "tv_rating", "basis": "ma",
             "stop_atr": 3.0, "trail_atr": (5.0, 2.0), "target_atr": 3.0},
}
CFD_RULES_RETIRED = {
    "BTC": {"label": "RSI-2 bounce (87%)", "votes": ["rsi2"], "filters": ["adx25"],
            "stop_atr": 3.0, "target_r": 0.2, "max_spread_share": 0.2,
            "forward_test": {"since": "2026-10-04", "trades_a_month": 50, "win": "87%", "per_trade": 30,
                             "luck_pct": 1.0,
                             # The record the guard keeps starts after the 4 Oct empty-ticket fix (c13f93a,
                             # ~15:56 IST) - the trades before it were other rules or that bug.
                             "since_ts": "2026-10-04T16:00:00+05:30",
                             # exness_orders._guard: live orders OFF (never on) when the demo's own record is
                             # clearly worse than the 3-year test - a win rate a working 87% rule would show
                             # less than 1% of the time (after 20 trades), or a drawdown 1.5 x the test's
                             # worst (7,358 per BTC, cfd_risk_overlay_study.py).
                             "guard": {"expect_win": 0.87, "p_floor": 0.01, "min_trades": 20,
                                       "max_dd_per_btc": 11037.0}}},
    "GOLD": {"label": "Trend + momentum rule", "votes": ["d1_trend", "h1_trend", "roc12"],
             "filters": ["adx_rising", "vol_rising"], "stop_atr": 3.0, "target_r": 0.75},
}


def cfd_rule(index_key):
    """This CFD's entry rule (CFD_RULES), or None - never for anything not a CFD."""
    return (globals().get("CFD_RULES") or {}).get(index_key) if is_cfd(index_key) else None


# EACH CRYPTO INSTRUMENT'S STRATEGY, chosen per account on the Dashboard's System selector (the user, 14 Oct 2026: "in
# trade setting add a drop down to change the startegy for crypt also"). "engine" is no rule: the tool's own votes
# (VOTE_OVERRIDES["crypto"]: Trend EMA 20/50, MACD, VWAP, ADX 25) and its 1:1 exit (CFD_EXIT_PLAN). The others are
# cfd_rules.py entry rules. An account that has not chosen gets what CFD_RULES says (BTC: the engine; gold: TradingView's
# MA rating) - nothing changes until someone picks. Their 3-year results on Exness's real ticks after spread and swap,
# per BTC / per gold lot, first two years / held-out:
#   BTC   engine -34,831 / -3,057 (crypto_engine_votes_study)   RSI-2 bounce +25,729 / +25,228 (the retired rule, $10
#         spread floor)   TradingView MA rating -59,602 / -15,806 (crypto_tv_ratings_study, MAs only, 30 x ATR target)
#   GOLD  TradingView MA rating +2,174 / +55,620 at 1:1 (3 x ATR, live from 15 Oct; +49,499 / +156,633 at 10 x ATR -
#         gold_tp_study)   engine -30,347 / -33,445   gold trend rule +108,722 / +47,774 (the retired rule)
# A rule offered here never carries the retired BTC rule's forward-test guard (it would switch live orders off on a
# record that started on 4 Oct under other rules).
_TV_MA = CFD_RULES["GOLD"]
CRYPTO_SYSTEMS = {
    "BTC": {"engine": None,
            "rsi2": {k: v for k, v in CFD_RULES_RETIRED["BTC"].items() if k != "forward_test"},
            "tv_ma": dict(_TV_MA, target_atr=10.0)},      # BTC keeps the far target; gold went 1:1 on 15 Oct
    "GOLD": {"tv_ma": _TV_MA, "engine": None, "gold_trend": CFD_RULES_RETIRED["GOLD"]},
}
CRYPTO_SYSTEM_LABELS = {"engine": "Tool votes (EMA, MACD, VWAP)", "tv_ma": "TradingView MA rating",
                        "rsi2": "RSI-2 bounce", "gold_trend": "Gold trend rule"}


def crypto_default_system(index_key):
    """The system a crypto instrument runs for an account that has not chosen: the one CFD_RULES names."""
    plan = cfd_rule(index_key)
    for k, v in (CRYPTO_SYSTEMS.get(index_key) or {}).items():
        if v is plan or (v is not None and plan is not None and v.get("label") == plan.get("label")):
            return k
    return "engine"


def cfd_plan(index_key, system):
    """The entry rule for this crypto instrument under `system` (CRYPTO_SYSTEMS), or None (the engine / unknown)."""
    return (CRYPTO_SYSTEMS.get(index_key) or {}).get(system) if is_cfd(index_key) else None


# The longest a CFD ticket is held, in minutes - 24 hours, the limit every Exness study walked with
# (96 fifteen-minute bars); closed at the market then (tickets._check_price). 0 = no limit.
CFD_MAX_HOLD_MINUTES = 24 * 60


def cfd_exit_plan(index_key):
    """This CFD's exit plan, or None for the engine's own ladder (and for anything not a CFD)."""
    return (globals().get("CFD_EXIT_PLAN") or {}).get(index_key) if is_cfd(index_key) else None


def is_cfd(index_key):
    """True for an instrument traded as a CFD (Exness): no options, the ticket is the
    instrument itself, bought (CE) or sold (PE)."""
    return bool((INSTRUMENTS.get(index_key) or {}).get("cfd"))


# Crypto is off unless asked for. It is a different venue, a different
# currency and a different session, and an operator who wants three Indian
# indices should not silently acquire two more instruments and a dependency on
# a foreign exchange's uptime because the code gained the ability.
ENABLE_CRYPTO = os.environ.get("ENABLE_CRYPTO", "").lower() in ("1", "true", "yes", "on")


def instruments_in(market):
    """The instrument keys trading in one market, in declaration order."""
    return [k for k, v in INSTRUMENTS.items()
            if v.get("market", DEFAULT_MARKET) == market
            and v.get("enabled", True)
            and (market != "crypto" or ENABLE_CRYPTO)]


def lot_choices(market=None):
    """The quantities the lots / contracts selector offers for one market.

    Whole lots for index options. For a venue that trades fractions, the
    fractions up to one contract, then whole contracts up to MAX_LOTS - so a
    small account can size down to the exchange minimum and a large one is not
    stuck clicking 0.1 fifty times.
    """
    listed = [v["lot_choices"] for v in INSTRUMENTS.values()
              if v.get("market", DEFAULT_MARKET) == (market or DEFAULT_MARKET) and v.get("lot_choices")]
    if listed:
        return [float(x) for x in listed[0]]      # a venue that names its own sizes (Delta: contracts)
    steps = [v.get("qty_step", 1) for v in INSTRUMENTS.values()
             if v.get("market", DEFAULT_MARKET) == (market or DEFAULT_MARKET)]
    step = min(steps) if steps else 1
    top = int(globals().get("MAX_LOTS", 5))
    if step >= 1:
        return [float(i) for i in range(1, top + 1)]
    n = int(round(1 / step))
    fr = [round(i * step, 4) for i in range(1, n + 1)]
    return fr + [float(i) for i in range(2, top + 1)]


def crypto_index(name):
    """The streamed index symbol of a crypto instrument on its provider:
    Delta's ".DEXBTUSD", Deribit's "btc_usd", or - on Exness, whose streamer is
    keyed by the tool's own instrument key - "BTC" / "GOLD" itself."""
    m = INSTRUMENTS.get(name) or {}
    if m.get("provider") == "exness":
        return name
    return m.get("delta_index") if m.get("provider") == "delta" else m.get("deribit_index")


def crypto_settle_time(name):
    """When a crypto option settles on its expiry day, in IST. Delta names its
    own hour per instrument (Bitcoin 12:00 UTC = 17:30 IST, gold 16:00 UTC =
    21:30 IST); Deribit settled at 08:00 UTC (13:30 IST)."""
    import datetime as _dt
    m = INSTRUMENTS.get(name) or {}
    if m.get("provider") != "delta":
        return _dt.time(13, 30)
    minutes = int(m.get("settle_hour_utc", 12)) * 60 + 330          # UTC -> IST is +5:30
    return _dt.time((minutes // 60) % 24, minutes % 60)


def max_spread_pct(index_key=None):
    """The widest bid-ask spread, in % of the mid, a ticket may open on: the
    instrument's own max_spread_pct when it has one (gold, whose spreads are
    5-8%), else the global MAX_SPREAD_PCT. Read at call time, so a test or a
    setting that changes the global still moves every instrument without one."""
    v = (INSTRUMENTS.get(index_key) or {}).get("max_spread_pct")
    return float(v) if v is not None else float(globals().get("MAX_SPREAD_PCT", 0) or 0)


def supertrend_params(index_key=None):
    """(length, multiplier) for the post-T1 Supertrend trail — see
    TRAIL_AFTER_T1_SUPERTREND below and supertrend_trail_study.py (2 Oct 2026,
    KEEP). NIFTY and SENSEX share the default (10, 2.5); Bank Nifty's own
    override is wider (3.0), both verified against the GitHub strategy
    comparison's published config — same per-instrument-override pattern as
    max_spread_pct() above, since all three NSE indices share one "market"
    and a per-market dict (like ADX_DX_SMOOTHING) couldn't tell them apart."""
    inst = INSTRUMENTS.get(index_key) or {}
    length = inst.get("supertrend_length")
    mult = inst.get("supertrend_mult")
    return (int(length) if length is not None else int(globals().get("SUPERTREND_LENGTH", 10) or 10),
            float(mult) if mult is not None else float(globals().get("SUPERTREND_MULT", 2.5) or 2.5))


def active_instruments():
    """Every instrument the server should actually run, grouped market first.

    Kept separate rather than merged: the two markets quote in different
    currencies, keep different hours and come from different venues, so a
    single flat list is the wrong shape for almost every caller.
    """
    out = []
    for m in MARKETS:
        out.extend(instruments_in(m))
    return out


# ROOM TO RUN'S LIMITS, per market (signal_engine.compute_reachability). "all": the tightest of the option market's
# expected move, the OI walls and what is left of the day's range. "range": the day's range alone - the expected move and
# the walls are still worked out and shown on the card, but no longer shrink the room the targets and the reward:risk
# gate are built from. The user, 14 Oct 2026, after room_fix_study.py: "build the room fix". The expected-move cap bound
# on ~70% of candles and halved the room; the rules with the day's range alone (on the live ~10-day normal day), per lot
# after costs, first two years / held-out: Sensex + Midcap +489,948 / +204,688 against +287,984 / +142,514 with the cap;
# Sensex on 5-minute candles +199,733 / +63,091 against +13,713 / +19,727. Only the Indian rules use the room (the Trend
# Rider and the TradingView rating set their own targets); crypto was not studied and keeps "all".
# BACK TO "all" on 15 Oct 2026, before the open - the user, after the far targets were explained ("what if the target is
# farway and it never reaches"): "no change it what it use to be". Live since 14 Oct 18:07, it never traded a session.
# "range" stays here as a switch; the numbers above are what it measured.
ROOM_LIMITS = {"nse_index": "all", "crypto": "all"}


def room_limits(index_key=None):
    """"range" or "all" for this instrument's market (ROOM_LIMITS); "all" when it is not known."""
    meta = INSTRUMENTS.get(index_key) or {}
    if not index_key or not meta:
        return "all"
    return (globals().get("ROOM_LIMITS") or {}).get(meta.get("market", DEFAULT_MARKET), "all")


def market_for(index_key=None):
    """The market profile an instrument trades in.

    Defaults to the NSE index profile, so every existing caller that does not
    name an instrument keeps the behaviour it had.
    """
    if not index_key:
        return MARKETS[DEFAULT_MARKET]
    meta = INSTRUMENTS.get(index_key) or {}
    return MARKETS.get(meta.get("market", DEFAULT_MARKET), MARKETS[DEFAULT_MARKET])


def vote_overrides(index_key=None):
    """This instrument's changes to the core entry vote: its market's VOTE_OVERRIDES
    (below), then the instrument's own "vote_overrides" on top (gold's ADX 25 - its own
    INSTRUMENTS entry). {} means build_recommendation() runs exactly as it always has."""
    meta = (INSTRUMENTS.get(index_key) or {}) if index_key else {}
    out = dict(globals().get("VOTE_OVERRIDES", {}).get(meta.get("market") or DEFAULT_MARKET) or {})
    out.update(meta.get("vote_overrides") or {})
    return out


def in_closing_auction(now, index_key=None):
    """True when the index has stopped updating but options still trade.

    `now` must be IST. Says nothing about whether the market is open - it is,
    and an open position still needs managing. It says the index is no longer
    a live price, which is a different question with a different answer.
    """
    m = market_for(index_key)
    if m["always_open"] or not m["cas"]:
        return False
    if now.weekday() >= 5:
        return False
    cas = (m["cas"][0], m["cas"][1])
    close = (m["close"][0], m["close"][1])
    return cas <= (now.hour, now.minute) <= close


def session_hours(index_key=None):
    """Length of the trading day in hours, derived rather than written down.

    A 24/7 market has no trading day, so it answers 24 - which is what the
    expected-move scaling needs: "how much of the move is left before expiry"
    has to count every hour, not six and a half of them.
    """
    m = market_for(index_key)
    if m["always_open"]:
        return 24.0
    o = m["open"][0] * 60 + m["open"][1]
    c = m["close"][0] * 60 + m["close"][1]
    return (c - o) / 60.0

# Bars stamped before the open belong to the PRE-OPEN auction (09:00-09:15),
# where indicative prices swing wildly on tiny volume. Feeding them to an EMA
# or an ATR produces a reading of an auction, not of a market. Dropped before
# any indicator sees them.
DROP_PREOPEN_CANDLES = True

# If the realistic reach is smaller than this multiple of the risk, the
# trade is rejected outright — you'd be risking materially more than the
# market is likely to hand back.
#
# Deliberately well BELOW 1.0. The reach estimate is conservative by
# construction: it only counts the move left in TODAY's session, and caps
# at OI walls that price trades through regularly. Measured reward:risk
# therefore understates the true figure, so vetoing at 1.0 rejected large
# numbers of perfectly ordinary trades. The reward:risk is always displayed
# either way, so a thin-but-tradeable setup is shown to you with its real
# numbers rather than silently withheld.
MIN_REACH_TO_RISK = 0.6

# ---------------------------------------------------------------------------
# How picky the signal is
# ---------------------------------------------------------------------------
# Three separate filters have to pass before a trade fires: the indicator
# score, the ADX trend-strength gate, and the reachability check. Stacked
# together they can go quiet for days at a time — which is correct behaviour
# if the market genuinely has nothing to offer, but frustrating if you want
# to see the tool work.
#
# The vote requirement is stated directly as counts — "at least N agree, at
# most M disagree" — rather than as a score threshold.
#
# A score threshold was subtly broken. Score = agreeing - disagreeing, so ONE
# dissenter moves the score by TWO (it removes a +1 and adds a -1). A margin
# of 1 was meant to tolerate a single dissenter but actually demanded
# unanimity, because the threshold fell on a score that parity made
# unreachable: with 5 indicators voting, the only possible scores are
# -5,-3,-1,1,3,5, and the requirement of 4 could never be met by anything
# except a clean sweep. With only 2 indicators voting it was impossible to
# fire at all. Counting agreement directly removes the whole class of bug.
#
#   "strict"   — >=3 agree, <=1 disagrees, ADX >= 20.
#   "balanced" — >=3 agree, <=2 disagree, ADX >= 18.
#   "loose"    — >=2 agree, <=2 disagree, ADX >= 15. Use this to watch the
#                machinery work, NOT to trade real money.
#
# Honest note: relaxing this does not find more good trades, it lowers the
# bar for what counts as one. Expect the win rate to fall as you loosen it.
SIGNAL_STRICTNESS = "strict"

# ---------------------------------------------------------------------------
# Live feed vs analysis cadence
# ---------------------------------------------------------------------------
# In kite mode prices arrive over a WebSocket — pushed by the exchange as
# they happen, exactly like the Kite app — so the spot price, your open
# trade's premium, P&L and target hits update continuously with no polling.
#
# Indicators are a different matter: EMA/MACD/RSI/ADX/VWAP are computed from
# 15-MINUTE candles, and the option chain (PCR, OI walls) comes from a REST
# call. Those cannot change faster than their underlying data no matter how
# often you ask, so they're recomputed on this slower timer instead. Asking
# more often just burns API quota for identical answers.
ANALYSIS_INTERVAL_SEC = 30       # kite mode (prices stream separately)
ANALYSIS_INTERVAL_FREE_SEC = 60  # free mode has no stream — this is the whole refresh

# How often the window reads the streamed prices out of memory. This is a
# local dict lookup, not a network call, so it costs essentially nothing.
LIVE_UI_MS = 250

# How often the FULL read is recomputed on the live candle — indicators,
# trend, reachability, targets. Measured at ~15 ms a pass, so once a second
# is a rounding error of CPU.
LIVE_ANALYSIS_MS = 1000

# Intra-candle readings genuinely flip back and forth. A direction has to
# survive this many consecutive live passes before a ticket is locked in, so
# a trade's levels are never frozen off a reading that vanishes seconds
# later. At LIVE_ANALYSIS_MS=1000 this is simply "hold for N seconds".
SIGNAL_CONFIRM_TICKS = 4

# ---------------------------------------------------------------------------
# CHURN BRAKES — the three reasons a day ran to 77 tickets
# ---------------------------------------------------------------------------
#
# 1. CONFIRMATION MEASURED IN SECONDS, NOT TICKS.
#    SIGNAL_CONFIRM_TICKS above counts live evaluations, and those arrive every
#    LIVE_UI_MS (250ms). Four of them is ONE SECOND. That is not a confirmation
#    window, it is a formality — the count was written for a slower cadence and
#    never revisited when the tick feed arrived. A direction now has to survive
#    this many seconds of live evaluation before it can become a ticket.
SIGNAL_CONFIRM_SECONDS = 120

# 2. A FLOOR UNDER THE GAP BETWEEN TICKETS, IN ANY DIRECTION.
#    REENTRY_COOLDOWN_MIN only ever governed re-entering the SAME direction. A
#    flip to the opposite side was free, so an index oscillating CE/PE could
#    issue tickets all session and nothing stopped it. This applies to every
#    new ticket, whichever way it points.
#
#    0 = OFF. Set here by request: a signal is never held back by the clock.
#    Restore it by putting 20 (or any number of minutes) back.
#
#    What this means in practice: the tool ran at 20 for the sessions after the
#    77-ticket day. With it at 0, the remaining brakes on ticket COUNT are the
#    120-second confirmation, one position at a time per index, and the daily
#    limits switch — which is currently off. Nothing else caps the day.
#
#    The measured expectancy on the logged trades is -0.090R after costs, so
#    more tickets is a faster loss rather than a bigger opportunity unless the
#    churn fixes have actually changed that. Worth re-running churn_report.py
#    after a couple of weeks to see which way it went.
MIN_MINUTES_BETWEEN_TICKETS = 0

# A separate, much smaller floor that ONLY governs auto re-arm, in seconds.
#
# This is not a churn brake and is not meant to be tuned. Auto re-arm skips the
# confirmation window by design — the direction was already confirmed when the
# ticket that just closed was issued — so with MIN_MINUTES_BETWEEN_TICKETS at 0
# and the daily limits switch off, nothing at all stands between a close and
# the next open. A ticket whose stop is already breached then closes on the
# next evaluation and re-arms immediately, four times a second, until the
# option chain refreshes: thirteen tickets in twelve seconds, measured.
#
# Sixty seconds is enough for the chain to move on and cannot hide a real
# setup, because a genuine re-entry a minute later is still taken.
REARM_MIN_SECONDS = 60

# 3. A FLIP NO LONGER KILLS A RUNNING TRADE.
#    The old behaviour closed the open position at market the moment the signal
#    changed its mind, and opened the opposite one. That is two trades and two
#    lots of costs for one change of opinion, and it happened dozens of times a
#    day. The levels are frozen at entry precisely so the trade can be left to
#    reach its own target or its own stop.
#
#    True restores the old behaviour.
CLOSE_ON_SIGNAL_FLIP = False

# 3b. A SUSTAINED REVERSAL CAN STILL END A TRADE EARLY - JUST NOT ON THE FIRST FLICKER.
#    CLOSE_ON_SIGNAL_FLIP above closed a running trade the INSTANT the signal changed its
#    mind, dozens of times a day, at -0.09R after costs (see its own comment). The rule tool
#    otherwise has no exit of its own at all between its entry and its frozen target/stop - it
#    never reconsiders, however long the trade runs against it (asked for by the user, 27 Sep
#    2026: "give the signal tool its own exit time like AI trades", where "AI trades" re-asks
#    itself on every 15-minute candle close and can leave on its own judgement).
#
#    This is the middle ground: while a ticket is open, the OPPOSITE direction has to hold for
#    the same SIGNAL_CONFIRM_SECONDS and SIGNAL_CONFIRM_TICKS that a fresh entry itself needs -
#    the identical test, just read against a position instead of "nothing open yet" - before the
#    ticket is closed early ("CLOSED - signal reversed and held"). A flicker that reverses for a
#    few seconds and comes back changes nothing.
#
#    And closing early does NOT hand the door straight back open: the clock that measures the
#    reversal is reset to zero the moment it fires, so the NEXT ticket - in either direction -
#    has to earn its own full confirmation from scratch, exactly as a first entry does. Without
#    that reset, a reversal that just satisfied the confirmation gate would satisfy it again on
#    the very next reading, and this would reopen CLOSE_ON_SIGNAL_FLIP's churn by another door.
#
#    Run through reversal_exit_study.py before being trusted, per this file's own standing practice -
#    against today's real entry gates (tickets.py's own _regime_hold / _divergence_hold / _reward_hold
#    / _spread_hold, called directly, not a snapshot of them), pro_study.py's own pricing (real
#    expiries, Zerodha's costs). History to 11 Sep 2026, per lot after costs, pooled NIFTY/BANKNIFTY/
#    SENSEX (3,627 trades in-sample, 2,385 held-out in both rows - only the exit differs; 328 of 6,012
#    trades, 5.5%, exited earlier than the live hold-to-target/stop would have):
#                    hold to T2/stop (before)         with this
#   in-sample        +643,422  PF 1.17  DD 163,495    +652,688  PF 1.17  DD 161,734
#   held-out year     +224,975  PF 1.08  DD 288,442   +252,730  PF 1.10  DD 273,776
# Better in both periods, with a shallower held-out drawdown. Switched on 27 Sep 2026 at the user's
# choice. One caveat the study cannot resolve: it can only see whether a 15-minute candle's CLOSE read
# a reversed signal, not whether that reading had genuinely held the full 120s/4 readings by then - so
# this is not proof live performs exactly this well, a reason to watch it, not a guarantee.
EARLY_EXIT_ON_REVERSAL = True

# ---------------------------------------------------------------------------
# TIME-BASED BREAKEVEN — a trade that hasn't started working yet gets less room
# ---------------------------------------------------------------------------
# pro_study.simulate()'s be_after_t1 moves the stop to breakeven once T1 IS touched - a trade
# that's working. This is the untested other half, from the user, 29 Sep 2026: "look for a new
# exit or sizing idea" (after three entry-side filters that day all failed to generalize). If
# T1 has NOT been touched within TIME_BREAKEVEN_MINUTES of entry, the stop tightens to
# breakeven and never loosens again - it does not close the trade by itself, unlike the
# (already tried, dropped) fixed time stop that force-closes at the current price. Target, the
# real stop and square-off are all unaffected.
#
# Run through time_breakeven_study.py before being trusted, per this file's own standing
# practice - against today's real entry gates (reversal_exit_study.live_gate), pro_study.py's
# own pricing. History to 11 Sep 2026, per lot after costs, pooled NIFTY/BANKNIFTY/SENSEX
# (3,627 trades in-sample, 2,385 held-out in both rows - identical entries, only the exit
# differs):
#                    hold to T2/stop (before)          with this (120 minutes)
#   in-sample        +643,422   PF 1.17  DD 163,495    +1,230,015  PF 1.48  DD 83,630
#   held-out year     +224,975  PF 1.08  DD 288,442      +452,296  PF 1.29  DD 129,881
# Roughly doubles profit and roughly halves the worst drawdown, in BOTH periods. A result this
# large earned extra scrutiny before being trusted on one setting: swept 30 minutes to 10 hours
# on the identical entries and pricing, and it KEEPS at every value tried, a smooth curve (a
# shorter wait trades a bigger drawdown cut for less total profit) rather than a spike at one
# lucky number - the opposite pattern from the entry-side filters tested the same day, which
# all failed the same way at every setting swept. 120 minutes is the pre-declared value (not
# the best-performing one in the sweep - that discipline is why the sweep is trustworthy).
# Switched on 29 Sep 2026 at the user's choice.
TIME_BREAKEVEN_MINUTES = 120        # 0 disables

# Per market since 3 Oct 2026: OFF for crypto (BTC and gold) - the user, "remove the 2h breakeven
# for btc and gold" - after exness_adx_study.py found it the biggest single drag on both on Exness's
# own prices (BTC at ADX 20: -1,346 in-sample / +31,921 held-out per BTC with it, +35,693 / +55,651
# without; gold: +28,981 / +129,367 per lot with it, about +75k / +152k without), and crypto_
# strategy_study.py found removing it helped every BTC vehicle on Delta too. The Indian indices keep
# TIME_BREAKEVEN_MINUTES, untouched. Worth knowing: the 29 Sep study behind the Indian setting filled a
# breakeven stop at entry even on bars trading wholly below it (nbs-btc-strategy-study), so its NSE
# benefit may be overstated - not re-tested, not changed. A market missing here uses the global.
TIME_BREAKEVEN_BY_MARKET = {"crypto": 0}


def time_breakeven_minutes(index_key=None):
    """The breakeven wait for this instrument's market: its own value in
    TIME_BREAKEVEN_BY_MARKET (crypto: 0 = off), else TIME_BREAKEVEN_MINUTES. Read at
    call time, so a test or setting that changes the global still moves every market
    without its own value."""
    market = (INSTRUMENTS.get(index_key) or {}).get("market") if index_key else None
    by = globals().get("TIME_BREAKEVEN_BY_MARKET") or {}
    m = market or DEFAULT_MARKET
    return by[m] if m in by else globals().get("TIME_BREAKEVEN_MINUTES", 0)

_STRICTNESS = {
    "strict":   {"min_agree": 3, "max_dissent": 1, "adx": 20, "min_rr": 0.6},
    "balanced": {"min_agree": 3, "max_dissent": 2, "adx": 18, "min_rr": 0.45},
    "loose":    {"min_agree": 2, "max_dissent": 2, "adx": 15, "min_rr": 0.3},
}


def strictness() -> dict:
    return _STRICTNESS.get(SIGNAL_STRICTNESS, _STRICTNESS["strict"])

# Approx delta used to translate an index-point move into an expected ATM
# option premium move. This is a rough rule of thumb, NOT a real Greeks
# calculation, and is only used as a FALLBACK when no live option LTP could
# be fetched (e.g. Sensex in free mode). ATM options have delta ~0.5.
APPROX_ATM_DELTA = 0.5

# Default (length, multiplier) for the post-T1 Supertrend trail — NIFTY and
# SENSEX use these; Bank Nifty's own override lives on its INSTRUMENTS entry.
# Read via supertrend_params(index_key), never directly. See
# TRAIL_AFTER_T1_SUPERTREND below.
SUPERTREND_LENGTH = 10
SUPERTREND_MULT = 2.5

# 3-tier PREMIUM targets, as a % gain from the live entry LTP (when
# available). This mirrors how many option buyers actually manage a
# position: scale out partial quantity at each tier rather than betting the
# whole position on a single exit.
PREMIUM_TARGET_PCTS = [20, 40, 75]   # T1, T2, T3 (% gain on premium)
PREMIUM_SL_PCT = 25                   # % loss on premium

# WHICH target actually closes the trade: "T1", "T2" or "T3".
#
# Worth being clear about what the three tiers do and do not do. The comment
# above says "scale out partial quantity at each tier" — that is how a person
# would trade them, but the TOOL has never done it. It holds the whole position
# and closes on one exit. T1 and T2 are markers: they tick, they timestamp, they
# tell you the move is working. They book nothing.
#
# So this is already a single-target system, and this setting is the single
# target. Moving it nearer raises the win rate and lowers what each win pays;
# moving it further does the reverse. On the 162 logged trades, counting only
# the ones the market actually decided:
#
#     exit at   win rate   avg reward:risk   break-even needs   R per trade
#     T1 +20%     75.0%        0.54 : 1           64.8%            +0.12R
#     T2 +40%     61.2%        0.95 : 1           51.2%            +0.09R
#     T3 +75%     48.9%        1.36 : 1           42.4%            -0.05R
#
# Read that with care: 98-117 of the 162 were closed early by a signal flip
# before the market answered, and the ones that DID resolve are the ones that
# moved decisively — which flatters every row. Treat it as a direction to lean,
# not a measurement.
#
# rule_review.py measured it properly on 11 Sep 2026 - the rules as they run
# now, Nifty + Sensex, three years, real expiries, after costs, per lot:
#
#     exit at   in-sample        held-out year
#     T1        +136k  PF 1.11   +132k  PF 1.16
#     T2        +339k  PF 1.24   +232k  PF 1.25   worst drawdown 57k / 90k
#     T3        +330k  PF 1.23   +201k  PF 1.22   worst drawdown 75k / 85k
#
# T2 is at least as good in both periods, with a quarter less in-sample
# drawdown; T1 gives too much away. Only 7% of trades ever reached T3 -
# two-thirds were still running at the close - so the far target was mostly a
# number the trade was measured against, not a price it got to. And the
# premium ladder converts index levels at 0.5 delta with no time decay, which
# overstates a far target more than a near one.
#
# T3 SINCE 13 OCT 2026 (the user: "yes switch to t3"). That 11 Sep measurement came before the one-position walk,
# the T1 step, the Supertrend trail and the 2-hour breakeven priced as it fills. Re-measured with all of them:
# stop_target_sweep.py (7 Oct) found T3 ahead of T2 on every index in both periods (the user kept T2 then); and
# t3_exit_recheck_study.py (13 Oct) - Sensex + Midcap Select, the indices the rules run on, with the T1-exit
# re-entry (WAIVE_COOLDOWN_AFTER_T1_EXIT) and the stop stepping to T2 at T2 as _check_price does on a T3 exit:
#     out at T2 + re-entry   +303,873 first two years   +197,048 held-out   worst drop 47,532 / 45,049
#     out at T3 + re-entry   +370,798                   +229,174            worst drop 47,174 / 40,601
# both indices better in both periods. Only the rules' tickets read this: the Trend Rider, the Exness rules and the
# AI desk fix their own exit at T3. A ticket freezes its exit at entry - one already open keeps the one it opened with.
EXIT_AT_TARGET = "T3"

# HOW THE RULES' OWN STOP MOVES on an Indian index. "steps": to T1 at T1 and T2 at T2 (at the candle close), the Supertrend
# trail after T1, the 2-hour breakeven. "fixed": nothing moves it - one stop, out at EXIT_AT_TARGET. The steps only looked
# best because every study filled a stop at its own price even when the candle opened past it (fills.py, 28 Oct 2026).
# Filled honestly (honest_retest.py, six years, per lot, to 15 Aug 2025 / held out), the rules with the steps -99,851 /
# -22,028 over the four indices; with the stop fixed, out at T3, +181,955 / +122,321 - better on every index in both
# periods, 10 of 13 half-years. The user, 28 Oct 2026: "change rules exit". Only the rules' own tickets (not the AI desk,
# the TradingView rating or the Trend Rider, which keep the exit they were measured with); frozen on the ticket at entry,
# so one opened before a change keeps its plan. The T1-exit re-entry needs a T1 step, so it no longer applies to them.
# REVERTED the same evening: with option prices corrected to the recorder's real ones (pricing.py, honest_retest.py
# re-run) the steps -596,164 / -65,453 against the fixed stop's -918,157 / -38,579 - the fixed stop no longer better in
# both periods. The user: "yes revert the rules exit". "fixed" stays available.
# "breakeven_t1" (the user, 4 Dec 2026: "change the rules"): at T1 the stop moves to the ENTRY and nothing else moves it -
# no T2 step, no Supertrend trail; the 2-hour breakeven before T1 as before; out at EXIT_AT_TARGET (T3). Live, every T1
# step since 5 Nov closed its ticket at T1 within minutes (14 of 14 - the option flickers around the level). Measured on
# 5-minute candles (exit_5m_study.py, six years, the rules as they run, one a day, per lot after costs, to 15 Aug 2025 /
# held out, the four indices): the step to T1 on the touch -473,265 / -67,975; the stop to entry at T1, out at T3
# -323,811 / -39,662 - better in both periods; the user's own trail on each 5-minute low after it, -404,026 / -87,980,
# was not. entry_sweep_study.py (24,960 combinations per index) found this exit better than both others on every index
# in both periods, taken across every combination. One of five exits tried: a lead, not proof - the rules still lose
# before Aug 2025 with it. Frozen on the ticket at entry like the others; only the rules' own Indian tickets.
#
# "breakeven_t1_t2", the same day before it went live (the user: "can we change after it reaches t2 the stop loss moves
# to t1 and after it reaches t3 it exit"): at T1 the stop to entry, at T2 up to T1, out at T3. exit_t2_ladder_study.py,
# the same walk with the reward:risk gate at 2.0, pooled to 15 Aug 2025 / held out: "breakeven_t1" -104,581 / +19,502,
# this -95,571 / +22,521 - better in both periods, and at double slippage; held-out drawdown 71,083 against 87,449. A
# small margin (better half-years 7 of 13; Bank Nifty and Sensex better in both periods, Nifty and Midcap in one).
RULES_EXIT = "breakeven_t1_t2"

# WHEN a target's step moves the stop (the T1 step; the T2 step on a T3 exit): 15 = once the 15-minute candle that
# touched it has CLOSED; 0 = on the touching tick itself. The user, 13 Oct 2026: "when the stop moves to t1 its
# instantly exiting at t1 only" - real trades confirmed it: of 36 rules tickets closed at their T1 stop, 35 closed
# within ~2 minutes of first touching T1 (the option flickering around the level), and 28 went on to T2 that day.
# Every study moved the stop only from the NEXT candle; live moved it on the tick. t1_step_timing_study.py, Sensex on
# 5-minute candles, the rules as they run now: from the next 15-minute candle +12,777 / +10,861 a lot after costs
# (first two years / held-out) against on the touch, worst drop smaller in both, 97 T1-stop exits instead of 130 -
# and live, on the option's own ticks, the touch is quicker still. The Supertrend trail after T1 starts when T1's
# step does. Only the Indian rules' tickets - what that evidence covers - and the Trend Rider's when it runs the rules'
# exit (TREND_RIDER_EXIT, measured that way in trend_rider_rules_stop_study.py); not its near-target ladder, not the AI
# desk's (never measured this way), not Exness CFDs (their exits were studied on real ticks) - those step on the touch.
# BACK TO THE TOUCH, 4 Nov 2026 (the user: "as soon as the target hits the target 1 stop loss will change to target 1 as
# before we had it"), knowing the 13 Oct finding above: the stop can close the trade seconds after T1 is touched.
STEP_STOP_AT_CANDLE_CLOSE = 0

# ---------------------------------------------------------------------------
# Kite Connect credentials (only needed if --mode kite)
# Prefer setting these as environment variables rather than editing this file:
#   export KITE_API_KEY=xxxx
#   export KITE_API_SECRET=xxxx
#   export KITE_ACCESS_TOKEN=xxxx   (generated fresh each trading day - see
#                                     kite_login_helper.py)
# ---------------------------------------------------------------------------
KITE_API_KEY = os.environ.get("KITE_API_KEY", "")
KITE_API_SECRET = os.environ.get("KITE_API_SECRET", "")
KITE_ACCESS_TOKEN = os.environ.get("KITE_ACCESS_TOKEN", "")

# The local address Zerodha redirects your browser back to after login, so
# kite_auth.py can catch the request_token instead of you copying it out of
# the address bar. This must MATCH the "Redirect URL" set on your app at
# https://developers.kite.trade/apps — set it there to exactly:
#
#     http://127.0.0.1:5055/
#
# Why 5055 and not the more obvious 5000: macOS gives 5000 and 5001 to AirPlay
# Receiver by default, so a tool defaulting to 5000 fails on a stock Mac with a
# confusing "port in use" error before it has done anything. 5055 is not
# claimed by anything common.
#
# Change it here only if 5055 is taken on your machine too — and if you do,
# change the Redirect URL in the Kite developer console to match. The two just
# have to agree.
KITE_REDIRECT_PORT = int(os.environ.get("KITE_REDIRECT_PORT", "5055"))

# ---------------------------------------------------------------------------
# WEB SERVER — operator login
# ---------------------------------------------------------------------------
# When the tool runs as a website on a machine that ISN'T the one you're sitting
# at, the desktop login flow can't work: it redirects to 127.0.0.1, which from
# your browser means YOUR computer, not the server. So the server exposes its
# own callback route instead.
#
# That route must be protected. The access token it produces belongs to whoever
# completed the login — leave it open and a stranger could point their own
# Zerodha account at your server and have it run on their credentials.
#
# Set this to a long random string in .env before exposing the site:
#     WEB_ADMIN_KEY=$(python3 -c "import secrets;print(secrets.token_urlsafe(32))")
# Empty means the admin routes are DISABLED entirely, which is the safe default
# for anyone who never reads this far.
WEB_ADMIN_KEY = os.environ.get("WEB_ADMIN_KEY", "")

# The public address Zerodha should redirect back to after an operator login,
# e.g. https://yourdomain.com  or  http://203.0.113.9:8080
# Whatever you put here + /kite/callback must be EXACTLY the Redirect URL set on
# your app at https://developers.kite.trade/apps.
WEB_PUBLIC_URL = os.environ.get("WEB_PUBLIC_URL", "").rstrip("/")


def web_callback_url():
    return f"{WEB_PUBLIC_URL}/kite/callback" if WEB_PUBLIC_URL else ""


def apply_credentials(api_key=None, api_secret=None, access_token=None):
    """Update the live credentials in place, after a fresh login.

    These are read into module-level names at import, so a token written to
    .env mid-session would otherwise not be seen until the next restart —
    which would make the whole point of a login button (log in, then press
    Start, in one sitting) not work.
    """
    global KITE_API_KEY, KITE_API_SECRET, KITE_ACCESS_TOKEN
    for name, value in (("KITE_API_KEY", api_key),
                        ("KITE_API_SECRET", api_secret),
                        ("KITE_ACCESS_TOKEN", access_token)):
        if value:
            os.environ[name] = value
            globals()[name] = value
    return KITE_ACCESS_TOKEN


# ---------------------------------------------------------------------------
# WEBSITE ACCOUNTS
# ---------------------------------------------------------------------------
# Require a login before anyone can see the signals.
WEB_REQUIRE_LOGIN = os.environ.get("WEB_REQUIRE_LOGIN", "0") not in ("0", "", "false", "False")

# Let strangers create their own accounts. OFF by default, and that default is
# deliberate: the moment people you don't know start acting on these signals,
# two things become true that weren't before. Their money is at risk on a rule
# set whose measured edge after costs is thin, modelled and unproven; and
# publishing buy/sell calls to the public moves you toward SEBI's Research
# Analyst rules. Neither is a reason you can't do it — both are reasons it
# should be a decision rather than a default.
WEB_ALLOW_SIGNUP = os.environ.get("WEB_ALLOW_SIGNUP", "0") not in ("0", "", "false", "False")


# ---------------------------------------------------------------------------
# RE-ENTRY IN THE SAME DIRECTION
# ---------------------------------------------------------------------------
# By default a ticket is only issued when the direction CHANGES. That exists for
# a good reason: the read recalculates about once a second, so without it a
# market that stayed bearish all afternoon would produce a new identical ticket
# every second.
#
# But it has a real cost. If the tool ticketed a PE at 10am and the downtrend
# runs all day, it will not offer you another PE — however good the next setup
# looks — until the read flips bullish and back again. Perfectly tradeable
# continuation entries are simply never shown.
#
# Turning this on lets a second ticket be issued in the SAME direction, provided
# all of these hold:
#     * no ticket is currently open (one position at a time)
#     * at least REENTRY_COOLDOWN_MIN minutes since the last one
#     * the setup passes every normal check — ADX gate, agreement, reward:risk
#
# The cooldown is the part that matters. Without it this is just "issue a ticket
# every second", which is how you turn a thin edge into a brokerage bill.
#
# Worth being plain about: this INCREASES the number of trades, and the measured
# expectancy of this rule set is already negative after costs. More trades at a
# negative expectancy is a faster loss, not a bigger opportunity. Turn it on to
# see continuation entries you're currently blind to — not because more signals
# is better.
ALLOW_SAME_DIRECTION_REENTRY = True
REENTRY_COOLDOWN_MIN = 20

# A second ticket in a direction already taken today must have real room left.
# The targets are placed INSIDE the room - T1/T2/T3 at 40/70/100% of it - so
# "can it hit the targets" comes down to whether the room is big enough to be
# worth the stop. A first entry needs room of 0.6x the risk; a re-entry needs
# the room to be at least as far as the stop, because the move has already had
# one leg and a second ticket on a tired trend is how a good morning becomes a
# bad one. 1.0 means T3 sits at least as far away as the stop does.
REENTRY_MIN_RR = 1.0

# REENTRY_COOLDOWN_MIN exists to stop chasing straight back into a read that
# was just wrong - a stop-out. The user, 2 Oct 2026: it earns its keep far
# less after a clean TARGET hit in a market that is still trending - the
# signal did not fail, it simply ran out of target. Backtested
# (conditional_cooldown_study.py): waive REENTRY_COOLDOWN_MIN entirely when
# the LAST same-direction ticket on this index closed by reaching its target
# AND ADX was still at/above ADX_TREND_THRESHOLD at that close. A stop-out, a
# time/square-off close, or a target hit in an already-fading market (ADX
# already under the threshold) still gets the full cooldown, unchanged -
# re-entering immediately there would be chasing, exactly what the cooldown
# exists to prevent. Result, 3yr NIFTY/BANKNIFTY/SENSEX against the properly
# sequential (one-open-position-per-index) baseline: KEEP, in-sample +38,262,
# held-out +17,237, held-out drawdown improved (not just no-worse) by 5,631.
# Robustly so: swept the ADX threshold itself 10/15/20/25/30/35 - KEEP at
# every single value, both periods, every time. Only the cooldown CLOCK is
# waived - one-open-position exclusivity, the room check (REENTRY_MIN_RR) and
# every other gate still apply exactly as today.
WAIVE_COOLDOWN_ON_TRENDING_TARGET = True

# The same waiver after a T1 EXIT (the user, 13 Oct 2026: "i am feeling i am loosing money after i exit t1", then "yes
# test the re-entry after t1 exit"). A ticket whose stop moved to T1 and was hit there (or trailed on from it) is a
# stop-out to the rule above, so it always waited the full REENTRY_COOLDOWN_MIN - yet 41.6% of those trades went on to
# T2 the same day (t1_stop_study.py), and every looser T1 stop tested earned less. t1_reentry_study.py: waive the
# cooldown after a same-direction T1 exit when ADX is still at/above ADX_TREND_THRESHOLD at that close - KEEP, Sensex +
# Midcap Select, first two years +51,648 / held-out +10,379 a lot after costs (+252,225 / +186,668 ->
# +303,873 / +197,048); worst drop -6,980 / +4,122; Sensex better both periods, Midcap better in the first two and
# -2,503 in the held-out year. Only the clock is waived: one open position, the room check (REENTRY_MIN_RR) and every
# other gate still apply. Not for a plain-exit (Trend Rider) ticket - its stop does not move at T1; not tested there.
WAIVE_COOLDOWN_AFTER_T1_EXIT = True

# Once T1 ratchets the stop to its own level (tickets.py's _check_price(),
# unconditional, always on), this keeps trailing it further: the stop
# continuously follows the Supertrend line computed on the index itself
# (supertrend_params(index_key) — per-instrument length/multiplier), never
# loosening, instead of sitting flat at T1 for the rest of the trade. On a
# premium-tracked ticket the Supertrend's index level is converted the same
# way build_recommendation() converts premium targets/stop at entry — a
# straight delta move off the trade's own entry anchor (entry_spot,
# entry_ltp) — since Supertrend itself is computed on the index, not the
# option. Backtested against the REAL live exit (supertrend_trail_study.py,
# 2 Oct 2026): KEEP, both periods — in-sample +7,621, held-out +2,426, held-
# out drawdown improved a further 2,426. Modest but real and consistent in
# direction both sides; the correction that study ALSO surfaced (the old
# backtest baseline never modelled the T1-ratchet at all) is separate and
# far larger — see supertrend_trail_study.py's own "VERDICT 1".
TRAIL_AFTER_T1_SUPERTREND = True

# Opening-range confirmation, Indian indices only. A CE is taken only once price
# is above the high of 09:15-09:45, a PE only below its low; nothing before the
# range is complete. Adopted from regime_study.py, whose simpler pricing (a fixed
# days-to-expiry guess) showed it turning a loss into a profit (-164k -> +253k
# in-sample, +20k -> +66k held-out, per lot).
#
# Re-measured 15 Sep 2026 with pro_study.py's pricing - real expiries, per lot
# after Zerodha's charges, exit at T2, on top of MIN_REWARD_RISK_T3, Nifty and
# Sensex, history to 11 Sep 2026 - it does not turn a loss into a profit:
#                    without the rule             with it
#   in-sample        +268k  PF 1.12  DD 128k      +333k  PF 1.30  DD  58k
#   held-out year    +260k  PF 1.14  DD 141k      +221k  PF 1.25  DD 106k
# About the same money on ~45% fewer trades, more per trade and a shallower
# worst drawdown in both periods; in the held-out year the unfiltered rules made
# more in total, with the deeper drawdown. Waiting out 09:15-09:45 WITHOUT
# requiring the break was not consistent (+341k in-sample, +223k held-out), and
# entries in that window lost in one period and won in the other - the break is
# the part that earns its place. Kept for steadier results, not for more profit.
#
# SWITCHED OFF 16 Sep 2026 at the user's choice, who wanted more trades. False
# here removes the confirmation entirely - no wait for 09:15-09:45 and no break -
# so entries may be issued from the first bar of the day. REGIME_OR_REQUIRE_BREAK
# below has no effect while this is False.
# RESULT (open_and_rr_study.py, pre-declared, on the rest of the live rules -
# trend-day room, no entry into an RSI divergence, T3 >= 1x, all three indices;
# per lot after costs, drawdowns in time order):
#                    with the wait (before)          no wait (this)
#   first two years  3,638 +629,112 PF 1.16 DD 174k  3,726 +573,879 PF 1.14 DD 196k
#   held-out year    2,520 +144,028 PF 1.05 DD 481k  2,570 +207,933 PF 1.07 DD 426k
# Mixed, and it does NOT pass the usual "better in both periods" bar: 55k worse
# in the first two years, 64k better in the held-out year with a 55k shallower
# drawdown. It also buys far fewer trades than it looks like it should - 138 out
# of 6,158, about 2% - because the 4-bar gap between entries and the daily cap
# refill the day anyway, so dropping the wait mostly moves entries earlier
# rather than adding them. Chosen knowing that. True waits out the range again.
REGIME_OR_BREAK = False

# Whether that confirmation also needs the BREAK, or only the wait for the range.
# Switched off on 15 Sep 2026 at the user's choice: the break cost trades - per
# index, 1.48 a day with no ticket on 38% of days, against 2.58 a day and 20% -
# without costing money. Measured with pro_study.py's pricing (per lot after
# Zerodha's charges, exit at T2, with MIN_REWARD_RISK_T3, Nifty and Sensex):
#                    wait only (this)             wait + break (before)
#   in-sample        +341k  PF 1.16  DD  86k      +333k  PF 1.30  DD  58k
#   held-out year    +223k  PF 1.12  DD 147k      +221k  PF 1.25  DD 106k
# About the same money on ~70% more trades, less per trade and deeper worst
# drawdowns in both periods. Chosen for more trades, knowing that. Set True to
# require the break again.
# (The drawdowns in this table were walked in index order - every Nifty trade, then Bank
# Nifty, then Sensex - and understate the real pooled figure; pro_study.stats walks them
# in time order from 15 Sep 2026. Totals and profit factors are unaffected.)
REGIME_OR_REQUIRE_BREAK = False

# ---------------------------------------------------------------------------
# ROOM TO RUN — at least what the stop risks
# ---------------------------------------------------------------------------
# (T3 IS the room to run: the full distance the market can plausibly travel
# today. Since trades exit at T2 - see EXIT_AT_TARGET - this is the "is there
# genuinely room for this trade?" test rather than the trade's own payoff.
# rule_review.py: measuring it on T2 instead cost 30% of the held-out year.)
# A ticket closes on T3 or the stop, so T3 is the reward and the stop is the
# risk. On 11 Sep 2026 all three index tickets had T3 CLOSER than the stop -
# Nifty's 23250 PE risked 44 of premium to make 29 - because the targets are
# capped by how far the market can plausibly run while the stop sits behind
# structure. A trade like that has to win well over half the time just to
# stand still, and it is the first thing a risk manager strikes off.
#
# pro_study.py, pre-declared at 1.0 (not swept), real expiries, after costs,
# per lot, on top of the opening-range rule:
#                   profit factor     worst drawdown      total
#   in-sample       1.14 -> 1.15      115k -> 106k        426k -> 402k
#   held-out year   1.05 -> 1.10      179k -> 142k         98k -> 157k
# Better per trade and shallower in both periods; the in-sample total is lower
# only because 11% fewer trades are taken. 0 switches it off.
#
# Per market since 30 Sep 2026. Crypto raised to 2.5 first, at the user's own
# choice; crypto_reward_risk_study.py then swept 0-4.0 against BTC's own
# history (backtest_intraday.py's real proxy entries, no real option chain -
# see that file's own module docstring for the fuller caveats) and found 2.5
# ranked 9th of 13 in-sample and 12th of 13 held-out on raw profit - among
# the worst of everything swept; 1.0, what crypto had before, was the most
# robust single value across both periods, though the sweep itself was not a
# smooth trend, so no single point in it should be trusted blindly. The user
# then chose 2.0 - a middle value the sweep did not single out either, but
# their own call to make. 0 for a market still switches the gate off for it.
#
# Back to 1.0 for crypto on 3 Oct 2026, at the user's request ("change risk
# reward back to 1.25 ... or back to 1:1") - 1.0 being crypto's own value
# before 30 Sep, and the one this sweep found most robust. The options-priced
# rerun (crypto_strategy_study.py) found 1.0 and 2.0 about the same on BTC -
# both lose after costs, neither consistently ahead - so this is not a fix for
# BTC's losses, only the user's preferred setting. The Indian indices are
# untouched at 1.0.
#
# The Indian indices to 2.0 on 4 Dec 2026 (the user: "change the rules", after entry_sweep_study.py). Across 24,960
# combinations of the rules' entry settings per index (six years, one a day, per lot after costs, chosen on the years
# to 15 Aug 2025 and judged on the year after), a higher bar here was the one setting better on all four indices in
# both periods: the median combination at 2.0 against 1.0 - Nifty -52,801 / +6,011 vs -150,509 / -40,117, Bank Nifty
# -43,452 / +26,678 vs -226,060 / -32,316, Sensex -16,448 / +3,519 vs -122,770 / -5,604, Midcap -17,991 / -21,715 vs
# -5,936 / -40,517 (Midcap's past the exception). The rules as they run with 2.0 and RULES_EXIT "breakeven_t1": -99,599
# / +18,758 pooled against -468,076 / -74,582 - about a quarter of the trades (807 / 290 against 3,363 / 996). Less
# loss, not yet a profit before Aug 2025.
# Indian-index ticket gate: T3 room must be at least 1.5 times the stop distance.
MIN_REWARD_RISK_T3 = {"nse_index": 1.5, "crypto": 1.0}


def min_reward_risk_t3(index_key=None):
    """MIN_REWARD_RISK_T3 for this instrument's market. No key means the
    default market - the desktop app and main.py's single-index runs, which
    are NSE. Same shape and fallback as adx_dx_smoothing()."""
    market = (INSTRUMENTS.get(index_key) or {}).get("market") if index_key else None
    return MIN_REWARD_RISK_T3.get(market or DEFAULT_MARKET, 1.0)

# No entry into an RSI divergence, Indian indices. From skills_study.py variant D,
# pre-declared 15 Sep 2026 with the skills installed that day: skip a CE when
# the entry close is a new 20-bar closing high but RSI(14) is more than 2 points
# under its value at the previous high (5-20 bars back); the mirror for a PE.
# Layered on the rules live that day, per lot after costs, history to 11 Sep 2026:
#                    live rules                       with this
#   in-sample        3,305  +339,871 PF 1.10 DD 132k   3,233  +359,660 PF 1.10 DD 111k
#   held-out year    2,436    +5,524 PF 1.00 DD 365k   2,380   +34,528 PF 1.01 DD 344k
#   Nifty + Sensex   +340,920 | +223,182               +351,351 | +238,825
# Better in both periods on both scopes, for about 2% fewer trades. Tested with
# it: an ATR trailing stop after T1 (worse in both) and the 1-hour trend agreeing
# (better in-sample, worse held-out) - neither used.
# (The drawdowns in this table were walked in index order - every Nifty trade, then Bank
# Nifty, then Sensex - and understate the real pooled figure; pro_study.stats walks them
# in time order from 15 Sep 2026. Totals and profit factors are unaffected.)
SKIP_RSI_DIVERGENCE = True

# Trend-day room. PRE-DECLARED 15 Sep 2026 and measured by trend_room_study.py
# before it may be switched on: once a day has used at least its normal range
# (after the ADX expansion) and price is within TREND_DAY_NEAR_EXTREME of the
# day's range from its extreme, the room in that direction is one more normal
# day's range instead of what is left of one. Other limits are unchanged.
#
# RESULT (trend_room_study.py, history to 11 Sep 2026, per lot after costs, the live
# rules with and without it; drawdowns in time order):
#                    without                              with
#   first two years  3,233  +359,660 PF 1.10 DD 227k      3,638  +629,112 PF 1.16 DD 174k
#   held-out year    2,380   +34,528 PF 1.01 DD 440k      2,520  +144,028 PF 1.05 DD 481k
# Better in both periods and on every index (Bank Nifty's held-out loss 204k -> 136k),
# for about 10% more trades; the held-out drawdown is 41k deeper. Switched on.
TREND_DAY_ROOM = True
TREND_DAY_NEAR_EXTREME = 0.20

# ---------------------------------------------------------------------------
# WATCH-ONLY INDICES — shown, explained, charted, never ticketed
# ---------------------------------------------------------------------------
# Bank Nifty lost its weekly expiry on 13 Nov 2024, and its results went with
# it. Same rules, same costs, per lot (pro_study.py):
#   weekly-expiry era            587 trades   +91k
#   monthly-only, in-sample      404 trades   +24k
#   monthly-only, held-out year  553 trades   -62k
# The only index negative on the held-out year in every configuration tested.
# The signal stays on screen so you can watch it, and so it is obvious the day
# it starts working again; it just no longer issues tickets. Remove the name
# from this tuple to trade it again.
#
# 15 Sep 2026: emptied at the user's choice, after seeing this. Re-measured under
# the rules live from that day (wait for the opening range, no break, T3 at
# least 1x the stop), pro_study.py pricing, per lot after costs:
#                      Bank Nifty                  all three together
#   in-sample          -1k   PF 1.00  DD 132k      +340k  PF 1.10  DD 132k
#   held-out year      -218k PF 0.80  DD 248k        +6k  PF 1.00  DD 365k
#   (Nifty + Sensex alone: +341k and +223k, worst drawdown 86k and 147k)
# Put "BANKNIFTY" back in the tuple to stop ticketing it.
# (The drawdowns in this table were walked in index order - every Nifty trade, then Bank
# Nifty, then Sensex - and understate the real pooled figure; pro_study.stats walks them
# in time order from 15 Sep 2026. Totals and profit factors are unaffected.)
WATCH_ONLY_INDICES = ()

# ---------------------------------------------------------------------------
# MACD MUST AGREE WITH THE BIAS
#
# WHAT THIS ACTUALLY CHANGES, stated plainly because the name understates it:
# MACD was ALREADY one of the four votes that build the bias (trend, MACD, RSI,
# VWAP). A signal could therefore fire with MACD voting against it, outvoted
# three to one. This promotes that vote to a VETO - momentum disagreeing is now
# enough to hold the trade back on its own.
#
# MEASURED ON THE VETO AS IT RUNS (remeasure_veto.py, 13 Sep 2026, per lot
# after Zerodha costs, real expiries, pooled over Nifty/BankNifty/Sensex):
#                    profit factor        net per period
#   in-sample        1.14 -> 1.23         +425,723 -> +538,176
#   held-out year    1.05 -> 1.11          +97,860 -> +160,228
#   2,980 trades -> 2,301 in-sample, 1,717 -> 1,373 held out.
#
# WHY THOSE NUMBERS AND NOT THE STUDY'S. strategy_study measured this as a gate
# OUTSIDE the engine, which scored +99,026 / +115,266 at PF 1.23 / 1.15. This
# is a veto INSIDE the engine, and the two are not the same rule: a blocked
# signal frees the entry spacing here, so a later bar can take its place. On
# Nifty alone the gate took 1,248 trades and the veto 1,253, sharing only
# 1,048. The held-out profit factor is 1.11, not the 1.15 the gate scored.
# Quoting the gate's figures against the veto would have been a measured-
# sounding claim about a rule nobody measured.
#
# The gate version held at 3 of 3 slippage assumptions (0%, 0.25%, 0.50%) and
# 2 of 2 expiry assumptions, and removed trades that were 61.0% losers against
# a 57.3% base rate, with the ten worst only 4% of the losses avoided - a broad
# improvement rather than a few rescued disasters. Those robustness checks were
# run on the gate; the veto has been measured on both periods only.
#
# HOW MUCH TO TRUST IT - read this before relying on the numbers above:
#   * It was the best of SEVENTEEN candidates tested. With that many, one
#     surviving both periods is roughly what luck alone delivers.
#   * It is unconfirmed on data that did not exist when it was chosen. The
#     only real test is live trades from here.
#   * The same trades priced six days from expiry instead of three swing the
#     pooled result by hundreds of thousands of rupees. That sensitivity is
#     larger than the gap between any two candidates in the study.
#   * The tool's own live record is one closed trade.
#
# False switches it off and restores the previous behaviour exactly.
MACD_MUST_AGREE = True

# ---------------------------------------------------------------------------
# VOLUME VOTE — backtest-only as of 2 Oct 2026, not yet live
# ---------------------------------------------------------------------------
# The user, 2 Oct 2026: "add volume and backtest... remove macd and add volume
# and backtest... check which one gives better results." The index itself has
# no volume (NIFTY/Bank Nifty are values, not traded instruments - the cached
# history's own Volume column is 0 for every row); the near-month FUTURE's
# volume is the real thing, fetched from NSE's own public archives
# (nse_futures_volume.py) since Zerodha's historical API cannot reach an
# expired contract's token at all.
#
# "off" (default): today's behaviour, exactly - build_recommendation() never
#     looks at this.
# "add": a volume oscillator (EMA5 vs EMA20 of the front-month future's daily
#     volume, from nse_futures_volume.py - same formula gann_volume_study.py
#     already used) joins Trend/MACD/RSI/VWAP(/PCR) as a FIFTH vote.
# "replace_macd": volume takes MACD's VOTE slot instead of adding a fifth.
#     The SEPARATE MACD_MUST_AGREE momentum veto just above is UNCHANGED
#     either way - that was independently validated on its own seventeen-way
#     study and this request was about the vote, not that veto.
# SENSEX has no comparably available futures volume source (BSE, not NSE -
# real searching turned up nothing usable) and abstains under either mode,
# same as PCR already does when the chain is unavailable.
VOLUME_VOTE_MODE = "off"

# Where the stop goes (signal_engine.build_recommendation). "swing" = today: beyond the last swing high/low plus a
# buffer, an ATR fallback, capped at MAX_RISK_ATR_MULT. "supertrend" = the index Supertrend line
# (supertrend_params) when it is on the trade's side of the price, else the swing stop. "tighter" = the line only
# when it is closer than the swing stop. Backtest-only (stop_supertrend_study.py, 7 Oct 2026).
SL_MODE = "swing"

# +DI/-DI as a core-signal vote - backtest-only as of 2 Oct 2026, same shape
# as VOLUME_VOTE_MODE above. The user, quoting an Investopedia guide: ADX is
# usually paired with +DI/-DI to know which way price is moving. Here ADX has
# only ever been a trend-STRENGTH gate; direction comes from the Trend/MACD/
# RSI/VWAP(/PCR) votes. +DI above -DI votes +1, -DI above +DI votes -1 (same
# length and smoothing as the live ADX, config.ADX_LENGTH, so the two stay
# tied to one reading).
#   "off"           - not a vote at all (today, live)
#   "add"           - joins Trend/MACD/RSI/VWAP as an extra vote
#   "replace_trend" - takes the EMA-based Trend vote's own slot
DI_VOTE_MODE = "off"

# Per-market changes to WHICH votes decide an entry, and how many must agree.
# The user, 2 Oct 2026: "just try to improve btc with delta exchange with what
# votes we have to enter the trades change that" - crypto_vote_study.py tests
# the candidates against BTC's own history, priced as the options it buys.
# An empty dict is today's rules for that market, unchanged. Keys:
#   "add"         extra votes: "Supertrend" (price above/below its line),
#                 "Volume" (a 15-minute candle on >= 1.5x the last 20 candles'
#                 volume votes its own direction, else abstains), "+DI/-DI",
#                 "Bollinger" (price above/below the bands' middle - the 20-candle
#                 average), "Bollinger break" (a close above the upper band +1,
#                 below the lower -1, inside them abstains) - BOLLINGER_* below
#   "drop"        votes to remove: "Trend", "MACD", "RSI", "VWAP"
#   "min_agree", "max_dissent", "adx"   override config.strictness() for this
#                 market only
# crypto since 6 Oct 2026 (the user, see CFD_RULES): Trend (EMA 20/50), MACD, VWAP - RSI dropped - all three must
# agree, and ADX 25 or more.
VOTE_OVERRIDES = {"nse_index": {}, "crypto": {"drop": ["RSI"], "min_agree": 3, "max_dissent": 0, "adx": 25}}
# The Bollinger Bands the two "Bollinger" votes read: textbook 20 candles, 2 standard deviations (bollinger_vote_study.py,
# 11 Oct 2026 - the user asked whether Bollinger Bands as a vote had been checked for the Indian market).
BOLLINGER_LENGTH = 20
BOLLINGER_MULT = 2.0

# The BTC option SELLER (btc_seller.py) - PAPER ONLY: it records what it would do
# and cannot place an order. The user, 2 Oct 2026: "yes build it in paper mode",
# after crypto_vol_selling_study.py: sell the next-day at-the-money straddle at
# 17:30 IST only when its implied vol is above BTC's last-7-day realised vol, hold
# to settlement. One server-wide book, the same for every viewer.
# It sells Delta's options, which Exness does not have: off whenever Bitcoin comes from
# Exness (CRYPTO_VENUE above) - its card disappears with it ("if something is not
# available remove it", the user, 3 Oct 2026). Its records stay on disk untouched.
BTC_SELLER_PAPER = CRYPTO_VENUE == "delta"
BTC_SELLER_LOTS = 250        # paper size, Delta contracts of 0.001 BTC (250 = 0.25 BTC)

# ---------------------------------------------------------------------------
# SPREAD — what it costs just to get in and out
# ---------------------------------------------------------------------------
# A market order buys at the offer and sells at the bid, so a round trip
# gives up the whole bid-ask spread before the index has moved at all. The
# tool prices tickets at the last trade (or Deribit's mark), which quietly
# assumes that cost is zero.
#
# Measured 11 Sep 2026, 14:15 IST, five strikes either side of the money:
#   Nifty 0.14-0.28%   Sensex 0.20-0.28%   Bank Nifty 0.26-0.43%
#   BTC, nearest daily expiry 8.7-18%;  weekly 25 Sep 1.6-5.1%
# Index options are nowhere near this limit. Near-dated BTC options almost
# always are - a 10% spread is a 10% loss on entry, which no target in this
# tool is large enough to earn back. Held, with the reason shown, rather than
# ticketed at a price nobody could have traded at. Pre-declared, not fitted;
# checked only when the chain actually quotes both sides. 0 switches it off.
#
# On crypto the same number also CHOOSES the contract: the chain is taken from
# the nearest BTC expiry whose at-the-money spread is under this limit
# (DeribitDataProvider.pick_expiry), rather than the nearest expiry outright.
# On 11 Sep that was 30 Oct at 1.9%, with the dailies at 7-13%. A ticket
# freezes the expiry it was issued on.
MAX_SPREAD_PCT = 3.0

# Is MIN_MINUTES_BETWEEN_TICKETS counted per index, or across all three?
# Moot while that setting is 0 — kept because it matters the moment it is not.
#
# False (the default it shipped with) means one gap shared by everything: a
# NIFTY ticket at 09:31 holds SENSEX back until 09:51, even though SENSEX is a
# different instrument with its own trend. That is a real brake on total
# trades, and it is also why a screen can show a 100%-confidence signal sitting
# in PREVIEW with nothing obviously wrong.
#
# True counts the gap separately for each index, so each one is only held back
# by its own last ticket. Expect MORE tickets — up to three times as many in
# the worst case. Given the measured expectancy is negative after costs, more
# tickets is a faster loss, not a bigger opportunity. Change it because you
# have decided the indices should be independent, not to see more signals.
TICKET_GAP_PER_INDEX = False
