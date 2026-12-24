"""Read-only constituent views. All times are IST, candles stamped at open."""
import datetime as dt
import math
import threading
import time

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
STEP = dt.timedelta(minutes=5)


class Pacer:
    """FIFO per request, at most one queued turn per admitted batch."""
    def __init__(self, capacity=6, spacing=1.1):
        self.capacity = capacity
        self.active = set()
        self.paused_until = 0
        self.condition = threading.Condition()
        self.queue = []
        self.spacing = spacing
        self.next = 0

    def admit(self, key):
        with self.condition:
            if key in self.active or len(self.active) >= self.capacity or time.monotonic() < self.paused_until:
                return False
            self.active.add(key)
            return True

    def release(self, key):
        with self.condition:
            self.active.remove(key)

    def throttle(self):
        with self.condition:
            self.paused_until = time.monotonic() + 300
            self.condition.notify_all()

    def take(self, stop):
        ticket = object()
        with self.condition:
            self.queue.append(ticket)
            try:
                while not stop.is_set():
                    if time.monotonic() < self.paused_until:
                        return False
                    delay = self.next - time.monotonic()
                    if self.queue[0] is ticket and delay <= 0:
                        self.next = time.monotonic() + self.spacing
                        return True
                    self.condition.wait(min(.2, delay) if delay > 0 else .2)
                return False
            finally:
                self.queue.remove(ticket)
                self.condition.notify_all()


PACER = Pacer()


class Refresh:
    """Shared by warm-up, Momentum and all scanner clients of one Feed."""
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.retry = self.failures = 0
        self.memo_lock = threading.Lock()
        self.memo = None
        self.closed_day = None
        self.closed_attempts = 0

    def request(self, feed, days, background, observed, session=None):
        # Warm-up and Momentum must consume the same closed-session budget.
        if session is None:
            session = history_session()
        start, opened = session
        closed = None if opened else start
        with self.lock:
            current = feed._hist_cache.get("5minute")
            fallback = current[1] if current and current[2] >= days else {}
            if self.running or current is not observed or time.monotonic() < self.retry:
                return fallback
            if closed is not None:
                if self.closed_day == closed and self.closed_attempts >= 2:
                    return fallback
                if fallback and not self.failures and oldest_request(current) >= (closed+75*STEP).timestamp():
                    return fallback
            key = feed.key
            if not PACER.admit(key):
                self.retry = max(PACER.paused_until, time.monotonic() + 30)
                return fallback
            if closed is not None:
                if self.closed_day != closed:
                    self.closed_day, self.closed_attempts = closed, 0
                self.closed_attempts += 1
            self.running = True

        def run():
            failed = True
            try:
                data, partial = feed._load_history("5minute", days, batch=True)
                failed = not data or partial
                return data
            except Exception:
                if not background:
                    raise
            finally:
                PACER.release(key)
                with self.lock:
                    self.failures = min(4, self.failures + 1) if failed else 0
                    self.retry = time.monotonic() + (300 * 2**(self.failures-1) if failed else 0)
                    self.running = False

        if not background:
            return run()
        try:
            threading.Thread(target=run, daemon=True, name=f"constituents-5m:{key}").start()
        except RuntimeError:
            PACER.release(key)
            with self.lock:
                self.running = False
                self.retry = time.monotonic() + 300
        return fallback


def regular(day):
    import main
    import market_calendar
    if market_calendar.special_session(day) is not None:
        raise ValueError("Special session unsupported")
    if day.year not in main.NSE_HOLIDAYS_BY_YEAR and day.year not in market_calendar.years():
        raise ValueError(f"NSE calendar unavailable for {day.year}")
    return day.weekday() < 5 and not main.is_nse_holiday(day)


