"""
live_orders.py — real Zerodha orders that follow a ticket
================================================================================
Asked for by the user on 17 Sep 2026: a switch per Indian index that makes the
tool take each ticket as a real trade, with the ticket's own targets and stop.
The user chose intraday (MIS) positions and to go live without a dry run.

WHAT A TICKET BECOMES, WHEN ITS INDEX IS SWITCHED ON
    1. BUY the ticket's exact contract (strike, type, expiry), lots x the lot
       size Zerodha lists - never the lot size in config - as a LIMIT order a
       little above the last price. Anything unfilled after FILL_WAIT_S is
       cancelled and only what filled is carried.
    2. The moment it fills, a STOP-LOSS LIMIT sell sits at Zerodha on the
       ticket's frozen stop. Zerodha does not accept stop-loss MARKET orders on
       index options, and a stop that lives at the exchange still works when
       this Mac is asleep, offline or restarting. If the stop cannot be placed
       the position is sold at once - it is never left unprotected.
       As the ticket's own staircase trailing stop moves (see tickets.py's
       _check_price(), added 22 Sep 2026), this resting order is repriced to
       match - modify_order(), never cancel-and-replace, so protection is
       never briefly absent. If a reprice is refused by Zerodha, the OLDER
       resting order is simply left in place: still real protection, just not
       trailed as tight as the ticket now reads.
    3. The ticket closes on T2 (or the stop, or Clear ticket): the stop order is
       cancelled and whatever is still held is sold with a LIMIT a little below
       the last price, repriced every REPRICE_S until it fills.
    4. At SQUARE_OFF (15:20), anything still open is closed, ticket and all,
       ahead of Zerodha's own intraday square-off around 15:25.

WHAT IS NEVER DONE
    No order for a ticket priced off the index rather than a live premium, for
    an index that was switched off when the ticket opened, from a second
    ticket on an index that already holds a position, after NO_ENTRY_AFTER, or
    beyond MAX_ENTRIES_PER_DAY. Every order is for this account only, with its
    own Zerodha token, and every step is written to <trade log>.live.json.

RESTARTS
    A restart closes every ticket in the record ("the tool stopped"), so a real
    position found open on start is sold too - the record and the account must
    not disagree about whether you are in a trade.

FUNDS (added 18 Sep 2026)
    Before an entry is sent, the account's cash is read from Zerodha and the
    order is not sent when it cannot pay for it - the note says by how much it
    falls short. funds_check() gives the AI desk the same answer for one
    ticket: yes or no and any shortfall, never the balance. If the funds cannot
    be read the order goes anyway: Zerodha checks them itself.

REAL FILLS (added 18 Sep 2026)
    Every closed position writes one line to <trade log>.live.fills.jsonl: what
    was really bought and at what average, the quantity-weighted average it was
    sold at (stop, sells, both), and the gross result. The AI desk's track
    record and Ask TradePicker read it beside the paper figures.

*** Zerodha rejects API orders from an IP that is not registered on the
*** developer console (SEBI, from 1 Apr 2026). That rejection is shown as-is.
"""
import datetime as dt
import json
import math
import os
import queue
import threading
import time

import config
from main import now_ist

# Midcap Select joined 11 Oct 2026 (the user: "can you add live trades for midcpnifty as well", after it ran on paper
# from 7 Oct). Its switch starts OFF like every other's. Its options are thin (see config.INSTRUMENTS["MIDCPNIFTY"]):
# the entry still goes through the same spread hold, mid-price chase and limit as the others.
INDICES = ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY")
EXCHANGE = {"NIFTY": "NFO", "BANKNIFTY": "NFO", "SENSEX": "BFO", "MIDCPNIFTY": "NFO"}
PRODUCT = "MIS"
SQUARE_OFF = (15, 20)
NO_ENTRY_AFTER = (15, 10)
ENTRY_BUFFER = 0.02
EXIT_BUFFER = 0.03
STOP_LIMIT_GAP = 0.05
FILL_WAIT_S = 20
# config.ENTRY_PRICE_MODE = "mid_chase": the entry starts at the middle of Zerodha's best bid and ask and is raised a
# step toward the ask every MID_STEP_S - never above the usual limit (live price + ENTRY_BUFFER), still cancelled at
# FILL_WAIT_S. The user, 6 Oct 2026: "yes build the mid price entry". Bid and ask are recorded on every entry either
# way, so a fill can be compared with the mid it could have had.
MID_CHASE_STEPS = 3
MID_STEP_S = 5
REPRICE_S = 5
MAX_EXIT_ATTEMPTS = 6
MAX_ENTRIES_PER_DAY = 10
VERIFY_S = 15                # how often an open position is checked against Zerodha's own positions
SETTLE_S = 10                # positions can lag a fill by a moment; not trusted to shrink a holding sooner
PLACING_WAIT_S = 15          # how long an unanswered entry is looked for before it is taken as never sent
POLL_S = 1.0
NOTES_KEPT = 30
FUNDS_CACHE_S = 30           # funds read for the AI desk are reused this long
CHARGES_ALLOWANCE = 60.0     # rupees kept aside for a buy's brokerage, fees and stamp duty

ACTIVE = ("placing", "entering", "open", "exiting", "attention")

_registry = {}
_registry_lock = threading.Lock()


def for_account(email, log_path, close_ticket, kite=None):
    """The one executor for an account. A feed is rebuilt when it goes idle and
    comes back; a second executor on the same positions could sell them twice,
    so the existing one is handed the new feed instead. That new feed's ticket
    book starts empty, so anything still held is sold, as on a restart."""
    key = (email or "").strip().lower()
    with _registry_lock:
        ex = _registry.get(key)
        if ex is None:
            ex = _registry[key] = Executor(email, log_path, kite=kite, close_ticket=close_ticket)
            return ex
    ex.close_ticket = close_ticket
    ex.recover_all("the tool's ticket tracking restarted while this position was open")
    return ex


