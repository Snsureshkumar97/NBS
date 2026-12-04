#!/usr/bin/env python3
"""
exit_5m_study.py — the user's exit: at T1 the stop to entry, then up to each 5-minute candle's low
================================================================================
The user, 4 Dec 2026, after live_now_study.py (every live T1 touch since 5 Nov closed at the T1 stop): "or we can change
to after reaching t1 the stop loss move to entry and after the 5 minutes candle close the stop loss move to the 5
minutes candle low how does this work".

ENTRIES: exactly live_now_study.py's - the rules as they run now (tested votes, the fast-ADX gate, tickets.py's own
holds), one a day, the at-the-money option of the real nearest expiry priced by pricing.py, every charge, per lot.
EXITS: walked on 5-minute index candles (Zerodha, 3 Aug 2020 - 3 Dec 2026; Midcap from 21 Jan 2022), from the first
5-minute candle after the 15-minute entry close. A stop the candle opens past fills at the open; inside a candle the
stop as it stood comes first, then T1, then T3; a level the candle touched and closed back through is out at that level.
FIXED BEFORE ANY RESULT WAS SEEN (4 Dec 2026), the same trades under each exit:
  NOW          what live does: out at T1 on the touch (14 of 14 live T1 touches since 5 Nov), at T3 if that candle
               reached it; before T1, the 2-hour breakeven
  IDEA         the user's: at T1 the stop to entry; after every 5-minute candle closes, the stop to its low (a put: its
               high) - only ever tightening; out at T3; before T1, the 2-hour breakeven
  IDEA_NO_T3   the same with no T3 - ride the trail to the stop or the day's close
  IDEA_15M     (information) the trail on 15-minute candle lows instead
  BE_AT_T1     (information) at T1 the stop to entry and nothing more, out at T3
IDEA (and IDEA_NO_T3) is BETTER than NOW only if it makes more in BOTH periods (to 15 Aug 2025 / held out), still at
double slippage (0.5% a side); half-years better and the Monte Carlo 95% worst drop shown. The exit is priced at the
close of the 5-minute exit candle (pro_study.price with that one time changed).

    HOME=<six-year history, with <KEY>_5m_6y.csv beside the 15-minute files> /usr/bin/python3 exit_5m_study.py

RESULT (4 Dec 2026, exit_5m_study_results.txt). One a day, per lot after costs, to 15 Aug 2025 / held out, pooled:
  NOW -473,265 / -67,975; IDEA -404,026 / -87,980 (+69,239 / -20,005: NOT better in both periods - better only on Bank
  Nifty, +23,897 / +1,309); IDEA_NO_T3 -415,866 / -92,286 (not better). Average win / loss: NOW +1,572 / -1,714, IDEA
  +1,661 / -1,664 - the trail lets a few run to T3 (135 vs 14) but gives back on the many that turn after T1.
  For information: BE_AT_T1 -323,811 / -39,662, better than NOW pooled in both periods (+149,454 / +28,313; Bank Nifty
  and Sensex both periods, Nifty and Midcap the first only) - one of five exits tried, so a lead, not a finding.
  Every exit loses pooled in both periods: the exit does not turn the rules into a profit.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
KEYS = ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY")
MODES = ("NOW", "IDEA", "IDEA_NO_T3", "IDEA_15M", "BE_AT_T1")


def walk5(o, h, l, c, mins, last, p0, tr, mode, be_min=120):
    """One trade, a call's view (a put is passed negated). mins[p]: minutes from 09:15 at candle p's start; last[p]:
    the day's last candle. -> (exit level, exit candle, how, T1 touched)."""
    e, t1, t3 = tr["entry"], tr["t1"], tr["t3"]
    t2 = tr.get("t2")
    stop, t1_done, t2_done, be_done = tr["stop"], False, False, False
    use_t3 = mode != "IDEA_NO_T3"
    blk_lo = None
    be_at = mins[p0] + be_min                    # the entry closed at mins[p0]; the 2-hour check at that candle's close
    p = p0
    while True:
        if l[p] <= stop:
            return min(stop, o[p]), p, "stop", t1_done
        touched = False
        if not t1_done and h[p] >= t1:
            t1_done = touched = True
            if mode == "NOW":
                return (t3, p, "target", True) if h[p] >= t3 else (t1, p, "stop", True)
            stop = max(stop, e)
        if mode == "LADDER" and t1_done and not t2_done and t2 is not None and h[p] >= t2:
            t2_done = touched = True             # exit_t2_ladder_study.py: at T2 the stop to T1
            stop = max(stop, t1)
        if use_t3 and t1_done and h[p] >= t3:
            return t3, p, "target", True
        if touched and c[p] < stop:
            return stop, p, "stop", True
        if t1_done:
            if mode in ("IDEA", "IDEA_NO_T3"):
                stop = max(stop, l[p])
            elif mode == "IDEA_15M":
                blk_lo = l[p] if blk_lo is None else min(blk_lo, l[p])
                if mins[p] % 15 == 10:           # this candle closes a 15-minute candle
                    stop, blk_lo = max(stop, blk_lo), None
        if not t1_done and not be_done and mins[p] + 5 >= be_at:
            be_done = True
            if c[p] <= e:
                return c[p], p, "breakeven-close", False
            stop = max(stop, e)
        if last[p]:
            return c[p], p, "close", t1_done
        p += 1