def sessions(now, trading=regular):
    day = now.date()
    today = trading(day)
    found = []
    for i in range(15):
        d = day - dt.timedelta(days=i)
        if trading(d) and (i or now.time() >= dt.time(9, 15)):
            found.append(dt.datetime.combine(d, dt.time(9, 15), IST))
            if len(found) == 2:
                return found[0], found[1], today and dt.time(9, 15) <= now.time() < dt.time(15, 30)
    raise ValueError("Session calendar incomplete")


def history_session(now=None):
    now = now or dt.datetime.now(IST)
    try:
        start, _, opened = sessions(now)
        return start, opened
    except ValueError:
        # Legacy history consumers can still request raw candles. Bound their
        # attempts by civil date. The scanner refuses to interpret this date.
        return now.replace(hour=9, minute=15, second=0, microsecond=0), False


def momentum_status(feed, hist, now):
    """Legacy Momentum can include forming bars. Never badge them as live."""
    gate = feed.stock_refresh
    hit = feed._hist_cache.get("5minute")
    age = int(now.timestamp()-hit[0]) if hit and hit[1] is hist else None
    try:
        start, _, opened = sessions(now)
        label = "Delayed history" if opened else "Historical snapshot"
    except ValueError as exc:
        start, opened = history_session(now)
        label = f"{exc} · raw history only"
    if age is not None:
        label += f" · {'stale ' if age >= 180 else ''}batch {age}s old at read"
    if gate.running:
        label += " · refreshing"
    elif not opened and gate.closed_day == start and gate.closed_attempts >= 2 and gate.failures:
        label += " · closed-session retries exhausted"
    elif gate.retry > time.monotonic():
        label += " · refresh paused"
    elif not hist:
        label += " · no candles available"
    return label


def oldest_request(hit):
    if not hit:
        return 0
    starts = (getattr(f, "attrs", {}).get("requested") for f in hit[1].values())
    return min((t for t in starts if type(t) in (float,int) and 0 < t <= hit[0]), default=0)