def fills_path(log_path):
    return (log_path + ".live.fills.jsonl") if log_path else None


def read_fills(log_path, source=None):
    """The real fills of this account's closed live positions, oldest first -
    only those of `source` ("rule" or "ai") when given."""
    path = fills_path(log_path)
    out = []
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if source is None or r.get("source", "rule") == source:
                    out.append(r)
    except (OSError, TypeError):
        pass
    return out


def _floor_tick(x, tick):
    return round(max(tick, math.floor(x / tick + 1e-9) * tick), 2)


def _ceil_tick(x, tick):
    return round(math.ceil(x / tick - 1e-9) * tick, 2)


def _unanswered(exc):
    name = type(exc).__name__
    return name in ("NetworkException", "Timeout", "ReadTimeout", "ConnectionError", "ConnectTimeout")


def _kite_factory(email):
    def make():
        from kiteconnect import KiteConnect
        import user_kite
        token = user_kite.token_for(email)
        if not token:
            raise RuntimeError("Zerodha is not connected for this account today.")
        # The account's OWN app when it has one - and then its own IP, through its order proxy, since Zerodha takes
        # an order only from an IP on that app's developer account (user_kite.order_proxy_for).
        proxy = user_kite.order_proxy_for(email)
        k = KiteConnect(api_key=user_kite.api_key_for(email), **({"proxies": {"https": proxy}} if proxy else {}))
        k.set_access_token(token)
        return k

    def identity():
        """What a client is built from - the login, the app, the route. Executor.kite() builds a new client when this
        changes: a client built before the morning's login keeps the dead token all day otherwise (6 and 7 Oct 2026:
        the day's first entry read the funds and the quote with it - "Incorrect `api_key` or `access_token`")."""
        import user_kite
        return user_kite.token_for(email), user_kite.api_key_for(email), user_kite.order_proxy_for(email)
    make.identity = identity
    return make