def _job(job):
    key, mode, slip2 = job
    if slip2:
        import index_fit_study as ifs
        ifs._double_slippage()
    import numpy as np
    import pandas as pd
    import backtest_intraday as bt
    import honest_retest as hr
    import order_block_study as ob
    import t3_exit_recheck_study as t3
    tz = "Asia/Kolkata"
    df15 = bt.fetch_history(key, years=3, use_cache=True)
    t15 = pd.DatetimeIndex(df15.index).tz_convert(tz)
    f5 = pd.read_csv(os.path.expanduser(f"~/trading-tool-logs/history/{key}_5m_6y.csv"), index_col=0)
    t5 = pd.DatetimeIndex(pd.to_datetime(f5.index, utc=True)).tz_convert(tz)
    o, h, l, c = (f5[x].to_numpy(float) for x in ("Open", "High", "Low", "Close"))
    days = np.asarray(t5.date)
    last = np.r_[days[1:] != days[:-1], True]
    mins = ((t5.hour - 9) * 60 + t5.minute - 15).to_numpy()
    stats = {"walked": 0, "fallback": 0}
    exact = {"i": None, "t": None}
    import pro_study as ps
    real_price = ps.price

    def price(key_, df, A, i, tr, legs, sigma, next_expiry_on_expiry_day=False):
        """pro_study.price, the option sold at the close of the 5-minute exit candle instead of the 15-minute one."""
        if exact["i"] != i:
            return real_price(key_, df, A, i, tr, legs, sigma, next_expiry_on_expiry_day)
        meta = ps.config.INSTRUMENTS[key_]
        step, qty = meta["strike_step"], meta["lot_size"]
        exch = "BSE" if meta["kite_exchange"] == "BSE" else "NSE"
        when = df.index[i] + pd.Timedelta(minutes=15)
        exp = ps.trade_expiry(key_, when.date(), A["days"])
        call = tr["side"] == "CE"
        K = round(tr["entry"] / step) * step
        p0 = ps.pricing.premium(tr["entry"], K, exp, when, sigma, call)
        if p0 <= 0.5:
            return None
        slip = ps.SLIP
        buy = p0 * (1 + slip) * qty
        (spot, j, w), = legs
        t_exit = exact["t"]
        p1 = ps.pricing.premium(spot, K, exp, t_exit, sigma, call)
        sells, orders = max(p1 * (1 - slip), 0.0) * qty * w, 2
        rs = ps.rs
        brokerage = rs.BROKERAGE_PER_ORDER * orders
        cost = (brokerage + rs.STT_SELL * sells + rs.TXN[exch] * (buy + sells) + rs.SEBI_PER_RUPEE * (buy + sells)
                + rs.STAMP_BUY * buy + rs.GST * (brokerage + rs.TXN[exch] * (buy + sells) + rs.SEBI_PER_RUPEE * (buy + sells)))
        out = {"when": when, "exit_time": t_exit, "net": sells - buy - cost, "expiry_day": exp == when.date(),
               "index": key_}
        if os.environ.get("EXIT5_CHECK"):
            ref = real_price(key_, df, A, i, tr, legs, sigma, next_expiry_on_expiry_day)
            assert abs(ref["net"] - out["net"]) < 1e-6, (ref["net"], out["net"])
            stats["checked"] = stats.get("checked", 0) + 1
        return out
    ps.price = price

    def walk(A, i, tr, st, _t, step_t2=False, **kw):
        exact["i"] = None
        entry_close = t15[i] + pd.Timedelta(minutes=15)
        p0 = int(t5.searchsorted(entry_close, side="left"))
        if p0 >= len(t5) or days[p0] != t15[i].date() or t5[p0] != entry_close:
            stats["fallback"] += 1
            return hr.sim(A, i, tr, st)
        stats["walked"] += 1
        if tr["side"] == "CE":
            px, p, how, t1d = walk5(o, h, l, c, mins, last, p0, tr, mode)
        else:
            neg = {k: -tr[k] for k in ("entry", "stop", "t1", "t2", "t3") if tr.get(k) is not None}
            px, p, how, t1d = walk5(-o, -l, -h, -c, mins, last, p0, neg, mode)
            px = -px
        j = int(t15.searchsorted(t5[p], side="right")) - 1
        exact["i"], exact["t"] = i, t5[p] + pd.Timedelta(minutes=5)
        if os.environ.get("EXIT5_CHECK"):            # the repricing must equal pro_study.price at the 15-minute close
            exact["t"] = t15[j] + pd.Timedelta(minutes=15)
        return [(px, j, 1.0)], how, t1d
    t3.sim = walk
    rows = ob.rules_rows(key, None)
    for r in rows:
        r["mode"] = mode
    return job, (rows, stats)