def price(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
        raise ValueError
    return v


def analyse(records, cutoff, start, previous):
    bars = {}
    for r in records:
        t = r["ts"]
        if not isinstance(t, dt.datetime) or t != t:
            raise ValueError
        t = t.astimezone(IST) if t.tzinfo else t.replace(tzinfo=IST)
        if t < previous and t.date() < previous.date():
            continue
        base = start if t.date() == start.date() else previous
        if t > cutoff or t in bars or not 0 <= (t-base)/STEP < 75 or (t-base) % STEP:
            raise ValueError
        if t + STEP > cutoff:
            continue
        o, h, l, c = [price(r[k]) for k in ("open", "high", "low", "close")]
        if not l <= min(o,c) <= max(o,c) <= h:
            raise ValueError
        v = r.get("volume")
        volume = v if type(v) in (float,int) and math.isfinite(v) and v >= 0 and int(v) == v else None
        bars[t] = [(t+STEP).strftime("%H:%M"), o,h,l,c,volume]

    times = sorted(t for t in bars if t >= start)
    if not times:
        return {"note":"No completed session bars"}
    out = {"end":(times[-1]+STEP).timestamp()}
    if times != [start+i*STEP for i in range(len(times))]:
        return dict(out, note="Gap or missing open")
    a = [bars[t] for t in times]
    flips, zones = [], []
    trend = None
    for i, (at,o,h,l,c,v) in enumerate(a):
        for z in zones:
            if not z["until"] and (c < z["low"] if z["side"] == "Bull" else c > z["high"]):
                z["until"] = at
        if i >= 3:
            window = a[i-3:i]
            side = "Bull" if c > max(b[2] for b in window) else "Bear" if c < min(b[3] for b in window) else None
            if side:
                if trend and trend != side:
                    flips.append(dict(at=at, side=side, close=c))
                trend = side
        if i >= 1:
            origin, po, ph, pl, pc, _ = a[i-1]
            side = "Bull" if pc < po and c > ph else "Bear" if pc > po and c < pl else None
            if side:
                zones.append(dict(side=side, origin=origin, at=at, low=pl, high=ph, until=None))
    out.update(bars=a, flips=flips, zones=zones, trend=trend)
    prior = [b for t,b in bars.items() if t < start]
    if len(prior) != 75:
        return dict(out, missing="Previous session incomplete")
    high, low = max(b[2] for b in prior), min(b[3] for b in prior)
    out.update(high=high, low=low, breaks=[])
    for side, level, col, sign in (("High",high,2,1), ("Low",low,3,-1)):
        hits = [b for b in a if sign*(b[col]-level)>0]
        if hits:
            first = hits[0]
            inside = next((b[0] for b in a if b[0]>first[0] and low<=b[4]<=high), None)
            out["breaks"].append(dict(side=side, at=first[0], volume=first[5],
                excursion=round(max(sign*(b[col]-level) for b in hits), 4),
                gap=sign*(first[1]-level)>0,
                ambiguous=first[3] <= level <= first[2],
                returned=inside))
    return out


def quote(feed, sym, now, opened):
    stream = feed.streamer
    tokens = feed.eq_tokens
    tok = tokens.get(sym)
    if not tok or list(tokens.values()).count(tok) != 1 or not hasattr(stream, "stock_tick"):
        return None
    tick = stream.stock_tick(tok)
    if not tick or stream is not feed.streamer or tokens is not feed.eq_tokens:
        return None
    try:
        token, value, at = tick
        age = now - price(at)
        if token == tok and age >= 0:
            return dict(price=price(value), at=at, live=opened and age <= 30)
    except (TypeError, ValueError):
        pass
    return None


def snapshot(feed, symbols, now, trading=regular):
    stamp = now.timestamp()
    result = dict(now=stamp, total=len(symbols), rows=[])
    if feed is None:
        return dict(result, note="Waiting for the dashboard feed · retrying in 15 seconds")
    try:
        start, previous, opened = sessions(now, trading)
    except ValueError as exc:
        return dict(result, note=str(exc))
    gate = feed.stock_refresh
    hit = feed._hist_cache.get("5minute")
    finish = start + 75*STEP
    expected = min(finish, start + ((now-start)//STEP)*STEP)
    if hit and not 0 < hit[0] <= stamp:
        return dict(result, note="Invalid cache time")
    # A batch may straddle the close. One final sweep must START after close.
    earliest = oldest_request(hit)
    needs_close = not opened and (earliest < finish.timestamp() or gate.failures > 0)
    if (opened or needs_close) and (not hit or stamp-(earliest or hit[0]) >= 300):
        gate.request(feed, max(5, hit[2] if hit else 5), True, hit, session=(start, opened))
    if needs_close and not gate.running and gate.closed_day == start and gate.closed_attempts >= 2:
        result["paused"] = "Closed-session retries exhausted · missing data unavailable until next session"
    result.update(oldest=earliest or None, session=str(start.date()), previous=str(previous.date()), opened=opened,
                  cached=hit[0] if hit else None, busy=gate.running,
                  retry=max(0, math.ceil(gate.retry-time.monotonic())))
    with gate.memo_lock:
        key = start, previous, tuple(symbols)
        if not gate.memo or gate.memo[0] is not hit or gate.memo[1] != key:
            rows = []
            for sym in symbols:
                frame = hit[1].get(sym) if hit else None
                row = {"note":"No history"}
                if frame is not None:
                    try:
                        at = price(frame.attrs["requested"])
                        if at > hit[0] or len(frame)>600:
                            raise ValueError
                        row = analyse(frame.to_dict("records"), dt.datetime.fromtimestamp(at, IST), start, previous)
                    except (ValueError, TypeError, KeyError, OverflowError, OSError, AttributeError):
                        row = {"note":"Invalid bars or request time"}
                rows.append(dict(row, sym=sym))
            gate.memo = hit, key, rows
        rows = gate.memo[2]
    result["rows"] = [dict(r, stale=r.get("end",0)<expected.timestamp(),
                           quote=quote(feed, r["sym"], stamp, opened)) for r in rows]
    return result
