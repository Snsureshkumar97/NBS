"""
tickets.py — the ticket engine, with no window attached to it
================================================================================
A live signal and an issued ticket are different things, and everything that
sits between them used to live inside gui.py's Tk class: the confirmation
window, the gap between tickets, the daily brake, freezing the levels at entry,
watching the frozen levels for a hit, closing, logging, re-arming.

That was fine while there was exactly one screen. It stopped being fine when
the website needed the same behaviour, because the logic was tangled up with
Tk variables, message boxes and `self.root.bell()` — none of which mean anything
over HTTP. Re-implementing it for the web would have produced a second set of
rules that agreed with the first until the day they quietly didn't.

So it is here instead: the same decisions, the same order, the same wording in
the badges, and nothing that knows what a window is.

WHAT CHANGED IN THE MOVE, AND WHY
    * Tk variables became plain settings on the book. `reentry`, `limits`,
      `auto_rearm` and `lots` are attributes with config-backed defaults.
    * Pop-ups and the terminal bell became EVENTS. `update()` returns a list of
      things that just happened, and the caller decides whether that is a
      dialog, a toast, or nothing at all.
    * The trade history text widget became a list of closed tickets.
    * The log is per-owner. One shared trades.csv across several website users
      would interleave their tickets and let each of them read the others'
      through the daily counters.

WHAT DELIBERATELY DID NOT CHANGE
    The rules. A ticket still needs the direction to hold for
    SIGNAL_CONFIRM_SECONDS, still respects MIN_MINUTES_BETWEEN_TICKETS, still
    refuses to replace a running position on a change of mind, still answers to
    the daily brake, and re-arm still goes through every one of those gates
    rather than around them — that last one being the fix for thirteen tickets
    in twelve seconds.

*** NOTHING HERE PLACES AN ORDER. A ticket is a record of what the rules said,
*** tracked against frozen levels so it can be measured honestly afterwards.
"""

import datetime as dt
from fractions import Fraction
import re
import threading
import time

import config
import indicators
import real_entry
import explain
import signal_engine
import trade_log
from main import is_market_open, nse_holiday_name, now_ist

TARGET_KEYS = ("T1", "T2", "T3")


def _cfg(name, fallback):
    return getattr(config, name, fallback)


def rules_exit(trade):
    """Does this ticket follow the rules' exit - the stop stepping to each target before its exit, the Supertrend trail
    after T1, the 2-hour breakeven? Every ticket but a plain-exit one (an Exness rule, which keeps one stop and one
    target as it was tested) - and a Trend Rider ticket too when config.TREND_RIDER_EXIT is "rules" (the user, 13 Oct
    2026, after trend_rider_rules_stop_study.py: "Switch to the rules' exit")."""
    if not trade.get("plain_exit"):
        # config.RULES_EXIT "fixed" (honest_retest.py, 28 Oct 2026): the rules' own Indian tickets keep one stop, out at
        # their exit target - read from the ticket, frozen at entry, so one opened before the switch keeps the steps
        return not (trade.get("rules_exit") == "fixed" and (trade.get("system") or "rules") == "rules"
                    and not trade.get("ai_reason") and not trade.get("cfd"))
    if trade.get("system") == "tv_rating":        # tv_rating.py: always the exit it was measured with
        return True
    return trade.get("system") == "trend_rider" and _cfg("TREND_RIDER_EXIT", "ladder") == "rules"


def breakeven_at_t1(trade):
    """config.RULES_EXIT "breakeven_t1" (4 Dec 2026, exit_5m_study.py): at T1 the stop moves to the ENTRY, and nothing
    else moves it - no step at T2, no Supertrend trail; the 2-hour breakeven before T1 as before. Read from the ticket
    (frozen at entry), so one opened under "steps" keeps the steps. The rules' own Indian tickets only.
    "breakeven_t1_t2" (the user, 4 Dec 2026, exit_t2_ladder_study.py) is the same with one more step: at T2 the stop
    moves to T1 - see t1_at_t2()."""
    return (trade.get("rules_exit") in ("breakeven_t1", "breakeven_t1_t2") and (trade.get("system") or "rules") == "rules"
            and not trade.get("ai_reason") and not trade.get("cfd") and not trade.get("plain_exit"))


def t1_at_t2(trade):
    """config.RULES_EXIT "breakeven_t1_t2": breakeven_at_t1()'s plan, and at T2 the stop moves to T1."""
    return breakeven_at_t1(trade) and trade.get("rules_exit") == "breakeven_t1_t2"


def system_allowed(system, index):
    """May this index trade on this system? It must be one of config.SYSTEMS, and - for one config.SYSTEM_INDICES limits
    (the TradingView rating: Nifty and Bank Nifty, where it was measured better) - one of its indices. A crypto
    instrument has its own list (config.CRYPTO_SYSTEMS, 14 Oct 2026)."""
    crypto = (_cfg("CRYPTO_SYSTEMS", {}) or {}).get(index)
    if crypto is not None:
        return bool(system) and system in crypto
    if not system or system not in _cfg("SYSTEMS", ("rules",)):
        return False
    only = (_cfg("SYSTEM_INDICES", {}) or {}).get(system)
    return only is None or index in only


def near_plan(trade):
    """The near-target steps for this ticket's system (config.NEAR_TARGET_STEPS) - none for a Trend Rider ticket on the
    rules' exit, or a TradingView-rating one (always that exit), which step at the targets themselves instead."""
    if trade.get("system") == "tv_rating":
        return []
    if trade.get("system") == "trend_rider" and _cfg("TREND_RIDER_EXIT", "ladder") == "rules":
        return []
    return (_cfg("NEAR_TARGET_STEPS", {}) or {}).get(trade.get("system")) or []


def stop_steps(trade):
    """The near-target stop steps planned for this ticket (config.NEAR_TARGET_STEPS, per system - the Trend Rider's), for
    a page to show: where each one fires, the target it moves the stop to, and whether it has. The same frozen levels, the
    same units (premium or index) and the same reference (the entry) _check_price() measures them on; [] when the
    ticket's system has no plan."""
    plan = near_plan(trade)
    targets = trade["premium_targets"] if trade["use_premium"] else trade["index_targets"]
    ref = trade["entry_ltp"] if trade["use_premium"] else trade["entry_spot"]
    done = trade.get("near_steps") or []
    out = []
    for n, (share, toward, to) in enumerate(plan):
        if toward not in TARGET_KEYS or to not in TARGET_KEYS or ref is None or not targets:
            continue
        ti, si = TARGET_KEYS.index(toward), TARGET_KEYS.index(to)
        tv = targets[ti] if len(targets) > ti else None
        sv = targets[si] if len(targets) > si else None
        if tv is None or sv is None:
            continue
        out.append({"near": toward, "to": to, "at": round(ref + share * (tv - ref), 2), "stop": sv, "done": n in done})
    return out


def cfd_pnl(trade, price):
    """Dollars on a CFD ticket (Exness BTCUSD / XAUUSD): the move in the trade's favour,
    less the spread it pays, times lot_size (1 BTC; 100 oz of gold) x lots.

    The spread is the whole cost on an Exness Standard account - buy at the ask, sell
    at the bid - and is charged once in full: the spread quoted when the ticket opened
    (half of it paid going in, half coming out at much the same spread). Levels are
    checked on the mid, as everywhere else here. Overnight swap is NOT included.
    None when a figure is missing."""
    entry = trade.get("entry_spot")
    if price is None or entry is None or not trade.get("lot_size"):
        return None
    sign = 1 if trade.get("option_type") == "CE" else -1
    units = float(trade["lot_size"]) * float(trade.get("lots", 1) or 1)
    return round((sign * (float(price) - float(entry)) - float(trade.get("entry_spread") or 0.0)) * units, 2)


def _below_t3_minimum(name, rec, rr, need):
    market = (config.INSTRUMENTS.get(name) or {}).get("market") or config.DEFAULT_MARKET
    if market != "nse_index" or need != 1.8:
        return rr < need
    targets = rec.get("gate_targets") or rec["index_targets"]
    # Use each scalar's decimal text before subtraction. No tick rounding or epsilon.
    try:
        spot, risk, t3 = (Fraction(str(x)) for x in (rec["spot"], rec["risk_points"], targets[2]))
    except ValueError:  # Non-finite or unsupported scalar text: keep the old comparison.
        return rr < need
    if risk <= 0:
        return rr < need
    return abs(t3 - spot) < Fraction(str(need)) * risk


def reward_risk_t3(name, rec):
    """(ratio, need) for the ticket gate _reward_hold() checks below - room to run (T3)
    over the stop distance, and the threshold this instrument's market actually
    requires (config.min_reward_risk_t3(), per-market since 30 Sep 2026). Both None if
    there is not enough of the recommendation to compute it (no targets yet, or the
    gate switched off for this market) - the same early-outs _reward_hold() itself
    takes. Pulled out to module level so the Signal card can show the exact number the
    gate uses, not a second, possibly-different one - the user, 30 Sep 2026, after
    raising crypto's own bar: "signal card [says 1x]" - that was reach_to_risk, a
    different, unchanged gate; this is the one that actually moved, and until this it
    had nowhere to be seen except inside a LOW REWARD hold message.

    Keep the unrounded float for the signal card and messages. The Indian
    1.8 gate compares the input decimals separately at the decision point."""
    need = config.min_reward_risk_t3(name)
    if not need:
        return None, None
    spot, risk = rec.get("spot"), rec.get("risk_points")
    # A CFD exit plan replaces the shown targets; the gate keeps the market-reach ladder it was
    # tested on (signal_engine's gate_targets).
    tg = rec.get("gate_targets") or rec.get("index_targets") or [None, None, None]
    t3 = tg[2] if len(tg) > 2 else None
    if spot is None or not risk or t3 is None:
        return None, None
    return abs(t3 - spot) / risk, need


def _safe_explain(rec):
    try:
        return explain.explain(rec)
    except Exception:
        return None


class IndexBook:
    """One index's ticket state for one owner."""

    def __init__(self, name):
        self.name = name
        self.trade = None              # the locked ticket, if any
        self.last_rec = None
        self.confirm_dir = None
        self.confirm_streak = 0
        self.confirm_since = None
        self.last_bias_signature = None
        self.last_ticket_at = None     # datetime, per index
        self.last_close_at = None      # datetime the last ticket here closed
        # How and in what trend strength the last ticket here closed - read by
        # the WAIVE_COOLDOWN_ON_TRENDING_TARGET check in _same_direction_hold().
        # "target" matches trade_log.is_target_close() exactly (a clean full
        # target reached - not a trailed stop, not a manual clear, not
        # square-off); anything else is "other". None until a ticket has
        # actually closed once.
        self.last_close_reason = None  # "target" | "other" | None
        self.last_close_adx = None     # float | None - ADX at that close
        # WAIVE_COOLDOWN_AFTER_T1_EXIT: the last ticket here was a T1 exit - T1 touched, then the stop that moved there
        # (or trailed on from it) hit - on a ticket that moves its stop at T1 (not a plain-exit Trend Rider one).
        self.last_close_t1 = False
        self.wait_reason = None        # (code, short, long)
        # A cooldown you chose to skip, pinned to the ticket or exit it was
        # counting from. Pinned rather than a flag so it is one-shot by
        # construction: the next ticket or exit moves the reference, and the
        # waiver stops matching without anything having to remember to clear it.
        self.cooldown_waived = None    # {"ref": datetime|None, "gap": datetime|None}
        self.waiver_applied = False    # set while evaluating, when it let one through
        # Same idea, automatic: set while evaluating when the trend waiver
        # (not a hand-chosen skip) is what let a same-direction entry through.
        # Kept separate from waiver_applied so the two can be measured apart.
        self.trend_waiver_applied = False
        self.t1_waiver_applied = False   # the same, when WAIVE_COOLDOWN_AFTER_T1_EXIT let it through
        self.live = None               # newest streamed price for this index

    # -- the gate that only this index knows about -------------------------
    def last_ticket_epoch(self):
        """When THIS index last issued, as a time.time() stamp.

        `last_ticket_at` is a datetime; the gap rule wants a float. The
        conversion lives here rather than at each call site.
        """
        if self.last_ticket_at is None:
            return None
        return time.time() - (now_ist() - self.last_ticket_at).total_seconds()