class Executor:
    """One account's live orders on the Indian indices."""

    def __init__(self, email, log_path, kite=None, close_ticket=None, now=None, clock=None, start=True):
        self.email = email
        self.path = (log_path + ".live.json") if log_path else None
        self.log_path = log_path
        self.make_kite = kite or _kite_factory(email)
        self.kite_identity = getattr(self.make_kite, "identity", None) or (lambda: None)
        self.close_ticket = close_ticket or (lambda index, status: None)
        self.now = now or now_ist
        self.clock = clock or time.time
        self.lock = threading.RLock()
        self.q = queue.Queue()
        # Two switches per index, both off: the rule tickets' own, and the AI
        # desk's. An AI ticket is paper unless its own switch here is on.
        self.enabled = {k: False for k in INDICES}
        self.enabled_ai = {k: False for k in INDICES}
        self.positions = {}          # trade_id -> position
        self.notes = []              # newest first
        self.day = None
        self.entries_today = 0
        self._instruments = {}       # (exchange, day) -> rows
        self._kite = None
        self._kite_day = None
        self._kite_who = None
        self._funds = None           # (read at, cash available) - never shown to the bot
        self._load()
        self._recover()
        self.thread = None
        if start:
            self.thread = threading.Thread(target=self._loop, daemon=True, name=f"live:{email}")
            self.thread.start()

    # ------------------------------------------------------------ disk
    def _load(self):
        if not self.path:
            return
        try:
            with open(self.path) as fh:
                s = json.load(fh)
        except Exception:
            return
        self.enabled.update({k: bool(v) for k, v in (s.get("enabled") or {}).items() if k in INDICES})
        self.enabled_ai.update({k: bool(v) for k, v in (s.get("enabled_ai") or {}).items() if k in INDICES})
        self.positions = s.get("positions") or {}
        self.notes = s.get("notes") or []
        self.day = s.get("day")
        self.entries_today = int(s.get("entries_today") or 0)

    def _save(self):
        if not self.path:
            return
        with self.lock:
            today = self._today()
            keep = {t: p for t, p in self.positions.items()
                    if p.get("day") == today or p.get("state") in ACTIVE}
            self.positions = keep
            data = {"enabled": self.enabled, "enabled_ai": self.enabled_ai,
                    "positions": keep, "notes": self.notes[:NOTES_KEPT],
                    "day": self.day, "entries_today": self.entries_today}
            tmp = self.path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(data, fh, default=str)
            os.replace(tmp, self.path)

    def _today(self):
        return self.now().strftime("%Y-%m-%d")

    def _note(self, index, text, level="info", pos=None):
        with self.lock:
            entry = {"at": self.now().strftime("%H:%M:%S"), "index": index, "text": text, "level": level}
            self.notes.insert(0, entry)
            del self.notes[NOTES_KEPT:]
            if pos is not None:
                pos.setdefault("log", []).append(entry)
        print(f"[live] {self.now():%Y-%m-%d %H:%M:%S} {index}: {text}", flush=True)

    # ------------------------------------------------------------ the switch
    def switches(self, source="rule"):
        return self.enabled_ai if source == "ai" else self.enabled

    def set_enabled(self, index, on, source="rule"):
        if index not in INDICES:
            raise ValueError("That index cannot place live orders.")
        if source not in ("rule", "ai"):
            raise ValueError("Unknown kind of ticket.")
        with self.lock:
            self.switches(source)[index] = bool(on)
            self._save()
        what = "AI trades on " + index if source == "ai" else index
        self._note(index, f"Live orders for {what} switched "
                          + ("ON." if on else "OFF. An open position is still managed to its exit."))
        if on:
            self.q.put(("warm", {}, {}))
        return self.switches(source)[index]

    # ------------------------------------------------------------ ticket events
    def on_ticket_event(self, kind, trade, source="rule", **info):
        """Called from inside a ticket engine's lock: only queue, never wait.
        `source` says whose ticket it is - the rules' or the AI desk's - and each
        has its own switch and its own live position per index."""
        if not trade or trade.get("index") not in INDICES:
            return
        info = dict(info, source=source)
        if kind == "opened":
            self.q.put(("open", dict(trade), info))
        elif kind == "closed":
            self.q.put(("close", {"trade_id": trade.get("trade_id"), "index": trade.get("index"),
                                  "status": trade.get("status")}, info))
        elif kind == "trailed":
            self.q.put(("trail", dict(trade), info))

    def _loop(self):
        while True:
            try:
                item = self.q.get(timeout=POLL_S)
            except queue.Empty:
                item = None
            try:
                if item:
                    self.handle(*item)
                self.poll()
            except Exception as exc:
                self._note("-", f"Unexpected error in the live-order loop: {type(exc).__name__}: {exc}", "error")

    def handle(self, what, trade, info):
        if what == "open":
            self._enter(trade, (info or {}).get("source") or "rule")
        elif what == "warm":
            for index in INDICES:
                if self.enabled.get(index) or self.enabled_ai.get(index):
                    self._rows(EXCHANGE[index])
        elif what == "trail":
            pos = self.positions.get(trade.get("trade_id"))
            if pos is not None:
                self._reprice_stop(pos, trade.get("premium_sl"))
        else:
            pos = self.positions.get(trade.get("trade_id"))
            if pos is not None:
                reason = (f"the ticket closed ({trade.get('status') or 'closed'})" if what == "close"
                          else info.get("reason") or "the tool restarted while this position was open")
                # Remembered for an entry whose fate is not known yet: when it
                # turns out to have reached Zerodha, it is sold, not protected.
                pos["ticket_closed"] = reason
                self._exit(pos, reason)
        self._save()

    # ------------------------------------------------------------ kite
    def kite(self):
        today = self._today()
        try:
            who = self.kite_identity()
        except Exception:
            who = self._kite_who                     # cannot tell: keep the client rather than fail the call
        if self._kite is None or self._kite_day != today or who != self._kite_who:
            self._kite, self._kite_day, self._kite_who = self.make_kite(), today, who
        return self._kite

    def _rows(self, exch):
        key = (exch, self._today())
        rows = self._instruments.get(key)
        if rows is None:
            rows = self._instruments[key] = [
                r for r in self.kite().instruments(exch)
                if r.get("name") in INDICES and r.get("instrument_type") in ("CE", "PE")]
            for old in [k for k in self._instruments if k[1] != key[1]]:
                del self._instruments[old]
        return rows

    def _contract(self, index, strike, option_type, expiry):
        rows = [r for r in self._rows(EXCHANGE[index]) if r.get("name") == index]
        want = str(expiry or "")[:10]
        for r in rows:
            if (str(r.get("expiry"))[:10] == want and r.get("instrument_type") == option_type
                    and float(r.get("strike") or 0) == float(strike)):
                return r
        return None

    def _quote(self, pos):
        """{bid, ask, ltp} for the contract right now off Zerodha's quote (best of its depth), or None."""
        try:
            key = f"{pos['exchange']}:{pos['tradingsymbol']}"
            q = (self.kite().quote([key]) or {}).get(key) or {}
            depth = q.get("depth") or {}
            bid = float(((depth.get("buy") or [{}])[0]).get("price") or 0)
            ask = float(((depth.get("sell") or [{}])[0]).get("price") or 0)
            ltp = float(q.get("last_price") or 0)
            return {"bid": bid or None, "ask": ask or None, "ltp": ltp or None}
        except Exception:
            return None

    def _ltp(self, pos):
        try:
            key = f"{pos['exchange']}:{pos['tradingsymbol']}"
            return float(self.kite().ltp([key])[key]["last_price"])
        except Exception:
            return None

    def _history(self, order_id):
        h = self.kite().order_history(order_id) or []
        return h[-1] if h else {}

    def _place(self, pos, **kw):
        return str(self.kite().place_order(
            variety="regular", exchange=pos["exchange"], tradingsymbol=pos["tradingsymbol"],
            product=PRODUCT, validity="DAY", tag=pos["tag"], **kw))

    # ------------------------------------------------------------ funds
    def _available(self, fresh=False):
        """Cash that can pay an option premium, from Zerodha: the smaller of
        `net` and `live_balance`. A premium is paid in cash - pledged collateral
        counts in `net` but cannot pay for a bought option. None if Zerodha
        does not say."""
        now = self.clock()
        if not fresh and self._funds and now - self._funds[0] < FUNDS_CACHE_S:
            return self._funds[1]
        m = self.kite().margins("equity") or {}
        vals = []
        for v in (m.get("net"), (m.get("available") or {}).get("live_balance")):
            try:
                if v is not None:
                    vals.append(float(v))
            except (TypeError, ValueError):
                pass
        avail = min(vals) if vals else None
        self._funds = (now, avail)
        return avail

    def funds_check(self, need):
        """Would the account's cash pay for an order costing `need` rupees, with
        charges? {"enough": True/False, "shortfall": rupees or None}, or
        {"enough": None} when it cannot be read. This is all the AI desk is
        told - the balance itself never leaves this class."""
        try:
            avail = self._available()
        except Exception:
            avail = None
        if avail is None or not need:
            return {"enough": None, "note": "Zerodha's funds could not be read just now."}
        short = round(float(need) + CHARGES_ALLOWANCE - avail, 2)
        return {"enough": short <= 0, "shortfall": short if short > 0 else None}

    def fills(self, source=None):
        """The real fills of closed positions - see read_fills."""
        return read_fills(self.log_path, source)

    # ------------------------------------------------------------ entry
    def _enter(self, trade, source="rule"):
        index, tid = trade["index"], trade.get("trade_id")
        if index == "BANKNIFTY": return
        who = "AI " if source == "ai" else ""
        now = self.now()
        today = self._today()
        with self.lock:
            if self.day != today:
                self.day, self.entries_today = today, 0
            if not self.switches(source).get(index):
                return
            if not tid or tid in self.positions:
                return
            if any(p.get("index") == index and p.get("source", "rule") == source
                   and p.get("state") in ACTIVE for p in self.positions.values()):
                self._note(index, f"No live order: this index already holds a live {who}position.", "warn")
                return
            if (now.hour, now.minute) >= NO_ENTRY_AFTER:
                self._note(index, f"No live order: tickets after {NO_ENTRY_AFTER[0]}:{NO_ENTRY_AFTER[1]:02d} "
                                  "stay on paper - too close to the 15:20 close.", "warn")
                return
            if self.entries_today >= MAX_ENTRIES_PER_DAY:
                self._note(index, f"No live order: {MAX_ENTRIES_PER_DAY} live entries today is the hard cap.", "warn")
                return
            if trade.get("far_expiry") and not getattr(config, "FAR_EXPIRY_LIVE_ORDERS", False):
                self._note(index, "No live order: this ticket is on the far expiry (Trade settings) - paper only "
                                  "until it has proved itself.", "warn")
                return
            if not trade.get("use_premium") or trade.get("premium_sl") is None:
                self._note(index, "No live order: this ticket is priced off the index, not a live option "
                                  "premium, so its stop is not a premium level.", "warn")
                return
            pos = self.positions[tid] = {
                "trade_id": tid, "index": index, "day": today, "state": "placing", "source": source,
                "strike": trade.get("strike"), "option_type": trade.get("option_type"),
                "expiry": str(trade.get("expiry") or "")[:10], "lots": trade.get("lots") or 1,
                "stop_trigger": trade.get("premium_sl"), "t2": (trade.get("premium_targets") or [None, None])[1],
                "paper_entry": trade.get("entry_ltp"),
                "tag": ("TP" + index[:2] + now.strftime("%H%M%S")),
                "entry_order_id": None, "stop_order_id": None, "exit_order_id": None,
                "filled_qty": 0, "avg_price": None, "stop_filled": 0, "exit_filled": 0,
                "exit_attempts": 0, "created": now.isoformat(), "log": [],
            }
            self.entries_today += 1
            self._save()
        try:
            inst = self._contract(index, pos["strike"], pos["option_type"], pos["expiry"])
            if not inst:
                return self._fail(pos, f"Zerodha lists no {index} {pos['strike']} {pos['option_type']} "
                                       f"expiring {pos['expiry']} - no order placed.")
            lots = int(float(pos["lots"]))
            lot_size = int(inst["lot_size"])
            pos.update(tradingsymbol=inst["tradingsymbol"], exchange=EXCHANGE[index],
                       tick=float(inst.get("tick_size") or 0.05), lot_size=lot_size, qty=lots * lot_size)
            if lots < 1:
                return self._fail(pos, "No live order: the ticket is for less than one lot.")
            q = self._quote(pos)
            if q:
                pos["quote_bid"], pos["quote_ask"], pos["quote_ltp"] = q["bid"], q["ask"], q["ltp"]
            ltp = (q or {}).get("ltp") or self._ltp(pos) or trade.get("entry_ltp")
            if not ltp:
                return self._fail(pos, "No live order: no live price for the contract.")
            cap = _ceil_tick(float(ltp) * (1 + ENTRY_BUFFER), pos["tick"])
            limit, pos["entry_mode"], pos["entry_cap"] = cap, "ltp_buffer", cap
            if str(getattr(config, "ENTRY_PRICE_MODE", "ltp_buffer")) == "mid_chase":
                bid, ask = (q or {}).get("bid"), (q or {}).get("ask")
                if bid and ask and ask >= bid > 0:
                    mid = (bid + ask) / 2.0
                    steps = list(dict.fromkeys(min(cap, _ceil_tick(mid + (ask - mid) * k / MID_CHASE_STEPS, pos["tick"]))
                                               for k in range(MID_CHASE_STEPS + 1)))       # no repeated price
                    limit = steps[0]
                    pos.update(entry_mode="mid_chase", entry_steps=steps, entry_step=0)
                else:
                    self._note(index, "No bid/ask from Zerodha for a mid-price entry - the usual limit "
                                      "(live price + 2%).", "warn", pos)
            pos["entry_limit"] = limit
            need = cap * pos["qty"] + CHARGES_ALLOWANCE
            try:
                avail = self._available(fresh=True)
            except Exception as exc:
                avail = None
                self._note(index, f"Could not read the account's funds ({self._why(exc)}) - sending the "
                                  "order anyway; Zerodha checks funds itself.", "warn", pos)
            if avail is not None and need > avail:
                pos["funds_short"] = round(need - avail, 2)
                return self._fail(pos, f"Not enough funds in Kite: this order needs about Rs {need:,.0f} "
                                       f"({pos['qty']} x {cap} plus charges) and the account is short by "
                                       f"Rs {need - avail:,.0f}. No order sent.")
            pos["sending"] = True
            pos["entry_order_id"] = self._place(pos, transaction_type="BUY", quantity=pos["qty"],
                                                order_type="LIMIT", price=limit)
            pos["state"], pos["entry_at"] = "entering", self.clock()
            book = (f", bid {pos['quote_bid']} / ask {pos['quote_ask']}" if pos.get("quote_bid") and pos.get("quote_ask")
                    else "")
            how = " - mid price, raised toward the ask if not filled" if pos["entry_mode"] == "mid_chase" else ""
            self._note(index, f"{who}ticket: BUY {pos['qty']} {pos['tradingsymbol']} limit {limit} sent "
                              f"(order {pos['entry_order_id']}{book}){how}.", pos=pos)
        except Exception as exc:
            if pos.get("sending") and not pos.get("entry_order_id") and _unanswered(exc):
                # It may have reached Zerodha. Look for it by its tag rather than
                # guess either way.
                pos["state"], pos["placing_at"] = "placing", self.clock()
                self._note(index, f"Zerodha did not answer the entry ({self._why(exc)}) - checking "
                                  "whether it arrived.", "warn", pos)
            else:
                self._fail(pos, f"Entry order refused: {self._why(exc)}")
        finally:
            self._save()

    def _fail(self, pos, text):
        pos["state"] = "failed"
        self._note(pos["index"], text + " The ticket carries on as a paper ticket.", "error", pos)
        self._save()

    def _why(self, exc):
        if type(exc).__name__ == "TokenException":
            self._kite = None
        msg = str(exc) or type(exc).__name__
        if " IP" in f" {msg}" or "whitelist" in msg.lower():
            msg += " (Is this connection's static IP registered on developers.kite.trade?)"
        return msg

    def _check_entry(self, pos):
        h = self._history(pos["entry_order_id"])
        status = h.get("status")
        pos["filled_qty"] = int(h.get("filled_quantity") or 0)
        if h.get("average_price"):
            pos["avg_price"] = float(h["average_price"])
        if status == "COMPLETE":
            return self._protect(pos)
        if status in ("REJECTED", "CANCELLED"):
            if pos["filled_qty"] > 0:
                return self._protect(pos)
            pos["entry_status"] = status          # Zerodha's own final word - vm_precheck reads it
            return self._fail(pos, f"Entry order {status.lower()} by Zerodha: {h.get('status_message') or 'no reason given'}.")
        steps, k = pos.get("entry_steps") or [], int(pos.get("entry_step") or 0)
        waited = self.clock() - pos.get("entry_at", 0)
        if (pos.get("entry_mode") == "mid_chase" and k < len(steps) - 1 and waited < FILL_WAIT_S
                and waited >= (k + 1) * MID_STEP_S):
            try:
                self.kite().modify_order(variety="regular", order_id=pos["entry_order_id"], price=steps[k + 1])
                pos["entry_step"], pos["entry_limit"] = k + 1, steps[k + 1]
                self._note(pos["index"], f"Not filled at {steps[k]} - raised to {steps[k + 1]} "
                                         f"(step {k + 1} of {len(steps) - 1} toward the ask).", pos=pos)
            except Exception as exc:
                pos["entry_step"] = len(steps) - 1           # stop chasing; the cancel at FILL_WAIT_S still applies
                self._note(pos["index"], f"Could not raise the entry price ({self._why(exc)}).", "warn", pos)
            return
        if waited >= FILL_WAIT_S:
            try:
                self.kite().cancel_order(variety="regular", order_id=pos["entry_order_id"])
            except Exception:
                pass
            h = self._history(pos["entry_order_id"])
            pos["filled_qty"] = int(h.get("filled_quantity") or 0)
            # The order's status AFTER the cancel: CANCELLED is confirmed; anything else means the cancel may not have
            # landed and the order could still fill - vm_precheck keeps blocking a restart on it (6 Oct 2026).
            pos["entry_status"] = h.get("status")
            if h.get("average_price"):
                pos["avg_price"] = float(h["average_price"])
            if pos["filled_qty"] > 0:
                self._note(pos["index"], f"Entry only partly filled in {FILL_WAIT_S}s: carrying "
                                         f"{pos['filled_qty']} of {pos['qty']}.", "warn", pos)
                return self._protect(pos)
            return self._fail(pos, f"Entry not filled within {FILL_WAIT_S}s at {pos['entry_limit']} or better "
                                   "- cancelled, nothing bought.")

    def _protect(self, pos):
        """Put the stop at Zerodha. A position that cannot be protected is sold."""
        trig = _floor_tick(float(pos["stop_trigger"]), pos["tick"])
        limit = _floor_tick(trig * (1 - STOP_LIMIT_GAP), pos["tick"])
        self._note(pos["index"], f"Bought {pos['filled_qty']} at {pos['avg_price']}.", pos=pos)
        pos["filled_at"] = pos["verified_at"] = self.clock()
        if pos.get("ticket_closed"):
            return self._exit(pos, pos["ticket_closed"])
        if pos["avg_price"] is not None and pos["avg_price"] <= trig:
            return self._exit(pos, "it filled at or below the stop")
        try:
            pos["stop_order_id"] = self._place(pos, transaction_type="SELL", quantity=pos["filled_qty"],
                                               order_type="SL", trigger_price=trig, price=limit)
            pos.update(state="open", stop_limit=limit, stop_trigger=trig)
            self._note(pos["index"], f"Stop-loss order at Zerodha: trigger {trig}, limit {limit} "
                                     f"(order {pos['stop_order_id']}).", pos=pos)
        except Exception as exc:
            self._note(pos["index"], f"Stop-loss order refused: {self._why(exc)} - selling now rather than "
                                     "hold an unprotected position.", "error", pos)
            self._exit(pos, "the stop-loss order could not be placed")

    def _reprice_stop(self, pos, new_sl):
        """Move the resting stop-loss order up to a rung the ticket just
        trailed to (tickets.py's staircase trailing stop, 22 Sep 2026).

        Only while there is a resting order to move - not yet placed, or
        already being cancelled on the way out, and this is a no-op. A
        refused reprice leaves the OLDER order exactly as it was: still real
        protection at the exchange, just not as tight as the ticket now reads.
        Never cancel-and-replace - the position would sit unprotected, even
        briefly, between the two calls.
        """
        if pos.get("state") != "open" or not pos.get("stop_order_id") or new_sl is None:
            return
        trig = _floor_tick(float(new_sl), pos["tick"])
        if trig <= pos["stop_trigger"]:
            return                      # not an improvement once rounded to a tick - nothing to send
        limit = _floor_tick(trig * (1 - STOP_LIMIT_GAP), pos["tick"])
        try:
            self.kite().modify_order(variety="regular", order_id=pos["stop_order_id"],
                                     trigger_price=trig, price=limit)
            pos.update(stop_trigger=trig, stop_limit=limit)
            self._note(pos["index"], f"Stop-loss trailed to {trig} (order {pos['stop_order_id']}).", pos=pos)
        except Exception as exc:
            self._note(pos["index"], f"Could not trail the stop-loss to {trig}: {self._why(exc)} - the order "
                                     f"resting at {pos['stop_trigger']} still protects the position.", "warn", pos)

    # ------------------------------------------------------------ holding
    def _check_open(self, pos):
        now = self.now()
        if (now.hour, now.minute) >= SQUARE_OFF:
            try:
                self.close_ticket(pos["index"], "CLOSED — intraday close at 15:20 (live order)")
            except Exception:
                pass                 # the record can lag; the account must not
            return self._exit(pos, "it is 15:20, the intraday close")
        if self.clock() - pos.get("verified_at", 0) >= VERIFY_S:
            pos["verified_at"] = self.clock()
            net = self._net_qty(pos)
            if net is not None and net < self._held(pos):
                return self._closed_outside(pos, net)
        h = self._history(pos["stop_order_id"])
        status = h.get("status")
        pos["stop_filled"] = int(h.get("filled_quantity") or 0)
        if status == "COMPLETE":
            pos["state"] = "closed"
            pos["exit_price"] = float(h.get("average_price") or 0) or None
            pos["stop_avg"] = pos["exit_price"]
            pos.setdefault("exit_reason", "the stop-loss order filled at Zerodha")
            self._note(pos["index"], f"Stop-loss order filled at Zerodha at {pos['exit_price']}. Position closed.",
                       "warn", pos)
            return
        if status == "OPEN":
            # Triggered, but the limit below it has not filled: price fell through.
            pos.setdefault("stop_open_at", self.clock())
            if self.clock() - pos["stop_open_at"] >= REPRICE_S:
                return self._exit(pos, "the stop triggered but its limit did not fill")
            return
        if status in ("REJECTED", "CANCELLED"):
            self._note(pos["index"], f"The stop-loss order was {status.lower()} "
                                     f"({h.get('status_message') or 'no reason given'}) - selling rather than "
                                     "hold an unprotected position.", "error", pos)
            return self._exit(pos, "the stop-loss order is gone")

    # ------------------------------------------------------------ exit
    def _exit(self, pos, reason):
        """Cancel what is working, then sell whatever is still held. Only ever
        from entering or open: an exit already under way is never started twice."""
        if pos.get("state") not in ("entering", "open"):
            return
        k = self.kite()
        if pos.get("state") == "entering" and pos.get("entry_order_id"):
            try:
                k.cancel_order(variety="regular", order_id=pos["entry_order_id"])
            except Exception:
                pass
            h = self._history(pos["entry_order_id"])
            pos["filled_qty"] = int(h.get("filled_quantity") or 0)
        if pos.get("stop_order_id"):
            h = self._history(pos["stop_order_id"])
            if h.get("status") in ("TRIGGER PENDING", "OPEN"):
                try:
                    k.cancel_order(variety="regular", order_id=pos["stop_order_id"])
                except Exception:
                    pass
                h = self._history(pos["stop_order_id"])
            pos["stop_filled"] = int(h.get("filled_quantity") or 0)
            if h.get("average_price") and pos["stop_filled"]:
                pos["stop_avg"] = float(h["average_price"])
        pos["exit_reason"] = reason
        self._sell_rest(pos)

    def _held(self, pos):
        return (int(pos.get("filled_qty") or 0) - int(pos.get("stop_filled") or 0)
                - int(pos.get("exit_filled") or 0) - int(pos.get("outside_sold") or 0))

    def _net_qty(self, pos):
        """This contract's intraday quantity at Zerodha right now, or None if it
        cannot be read. Never trusted in the first SETTLE_S after the fill."""
        if self.clock() - pos.get("filled_at", 0) < SETTLE_S:
            return None
        try:
            net = (self.kite().positions() or {}).get("net") or []
        except Exception:
            return None
        return sum(int(p.get("quantity") or 0) for p in net
                   if p.get("tradingsymbol") == pos.get("tradingsymbol") and p.get("product") == PRODUCT)

    def _closed_outside(self, pos, net):
        """Some or all of the position was sold outside the tool - in Kite, say.
        Its stop must not be left to sell what is no longer held."""
        held = self._held(pos)
        k = self.kite()
        if pos.get("stop_order_id"):
            try:
                k.cancel_order(variety="regular", order_id=pos["stop_order_id"])
            except Exception:
                pass
            h = self._history(pos["stop_order_id"])
            pos["stop_filled"] = int(h.get("filled_quantity") or 0)
            if h.get("average_price") and pos["stop_filled"]:
                pos["stop_avg"] = float(h["average_price"])
            held = self._held(pos)
        net = max(0, net)
        if net < held:
            pos["outside_sold"] = int(pos.get("outside_sold") or 0) + held - net
        if self._held(pos) <= 0:
            pos["state"] = "closed"
            pos.setdefault("exit_reason", "it was closed outside the tool")
            self._note(pos["index"], "The position was closed outside the tool (in Kite?). Its stop-loss "
                                     "order is cancelled so it cannot sell what is no longer held.", "warn", pos)
            return
        self._note(pos["index"], f"Part of the position was sold outside the tool; {self._held(pos)} still "
                                 "held. Re-placing the stop for that.", "warn", pos)
        trig, limit = pos["stop_trigger"], pos.get("stop_limit") or _floor_tick(
            float(pos["stop_trigger"]) * (1 - STOP_LIMIT_GAP), pos["tick"])
        remaining = self._held(pos)
        try:
            pos["stop_order_id"] = self._place(pos, transaction_type="SELL", quantity=remaining,
                                               order_type="SL", trigger_price=trig, price=limit)
            # A new stop order counts its own fills from zero; what the old one
            # sold is folded into filled_qty so the holding stays the same number,
            # and banked - quantity and value - so the real fills still count it.
            old_sf = int(pos.get("stop_filled") or 0)
            if old_sf:
                pos["banked_qty"] = int(pos.get("banked_qty") or 0) + old_sf
                pos["banked_value"] = float(pos.get("banked_value") or 0) + old_sf * float(pos.get("stop_avg") or 0)
                if not pos.get("stop_avg"):
                    pos["banked_unpriced"] = int(pos.get("banked_unpriced") or 0) + old_sf
            pos["filled_qty"] = remaining + int(pos.get("exit_filled") or 0) + int(pos.get("outside_sold") or 0)
            pos["stop_filled"] = 0
            pos.pop("stop_avg", None)
        except Exception as exc:
            self._note(pos["index"], f"Stop-loss order refused: {self._why(exc)} - selling the rest.", "error", pos)
            self._exit(pos, "the stop-loss order could not be re-placed")

    def _sell_rest(self, pos):
        if pos.get("exit_order_id"):
            return                   # one sell working at a time, always
        rest = self._held(pos)
        if rest > 0:
            net = self._net_qty(pos)
            if net is not None and net < rest:
                pos["outside_sold"] = int(pos.get("outside_sold") or 0) + rest - max(0, net)
                self._note(pos["index"], f"Zerodha shows {max(0, net)} held, not {rest} - selling only "
                                         "what is actually held.", "warn", pos)
                rest = self._held(pos)
        if rest <= 0:
            pos["state"] = "closed"
            self._note(pos["index"], f"Nothing left to sell ({pos.get('exit_reason')}). Position closed.", pos=pos)
            return
        if pos.get("exit_attempts", 0) >= MAX_EXIT_ATTEMPTS:
            if pos.get("state") != "attention":
                pos["state"] = "attention"
                self._note(pos["index"], f"{rest} still held after {MAX_EXIT_ATTEMPTS} sell attempts - "
                                         "CHECK KITE NOW. Zerodha squares off intraday positions around 15:25.",
                           "error", pos)
            return
        ltp = self._ltp(pos)
        if ltp is None:
            ltp = pos.get("avg_price") or pos.get("stop_trigger")
        limit = _floor_tick(float(ltp) * (1 - EXIT_BUFFER), pos.get("tick", 0.05))
        pos["exit_attempts"] = pos.get("exit_attempts", 0) + 1
        try:
            pos["exit_order_id"] = self._place(pos, transaction_type="SELL", quantity=rest,
                                               order_type="LIMIT", price=limit)
            pos.update(state="exiting", exit_at=self.clock(), exit_limit=limit)
            self._note(pos["index"], f"SELL {rest} limit {limit} sent - {pos.get('exit_reason')} "
                                     f"(order {pos['exit_order_id']}).", pos=pos)
        except Exception as exc:
            pos["state"] = "exiting"
            pos["exit_order_id"] = None
            pos["exit_at"] = self.clock()
            self._note(pos["index"], f"Sell order refused: {self._why(exc)} - retrying.", "error", pos)

    def _check_exit(self, pos):
        oid = pos.get("exit_order_id")
        if not oid:
            if self.clock() - pos.get("exit_at", 0) >= REPRICE_S:
                self._sell_rest(pos)
            return
        h = self._history(oid)
        status, filled = h.get("status"), int(h.get("filled_quantity") or 0)
        if status == "COMPLETE" or (status in ("REJECTED", "CANCELLED")):
            pos["exit_filled"] = int(pos.get("exit_filled") or 0) + filled
            if h.get("average_price") and filled:
                pos["exit_price"] = float(h["average_price"])
                pos["exit_value"] = float(pos.get("exit_value") or 0) + filled * pos["exit_price"]
                pos["exit_priced"] = int(pos.get("exit_priced") or 0) + filled
            pos["exit_order_id"] = None
            if status != "COMPLETE":
                self._note(pos["index"], f"Sell order {status.lower()}: {h.get('status_message') or 'no reason given'}.",
                           "error", pos)
            if self._held(pos) <= 0:
                pos["state"] = "closed"
                self._note(pos["index"], f"Sold at {pos.get('exit_price')}. Position closed.", pos=pos)
                return
            return self._sell_rest(pos)
        if self.clock() - pos.get("exit_at", 0) >= REPRICE_S:
            ltp = self._ltp(pos)
            if ltp is None:
                return
            limit = _floor_tick(ltp * (1 - EXIT_BUFFER), pos.get("tick", 0.05))
            try:
                self.kite().modify_order(variety="regular", order_id=oid, price=limit)
                pos.update(exit_at=self.clock(), exit_limit=limit)
                self._note(pos["index"], f"Sell not filled yet - repriced to {limit}.", pos=pos)
            except Exception as exc:
                self._note(pos["index"], f"Could not reprice the sell: {self._why(exc)}.", "error", pos)
                pos["exit_at"] = self.clock()

    # ------------------------------------------------------------ real fills
    @staticmethod
    def _sold(pos):
        """(quantity-weighted average sell price, quantity it covers) over the
        stop orders and the sells. What was sold in Kite by hand has no price
        here and is left out."""
        qty = int(pos.get("banked_qty") or 0) - int(pos.get("banked_unpriced") or 0)
        val = float(pos.get("banked_value") or 0)
        sf = int(pos.get("stop_filled") or 0)
        if sf and pos.get("stop_avg"):
            qty += sf
            val += sf * float(pos["stop_avg"])
        if pos.get("exit_priced"):
            qty += int(pos["exit_priced"])
            val += float(pos.get("exit_value") or 0)
        return (round(val / qty, 2) if qty > 0 else None), max(qty, 0)

    def _log_fills(self):
        """One line per closed position that bought anything, written once."""
        path = fills_path(self.log_path)
        if not path:
            return
        wrote = False
        for pos in list(self.positions.values()):
            if pos.get("state") != "closed" or pos.get("fills_logged"):
                continue
            bought = int(pos.get("filled_qty") or 0) + int(pos.get("banked_qty") or 0)
            if bought <= 0 or pos.get("avg_price") is None:
                pos["fills_logged"] = True
                continue
            exit_avg, priced = self._sold(pos)
            row = {"trade_id": pos.get("trade_id"), "index": pos.get("index"),
                   "source": pos.get("source", "rule"), "day": pos.get("day"),
                   "contract": pos.get("tradingsymbol"), "qty": bought,
                   "entry_avg": pos.get("avg_price"), "paper_entry": pos.get("paper_entry"),
                   # how it was bought, and the book at that moment - mid-price entry's real effect is read off these
                   "entry_mode": pos.get("entry_mode"), "quote_bid": pos.get("quote_bid"),
                   "quote_ask": pos.get("quote_ask"), "quote_ltp": pos.get("quote_ltp"),
                   "entry_limit": pos.get("entry_limit"),
                   "exit_avg": exit_avg, "exit_qty_priced": priced,
                   "sold_outside_qty": int(pos.get("outside_sold") or 0),
                   "gross_pnl": (round((exit_avg - float(pos["avg_price"])) * priced, 2)
                                 if exit_avg is not None else None),
                   "exit_reason": pos.get("exit_reason"), "logged": self.now().isoformat()}
            try:
                with open(path, "a") as fh:
                    fh.write(json.dumps(row, default=str) + "\n")
                pos["fills_logged"] = True
                wrote = True
            except OSError:
                pass
        if wrote:
            self._save()

    # ------------------------------------------------------------ the loop's work
    def poll(self):
        self._log_fills()
        active = [p for p in list(self.positions.values()) if p.get("state") in ACTIVE]
        if not active:
            return
        for pos in active:
            try:
                state = pos.get("state")
                if state == "entering":
                    self._check_entry(pos)
                elif state == "open":
                    self._check_open(pos)
                elif state == "exiting" or (state == "attention" and pos.get("exit_order_id")):
                    self._check_exit(pos)
                elif state == "placing":
                    self._recover_placing(pos)
            except Exception as exc:
                msg = f"Could not check the order: {self._why(exc)}"
                last = pos.get("last_err") or ["", 0]
                if msg != last[0] or self.clock() - last[1] >= 60:
                    pos["last_err"] = [msg, self.clock()]
                    self._note(pos["index"], msg, "error", pos)
        self._save()

    def _recover_placing(self, pos):
        """The entry was being sent when the process stopped: find it by its tag."""
        orders = [o for o in (self.kite().orders() or []) if o.get("tag") == pos["tag"]
                  and o.get("transaction_type") == "BUY"]
        if not orders:
            if self.clock() - pos.get("placing_at", 0) < PLACING_WAIT_S:
                return               # an order Zerodha took can take a moment to list
            pos["state"] = "failed"
            self._note(pos["index"], "Zerodha has no record of the entry that went unanswered - nothing bought. "
                                     "The ticket carries on as a paper ticket.", "warn", pos)
            return
        pos["entry_order_id"] = str(orders[-1]["order_id"])
        pos["state"], pos["entry_at"] = "entering", self.clock()
        if pos.get("restarted") or pos.get("ticket_closed"):
            pos["entry_at"] = 0
            self._exit(pos, pos.get("ticket_closed") or "the tool restarted while this entry was being placed")
        else:
            self._note(pos["index"], f"The entry did reach Zerodha (order {pos['entry_order_id']}).", "warn", pos)

    def _recover(self):
        """Positions left from a stopped process. Their tickets are gone, so what
        is still held today is sold."""
        today = self._today()
        for pos in self.positions.values():
            if pos.get("state") in ACTIVE and pos.get("day") != today:
                pos["state"] = "closed"
                pos.setdefault("log", []).append({"at": "", "text": "From an earlier session - intraday "
                                                  "positions are squared off by Zerodha at the close."})
        self.recover_all("the tool restarted while this position was open")
        if any(self.enabled.values()) or any(self.enabled_ai.values()):
            self.q.put(("warm", {}, {}))

    def recover_all(self, reason):
        with self.lock:
            for pos in self.positions.values():
                if pos.get("state") == "placing":
                    pos["restarted"] = True
                elif pos.get("state") in ("entering", "open"):
                    self.q.put(("recover", {"trade_id": pos["trade_id"]}, {"reason": reason}))

    # ------------------------------------------------------------ reading
    def real_entry(self, trade_id):
        """(the average price Zerodha filled this ticket's buy at, "Zerodha"), or None until anything has filled."""
        with self.lock:
            p = self.positions.get(trade_id)
            if not p or p.get("avg_price") is None or int(p.get("filled_qty") or 0) <= 0:
                return None
            return float(p["avg_price"]), "Zerodha"

    def public(self):
        with self.lock:
            today = self._today()
            pos = [{k: p.get(k) for k in ("trade_id", "index", "state", "source", "tradingsymbol", "qty", "filled_qty",
                                          "avg_price", "stop_trigger", "stop_limit", "exit_price",
                                          "exit_reason", "entry_order_id", "stop_order_id")}
                   for p in self.positions.values() if p.get("day") == today]
            pos.sort(key=lambda p: p.get("trade_id") or "", reverse=True)
            return {"enabled": dict(self.enabled), "enabled_ai": dict(self.enabled_ai),
                    "positions": pos, "notes": self.notes[:8],
                    "entries_today": self.entries_today if self.day == today else 0,
                    "max_entries": MAX_ENTRIES_PER_DAY}