def main():
    import multiprocessing as mp
    import numpy as np
    import pandas as pd
    import oneperday_study as ops
    import robustness as rb
    import stop_day_study as sds

    jobs = [(k, m, s2) for k in KEYS for m in MODES for s2 in (False, True)]
    with mp.get_context("spawn").Pool(processes=6, maxtasksperchild=1) as pool:
        got = dict(pool.map(_job, jobs, chunksize=1))
    one = lambda rows: sorted(ops.first_per_day(rows), key=lambda r: pd.Timestamp(r["when"]))
    R = {(k, m, s2): one(got[(k, m, s2)][0]) for k, m, s2 in jobs}

    def tot(rows):
        r = sds.split(rows)
        return r["is"]["total"], r["oos"]["total"]

    W = 170
    pooled = {}
    for scope, keys in tuple((k, (k,)) for k in KEYS) + (("ALL FOUR POOLED", KEYS),):
        print("=" * W)
        st = [got[(k, "IDEA", False)][1] for k in keys]
        print(f"{scope}   one a day, per lot after costs  (to 15 Aug 2025 | held out)   "
              f"5-minute walk: {sum(x['walked'] for x in st):,} trades, fallback to 15-minute {sum(x['fallback'] for x in st)}")
        print("=" * W)
        D = {m: sorted([r for k in keys for r in R[(k, m, False)]], key=lambda r: pd.Timestamp(r["when"])) for m in MODES}
        D2 = {m: sorted([r for k in keys for r in R[(k, m, True)]], key=lambda r: pd.Timestamp(r["when"])) for m in MODES}
        for m in MODES:
            print(sds.line("  " + m, D[m]))
        print(f"  {'':44s} {'double slippage (0.5%)':>26s}   {'half-years in profit':>21s}  {'better than NOW':>16s}   "
              f"{'Monte Carlo 95% worst drop':>28s}   closed how")
        hn = rb.by_half(D["NOW"])
        for m in MODES:
            a2, b2 = tot(D2[m])
            h = rb.by_half(D[m])
            both = h.index.intersection(hn.index)
            better = int((h[both] > hn[both]).sum())
            m1 = rb.monte_carlo([r for r in D[m] if r["when"] < sds.SPLIT])["dd_p95"]
            m2 = rb.monte_carlo([r for r in D[m] if r["when"] >= sds.SPLIT])["dd_p95"]
            how = pd.Series([r.get("how") for r in D[m]]).value_counts()
            print(f"  {m:44s} ₹{a2:>+10,.0f} | ₹{b2:>+9,.0f}   {int((h > 0).sum()):>8} of {len(h):<3}     "
                  f"{'-' if m == 'NOW' else f'{better} of {len(both)}':>14s}     ₹{m1:>9,.0f} | ₹{m2:>9,.0f}     "
                  + ", ".join(f"{k} {v}" for k, v in how.items()))
        a0, b0 = tot(D["NOW"])
        a02, b02 = tot(D2["NOW"])
        for m in ("IDEA", "IDEA_NO_T3"):
            a, b = tot(D[m])
            a2, b2 = tot(D2[m])
            ok = a > a0 and b > b0 and a2 > a02 and b2 > b02
            print(f"  VERDICT {m} vs NOW: ₹{a - a0:+,.0f} / ₹{b - b0:+,.0f} (double slippage ₹{a2 - a02:+,.0f} / "
                  f"₹{b2 - b02:+,.0f})  ->  {'BETTER' if ok else 'NOT better in both periods'}")
            pooled[(scope, m)] = ok
        idea = D["IDEA"]
        if idea:
            wins = [r["net"] for r in idea if r["net"] > 0]
            loss = [r["net"] for r in idea if r["net"] <= 0]
            nw = [r["net"] for r in D["NOW"] if r["net"] > 0]
            nl = [r["net"] for r in D["NOW"] if r["net"] <= 0]
            print(f"  average win / loss per trade: NOW ₹{np.mean(nw):+,.0f} / ₹{np.mean(nl):+,.0f} ({len(nw)} won of "
                  f"{len(D['NOW'])})   IDEA ₹{np.mean(wins):+,.0f} / ₹{np.mean(loss):+,.0f} ({len(wins)} won of {len(idea)})")


if __name__ == "__main__":
    main()