class TicketBook:
    """Every index's tickets for one owner, plus the day's running totals.

    `owner` is a website account's email, or None for a single-user caller
    that wants the shared desktop log.
    """

    def __init__(self, owner=None, market=None, path=None):
        self.owner = owner
        # The executor of live orders, when this book's tickets can place any: the day's open P&L is worked from the
        # price it filled at (real_entry.py), like the ticket on the screen.
        self.fill_source = None
        # A callable (index, rec) -> a fresher price of the contract `rec` names, or None. Where the chain's price can be
        # seconds old (Delta's REST snapshot), the feed supplies the live one so a ticket is frozen - entry, stop and targets
        # together - from the price the order will be priced from. Not given to the AI desk's book: its levels are the model's.
        self.fresh_price = None
        # A callable (index, strike, side) -> the far-expiry contract and its live quote (data_providers.far_contract), or
        # None. The feed supplies it; an index this account trades on the far expiry holds without it (_far_hold).
        self.far_quote = None
        self.market = market or config.DEFAULT_MARKET
        # `path` gives a second book its own log - the AI desk's paper tickets,
        # which must never be counted in the rule tickets' record or limits.
        self.path = path or (trade_log.user_log_path(owner, self.market) if owner else None)
        self.lock = threading.RLock()
        self.books = {name: IndexBook(name)
                      for name in config.instruments_in(self.market)}
        self.closed = []               # this session's closed tickets, newest first
        # Called as fn(kind, trade) when a ticket opens or closes - how live
        # orders follow a ticket. Called under self.lock, so a listener must
        # only queue work, never wait on anything.
        self.listeners = []
        self.session_net = 0.0
        self._day_cache = None
        self._contracts_cache = None

        # What used to be checkboxes. Defaults come from config so the website
        # and the desktop start from the same place.
        # The smallest size the market allows: one lot of an index option,
        # 0.1 of a BTC contract.
        self.lots = config.lot_choices(self.market)[0]
        # Each instrument's own lots (the user, 7 Oct 2026: "make lot selects separate for markets each market i
        # should select different lots may you can add one in dashboard"). An instrument not in here takes `lots`.
        self.lots_by = {}
        # Each Indian index's system ("rules" / "trend_rider", config.SYSTEMS) - the user's choice, else
        # config.SYSTEM_DEFAULTS (7 Oct 2026). See system_for().
        self.systems_by = {}
        # Each Indian index's vote rule for a rules ticket - "all" or "tested" (config.VOTES_RULE_CHOICES; the user, 21
        # Oct 2026). See votes_rule_for().
        self.votes_by = {}
        # Each Indian index's big candle, "on" / "off" (config.BIG_CANDLE_CHOICES, 26 Oct 2026; big_candle.py).
        self.bigc_by = {}
        # Each Indian index's expiry, "nearest" / "far" (config.EXPIRY_CHOICES, 28 Oct 2026). See expiry_for().
        self.expiry_by = {}
        # Each Indian index's levels check, "off" / "on" (config.LEVELS_CHOICES, 28 Oct 2026). See levels_for().
        self.levels_by = {}
        # Each Indian index's trades a day, "any" / "one" (config.DAY_TRADES_CHOICES, 29 Oct 2026). See day_trades_for().
        self.day_trades_by = {}
        self.reentry = bool(_cfg("ALLOW_SAME_DIRECTION_REENTRY", False))
        self.auto_rearm = True
        self.limits = bool(_cfg("DAILY_LIMITS_ON", False))
        # Account risk. Kept on disk beside the log, unlike the lots: the
        # account size is a fact about the person, and asking for it again
        # after every restart would mean the loss limit silently switched off
        # each morning until somebody noticed.
        self.capital = None
        self.risk_pct = float(_cfg("RISK_PER_TRADE_PCT", 1.0))
        self._booked_cache = None
        self._load_settings()

        self._reconcile()
        self._restore_memory()

    # =====================================================================
    def _settings_path(self):
        return (self.path + ".settings.json") if self.path else None

    def _load_settings(self):
        p = self._settings_path()
        if not p:
            return
        try:
            import json
            with open(p) as fh:
                s = json.load(fh)
            cap = s.get("capital")
            self.capital = float(cap) if cap else None
            if s.get("risk_pct") in _cfg("RISK_PCT_CHOICES", (1.0,)):
                self.risk_pct = float(s["risk_pct"])
            # The lot size the user picked. It used to live only in memory, so
            # every restart quietly put it back to the smallest size while an
            # open page kept showing the chosen number - on 23 Sep 2026 every
            # ticket and real order went out at 1 lot after a restart, whatever
            # the selector said. Snapped to what the market offers now.
            if s.get("lots") not in (None, ""):
                choices = config.lot_choices(self.market)
                saved = self._from_contracts(float(s["lots"]), choices)
                self.lots = min(choices, key=lambda c: abs(c - saved))
            names = set(config.instruments_in(self.market))
            for k, v in (s.get("lots_by") or {}).items():
                if k in names and v not in (None, ""):
                    self.lots_by[k] = self._snap_lots(v)
            for k, v in (s.get("systems_by") or {}).items():
                if k in names and system_allowed(v, k):
                    self.systems_by[k] = v
            for k, v in (s.get("votes_by") or {}).items():
                if k in names and v in _cfg("VOTES_RULE_CHOICES", ()):
                    self.votes_by[k] = v
            for k, v in (s.get("bigc_by") or {}).items():
                if k in names and v in _cfg("BIG_CANDLE_CHOICES", ()):
                    self.bigc_by[k] = v
            for k, v in (s.get("expiry_by") or {}).items():
                if k in names and v in _cfg("EXPIRY_CHOICES", ()):
                    self.expiry_by[k] = v
            for k, v in (s.get("levels_by") or {}).items():
                if k in names and v in _cfg("LEVELS_CHOICES", ()):
                    self.levels_by[k] = v
            for k, v in (s.get("day_trades_by") or {}).items():
                if k in names and v in _cfg("DAY_TRADES_CHOICES", ()):
                    self.day_trades_by[k] = v
        except Exception:
            pass

    def _from_contracts(self, lots, choices):
        """A size in Delta contracts (10-500, one contract 0.001 BTC) read into an Exness
        market, where a lot is 1 BTC: 250 contracts is 0.25 - not the nearest Exness
        choice to 250, which would be a whole coin. A saved setting from before the
        switch, or a page still showing Delta's sizes, both come through here."""
        if lots > max(choices) and any(v.get("cfd") and v.get("market") == self.market
                                       for v in config.INSTRUMENTS.values()):
            return lots * 0.001
        return lots

    def _snap_lots(self, lots):
        """The nearest size this market offers - a stale page asking for "3" on crypto or "0.3" on Nifty still gets a
        real one."""
        choices = config.lot_choices(self.market)
        return min(choices, key=lambda c: abs(c - self._from_contracts(float(lots), choices)))

    def rules_only(self):
        """config.INDIAN_RULES_ONLY on an Indian book: the rules alone, and no strategy choices offered or honoured."""
        return self.market == "nse_index" and bool(_cfg("INDIAN_RULES_ONLY", False))

    def system_for(self, index):
        """Which system trades this instrument: the user's choice, else config.SYSTEM_DEFAULTS, else the tool's own
        rules. Indian indices only - every other market trades on its own rules."""
        if self.market != "nse_index":
            # a crypto instrument: the account's choice of config.CRYPTO_SYSTEMS, else the one config.CFD_RULES names
            if index in (_cfg("CRYPTO_SYSTEMS", {}) or {}):
                v = self.systems_by.get(index)
                return v if system_allowed(v, index) else config.crypto_default_system(index)
            return "rules"
        if self.rules_only():
            return "rules"
        v = self.systems_by.get(index)
        if not system_allowed(v, index):
            v = (_cfg("SYSTEM_DEFAULTS", {}) or {}).get(index)
        return v if system_allowed(v, index) else "rules"

    def votes_rule_for(self, index):
        """How many of the votes a rules ticket on this Indian index needs: "all" (Trend, MACD, RSI, VWAP and PCR all
        the trade's way) or "tested" (3 agreeing, at most 1 against - what the studies measure). The account's choice,
        else config.VOTES_RULE_DEFAULT. None off the Indian market: crypto keeps its own votes."""
        if self.market != "nse_index":
            return None
        v = self.votes_by.get(index)
        return v if v in _cfg("VOTES_RULE_CHOICES", ()) else _cfg("VOTES_RULE_DEFAULT", "tested")

    def big_candle_for(self, index):
        """Whether the big candle (big_candle.py) takes tickets on this Indian index: "on" / "off" - the
        account's choice, else config.BIG_CANDLE_DEFAULT. None off the Indian market."""
        if self.market != "nse_index":
            return None
        if self.rules_only():
            return "off"
        v = self.bigc_by.get(index)
        return v if v in _cfg("BIG_CANDLE_CHOICES", ()) else _cfg("BIG_CANDLE_DEFAULT", "off")

    def expiry_for(self, index):
        """Which expiry this account's tickets on an Indian index buy: "nearest" / "far" (config.EXPIRY_CHOICES) - the
        account's choice, else config.EXPIRY_DEFAULT. None off the Indian market."""
        if self.market != "nse_index":
            return None
        if self.rules_only():
            return "nearest"
        v = self.expiry_by.get(index)
        return v if v in _cfg("EXPIRY_CHOICES", ()) else _cfg("EXPIRY_DEFAULT", "nearest")

    def day_trades_for(self, index):
        """How many tickets this account takes a day on an Indian index: "any" / "one" (config.DAY_TRADES_CHOICES) -
        the account's choice, else config.DAY_TRADES_DEFAULT. None off the Indian market."""
        if self.market != "nse_index":
            return None
        v = self.day_trades_by.get(index)
        return v if v in _cfg("DAY_TRADES_CHOICES", ()) else _cfg("DAY_TRADES_DEFAULT", "any")

    def levels_for(self, index):
        """Whether yesterday's levels hold this account's tickets on an Indian index (levels.py): "off" / "on" - the
        account's choice, else config.LEVELS_DEFAULT. None off the Indian market."""
        if self.market != "nse_index":
            return None
        if self.rules_only():
            return "off"
        v = self.levels_by.get(index)
        return v if v in _cfg("LEVELS_CHOICES", ()) else _cfg("LEVELS_DEFAULT", "off")

    def cfd_plan(self, index):
        """The entry rule this account's crypto instrument trades on (config.cfd_plan of its system), or None: the
        tool's own votes (the engine)."""
        if self.market == "nse_index":
            return None
        return config.cfd_plan(index, self.system_for(index))

    def system_choices_for(self, index):
        """The systems this index may be set to (config.SYSTEMS, less those config.SYSTEM_INDICES keeps elsewhere; a
        crypto instrument's own config.CRYPTO_SYSTEMS)."""
        crypto = (_cfg("CRYPTO_SYSTEMS", {}) or {}).get(index)
        if crypto is not None:
            return list(crypto)
        if self.market != "nse_index" or self.rules_only():
            return []
        return [s for s in _cfg("SYSTEMS", ("rules",)) if system_allowed(s, index)]

    def lots_for(self, index):
        """How many lots a ticket on this instrument is issued for: its own choice, else the market's."""
        return self.lots_by.get(index, self.lots)

    def _save_settings(self):
        p = self._settings_path()
        if not p:
            return
        try:
            import json, os
            tmp = p + ".tmp"
            with open(tmp, "w") as fh:
                json.dump({"capital": self.capital, "risk_pct": self.risk_pct, "lots": self.lots,
                           "lots_by": self.lots_by, "systems_by": self.systems_by, "votes_by": self.votes_by,
                           "bigc_by": self.bigc_by, "expiry_by": self.expiry_by, "levels_by": self.levels_by,
                           "day_trades_by": self.day_trades_by}, fh)
            os.replace(tmp, p)
        except Exception:
            pass

    def loss_limit(self):
        """Today's loss limit in money, or None when no capital is set."""
        pct = self.loss_limit_pct()
        if not self.capital or not pct:
            return None
        return round(self.capital * pct / 100.0, 2)

    def loss_limit_pct(self):
        """DAILY_LOSS_LIMIT_R full-risk losses, as a share of capital - 0 (no limit) on a DAILY_LOSS_LIMIT_OFF market."""
        if self.market in _cfg("DAILY_LOSS_LIMIT_OFF", ()):
            return 0.0
        return round(float(_cfg("DAILY_LOSS_LIMIT_R", 0)) * self.risk_pct, 2)

    def booked_net_today(self, index=None):
        """Closed P&L for today, from the log, cached for a few seconds - the whole book's, or one
        instrument's own when `index` is given (DAILY_LOSS_LIMIT_PER_INSTRUMENT)."""
        now = time.time()
        c = self._booked_cache
        if c is None or now - c[0] > 3.0:
            try:
                per, _ = trade_log.booked_today(now_ist().strftime("%Y-%m-%d"),
                                                path=self.path)
                per = per or {}
            except Exception:
                per = None
            self._booked_cache = c = (now, per)
        per = c[1]
        if per is None:
            return None
        if index is not None:
            return round(per.get(index, 0.0), 2)
        return round(sum(per.values()), 2) if per else 0.0

    def _restore_memory(self):
        """Rebuild, from the log, what each index remembers about its last
        ticket: which way it went, when it opened, when it closed.

        That memory drives the same-direction rules - the cooldown after an
        exit and the room check - and it lived only in memory, so every
        restart forgot the morning and the next same-way signal skipped both.
        Only the recent past counts: today's session for an index, the last
        24 hours for a market that never closes.
        """
        if not self.path:
            return
        try:
            import datetime as _dt
            rows = trade_log._read_rows(self.path)
            now = now_ist()
            always = config.MARKETS.get(self.market, {}).get("always_open", False)
            for r in rows:
                name = r.get("index")
                book = self.books.get(name)
                if book is None:
                    continue
                try:
                    when = _dt.datetime.strptime(f"{r.get('date')} {r.get('time_ist')}",
                                                 "%Y-%m-%d %H:%M:%S").replace(tzinfo=now.tzinfo)
                except (TypeError, ValueError):
                    continue
                recent = ((now - when).total_seconds() < 86400) if always \
                    else when.date() == now.date()
                if not recent:
                    continue
                ev = (r.get("event") or "").upper()
                if r.get("system") == "big_candle":     # not the rules' own (consider_big_candle)
                    continue
                if ev == "OPEN":
                    opt = r.get("option_type")
                    bias = {"CE": "BULLISH", "PE": "BEARISH"}.get(opt)
                    if bias and (book.last_ticket_at is None or when >= book.last_ticket_at):
                        book.last_ticket_at = when
                        book.last_bias_signature = (bias, opt)
                elif ev == "CLOSE":
                    if book.last_close_at is None or when >= book.last_close_at:
                        book.last_close_at = when
        except Exception:
            pass

    # =====================================================================
    def _reconcile(self):
        """Close out tickets left OPEN by a process that is no longer running.

        The book lives in memory. A restart used to lose every open ticket
        while its OPEN row stayed in the CSV forever, so the log filled with
        opens that never closed — thirty-four of them against four closes —
        and the same signal was re-ticketed on every restart because the new
        book had no idea one was already running.

        There is no honest exit price for a trade nobody was watching, so
        these are closed with no P&L and a status that says exactly what
        happened. A missing number is better than an invented one, and a row
        that says "the process died" is better than a row that pretends the
        trade is still live.
        """
        if not self.path:
            return
        try:
            rows = trade_log._read_rows(self.path)
        except Exception:
            return
        seen = {}
        for r in rows:
            tid = r.get("trade_id") or ""
            if not tid:
                continue
            seen.setdefault(tid, {"open": None, "closed": False})
            if (r.get("event") or "").upper() == "OPEN":
                seen[tid]["open"] = r
            elif (r.get("event") or "").upper() == "CLOSE":
                seen[tid]["closed"] = True

        orphans = [v["open"] for v in seen.values() if v["open"] and not v["closed"]]
        for row in orphans:
            try:
                trade_log._append({
                    "trade_id": row.get("trade_id", ""),
                    "date": now_ist().strftime("%Y-%m-%d"),
                    "time_ist": now_ist().strftime("%H:%M:%S"),
                    "index": row.get("index"), "strike": row.get("strike"),
                    "option_type": row.get("option_type"),
                    "entry": row.get("entry"), "exit": None, "pnl": None,
                    "lot_size": row.get("lot_size"), "lots": row.get("lots"),
                    "tracked_on": row.get("tracked_on"),
                    "entry_spot": row.get("entry_spot"),
                    "event": "CLOSE", "t1_hit": False, "t2_hit": False,
                    "t3_hit": False, "sl_hit": False,
                    "status": "CLOSED — the tool stopped while this was open, "
                              "so there is no exit price for it",
                }, self.path)
            except Exception:
                pass
        if orphans:
            self._day_cache = None

    # =====================================================================
    # settings
    # =====================================================================
    def configure(self, lots=None, reentry=None, auto_rearm=None, limits=None,
                  capital=None, risk_pct=None, lots_index=None, system=None, system_index=None,
                  votes=None, votes_index=None, bigc=None, bigc_index=None, expiry=None, expiry_index=None,
                  levels=None, levels_index=None, day_trades=None, day_trades_index=None):
        with self.lock:
            if capital is not None:
                # 0 or blank clears it, which also switches the loss limit off.
                self.capital = float(capital) if capital and capital > 0 else None
                self._save_settings()
            if risk_pct is not None and risk_pct in _cfg("RISK_PCT_CHOICES", (1.0,)):
                self.risk_pct = float(risk_pct)
                self._save_settings()
            if lots is not None:
                # One instrument's lots when `lots_index` names one of this market's; with none named (a page from
                # before 7 Oct 2026), every instrument's, as the one selector always meant.
                if lots_index:
                    if lots_index in config.instruments_in(self.market):     # an unknown name changes nothing
                        self.lots_by[lots_index] = self._snap_lots(lots)
                else:
                    self.lots = self._snap_lots(lots)
                    self.lots_by = {}
                self._save_settings()
            if system is not None and not self.rules_only() and (self.market == "nse_index"
                                                                 or system_index in (_cfg("CRYPTO_SYSTEMS", {}) or {})):
                # One index's system; an unknown index or system changes nothing. A ticket already open keeps the exit
                # it was opened with.
                if system_index in config.instruments_in(self.market) and system_allowed(system, system_index):
                    self.systems_by[system_index] = system
                    self._save_settings()
            if votes is not None and self.market == "nse_index":
                # One index's vote rule; an unknown index or rule changes nothing.
                if votes_index in config.instruments_in(self.market) and votes in _cfg("VOTES_RULE_CHOICES", ()):
                    self.votes_by[votes_index] = votes
                    self._save_settings()
            if bigc is not None and self.market == "nse_index" and not self.rules_only():
                if bigc_index in config.instruments_in(self.market) and bigc in _cfg("BIG_CANDLE_CHOICES", ()):
                    self.bigc_by[bigc_index] = bigc
                    self._save_settings()
            if expiry is not None and self.market == "nse_index" and not self.rules_only():
                # One index's expiry; an open ticket keeps the contract it bought.
                if expiry_index in config.instruments_in(self.market) and expiry in _cfg("EXPIRY_CHOICES", ()):
                    self.expiry_by[expiry_index] = expiry
                    self._save_settings()
            if levels is not None and self.market == "nse_index" and not self.rules_only():
                if levels_index in config.instruments_in(self.market) and levels in _cfg("LEVELS_CHOICES", ()):
                    self.levels_by[levels_index] = levels
                    self._save_settings()
            if day_trades is not None and self.market == "nse_index":
                if day_trades_index in config.instruments_in(self.market) and day_trades in _cfg("DAY_TRADES_CHOICES", ()):
                    self.day_trades_by[day_trades_index] = day_trades
                    self._save_settings()
            if reentry is not None:
                self.reentry = bool(reentry)
            if auto_rearm is not None:
                self.auto_rearm = bool(auto_rearm)
            if limits is not None:
                self.limits = bool(limits)

    # =====================================================================
    # the day's counters, read off the log rather than from memory
    # =====================================================================
    def day_stats(self):
        """(tickets, T3 wins, stop-outs, trailed-stop profits) for today, cached
        for a few seconds. A stop-out is a trade that LOST to its stop; one that
        closed in profit on a trailed stop is the fourth number (trade_log.is_stop_out).

        From disk, not memory: restarting must not hand you a fresh set of
        daily limits. Today explicitly — left to its own default the log
        answers about the newest date it holds, which on a fresh morning is
        yesterday, and yesterday's two winners would lock you out before the
        bell.
        """
        now = time.time()
        c = self._day_cache
        if c is None or now - c[0] > 3.0:
            try:
                vals = trade_log.day_outcomes(now_ist().strftime("%Y-%m-%d"),
                                              path=self.path)
            except Exception:
                vals = (None, None, None, None)
            self._day_cache = (now, vals)
            return vals
        return c[1]

    def contracts_today(self):
        """{(index, strike, "CE"/"PE")} this book has issued a ticket on today,
        open or closed, read off the trade log - so a restart forgets nothing,
        which is also why the AI desk's own in-memory list was never enough for
        the rules. Cached for a few seconds: it is asked once a second per index.

        By calendar day rather than by expiry - the log does not carry one. On an
        index option that is exact (the nearest expiry cannot change inside a
        day); on Bitcoin, which lists a new expiry every day, it can rule out a
        strike that is new again after 21:30 IST, which only ever costs a
        neighbouring strike."""
        now = time.time()
        c = self._contracts_cache
        if c is not None and now - c[0] <= 3.0:
            return c[1]
        out = set()
        try:
            today = now_ist().strftime("%Y-%m-%d")
            for r in trade_log._read_rows(self.path):
                if r.get("event") == "OPEN" and r.get("date") == today:
                    try:
                        out.add((r["index"], float(r["strike"]), r["option_type"]))
                    except (KeyError, TypeError, ValueError):
                        pass
        except Exception:
            out = set()
        self._contracts_cache = (now, out)
        return out

    def _strike_taken(self, book, rec):
        """Why this reading cannot open a ticket on its strike, or None.

        Two ways: the reading itself says no strike near the money is free, or -
        a reading built a moment before another ticket opened, or before the last
        one closed - it still names a contract already traded today. The strike
        itself is chosen when the reading is built (signal_engine._next_free_strike);
        this is the invariant behind it, so no reading, stale or otherwise, and no
        auto re-arm can put a second ticket on a strike already used."""
        if config.is_cfd(rec.get("index")):
            return None                  # a CFD has no strikes: the instrument itself is the trade
        if rec.get("strike_taken"):
            return ("strike_taken", "NO FREE STRIKE",
                    "Every strike near the money has already been traded today, so a new "
                    "ticket here would buy one of them again - averaging into it in a real "
                    "account. It waits for the money to move to a strike not yet used.")
        try:
            key = (rec["index"], float(rec.get("suggested_strike")), rec.get("option_type"))
        except (KeyError, TypeError, ValueError):
            return None
        if key in self.contracts_today():
            return ("strike_taken", "STRIKE TAKEN",
                    f"{rec['index']} {key[1]:g} {key[2]} was already traded today. The next "
                    "reading names a strike that has not been - one moment.")
        return None

    def _ref_key(self):
        """Any instrument in this book's market — they share a session."""
        keys = config.instruments_in(self.market)
        return keys[0] if keys else None

    def entry_block(self, index=None):
        """Why no new ticket may be issued right now — or None if one may. `index` is the
        instrument asking: on a DAILY_LOSS_LIMIT_PER_INSTRUMENT market its own losses count.

        Deliberately separate from the signal itself: the analysis keeps
        running and the signal keeps being shown and explained. Only the act
        of taking it is held, because seeing the trade you did not take is how
        you learn whether the limit is helping or costing you.

        Returns (code, short, long) or None.
        """
        now = now_ist()

        # The session itself. This was missing, and the analysis loop keeps
        # running after the close — so tickets were being issued at 20:30 on a
        # market that shut at 15:40, against a premium that had not moved since
        # the bell. Every gate below assumed something upstream had already
        # established the market was open. Nothing had.
        # Ask about THIS book's market. Both of these took no instrument, so
        # both answered for an NSE index - and a crypto ticket was therefore
        # blocked with MARKET CLOSED all night, every night, on a market that
        # never closes. The confirm streak would run its 120 seconds and then
        # hit a gate belonging to a different exchange.
        ref = self._ref_key()
        if not is_market_open(now, ref):
            # Before the open is not "the session is over". That sentence, shown
            # at 08:52 with "09:15-15:40" in it, was read as the opening-range
            # wait that had been switched off the day before (17 Sep 2026).
            m = config.market_for(ref)
            o, c = m.get("open"), m.get("close")
            # A specific name, not just "shut" - the user, 2 Oct 2026, on Gandhi
            # Jayanti: "the tool should give a message... why the market closed
            # today". A weekend needs no explanation; a holiday on an otherwise
            # ordinary weekday does, and NSE's own name for it was sitting right
            # there in main.py, previously only as a comment nothing could read.
            holiday = nse_holiday_name(now.date()) if m.get("holidays") else None
            trading_day = not ((not m.get("weekends") and now.weekday() >= 5) or holiday)
            if trading_day and o and (now.hour, now.minute) < tuple(o):
                return ("closed", "BEFORE THE OPEN",
                        f"The market opens at {o[0]:02d}:{o[1]:02d}. The signal is already "
                        "being worked out from the latest candles, and a ticket can be "
                        "issued from the open.")
            hours = (f"{o[0]:02d}:{o[1]:02d} to {c[0]:02d}:{c[1]:02d}" if o and c
                     else "market hours")
            # What the exchange itself says, word for word, and a special session named
            # as one (the user, 20 Oct 2026: "anything in future it happens it have show
            # whatever zerodha shows") - read live by market_calendar from NSE.
            import market_calendar
            nse = market_calendar.status(now) if m.get("holidays") else None
            said = f" NSE right now: {nse['text']}." if nse and nse.get("text") else ""
            special = market_calendar.special_session(now.date(), now) if m.get("holidays") else None
            if special is not None:
                day = (f"Today is {special}, and NSE holds a special trading session" if special
                       else "NSE is holding a special trading session today, on a day its calendar has shut")
                return ("closed", "SPECIAL SESSION",
                        f"{day}, at hours it sets by circular (Diwali's is Muhurat trading).{said} The tool "
                        "sits special sessions out - they are short and thin, and none is in "
                        "its tests - so no ticket is issued today. The analysis keeps "
                        "running so you can see where things are.")
            if holiday:
                return ("closed", "MARKET CLOSED",
                        f"Today is {holiday}, an NSE trading holiday - the exchange "
                        "is shut for the day. The analysis keeps running so you can "
                        f"see where things ended, but tickets are only issued from "
                        f"{hours} on a trading day.{said}")
            return ("closed", "MARKET CLOSED",
                    "The session is over. The analysis keeps running so you can see "
                    f"where things ended, but tickets are only issued from {hours}.{said}")

        # The closing auction. The market is open and the premium is still
        # moving, so every check below would pass - but from 15:15 the index
        # is a held value, and with it RSI, MACD, ADX, VWAP and the trend.
        # Issuing here means acting on a signal whose inputs stopped updating
        # twenty minutes ago while quoting a price that did not. Anything
        # already open is untouched: it is tracked on its own premium, which
        # is live, and it can still be closed until 15:40.
        if config.in_closing_auction(now, ref):
            return ("auction", "CLOSING AUCTION",
                    "From 15:15 every Nifty constituent is in NSE's closing "
                    "auction, so the index holds one value until the closing "
                    "prices publish around 15:35 - and every reading taken "
                    "from it is frozen with it. Options trade on until 15:40, "
                    "so anything already open is still tracked and can still "
                    "be closed. No new entry is issued on a stopped index.")

        # Waiting for the opening auction to settle only means something on a
        # market that has one. Applied to crypto it read "MARKET OPENING" every
        # night until 09:20 IST, which is neither an opening nor a reason.
        cut = _cfg("NO_NEW_TRADES_BEFORE", None)
        if config.market_for(ref)["always_open"]:
            cut = None
        if cut and (now.hour, now.minute) < (cut[0], cut[1]):
            return ("early", "MARKET OPENING",
                    f"No entries before {cut[0]:02d}:{cut[1]:02d} IST — the opening "
                    f"auction is still settling and the first candle barely "
                    f"exists. The signal is live; only the entry is held.")

        # The daily loss limit. Ahead of the limits switch on purpose: those
        # caps are about how much to trade, this is about how much a bad day
        # may cost, and it is only live once the account size is known.
        # Closed trades only - an open ticket's P&L is still moving, and a
        # limit that trips on a dip and un-trips on the bounce is no limit.
        limit = self.loss_limit()
        if limit:
            own = bool(index) and self.market in _cfg("DAILY_LOSS_LIMIT_PER_INSTRUMENT", ())
            booked = self.booked_net_today(index if own else None)
            if booked is not None and booked <= -limit:
                pct = self.loss_limit_pct()
                return ("loss_limit", "LOSS LIMIT",
                        f"Today's closed {index + ' ' if own else ''}trades are down {abs(booked):,.0f}, past "
                        f"the daily loss limit of {limit:,.0f} ({pct:g}% of the "
                        f"account). No new tickets today - the "
                        f"signal is still shown. A losing day ends here rather "
                        f"than being chased.")
        # One trade a day on this index (Trade settings; config.DAY_TRADES_CHOICES) - ahead of the limits switch, which
        # it does not need. Today's tickets are read off the trade log, so a restart forgets nothing.
        if index is not None and self.day_trades_for(index) == "one" \
                and any(c[0] == index for c in self.contracts_today()):
            return ("one_a_day", "ONE A DAY",
                    f"Today's {index} ticket has been taken (Trade settings: one trade a day) - the next one is "
                    f"tomorrow. The signal is still shown.")
        if not self.limits:
            return None
        issued, wins, stops, _locked = self.day_stats()
        if issued is None:
            return None
        cap = _cfg("DAILY_TARGET_WINS", 0)
        if cap and wins >= cap:
            return ("won", "DAY DONE",
                    f"{wins} trade{'s' if wins != 1 else ''} ran all the way to T3 "
                    f"today — that is the daily target. No new entries: the "
                    f"signal is still shown, but a good day is not worth "
                    f"handing back.")
        cap = _cfg("MAX_TRADES_PER_DAY", 0)
        if cap and issued >= cap:
            return ("maxed", "DAY LIMIT",
                    f"{issued} tickets issued today, which is the daily maximum. "
                    f"No new entries. The signal is still shown and logged.")
        return None

    # =====================================================================
    # the main entry point
    # =====================================================================
    def update(self, name, rec):
        """Feed one fresh recommendation in. Returns a list of events.

        Each event is {"kind": ..., ...} — "opened", "target", "stop",
        "closed". The caller turns them into whatever it has: a dialog, a
        toast, a line in a log, or nothing.
        """
        if not rec:
            return []
        with self.lock:
            book = self.books.get(name)
            if book is None:
                book = self.books[name] = IndexBook(name)
            book.last_rec = rec
            # How long the CURRENT reading's direction has held - shared by the entry
            # confirmation below (_consider) and, when EARLY_EXIT_ON_REVERSAL is on, an
            # early exit from an open ticket (_check_price): one clock, both ways. Updated
            # here, before either reads it, so both see this reading, not the last one.
            self._track_direction(book, rec)
            events = []
            # Order matters and matches the desktop: an already-open ticket is
            # checked against its frozen levels FIRST, so a target that was
            # reached is registered before anything decides whether a new
            # ticket may be issued in its place.
            events += self._track(book, rec)
            events += self._consider(book, rec)
            return events

    def _track_direction(self, book, rec):
        """Update book.confirm_dir/confirm_streak/confirm_since for THIS reading.

        Only ever called from update() - never from the public track(), which is how an
        AI-desk book (tickets tracked but never issued by these rules) is tracked instead.
        Such a book's confirm_dir simply stays None forever, which is exactly why the
        reversal-exit check below (gated on confirm_dir being set) never fires for it: the
        AI desk already re-asks itself on every candle close and decides in its own way.
        """
        direction = ((rec["bias"], rec["option_type"])
                     if rec.get("bias") not in (None, "NEUTRAL") else None)
        now = time.time()
        if direction == book.confirm_dir:
            book.confirm_streak += 1
        else:
            book.confirm_dir = direction
            book.confirm_streak = 1
            book.confirm_since = now
        return direction

    def track(self, name, rec):
        """Check an open ticket against a fresh reading, and nothing else - no
        new ticket is ever issued from here. For a book whose tickets are not
        the rules' own (the AI desk's): keep auto_rearm off on such a book."""
        if not rec:
            return []
        with self.lock:
            book = self.books.get(name)
            if book is None:
                return []
            book.last_rec = rec
            return self._track(book, rec)

    # ------------------------------------------------------------- tracking
    def _price_for(self, trade, rec):
        """Price of the LOCKED contract.

        Looked up by the trade's own frozen strike rather than taken from
        rec["live_ltp"], which reflects whatever strike is suggested *now* —
        possibly a different contract entirely.
        """
        if trade is None or rec is None:
            return None
        if trade["use_premium"]:
            oi = rec.get("option_chain")
            if not oi:
                return None
            # The chain on hand is for another expiry now - its price for
            # this strike belongs to a different contract. The tick stream,
            # subscribed to the ticket's own contract, carries it instead.
            if (trade.get("expiry") and oi.get("expiry")
                    and str(oi["expiry"])[:10] != str(trade["expiry"])[:10]):
                return self._streamed(trade)
            try:
                return signal_engine._find_strike_ltp(oi, trade["strike"],
                                                      trade["option_type"])
            except Exception:
                return None
        return rec.get("spot")

    def _streamed(self, trade):
        """The ticket's own contract as last streamed, or None. Used when the
        chain on hand is for another expiry, so a clear or the bell still logs
        a real exit price - they were logging none."""
        book = self.books.get(trade.get("index"))
        return book.live if book is not None else None

    def _track(self, book, rec):
        """Check an open ticket against its frozen levels, then re-arm if it
        closed naturally and the direction still holds."""
        trade = book.trade
        if trade is None or trade["status"] != "OPEN":
            return []
        events = self._check_price(book, self._price_for(trade, rec), rec)
        closed = book.trade is not None and book.trade["status"] != "OPEN"
        natural = closed and (trade_log.is_target_close(book.trade["status"])
                              or "stop-loss hit" in book.trade["status"])
        # a big candle's close never re-arms into the rules - they enter only on their own gates
        if natural and self.auto_rearm and rec.get("bias") != "NEUTRAL" and trade.get("system") != "big_candle":
            if self._rearm(book, rec):
                events.append({"kind": "opened", "index": book.name,
                               "rearmed": True, "trade": self._public_trade(book.trade)})
        return events

    def _check_price(self, book, price, rec):
        """One price against the FROZEN targets and a stop that can only ever
        move in the trade's favour.

        Independent of whatever the live signal says now: an in-progress trade
        keeps being tracked correctly long after the signal itself has moved
        on, which is the entire reason the levels were frozen.

        THE TRAILING STOP — asked for by the user on 22 Sep 2026 ("when the
        ltp hit target one and cross the stop loss should change to target
        1 ... if the strike have more way to go we can do the same way"):
        each target strictly before the trade's own exit rung becomes the new
        stop the instant price crosses it, so a reversal after reaching T1 (or
        T2) costs back only to that rung, never all the way to the original
        stop. The exit rung itself still just closes the trade outright - it
        is the ceiling, not another waypoint. Rule tickets and AI tickets
        share this one method (see ai_desk.py's self.book), so both get it.
        """
        trade = book.trade
        if trade is None or trade["status"] != "OPEN":
            return []
        events = []
        opt = trade["option_type"]
        sl_field = "premium_sl" if trade["use_premium"] else "index_sl"
        # Which way is TIGHTER. The stop sits below what the ticket tracks - a premium (a call's or a put's: both are
        # bought, both gain as they rise) or the index for a call - and above the index for a put. Until 8 Oct 2026 the
        # breakeven and the Supertrend trail below asked only "CE or PE", so on a premium-tracked PUT the trail could
        # move the stop DOWN from T1 and the breakeven never applied.
        below = trade["use_premium"] or opt == "CE"
        tighten = lambda cur, lvl: (max(cur, lvl) if below else min(cur, lvl)) if cur is not None else lvl

        if trade["use_premium"]:
            targets = trade["premium_targets"]
            # Premium targets are always "premium rising is good", CE or PE
            # alike — that is how build_recommendation computes them.
            hit_t = lambda v, t: v is not None and t is not None and v >= t
            hit_s = lambda v, s: v is not None and s is not None and v <= s
        else:
            targets = trade["index_targets"]
            if opt == "CE":
                hit_t = lambda v, t: v is not None and t is not None and v >= t
                hit_s = lambda v, s: v is not None and s is not None and v <= s
            else:                      # PE — the index falling is favourable
                hit_t = lambda v, t: v is not None and t is not None and v <= t
                hit_s = lambda v, s: v is not None and s is not None and v >= s

        # Which target ends the trade — frozen at entry for the same reason
        # the levels and the lots are. Moving the setting at lunchtime must not
        # retroactively change where the morning's trade was meant to exit.
        exit_key = trade.get("exit_at") or _cfg("EXIT_AT_TARGET", "T3")
        if exit_key not in TARGET_KEYS:
            exit_key = "T3"
        exit_i = TARGET_KEYS.index(exit_key)

        # STEP_STOP_AT_CANDLE_CLOSE (config.py, 13 Oct 2026): a rung's step to the stop waits for the candle that
        # touched it to close. Due ones are applied first - they belong to an earlier candle - so this candle's stop
        # check reads them, exactly as every study moved the stop "from the next candle".
        ratcheted = False
        pending = trade.get("stop_pending") or []
        if pending:
            now = now_ist()
            for p in [p for p in pending if p["at"] <= now]:
                pending.remove(p)
                if not trade["sl_hit"]:
                    new = tighten(trade[sl_field], p["level"])
                    if new != trade[sl_field]:
                        trade[sl_field] = new
                        ratcheted = True
                    trade.setdefault("stepped", []).append(p["rung"])

        # Captured BEFORE this tick's targets can move it - otherwise the very
        # tick that first reaches a rung would also read as hitting the stop
        # it just moved to, closing a winning trade as a stop-out.
        sl_before = trade[sl_field]
        if not trade["sl_hit"] and hit_s(price, sl_before):
            trade["sl_hit"] = True
            trade["sl_hit_time"] = now_ist().strftime("%H:%M:%S")
            events.append({"kind": "stop", "index": book.name, "price": price, "level": sl_before})

        # Only the Indian rules' tickets - what the evidence covers (their real T1 exits; t1_step_timing_study.py on their
        # entries). The AI desk's (never measured this way) and Exness CFDs (studied on real ticks) step on the touch.
        step_min = (_cfg("STEP_STOP_AT_CANDLE_CLOSE", 0)
                    if (self.market == "nse_index" and not trade.get("ai_reason") and not trade.get("cfd")
                        and (trade.get("system") or "rules") in ("rules", "trend_rider", "tv_rating")) else 0)
        be1 = breakeven_at_t1(trade)
        for i, key in enumerate(TARGET_KEYS):
            tv = targets[i] if targets and len(targets) > i else None
            if not trade["hit"][key] and hit_t(price, tv):
                trade["hit"][key] = True
                trade["hit_time"][key] = now_ist().strftime("%H:%M:%S")
                events.append({"kind": "target", "index": book.name, "target": key, "price": price, "level": tv})
                if tv is not None and i < exit_i and not trade["sl_hit"] and rules_exit(trade):
                    # RULES_EXIT "breakeven_t1": T1 moves the stop to the entry (never looser than it is); T2 nothing.
                    # "breakeven_t1_t2": the same, and T2 moves it to T1.
                    level = tv
                    if be1:
                        level = ((trade["entry_ltp"] if trade["use_premium"] else trade["entry_spot"]) if key == "T1"
                                 else targets[0] if key == "T2" and t1_at_t2(trade) and targets else None)
                        level = tighten(trade[sl_field], level) if level is not None else None
                    if level is None:
                        continue
                    if step_min:
                        # waits for this candle to close: the next step_min-minute boundary (candles start 09:15,
                        # a multiple of 15, so the clock's own quarter hours are the candle edges in both markets)
                        now = now_ist()
                        at = now.replace(second=0, microsecond=0) - dt.timedelta(minutes=now.minute % step_min) \
                            + dt.timedelta(minutes=step_min)
                        trade.setdefault("stop_pending", []).append({"rung": key, "level": level, "at": at})
                    else:
                        trade[sl_field] = level
                        trade.setdefault("stepped", []).append(key)
                        ratcheted = True

        # NEAR-TARGET STEPS (config.NEAR_TARGET_STEPS, per system - the Trend Rider's): close to T2 the stop moves to
        # T1, close to T3 to T2, so a trade that nearly reaches its target closes in profit if it turns (the user,
        # 8 Oct 2026). Measured on the ticket's own frozen levels and units (premium or index), from its entry.
        plan = near_plan(trade)
        if plan and not trade["sl_hit"] and targets:
            ref = trade["entry_ltp"] if trade["use_premium"] else trade["entry_spot"]
            done = trade.setdefault("near_steps", [])
            for n, (share, toward, to) in enumerate(plan):
                if n in done or toward not in TARGET_KEYS or to not in TARGET_KEYS:
                    continue
                tv = targets[TARGET_KEYS.index(toward)] if len(targets) > TARGET_KEYS.index(toward) else None
                sv = targets[TARGET_KEYS.index(to)] if len(targets) > TARGET_KEYS.index(to) else None
                if ref is None or tv is None or sv is None or not hit_t(price, ref + share * (tv - ref)):
                    continue
                done.append(n)
                new = tighten(trade[sl_field], sv)
                if new != trade[sl_field]:
                    trade[sl_field] = new
                    ratcheted = True
                    events.append({"kind": "stop_stepped", "index": book.name, "price": price, "level": sv,
                                   "to": to, "near": toward})

        # TIME-BASED BREAKEVEN (config.TIME_BREAKEVEN_MINUTES, 0 disables) — tested via
        # time_breakeven_study.py, 29 Sep 2026: KEEP, and robustly so — every wait time from
        # 30 minutes to 10 hours beat the live exit both in-sample and held-out on identical
        # entries, roughly doubling profit and roughly halving the worst drawdown in both
        # periods. If T1 has not been touched within this many minutes of entry, the stop
        # tightens to breakeven and never loosens again — it does not close the trade by
        # itself; target, the real stop and square-off are all unaffected. A T1 touch already
        # ratchets the stop to T1 above, more favourable than breakeven, so this only ever
        # matters — and only ever tightens further — while T1 is still untouched.
        # Per market (config.time_breakeven_minutes): off for crypto since 3 Oct 2026, the
        # Indian indices unchanged.
        wait_min = config.time_breakeven_minutes(trade.get("index") or book.name)
        if not rules_exit(trade):
            wait_min = 0          # one stop and target, as tested (an entry rule, the Trend Rider): no breakeven
        if (wait_min and not trade["sl_hit"] and not trade["hit"]["T1"]
                and not trade["time_breakeven_done"]):
            elapsed_min = (now_ist() - trade["entry_ts"]).total_seconds() / 60.0
            if elapsed_min >= wait_min:
                be = trade["entry_ltp"] if trade["use_premium"] else trade["entry_spot"]
                if be is not None:
                    current = trade[sl_field]
                    tightened = tighten(current, be)
                    if tightened != current:
                        trade[sl_field] = tightened
                        ratcheted = True
                trade["time_breakeven_done"] = True

        # SUPERTREND TRAIL AFTER T1 (config.TRAIL_AFTER_T1_SUPERTREND, True by
        # default) — tested via supertrend_trail_study.py, 2 Oct 2026: KEEP
        # against the REAL live exit (T1-ratchet included), both periods.
        # Once T1 has been touched, the stop keeps following the index's own
        # Supertrend line instead of sitting flat at T1 for the rest of the
        # trade — only ever tightening further, same as every ratchet above.
        # rec["supertrend"] is in INDEX points; on a premium-tracked ticket
        # it is converted the same way build_recommendation() converts
        # premium targets/stop at entry — a straight delta move off the
        # trade's own frozen entry anchor (entry_spot/entry_ltp), since
        # Supertrend is computed on the index, not the option. Skipped
        # outright on a missing/NaN reading (indicator still warming up)
        # rather than guessing a level.
        st = rec.get("supertrend") if rec else None
        t1_live = ("T1" in (trade.get("stepped") or [])) if step_min else trade["hit"]["T1"]
        if (_cfg("TRAIL_AFTER_T1_SUPERTREND", True) and t1_live and not be1
                and not trade["sl_hit"] and st is not None and rules_exit(trade)):
            if trade["use_premium"]:
                sign = 1 if opt == "CE" else -1
                st_level = trade["entry_ltp"] + sign * config.APPROX_ATM_DELTA * (st - trade["entry_spot"])
            else:
                st_level = st
            current = trade[sl_field]
            tightened = tighten(current, st_level)
            if tightened != current:
                trade[sl_field] = tightened
                ratcheted = True

        # THE ATR TRAIL of a TradingView-rating CFD rule (cfd_rules._apply_tv; crypto_tv_ratings_study.walk_trail): the
        # best price so far, and once it is atr_trail[0] in profit the stop follows atr_trail[1] behind it - only ever
        # tighter. Exness's own stop is moved too ("trailed"), but only when it has moved a quarter of that distance
        # since the last move sent: the ticket closes the position itself at its exact stop, and a move per tick would
        # flood MetaApi (the 4-5 Oct 429 freezes).
        at = trade.get("atr_trail")
        if at and not trade["sl_hit"] and price is not None and trade.get("trail_best") is not None:
            act, off = at
            best = max(trade["trail_best"], price) if opt == "CE" else min(trade["trail_best"], price)
            trade["trail_best"] = best
            ent = trade["entry_spot"]
            if (best - ent if opt == "CE" else ent - best) >= act:
                cur = trade[sl_field]
                new = tighten(cur, best - off if opt == "CE" else best + off)
                if new != cur:
                    trade[sl_field] = new
                    trade["trail_active"] = True
                    sent = trade.get("trail_sent")
                    if sent is None or abs(new - sent) >= 0.25 * off:
                        trade["trail_sent"] = new
                        ratcheted = True

        if trade["hit"][exit_key]:
            trade["status"] = f"CLOSED — {exit_key} hit (full target reached)"
        elif trade["sl_hit"] and trade.get("trail_active"):
            trade["status"] = "CLOSED — trailing stop hit"
        elif trade["sl_hit"]:
            # the last rung whose step had TAKEN EFFECT - a touch whose step was still waiting moved nothing
            trailed_to = next((k for k in reversed(TARGET_KEYS[:exit_i])
                               if k in (trade.get("stepped") or []) or (not step_min and trade["hit"][k])), None)
            trade["status"] = ("CLOSED — stop-loss hit (at T1, after T2)" if be1 and "T2" in (trade.get("stepped") or [])
                               else "CLOSED — stop-loss hit (at entry, after T1)" if trailed_to and be1
                               else f"CLOSED — stop-loss hit (trailed to {trailed_to})" if trailed_to
                               else "CLOSED — stop-loss hit")

        # A SUSTAINED REVERSAL (EARLY_EXIT_ON_REVERSAL, config.py - off by default, and only ever
        # for a book update() tracks: see _track_direction). Checked only once target and stop have
        # NOT already ended the trade this tick, so the two never race for the same close. The test
        # is exactly the one a fresh entry itself has to pass - the same clock, the same tick count,
        # just read against a position instead of nothing open - and firing it resets that clock, so
        # the next ticket, either direction, has to earn its own confirmation from scratch: without
        # that, this reversal's own just-satisfied clock would satisfy the entry gate again on the
        # very next reading, reopening the churn CLOSE_ON_SIGNAL_FLIP existed to describe.
        if trade["status"] == "OPEN" and _cfg("EARLY_EXIT_ON_REVERSAL", False) and not trade.get("rule_strategy"):
            rd = book.confirm_dir
            need_s = _cfg("SIGNAL_CONFIRM_SECONDS", 0)
            need_ticks = _cfg("SIGNAL_CONFIRM_TICKS", 1)
            if (rd is not None and rd[1] != opt
                    and need_s and (time.time() - (book.confirm_since or time.time())) >= need_s
                    and book.confirm_streak >= need_ticks):
                trade["status"] = "CLOSED — signal reversed and held"
                book.confirm_since = time.time()
                book.confirm_streak = 1

        # A CFD (Exness) is held 24 hours at most - the limit every Exness study walked with (96
        # fifteen-minute bars) - closed at the market after that. Options had their own expiry to
        # end them; a CFD has none, and every night held costs a buy its overnight swap.
        if trade["status"] == "OPEN" and trade.get("cfd"):
            limit = _cfg("CFD_MAX_HOLD_MINUTES", 0)
            if limit and (now_ist() - trade["entry_ts"]).total_seconds() / 60.0 >= limit:
                trade["status"] = f"CLOSED — time limit ({limit / 60:g} hours) reached"

        if trade["status"] != "OPEN":
            events.append(self._close(book, trade, price, rec))
        elif ratcheted:
            # A live order (Zerodha SL order, or Delta's own tool-held level)
            # follows this so the real stop actually moves too - see
            # live_orders.py / delta_orders.py's on_ticket_event("trailed", ...).
            # Never fired on a tick that also closes the trade: the close
            # itself cancels/exits the real position a moment later, so
            # repricing first would be a wasted broker call.
            self._emit("trailed", trade)
        return events

    # -------------------------------------------------------------- issuing
    def _consider_rule(self, book, rec):
        """An Exness entry rule's reading (cfd_rules.py, config.CFD_RULES) - issued exactly as it
        was tested (cfd_vote_search.py), with none of the engine's own entry gates in between:
        the session and the daily brake, a closed market, one position at a time, ONE decision
        per closed 15-minute candle taken in the first cfd_rules.RULE_ENTRY_WINDOW_S after it,
        and REENTRY_COOLDOWN_MIN after an exit."""
        done = []                       # a reversal's close, returned with whatever follows it

        def hold(code, short, why):
            book.wait_reason = (code, short, why)
            return list(done)
        # A rule that reverses (a TradingView-rating CFD rule, cfd_rules._apply_tv - as TradingView's own strategy
        # does): an opposite reading at a close ends the open ticket at the price now - an exit, so before any entry
        # gate - and the same close may then open the other way.
        info = rec.get("rule") or {}
        tr_ = book.trade
        if (info.get("reverse") and tr_ is not None and tr_["status"] == "OPEN" and tr_.get("rule_strategy")
                and info.get("ready") and info.get("fresh") and info.get("side")
                and ("CE" if info["side"] > 0 else "PE") != tr_["option_type"]
                and getattr(book, "last_rule_bar", None) != info.get("bar_close") and rec.get("spot") is not None):
            tr_["status"] = "CLOSED — opposite signal (reversed)"
            done.append(self._close(book, tr_, rec["spot"], rec))
        block = self.entry_block(book.name)
        if block is not None:
            return hold(*block)
        block = self._closed_hold(rec)
        if block is not None:
            return hold(*block)
        if book.trade is not None and book.trade["status"] == "OPEN":
            return hold("position_open", "POSITION OPEN",
                        "A ticket is already running on this instrument. It ends at its target, its stop or "
                        + ("the day's close." if self.market == "nse_index" else "24 hours."))
        info = rec.get("rule") or {}
        if not info.get("ready"):
            return hold("neutral", "NO SIGNAL", info.get("why") or "The rule has no reading yet.")
        if not info.get("side"):
            return hold("neutral", "NO SIGNAL", "The rule's votes and filters do not all agree on the last "
                        "15-minute close. It decides again at the next close.")
        # A ticket is a direction AND a stop AND a target, or it is not issued - whatever the reading's side
        # says (the 4 Oct 2026 ticket with none of them went to Exness as an unprotected SELL).
        want = "CE" if info.get("side", 0) > 0 else "PE"
        tg = rec.get("index_targets") or []
        if (rec.get("option_type") != want or rec.get("index_stop_loss") is None or len(tg) < 3
                or any(x is None for x in tg)):
            return hold("neutral", "NO SIGNAL", "The rule's reading has no complete set of levels (a direction, "
                        "a stop and a target), so no ticket is issued.")
        if getattr(book, "last_rule_bar", None) == info.get("bar_close"):
            return hold("neutral", "NEXT CLOSE", "This 15-minute close has already been decided. The next "
                        "decision is at the next close.")
        if not info.get("fresh"):
            return hold("neutral", "NEXT CLOSE", "The rule agreed on the last 15-minute close, but a decision is "
                        "only taken in the first two minutes after a close - as it was tested. The next one is at "
                        "the next close.")
        # An index option's ticket is frozen from its OWN live premium, as the engine's tickets are (_price_hold).
        block = self._price_hold(rec)
        if block is not None:
            return hold(*block)
        # The Trend Rider was tested with no wait after an exit - its "first close where it holds" is its own spacing.
        cd = 0 if info.get("no_cooldown") else _cfg("REENTRY_COOLDOWN_MIN", 0)
        if cd and book.last_close_at is not None and (now_ist() - book.last_close_at).total_seconds() < cd * 60:
            left = int(cd - (now_ist() - book.last_close_at).total_seconds() / 60) + 1
            return hold("reentry_cooldown", "COOLDOWN", f"{cd} minutes after the last exit before a new ticket - "
                        f"about {left} more minute{'s' if left != 1 else ''}.")
        block = self._levels_hold(rec) if info.get("system") != "big_candle" else None
        if block is not None:
            return hold(*block)
        block = self._far_hold(rec)
        if block is not None:
            return hold(*block)
        book.last_rule_bar = info.get("bar_close")
        if info.get("system") != "big_candle":
            book.last_bias_signature = (rec["bias"], rec["option_type"])
        book.wait_reason = None
        self._open(book, rec)
        return done + [{"kind": "opened", "index": book.name, "rearmed": False, "trade": self._public_trade(book.trade)}]

    def consider_big_candle(self, name, rec):
        """The day's first big 15-minute candle (big_candle.py) as one of this book's own tickets - live orders follow it
        as they follow any ticket on the index (the user, 26 Oct 2026: "add the big candle in our rules with live
        orders"). Only on an index switched on for it (big_candle_for), only when the index holds nothing, through the
        rule path: the one decision on its candle's close, in the first two minutes after it. It never closes or
        replaces a ticket that is open; while its own is open the rules' next entry waits - one position per index, the
        "first come" the six-year one-slot check measured. `rec` is big_candle.apply's copy of the reading."""
        if self.market != "nse_index" or not rec or self.big_candle_for(name) != "on":
            return []
        info = rec.get("rule") or {}
        if info.get("system") != "big_candle" or not (info.get("ready") and info.get("side") and info.get("fresh")):
            return []
        with self.lock:
            book = self.books.get(name)
            if book is None or (book.trade is not None and book.trade["status"] == "OPEN"):
                return []
            held = book.wait_reason
            evs = self._consider_rule(book, rec)
            if not any(e.get("kind") == "opened" for e in evs):
                book.wait_reason = held          # a big candle not taken never replaces the rules' own hold
            return evs

    def _consider(self, book, rec):
        """Whether to issue a ticket. The five gates, in the order the desktop
        applies them, with the same badge words."""
        if rec.get("rule") is not None:
            return self._consider_rule(book, rec)
        direction = book.confirm_dir          # this reading's direction - set by update(), just before this ran
        now = time.time()
        book.waiver_applied = False
        book.trend_waiver_applied = False
        book.t1_waiver_applied = False

        def hold(code, short, why):
            book.wait_reason = (code, short, why)
            return []

        # --- 0. the session and the daily brake ---------------------------
        # First of all - even before asking whether the indicators agree on
        # a direction. This used to sit after that question, and after the
        # confirmation gate below it, so a holiday/closed-session reason
        # could be masked by "the indicators do not agree on a direction
        # yet" whenever the signal happened to be sitting at NEUTRAL when
        # the session ended - which is exactly when the feed goes quiet and
        # nothing moves it off NEUTRAL again until trading resumes. Whether
        # the market is open at all is a more fundamental fact than what the
        # indicators say, and must never depend on which direction the
        # signal happened to be reading by chance. The user, 2 Oct 2026, on
        # an actual NSE holiday: "the tool should give a message... why the
        # market closed today."
        block = self.entry_block(book.name)
        if block is not None:
            book.confirm_since = now
            book.confirm_streak = 1
            return hold(*block)
        # 0b. a CFD (Exness) whose price has stopped is a closed market, whatever
        # the 24/7 crypto session says - gold from Friday night to Sunday night.
        block = self._closed_hold(rec)
        if block is not None:
            return hold(*block)

        if direction is None:
            return hold("neutral", "NO SIGNAL",
                        "The indicators do not agree on a direction yet.")

        # --- 1. the direction has to hold, measured in seconds -------------
        need_s = _cfg("SIGNAL_CONFIRM_SECONDS", 0)
        if need_s and (now - (book.confirm_since or now)) < need_s:
            left = int(need_s - (now - (book.confirm_since or now)))
            return hold("confirming", "CONFIRMING",
                        f"The direction has to hold for {need_s}s before a ticket "
                        f"is issued — about {max(1, left)}s to go.")
        if book.confirm_streak < _cfg("SIGNAL_CONFIRM_TICKS", 1):
            return hold("confirming", "CONFIRMING",
                        f"Waiting for {_cfg('SIGNAL_CONFIRM_TICKS', 1)} agreeing "
                        f"readings — {book.confirm_streak} so far.")

        # --- 2. same direction, already taken today ------------------------
        if direction == book.last_bias_signature:
            held = self._same_direction_hold(book, rec, direction)
            if held:
                return hold(*held)

        # --- 3. a floor under the gap between tickets ----------------------
        gap = _cfg("MIN_MINUTES_BETWEEN_TICKETS", 0)
        per_index = _cfg("TICKET_GAP_PER_INDEX", False)
        last_any = book.last_ticket_epoch() if per_index else self._last_any()
        waived = book.cooldown_waived or {}
        if (gap and last_any is not None and (now - last_any) < gap * 60
                and "gap" in waived and waived["gap"] == self._gap_ref(book)):
            book.waiver_applied = True
        elif gap and last_any is not None and (now - last_any) < gap * 60:
            left = int((gap * 60 - (now - last_any)) / 60) + 1
            scope = "on this index" if per_index else "across all indices"
            return hold("ticket_gap", "COOLDOWN",
                        f"A minimum of {gap} minutes between tickets {scope} — "
                        f"about {left} more minute{'s' if left != 1 else ''}.")

        # --- 4. a change of mind does not close a running trade ------------
        if (book.trade is not None and book.trade["status"] == "OPEN"
                and not _cfg("CLOSE_ON_SIGNAL_FLIP", False)):
            return hold("position_open", "POSITION OPEN",
                        "A ticket is already running on this index. It is left "
                        "alone to find its own target or stop.")

        # --- 5. the daily brake --------------------------------------------
        # Checked here rather than earlier so the confirm streak and the
        # direction signature still advance; otherwise the first trade after
        # the block lifts would fire on a stale streak.
        # (5. the daily brake now runs first, as step 0. It still does NOT
        # stamp last_bias_signature: doing so marked the direction "already
        # ticketed", and a signal at 09:17 locked the index out for the day.)

        # --- 6. the opening range has to be complete (and, if required, broken this way)
        # After the daily brake, so "market closed" and "closing auction" still
        # speak first. The confirm streak is left alone: once price does break,
        # the ticket goes at once rather than starting its 120 seconds again.
        held = self._regime_hold(rec)
        if held is not None:
            return hold(*held)

        # --- 6b. no entry into an RSI divergence (skills_study.py, variant D)
        held = self._divergence_hold(rec)
        if held is not None:
            return hold(*held)

        # --- 6c. every vote the trade's way, where the account asks for it ---
        held = self._votes_hold(book.name, rec)
        if held is not None:
            return hold(*held)

        # --- 7. worth taking: the final target pays at least the risk ------
        held = self._reward_hold(book.name, rec)
        if held is not None:
            return hold(*held)

        # --- 8. and can be bought without handing the edge to the spread ---
        held = self._spread_hold(rec)
        if held is not None:
            return hold(*held)

        # --- 9. and is not a strike already traded today -------------------
        held = self._strike_taken(book, rec)
        if held is not None:
            return hold(*held)

        # --- 10. and is frozen from the contract's own live price ----------
        held = self._price_hold(rec)
        if held is not None:
            return hold(*held)

        # --- 11. and yesterday's levels leave it room (when switched on) -----
        held = self._levels_hold(rec)
        if held is not None:
            return hold(*held)

        # --- 12. and, on the far expiry, that contract has a live price -----
        held = self._far_hold(rec)
        if held is not None:
            return hold(*held)

        events = []
        if book.trade is not None and book.trade["status"] == "OPEN":
            px = self._price_for(book.trade, rec)
            book.trade["status"] = "CLOSED — signal changed before target/SL was hit"
            events.append(self._close(book, book.trade, px, rec))
        book.last_bias_signature = direction
        book.wait_reason = None
        self._open(book, rec)
        events.append({"kind": "opened", "index": book.name, "rearmed": False,
                       "trade": self._public_trade(book.trade)})
        return events

    def _last_any(self):
        """The newest ticket across every index, as a time.time() stamp."""
        stamps = [b.last_ticket_epoch() for b in self.books.values()]
        stamps = [s for s in stamps if s is not None]
        return max(stamps) if stamps else None

    def _regime_hold(self, rec):
        """Held until the opening range is complete and - when
        REGIME_OR_REQUIRE_BREAK is on - until price has broken it in the trade's
        direction. Only for markets that have an opening; crypto has none."""
        if not _cfg("REGIME_OR_BREAK", False):
            return None
        if config.market_for(rec.get("index"))["always_open"]:
            return None
        orng = rec.get("opening_range") or {}
        need_break = bool(_cfg("REGIME_OR_REQUIRE_BREAK", True))
        if not orng.get("ready"):
            return ("or_wait", "OPENING RANGE",
                    "The first half hour, 09:15 to 09:45, sets the opening range. "
                    + ("Entries wait until it is complete, then need a break of it "
                       "in the trade's direction." if need_break else
                       "Entries wait until it is complete."))
        if not need_break:
            return None
        spot, hi, lo = rec.get("spot"), orng.get("high"), orng.get("low")
        if spot is None or hi is None or lo is None:
            return None
        if rec.get("option_type") == "CE" and spot <= hi:
            return ("or_break", "WAITING FOR BREAK",
                    f"A CE here is taken only above the opening-range high of "
                    f"{hi:,.2f}. Price is {spot:,.2f}, {hi - spot:,.2f} below it. "
                    f"Over three years this rule made about the same money on "
                    f"nearly half the trades, with a smaller worst losing run.")
        if rec.get("option_type") == "PE" and spot >= lo:
            return ("or_break", "WAITING FOR BREAK",
                    f"A PE here is taken only below the opening-range low of "
                    f"{lo:,.2f}. Price is {spot:,.2f}, {spot - lo:,.2f} above it. "
                    f"Over three years this rule made about the same money on "
                    f"nearly half the trades, with a smaller worst losing run.")
        return None

    def _price_hold(self, rec):
        """Held until the suggested option's OWN live price is in - Indian indices, premium-tracked tickets.

        The reading's premium can be the option chain's, and the chain is streamed only for some strikes: a suggestion
        that has just moved to a new strike carries a price seconds old in a fast market. 5 Oct 2026: a Nifty ticket
        froze 115.5 while that minute traded 120.95-128.9; the real buy filled 123.5, and the stop and targets sat
        where they would for a price nobody paid. The feed (feeds._fresh_premium) answers only off the socket, for
        this strike and side, within a few seconds; a second later it usually has it. A book with no feed behind it
        (fresh_price None) and every other market are left as they were."""
        if self.market != "nse_index" or self.fresh_price is None or rec.get("premium_source") != "live":
            return None
        try:
            px = self.fresh_price(rec["index"], rec)
        except Exception:
            px = None
        if px:
            return None
        return ("price_wait", "WAITING FOR PRICE",
                f"The {rec.get('suggested_strike')} {rec.get('option_type')}'s own live price has not arrived yet - "
                "the ticket is frozen from it, not from an older quote. Usually a second or two.")


    def _levels_hold(self, rec):
        """Yesterday's high, low or a floor pivot (levels.py) closer than config.LEVELS_ROOM_R x the trade's risk in its
        way - above a call's entry, below a put's - on an index this account has the check on (levels_for "on"). None
        when it is off, off the Indian market, or there is room (or no candles to read yesterday from)."""
        if self.market != "nse_index" or self.levels_for(rec.get("index")) != "on":
            return None
        try:
            import levels
            got = levels.blocking(rec.get("candles"), rec.get("spot"), rec.get("index_stop_loss"),
                                  rec.get("option_type") == "CE", _cfg("LEVELS_ROOM_R", 1.5))
        except Exception:
            got = None
        if got is None:
            return None
        name, lvl, dist, risk = got
        return ("levels", "LEVEL CLOSE",
                f"{name.capitalize()} at {lvl:,.0f} is only {dist:,.0f} points {'above' if rec.get('option_type') == 'CE' else 'below'} "
                f"- less than {_cfg('LEVELS_ROOM_R', 1.5):g}x the {risk:,.0f}-point risk (Trade settings: Levels on). "
                f"Waiting for room.")

    def _far_hold(self, rec):
        """An index this account trades on the far expiry (expiry_for "far"): the contract a ticket would buy - this
        strike and side, at the first expiry at least config.FAR_EXPIRY_DAYS days out - and its live price, put on
        rec["far_contract"]. Held when there is none: the experiment needs that contract's own price, and buying the
        nearest instead would quietly mix the two. None (no hold) on the nearest expiry, or off the Indian market."""
        if self.market != "nse_index" or self.expiry_for(rec.get("index")) != "far":
            return None
        days = _cfg("FAR_EXPIRY_DAYS", 14)
        got = None
        if self.far_quote is not None and rec.get("option_type") in ("CE", "PE") \
                and rec.get("suggested_strike") is not None:
            try:
                got = self.far_quote(rec["index"], rec["suggested_strike"], rec["option_type"])
            except Exception:
                got = None
        if not got or not got.get("ltp") or not got.get("expiry") \
                or signal_engine.onto_contract(rec, got) is None:
            return ("no_far_price", "NO FAR PRICE",
                    f"This index trades the expiry at least {days} days out (Trade settings), and there is no live "
                    f"price for that contract right now - so no ticket rather than the nearest expiry's instead.")
        rec["far_contract"] = got
        return None
    def _divergence_hold(self, rec):
        """Held while the entry runs into an RSI divergence against it - a new
        20-candle closing high for a CE (low for a PE) that RSI does not
        confirm. Indian indices only: that is where it was tested."""
        if not _cfg("SKIP_RSI_DIVERGENCE", False):
            return None
        if config.market_for(rec.get("index"))["always_open"]:
            return None
        df, side = rec.get("candles"), rec.get("option_type")
        if df is None or side not in ("CE", "PE") or len(df) < 30:
            return None
        try:
            closes = df["Close"]
            if not indicators.rsi_divergence(closes.to_numpy(),
                                             indicators.rsi(closes, 14).to_numpy(), side):
                return None
        except Exception:
            return None
        word = "high" if side == "CE" else "low"
        return ("rsi_divergence", "RSI DIVERGENCE",
                f"Price has just made a new 20-candle closing {word}, but RSI is more "
                f"than 2 points weaker than it was at the previous {word}: momentum is "
                f"not confirming the move. Over three years, skipping entries like this "
                f"made more in both the tested years and the held-out one, with a "
                f"shallower drawdown. Held until the divergence clears.")

    def _votes_hold(self, name, rec):
        """Held unless every vote is the trade's way, on an index this account set to "all" (votes_rule_for; the user,
        21 Oct 2026: "i want all 7 votes for the trade"). Trend, MACD, RSI and VWAP must each vote the trade's way - one
        not voting counts as not agreeing. PCR is the exception (the user, the same evening: "if PCR vote does make
        difference we can make as an exception just to show when it counts"): it sits inside 0.80-1.20 most of the day,
        so it counts only when it votes - against the trade, it holds it; neutral or no chain, it is shown, not
        required. Rules tickets only: the Trend Rider and the TradingView rating have their own entry rule, and never
        reach here (_consider_rule)."""
        if not name or self.votes_rule_for(name) != "all" or self.system_for(name) != "rules":
            return None
        side = 1 if rec.get("option_type") == "CE" else -1 if rec.get("option_type") == "PE" else 0
        if not side:
            return None
        votes = rec.get("votes") or {}
        names = _cfg("VOTES_ALL_NAMES", ("Trend", "MACD", "RSI", "VWAP"))
        optional = _cfg("VOTES_WHEN_CAST", ("PCR",))
        off = [n for n in names if votes.get(n) != side] + [n for n in optional if votes.get(n) == -side]
        if not off:
            return None

        def word(n):
            v = votes.get(n)
            if v is None:
                return f"{n} has no reading"
            return f"{n} is against" if v == -side else f"{n} is not voting"
        agree = sum(1 for n in names if votes.get(n) == side)
        return ("all_votes", "NOT ALL VOTES",
                f"Your setting for {name} needs all {len(names)} votes - {', '.join(names)} - to agree before a "
                f"ticket, with the ADX and room checks as well; PCR only counts when it votes, and then it has to "
                f"agree too. {agree} of {len(names)} agree for a {'call' if side > 0 else 'put'}: "
                f"{'; '.join(word(n) for n in off)}. Held until every one agrees. Change it in Trade settings.")

    def _reward_hold(self, name, rec):
        """Watch-only indices, then reward:risk to T3. Last of the gates, so
        every rule about WHEN has spoken before this one says whether the
        trade itself is worth having."""
        if name in _cfg("WATCH_ONLY_INDICES", ()):
            return ("watch_only", "WATCH ONLY",
                    f"{name} is shown but not ticketed. Since its weekly expiry "
                    f"ended in November 2024 the same rules have lost money on "
                    f"it (-62k per lot over the held-out year, after costs), "
                    f"while Nifty and Sensex made money. Remove it from "
                    f"WATCH_ONLY_INDICES in config.py to trade it again.")
        rr, need = reward_risk_t3(name, rec)
        if rr is None:
            return None
        if _below_t3_minimum(name, rec, rr, need):
            spot, risk = rec.get("spot"), rec.get("risk_points")
            t3 = (rec.get("index_targets") or [None, None, None])[2]
            return ("low_rr", "LOW REWARD",
                    f"The market has about {abs(t3 - spot):,.0f} points of room "
                    f"this way today and the stop is {risk:,.0f} away - "
                    f"{rr:.2f} to 1. There is not enough room for the trade to "
                    f"pay for the risk it takes. Held until the room is at "
                    f"least {need:g}x the distance to the stop.")
        return None

    def _closed_hold(self, rec):
        """Held when a CFD (Exness) has no live price, or its last real tick is older than
        config.CFD_STALE_QUOTE_S: that is a closed market - gold stops from Friday night to
        Sunday night and pauses daily - and its last price must not open a ticket, though
        the crypto session itself never closes. Not a CFD: never holds."""
        name = (rec or {}).get("index")
        if not config.is_cfd(name):
            return None
        age = rec.get("quote_age_s")
        if age is None:
            return ("closed", "NO LIVE PRICE",
                    f"No live {name} price from Exness yet, so no ticket can open. It waits "
                    "for the first quote.")
        limit = float(_cfg("CFD_STALE_QUOTE_S", 600))
        if age > limit:
            mins = int(age // 60)
            return ("closed", "MARKET CLOSED",
                    f"Exness has not quoted {name} for {mins} minute{'s' if mins != 1 else ''}, so "
                    "its market is closed right now (gold stops from Friday night to Sunday night "
                    "and pauses briefly each day). No ticket opens on the last price; it waits for "
                    "trading to resume.")
        return None

    def _spread_hold(self, rec):
        """Held when the contract's bid-ask spread is wider than
        MAX_SPREAD_PCT of its mid. Unknown spreads never block."""
        cap = config.max_spread_pct(rec.get("index"))     # per instrument: gold's spreads are 5-8%
        sp = rec.get("spread") or {}
        pct = sp.get("pct")
        if not cap or pct is None or pct <= cap:
            return None
        return ("wide_spread", "WIDE SPREAD",
                f"{rec.get('suggested_strike')} {rec.get('option_type')} is quoted "
                f"{sp['bid']:,.2f} bid / {sp['ask']:,.2f} ask - a spread of "
                f"{pct:.1f}% of the price. Buying at the offer and selling at "
                f"the bid gives that up before the market moves at all, and "
                f"no target here earns it back. Held until it is under "
                f"{cap:g}%. If you trade it anyway, use a limit order near the "
                f"middle, never a market order.")

    def _same_direction_hold(self, book, rec, direction):
        """Why a second ticket in a direction already taken today is held, or
        None if it may go.

        It may go when nothing is open, the cooldown has passed, and there is
        genuinely room left to reach the targets - measured as room ahead
        against risk to the stop, and held to a stricter bar than a first entry
        because the move has already had one leg.
        """
        side = direction[1]
        if not self.reentry:
            return ("same_direction", "ALREADY TAKEN",
                    f"This index was already ticketed {side} today, and re-entry "
                    f"in the same direction is off - the next ticket here waits "
                    f"for the direction to change.")
        if book.trade is not None and book.trade["status"] == "OPEN":
            return ("position_open", "POSITION OPEN",
                    "A ticket is already running on this index. It is left alone "
                    "to find its own target or stop.")
        mins = _cfg("REENTRY_COOLDOWN_MIN", 20)
        # From the later of the last entry and the last exit. Counted from the
        # entry alone, a trade stopped out 22 minutes in could be bought
        # straight back - exactly what this pause exists to prevent.
        ref = self._reentry_ref(book)
        if ref is not None:
            gap = (now_ist() - ref).total_seconds() / 60.0
            waived = book.cooldown_waived or {}
            manual_waiver = (gap < mins and "ref" in waived and waived["ref"] == ref)
            # WAIVE_COOLDOWN_ON_TRENDING_TARGET, backtested 2 Oct 2026
            # (conditional_cooldown_study.py) - a robust KEEP, every ADX
            # threshold swept. The LAST same-direction ticket here closed by
            # reaching its own target, and the market was still trending (ADX
            # at/above ADX_TREND_THRESHOLD) at that exact close - re-entering
            # now is riding a continuation, not chasing a loss, which is the
            # case this cooldown exists to prevent. A stop-out, a
            # time/square-off close, or a target hit in an already-fading
            # market (ADX already under the threshold) earns no waiver here
            # and falls straight through to the ordinary cooldown below.
            trend_waiver = (gap < mins and not manual_waiver
                             and _cfg("WAIVE_COOLDOWN_ON_TRENDING_TARGET", False)
                             and book.last_close_reason == "target"
                             and book.last_close_adx is not None
                             and book.last_close_adx >= _cfg("ADX_TREND_THRESHOLD", 20))
            # WAIVE_COOLDOWN_AFTER_T1_EXIT (t1_reentry_study.py, 13 Oct 2026 - KEEP): the same waiver after a T1 exit -
            # T1 touched, then its moved stop hit - with ADX still at/above the threshold at that close. 41.6% of
            # those trades went on to T2 the same day; re-entering catches some of that run without loosening the T1
            # stop, which every test (five of them) found costs money.
            t1_waiver = (gap < mins and not manual_waiver and not trend_waiver
                         and _cfg("WAIVE_COOLDOWN_AFTER_T1_EXIT", False)
                         and getattr(book, "last_close_t1", False)
                         and book.last_close_adx is not None
                         and book.last_close_adx >= _cfg("ADX_TREND_THRESHOLD", 20))
            if manual_waiver:
                # Skipped by hand. Only the clock is waived: the room check
                # below, and every gate after this one, still decide.
                book.waiver_applied = True
            elif trend_waiver:
                book.trend_waiver_applied = True
            elif t1_waiver:
                book.t1_waiver_applied = True
            elif gap < mins:
                return ("reentry_cooldown", "COOLDOWN",
                        f"Already ticketed {side} today. A second ticket the same "
                        f"way waits {mins} minutes after the last - about "
                        f"{max(1, int(round(mins - gap)))} to go - so a stop-out "
                        f"is not bought straight back.")
        need = float(_cfg("REENTRY_MIN_RR", 1.0))
        rr = rec.get("reach_to_risk")
        room, risk = rec.get("reach_points"), rec.get("risk_points")
        if rr is None or room is None:
            return ("reentry_no_room", "ROOM CHECK",
                    f"Already ticketed {side} today, and the room to run cannot be "
                    f"measured right now, so a second ticket is not issued on a "
                    f"guess.")
        if rr < need:
            return ("reentry_no_room", "NOT ENOUGH ROOM",
                    f"Same direction again, but only {room:,.0f} pts of room against "
                    f"{(risk or 0):,.0f} at risk ({rr:.2f}x). A second ticket this "
                    f"way needs at least {need:.1f}x - room at least as far as the "
                    f"stop - so the targets are really within reach.")
        return None

    def _reentry_allowed(self, book):
        """A SECOND ticket in a direction already ticketed today.

        Only with re-entry on, only with nothing open, and only after a
        cooldown — without which this fires once a second for as long as the
        trend lasts.
        """
        if not self.reentry:
            return False
        if book.trade is not None and book.trade["status"] == "OPEN":
            return False               # one position at a time
        if book.last_ticket_at is None:
            return True
        gap_min = (now_ist() - book.last_ticket_at).total_seconds() / 60.0
        return gap_min >= _cfg("REENTRY_COOLDOWN_MIN", 20)

    def _rearm(self, book, rec):
        """Re-arm after a natural close — through the SAME gates as any other
        entry.

        This used to call the open path directly, which meant it answered to
        nothing: not the daily cap, not the gap, not the opening window. A
        ticket whose stop was already breached would close and re-arm on the
        next evaluation, several times a second, until the chain refreshed.
        Thirteen tickets in twelve seconds against a cap of four, measured.
        """
        book.waiver_applied = False
        book.trend_waiver_applied = False
        book.t1_waiver_applied = False
        if rec.get("rule") is not None:
            return False                 # an entry rule decides only at a 15-minute close (_consider_rule)
        if self.entry_block(book.name) is not None:
            return False
        # Re-arm is only ever a second ticket the SAME way, so it answers to
        # the same-direction rules: the cooldown after the last exit and the
        # room check. It skipped both, and re-bought a stop-out 60 seconds
        # later. A signal that has turned the other way is not a re-arm at
        # all - it goes through _consider and its full confirmation.
        direction = ((rec.get("bias"), rec.get("option_type"))
                     if rec.get("bias") not in (None, "NEUTRAL") else None)
        if direction is None or direction != book.last_bias_signature:
            return False
        if self._same_direction_hold(book, rec, direction) is not None:
            return False
        # The trade-quality gates too. Re-arm skipped them, so a Bank Nifty
        # ticket could re-open while the index was watch-only, and a 0.6:1
        # trade could re-open straight after a stop on a 1:1 one.
        if (self._closed_hold(rec) is not None
                or self._regime_hold(rec) is not None
                or self._votes_hold(book.name, rec) is not None
                or self._reward_hold(book.name, rec) is not None
                or self._spread_hold(rec) is not None
                or self._strike_taken(book, rec) is not None
                or self._price_hold(rec) is not None
                or self._levels_hold(rec) is not None
                or self._far_hold(rec) is not None):
            return False
        last = self._last_any()
        gap_s = _cfg("MIN_MINUTES_BETWEEN_TICKETS", 0) * 60
        # The churn brake if one is set, and ALWAYS the anti-runaway floor.
        gap_s = max(gap_s, _cfg("REARM_MIN_SECONDS", 60))
        if last is not None and (time.time() - last) < gap_s:
            return False
        self._open(book, rec)
        return True

    def _open(self, book, rec):
        """Freeze this signal's entry, targets and stop as fixed numbers.

        Everything from here on checks live price against THESE, not against
        whatever the next cycle recalculates.
        """
        if self.fresh_price is not None and rec.get("premium_source") == "live":
            try:
                rec = signal_engine.rebase_premium(rec, self.fresh_price(rec["index"], rec))
            except Exception:
                pass
        # The far expiry (expiry_for "far"): the contract _far_hold found, its price and levels in place of the nearest's.
        far = None
        if rec.get("far_contract") and self.expiry_for(rec["index"]) == "far":
            moved = signal_engine.onto_contract(rec, rec["far_contract"])
            if moved is not None:
                rec, far = moved, moved["far_contract"]
        cfd = config.is_cfd(rec["index"])
        use_premium = (not cfd and rec.get("premium_source") == "live"
                       and rec.get("live_ltp") is not None)
        meta = config.INSTRUMENTS.get(rec["index"], {})
        stamp = now_ist()
        trade = {
            "index": rec["index"],
            "option_type": rec["option_type"],
            "strike": rec["suggested_strike"],
            # Frozen with the strike. On crypto the expiry is picked by spread
            # and can move while a ticket is open; without this the ticket
            # would silently start reading a different contract's price.
            "expiry": far["expiry"] if far else (rec.get("option_chain") or {}).get("expiry"),
            # Bought on the far expiry (Trade settings, config.EXPIRY_CHOICES): paper only (live_orders), and the page
            # names the contract's expiry - the chain on screen is still the nearest's.
            "far_expiry": bool(far),
            "contract": far.get("tradingsymbol") if far else None,
            "entry_time": stamp.strftime("%H:%M:%S"),
            "entry_ts": stamp,
            # The reasoning frozen at this instant. Without it, reading the
            # ticket an hour later explains what the market looks like *then*,
            # which is not the question — the question is always "why did it
            # fire?", and that answer must not drift.
            #
            # Guarded: explain() reaches into the option chain, and a chain
            # that is present but missing a field raises. Losing the frozen
            # reasoning is a bad outcome; losing the ticket because the prose
            # about it could not be generated would be a much worse one.
            "why": _safe_explain(rec),
            "entry_spot": rec["spot"],
            "entry_ltp": rec.get("live_ltp"),
            "use_premium": use_premium,
            "lot_size": meta.get("lot_size"),
            "lots": self.lots_for(book.name),          # frozen on purpose - this instrument's own lots
            # A CFD (Exness): the ticket is the instrument itself, and the spread
            # paid to get in and out is its cost - frozen with the entry.
            "cfd": cfd,
            "entry_spread": rec.get("cfd_spread") if cfd else None,
            # A CFD exit plan (config.cfd_exit_plan) or an entry rule (config.CFD_RULES, the Trend Rider): ONE
            # target, no T1 step-up or trail (the Trend Rider's own near-target steps aside - NEAR_TARGET_STEPS); a
            # rule's ticket has no reversal exit either.
            "plain_exit": rec.get("target_basis") in ("plain_r", "rule"),
            "rule_strategy": rec.get("target_basis") == "rule",
            # A TradingView-rating CFD rule's trailing stop (cfd_rules._apply_tv): [how far in profit before it starts,
            # how far behind the best price it follows], in price, frozen from the entry's ATR; the best price so far.
            "atr_trail": (list(rec["rule_trail"]) if cfd and rec.get("target_basis") == "rule" and rec.get("rule_trail")
                          else None),
            "trail_best": rec["spot"] if cfd and rec.get("rule_trail") else None,
            # Which system issued it: "trend_rider" (trend_rider.py), else the tool's own rules - the page's TR badge.
            "system": (rec.get("rule") or {}).get("system") or "rules",
            # A rule's reward:risk is fixed with its levels (target over stop); frozen so the open
            # ticket's panel keeps showing it after the rule's reading goes quiet.
            "reward_risk": rec.get("reach_to_risk") if rec.get("target_basis") == "rule" else None,
            # the rules' own stop plan (config.RULES_EXIT), frozen like exit_at; rules_exit() reads it
            "rules_exit": _cfg("RULES_EXIT", "steps") if self.market == "nse_index" else "steps",
            "exit_at":("T3" if rec.get("target_basis") in ("plain_r", "rule")
                        else _cfg("EXIT_AT_TARGET", "T3") if _cfg("EXIT_AT_TARGET", "T3") in TARGET_KEYS else "T3"),
            "index_targets": rec["index_targets"],
            "index_sl": rec["index_stop_loss"],
            "premium_targets": rec["premium_targets"],
            "premium_sl": rec["premium_stop_loss"],
            "hit": {k: False for k in TARGET_KEYS},
            "hit_time": {k: None for k in TARGET_KEYS},
            "sl_hit": False,
            "sl_hit_time": None,
            "time_breakeven_done": False,
            "status": "OPEN",
            "trade_id": f"{rec['index']}-{stamp.strftime('%Y%m%d-%H%M%S')}",
            # Issued only because you skipped a cooldown by hand. Kept with the
            # ticket and written to the log, so the record can show whether
            # those entries earn their keep separately from the ones the
            # rules let through on their own.
            "cooldown_skipped": bool(book.waiver_applied),
            # Issued only because WAIVE_COOLDOWN_ON_TRENDING_TARGET let it
            # through automatically - a same-direction continuation, not a
            # hand-chosen skip. Kept separate from cooldown_skipped above so
            # the two can be measured apart.
            "cooldown_waived_trend": bool(book.trend_waiver_applied),
            # ...and because WAIVE_COOLDOWN_AFTER_T1_EXIT did (a re-entry straight after a T1 exit)
            "cooldown_waived_t1": bool(book.t1_waiver_applied),
            # Set when this strike is not the one at the money because that one
            # was already traded today - so the ticket can say why it is here.
            "strike_swap": rec.get("strike_swap"),
        }
        self._commit_open(book, trade, rec, stamp)
        self._day_cache = None          # it counts against today from now
        self._contracts_cache = None    # and its strike is spoken for from now
        self._emit("opened", book.trade)

    def _commit_open(self, book, trade, rec, stamp):
        self._remember_open(book, trade, stamp)
        # Written to disk immediately rather than on close — if this dies
        # mid-trade there is still proof the signal happened.
        try:
            trade_log.log_open(book.trade, rec, stamp, path=self.path)
        except Exception:
            pass

    def _remember_open(self, book, trade, stamp):
        book.trade = trade
        book.cooldown_waived = None
        book.waiver_applied = False
        book.trend_waiver_applied = False
        book.t1_waiver_applied = False
        # A big-candle ticket (big_candle.py) holds the slot but is not the rules' own last ticket: their spacing,
        # cooldown and re-arm read only their own, as big_candle_6y_study / the one-slot check measured them.
        if book.trade.get("system") != "big_candle":
            book.last_ticket_at = stamp
        # The previous ticket's streamed price is not this one's.
        book.live = None

    def _emit(self, kind, trade):
        for fn in list(self.listeners):
            try:
                fn(kind, trade)
            except Exception:
                pass

    def _record_close(self, trade, rec, price, realized):
        try:
            trade_log.log_close(trade, rec, now_ist(), price, realized,
                                path=self.path)
        except Exception:
            pass

    def _close(self, book, trade, price, rec):
        """Log a ticket that has stopped being OPEN, and bank its P&L."""
        entry = trade["entry_ltp"] if trade["use_premium"] else trade["entry_spot"]
        realized = None
        if trade.get("cfd"):
            realized = cfd_pnl(trade, price)
            if realized is not None:
                self.session_net += realized
        elif (trade["use_premium"] and trade["lot_size"]
                and price is not None and entry is not None):
            realized = round((price - entry) * trade["lot_size"]
                             * trade.get("lots", 1), 2)
            self.session_net += realized
        self._record_close(trade, rec, price, realized)
        self._day_cache = None
        self._booked_cache = None        # a close changes today's booked P&L - the loss limit must see it now
        if trade.get("system") != "big_candle":       # the rules' own cooldown clock - not a big candle's exit
            book.last_close_at = now_ist()
            # For WAIVE_COOLDOWN_ON_TRENDING_TARGET: how this one closed, and the
            # trend strength at that moment - read back the NEXT time a
            # same-direction entry is considered here. rec is whatever the caller
            # had on hand at close (the live tick's rec for a natural close,
            # book.last_rec for a manual one) - never re-fetched, so this reflects
            # exactly what was known at the moment of closing, nothing fresher.
            book.last_close_reason = ("target" if trade_log.is_target_close(trade["status"])
                                       else "other")
            book.last_close_adx = (rec or {}).get("adx")
            book.last_close_t1 = bool(trade.get("sl_hit") and (trade.get("hit") or {}).get("T1")
                                      and not trade.get("plain_exit") and rules_exit(trade))     # a T1 STEP's exit
        row = {
            "trade_id": trade.get("trade_id"),                # so the page can say whether it was a live order
            "index": trade["index"], "strike": trade["strike"],
            "expiry": trade.get("expiry"),
            "option_type": trade["option_type"], "entry": entry,
            "exit": price, "entry_time": trade["entry_time"],
            "exit_time": now_ist().strftime("%H:%M:%S"),
            "status": trade["status"], "pnl": realized,
            "lots": trade.get("lots", 1),
        }
        self.closed.insert(0, row)
        del self.closed[40:]            # a session strip, not an archive
        self._emit("closed", trade)
        return {"kind": "closed", "index": book.name, "trade": row}

    def tick_price(self, name, price):
        """Check an open ticket against ONE streamed price.

        The analysis cycle runs every thirty seconds; ticks arrive several
        times a second. Without this, a target reached at 11:44:09 would be
        registered at 11:44:30 with the price it happened to have by then —
        which is not when it was reached and not what it was worth. The
        desktop has always checked on the tick, so the website does too.
        """
        if price is None:
            return []
        with self.lock:
            book = self.books.get(name)
            if book is None or book.trade is None or book.trade["status"] != "OPEN":
                return []
            evs = self._check_price(book, price, book.last_rec)
            for ev in evs:
                ev["live"] = True
            return evs

    def live_price(self, name, price):
        """Remember the newest streamed price for an index, so the ticket
        panel can quote a premium that is current rather than one that is up
        to a poll old."""
        with self.lock:
            book = self.books.get(name)
            if book is not None:
                book.live = price

    # =====================================================================
    # manual actions
    # =====================================================================
    def clear(self, name):
        """Drop a ticket without waiting for a target or a stop — for when
        you have decided not to take a signal and do not want it sitting on
        screen as OPEN. It is still logged, because it still happened."""
        with self.lock:
            book = self.books.get(name)
            if not book or book.trade is None:
                return None
            if book.trade["status"] == "OPEN":
                px = self._price_for(book.trade, book.last_rec)
                book.trade["status"] = "CLOSED — cleared manually"
                ev = self._close(book, book.trade, px, book.last_rec)
                book.trade = None
                return ev
            book.trade = None
            return None

    def close_ticket(self, name, status, price=None, trade_id=None):
        """Close an open ticket for a stated reason - the live-order intraday
        close at 15:20, an AI exit - logged at the price
        that caused it when there is one, else the ticket's own streamed price,
        else the chain's (which can be a REST pass old). With trade_id, only that
        ticket: a broker closing an older position (Exness's own stop, after a
        restart) must never close a newer ticket on the same instrument."""
        with self.lock:
            book = self.books.get(name)
            if not book or book.trade is None or book.trade["status"] != "OPEN":
                return None
            if trade_id is not None and book.trade.get("trade_id") != trade_id:
                return None
            px = price if price is not None else book.live
            if px is None:
                px = self._price_for(book.trade, book.last_rec)
            book.trade["status"] = status
            ev = self._close(book, book.trade, px, book.last_rec)
            book.trade = None
            return ev

    def skip_cooldown(self, name):
        """Let the next ticket on this index through its cooldown, once.

        Only the clock is lifted. The ticket is still issued by the rules on
        the next reading - the direction confirmed, room to the targets, reward
        to risk, the spread, one position at a time, the daily brake - so this
        cannot open anything those would refuse. Returns (ok, message).
        """
        with self.lock:
            book = self.books.get(name)
            if book is None:
                return False, "That index is not on this market."
            if book.trade is not None and book.trade["status"] == "OPEN":
                return False, "A ticket is already open on this index."
            code = (book.wait_reason or (None,))[0]
            if code not in ("reentry_cooldown", "ticket_gap"):
                return False, "Nothing on this index is waiting on a cooldown right now."
            book.cooldown_waived = {"ref": self._reentry_ref(book),
                                    "gap": self._gap_ref(book)}
            book.wait_reason = ("cooldown_skipped", "COOLDOWN SKIPPED",
                                "Cooldown skipped. The ticket is issued on the next "
                                "reading if every other check still passes.")
            return True, (f"Cooldown skipped on {name}. The ticket comes on the next "
                          f"reading if the other checks still pass.")

    def _reentry_ref(self, book):
        """What the same-direction cooldown counts from: the later of the last
        entry and the last exit on this index."""
        return max([t for t in (book.last_ticket_at, book.last_close_at) if t is not None],
                   default=None)

    def _gap_ref(self, book):
        """What the between-tickets gap counts from, as a datetime - stable
        between readings, unlike the float stamps the gap itself compares."""
        if _cfg("TICKET_GAP_PER_INDEX", False):
            return book.last_ticket_at
        stamps = [b.last_ticket_at for b in self.books.values() if b.last_ticket_at]
        return max(stamps) if stamps else None

    def clear_all(self):
        """The bulk form of clear() - drop every open ticket across every index in
        this book at once, without waiting for a target or a stop. Each one is
        still logged, because it still happened.

        Defensive per ticket, like close_all_at_bell(): one index's price lookup
        failing must not stop the rest from clearing too - the entire point of a
        bulk "get me out of everything" action is that it cannot half-work."""
        out = []
        with self.lock:
            for book in self.books.values():
                t = book.trade
                if t is None or t["status"] != "OPEN":
                    continue
                try:
                    px = self._price_for(t, book.last_rec)
                except Exception:
                    px = None
                t["status"] = "CLOSED — cleared manually"
                out.append(self._close(book, t, px, book.last_rec))
                book.trade = None
        return out

    def close_all_at_bell(self):
        """Square up every open ticket at the close.

        An intraday position does not survive the session, so leaving one
        marked OPEN is not caution — it is a missing row.
        """
        out = []
        with self.lock:
            for book in self.books.values():
                t = book.trade
                if t is None or t["status"] != "OPEN":
                    continue
                try:
                    px = self._price_for(t, book.last_rec)
                except Exception:
                    px = None
                t["status"] = "CLOSED — market closed with the trade still open"
                out.append(self._close(book, t, px, book.last_rec))
        return out

    # =====================================================================
    # reading
    # =====================================================================
    def _public_trade(self, trade, rec=None, live=None):
        if trade is None:
            return None
        # A streamed price beats a polled one: it is the same number, seconds
        # fresher, and it is what the desktop quotes.
        price = live if live is not None else (
            self._price_for(trade, rec) if rec is not None else None)
        entry = trade["entry_ltp"] if trade["use_premium"] else trade["entry_spot"]
        pnl = None
        if trade.get("cfd"):
            pnl = cfd_pnl(trade, price)
        elif (trade["use_premium"] and trade["lot_size"]
                and price is not None and entry is not None):
            pnl = round((price - entry) * trade["lot_size"] * trade.get("lots", 1), 2)
        return {
            "trade_id": trade.get("trade_id"),
            "index": trade["index"], "strike": trade["strike"],
            "expiry": trade.get("expiry"), "far_expiry": bool(trade.get("far_expiry")),
            "option_type": trade["option_type"],
            "status": trade["status"], "open": trade["status"] == "OPEN",
            "entry_time": trade["entry_time"],
            "entry": entry, "now": price, "pnl": pnl,
            "tracked_on": "premium" if trade["use_premium"] else "index",
            # A CFD ticket (Exness): BUY (CE) or SELL (PE) the instrument itself - no
            # strike, no expiry - and the spread it paid, frozen at entry.
            "cfd": bool(trade.get("cfd")), "entry_spread": trade.get("entry_spread"),
            "reward_risk": trade.get("reward_risk"),      # a rule's fixed one; None = the panel reads the live signal's
            "lots": trade.get("lots", 1), "lot_size": trade.get("lot_size"), "system": trade.get("system") or "rules",
            "targets": (trade["premium_targets"] if trade["use_premium"]
                        else trade["index_targets"]),
            "stop": (trade["premium_sl"] if trade["use_premium"]
                     else trade["index_sl"]),
            # the Trend Rider's near-target stop steps: where each fires, where it moves the stop, done or not
            "stop_steps": stop_steps(trade),
            # a rung's step waiting for its candle to close (STEP_STOP_AT_CANDLE_CLOSE): where the stop goes, and when
            "stop_pending": [{"rung": p["rung"], "level": p["level"], "at": p["at"].strftime("%H:%M")}
                             for p in (trade.get("stop_pending") or [])],
            "stepped": list(trade.get("stepped") or []),
            # the rules' fixed stop (config.RULES_EXIT "fixed"): the page says the stop stays where it is
            "fixed_stop": trade.get("rules_exit") == "fixed" and not rules_exit(trade),
            # RULES_EXIT "breakeven_t1": the page says the stop went to the entry at T1, not "trailed to T1"
            "be_at_t1": breakeven_at_t1(trade),
            "t1_at_t2": t1_at_t2(trade),
            # a TradingView-rating CFD rule's trail (cfd_rules._apply_tv): [start, gap] in price, and whether it is on
            "atr_trail": trade.get("atr_trail"), "trail_active": bool(trade.get("trail_active")),
            "hit": trade["hit"], "hit_time": trade["hit_time"],
            "sl_hit": trade["sl_hit"], "sl_hit_time": trade["sl_hit_time"],
            "exit_at": trade.get("exit_at", "T3"),
            "cooldown_skipped": bool(trade.get("cooldown_skipped")),
            "strike_swap": trade.get("strike_swap"),
            # The frozen INDEX levels, whichever way the ticket is tracked, so
            # the chance of reaching each can be priced from the live index -
            # a premium ticket's rungs are these same levels in option terms.
            "index_targets": trade.get("index_targets"),
            "index_stop": trade.get("index_sl"),
            # Where the INDEX was at entry, whichever way the ticket is tracked:
            # the chart draws the entry line in index points.
            "entry_spot": trade.get("entry_spot"),
        }

    def public(self, name, rec=None):
        """This index's ticket state, for a page to render."""
        with self.lock:
            book = self.books.get(name)
            if book is None:
                return {"ticket": None, "wait": None}
            rec = rec if rec is not None else book.last_rec
            wait = book.wait_reason
            return {
                "ticket": self._public_trade(book.trade, rec, book.live),
                "wait": ({"code": wait[0], "badge": wait[1], "why": wait[2],
                          "base": self._wait_base(wait[0], wait[2]), "left_s": self._wait_left_s(book)}
                         if wait else None),
            }

    # The three holds that are a clock - the direction must hold for N seconds, a second ticket the same way waits N
    # minutes after the last, a minimum gap between tickets - say how long is left as a NUMBER, so the page can count
    # it down every second instead of showing "about 47s to go" that only moves when a poll arrives (25 Sep 2026: "i
    # dont see that 20 sec holding text or 20 minutes holding text with timers"). Worked out from the same state the
    # gates read, at the moment it is asked for; None for every other hold.
    def _wait_left_s(self, book):
        code = (book.wait_reason or (None,))[0]
        try:
            if code == "confirming":
                need = _cfg("SIGNAL_CONFIRM_SECONDS", 0)
                if need and book.confirm_since is not None:
                    return round(max(0.0, need - (time.time() - book.confirm_since)), 1)
            elif code == "reentry_cooldown":
                ref = self._reentry_ref(book)
                if ref is not None:
                    return round(max(0.0, _cfg("REENTRY_COOLDOWN_MIN", 20) * 60 - (now_ist() - ref).total_seconds()), 1)
            elif code == "ticket_gap":
                gap = _cfg("MIN_MINUTES_BETWEEN_TICKETS", 0)
                last = book.last_ticket_epoch() if _cfg("TICKET_GAP_PER_INDEX", False) else self._last_any()
                if gap and last is not None:
                    return round(max(0.0, gap * 60 - (time.time() - last)), 1)
        except Exception:
            return None
        return None

    @staticmethod
    def _wait_base(code, why):
        """The reason without its "about N to go", for a page that shows a live clock beside it."""
        if code == "confirming":
            return re.sub(r"\s*\u2014\s*about \d+s to go\.$", ".", why)
        if code == "reentry_cooldown":
            return re.sub(r" - about \d+ to go - ", ", ", why)
        if code == "ticket_gap":
            return re.sub(r"\s*\u2014\s*about \d+ more minutes?\.$", ".", why)
        return why

    def session(self):
        """The day's totals — booked from the log, open from live prices.

        Booked is read back off disk rather than kept in memory, because
        restarting at lunchtime must not reset the morning to zero: those
        trades happened whether or not this process was running when they
        closed.
        """
        with self.lock:
            try:
                per_index, n = trade_log.booked_today(
                    now_ist().strftime("%Y-%m-%d"), path=self.path)
            except Exception:
                per_index, n = {}, 0
            booked = round(sum(per_index.values()), 2) if per_index else 0.0
            open_pnl = 0.0
            per = dict(per_index)
            for name, book in self.books.items():
                t = book.trade
                if t is None or t["status"] != "OPEN":
                    continue
                pub = self._public_trade(t, book.last_rec, book.live)
                if pub:
                    real_entry.apply(self.fill_source, pub)
                if pub and pub["pnl"] is not None:
                    open_pnl += pub["pnl"]
                    per[name] = round(per.get(name, 0.0) + pub["pnl"], 2)
            issued, wins, stops, locked = self.day_stats()
            return {
                "per_index": per,
                "booked": round(booked, 2),
                "open": round(open_pnl, 2),
                "net": round(booked + open_pnl, 2),
                "closed_today": n,
                "issued": issued, "wins": wins, "stops": stops, "locked": locked,
                "max_trades": _cfg("MAX_TRADES_PER_DAY", 0),
                "limits": self.limits,
                "recent": self.closed[:8],
                "lots": self.lots,
                "lots_by": {k: self.lots_for(k) for k in config.instruments_in(self.market)},
                "votes_by": ({k: self.votes_rule_for(k) for k in config.instruments_in(self.market)}
                             if self.market == "nse_index" else {}),
                "votes_choices": list(_cfg("VOTES_RULE_CHOICES", ())) if self.market == "nse_index" else [],
                "bigc_by": ({k: self.big_candle_for(k) for k in config.instruments_in(self.market)}
                            if self.market == "nse_index" else {}),
                "bigc_choices": (list(_cfg("BIG_CANDLE_CHOICES", ()))
                                 if self.market == "nse_index" and not self.rules_only() else []),
                "expiry_by": ({k: self.expiry_for(k) for k in config.instruments_in(self.market)}
                              if self.market == "nse_index" else {}),
                "expiry_choices": (list(_cfg("EXPIRY_CHOICES", ()))
                                   if self.market == "nse_index" and not self.rules_only() else []),
                "far_expiry_days": _cfg("FAR_EXPIRY_DAYS", 14),
                "levels_by": ({k: self.levels_for(k) for k in config.instruments_in(self.market)}
                              if self.market == "nse_index" else {}),
                "levels_choices": (list(_cfg("LEVELS_CHOICES", ()))
                                   if self.market == "nse_index" and not self.rules_only() else []),
                "levels_room_r": _cfg("LEVELS_ROOM_R", 1.5),
                "day_trades_by": ({k: self.day_trades_for(k) for k in config.instruments_in(self.market)}
                                  if self.market == "nse_index" else {}),
                "day_trades_choices": list(_cfg("DAY_TRADES_CHOICES", ())) if self.market == "nse_index" else [],
                "systems_by": {k: self.system_for(k) for k in config.instruments_in(self.market)
                               if self.market == "nse_index" or k in (_cfg("CRYPTO_SYSTEMS", {}) or {})},
                "system_choices": ([] if self.rules_only() else
                                   list(_cfg("SYSTEMS", ("rules",))) if self.market == "nse_index" else
                                   list(dict.fromkeys(s for k in config.instruments_in(self.market)
                                                      for s in self.system_choices_for(k)))),
                # each index's own (the TradingView rating is offered on Nifty and Bank Nifty only; crypto its own)
                "system_choices_by": {k: self.system_choices_for(k) for k in config.instruments_in(self.market)
                                      if self.system_choices_for(k)},
                "system_labels": dict(_cfg("CRYPTO_SYSTEM_LABELS", {}) or {}),
                "lot_choices": config.lot_choices(self.market),
                "capital": self.capital,
                "risk_pct": self.risk_pct,
                "risk_choices": list(_cfg("RISK_PCT_CHOICES", (1.0,))),
                "loss_limit": self.loss_limit(),
                "loss_limit_pct": self.loss_limit_pct(),
                "auto_rearm": self.auto_rearm,
                "reentry": self.reentry,
            }
