#!/usr/bin/env python3
"""
live_now_study.py — the rules EXACTLY as the tool runs them now, against the strategies that passed index_fit_study.py
================================================================================
The user, 4 Dec 2026, after index_fit_study.py: "can you re test the thing we use now and comapre it".

WHAT RUNS NOW (ba87695, live since 4 Nov 19:58 IST; the user's account settings read 4 Dec): config.INDIAN_RULES_ONLY,
so every index runs the rules at the nearest expiry (the account's saved systems / far expiry / levels are ignored);
votes "tested" on all four (3 agree, at most 1 against - what every backtest measures); the ADX gate at 20 on the fast
ADX (DX over 3 - backtest_intraday.precompute reads config.adx_dx_smoothing, as live); the room / regime / divergence /
spread holds (tickets.py's own, via reversal_exit_study.live_gate); the stop to T1 at T1 and T2 at T2, ON THE TOUCH
(STEP_STOP_AT_CANDLE_CLOSE = 0), the Supertrend trail after T1, the 2-hour breakeven, out at T3 (EXIT_AT_TARGET); ONE
TRADE A DAY on all four (day_trades_by). Not testable: the PCR vote (no history; it votes only outside 0.80-1.20).

THE SAME WALK AS honest_retest.py / index_fit_study.py: 15-minute candles 4 Aug 2020 (Midcap 21 Jan 2022) - 3 Dec 2026,
the at-the-money option of the real nearest expiry priced by pricing.py, stops filled honestly (fills.py), every charge,
per lot. First period to 15 Aug 2025, then held out.

ON THE TOUCH, on 15-minute candles (fixed before any result) - 15-minute candles cannot show the flicker inside a
candle, so two bounds; the truth lies between, and the real paper log since 5 Nov says which side it sits on:
  LIVE_NOW (best case)   honest_retest.sim with everything on, plus: inside the candle that touches T1 (or T2), when
                         that candle CLOSES back through the new stop, out at the stop there. A candle that touches and
                         closes beyond it is assumed never to have dipped back.
  LIVE_NOW_FLICKER       (worst case) every touch of T1 (or T2) is out at that level in the same candle, unless the
                         candle also reached T3 - live, on the option's own ticks, it mostly is (t1_step_timing_study.py:
                         35 of 36 T1-stop exits within ~2 minutes of the touch; 1 Dec, four tickets out at T1 in 1-8 min).
With the touch off, the walk is asserted equal to honest_retest.sim on every trade.
ONE A DAY: oneperday_study.first_per_day - each index's first trade of the day (exact: later trades never move the first).

SYSTEMS, each index: RULES (plain - index_fit_study's), RULES_ONE_A_DAY, LIVE_NOW and LIVE_NOW_FLICKER (on the touch
+ one a day - what the account runs, the two bounds), BIG_CANDLE (one a day by design), SUPERTR, SUPERTR_ONE_A_DAY, CAMARILLA,
CAMARILLA_ONE_A_DAY. The same three tests as index_fit_study.py (money in both periods; still at double slippage; 60% of
half-years in profit). Also: the backtest's LIVE_NOW trades 5 Nov - 3 Dec 2026, to set beside the tool's real paper log.

    HOME=<six-year history> /usr/bin/python3 live_now_study.py

RESULT (4 Dec 2026, live_now_study_results.txt). Per lot after costs, to 15 Aug 2025 / held out.
  THE REAL PAPER LOG SIDES WITH THE WORST CASE: 5 Nov - 4 Dec, all 14 trades that touched T1 closed at the T1 stop.
  LIVE_NOW_FLICKER (worst case = what live does): Nifty -127,503 / -8,694, Bank Nifty -137,100 / -38,640, Sensex
  -81,490 / +26,113, Midcap +70,422 / -14,811; pooled -275,671 / -36,032. Best case: pooled +23,250 / +67,320.
  Neither bound passes the three tests on any index. Both changes since the plain rules help: plain rules pooled
  -739,020 / -178,770; one a day alone -496,242 / -129,482 (better everywhere but Midcap held out); the touch on top
  (worst case) better again on every index in both periods.
  Against what passed: Nifty big candle +61,489 / +22,041; Bank Nifty nothing; Sensex big candle +20,972 / +31,384
  (the setup's held-out +26,113 to +42,828 is as good - it loses the five years before); Midcap Supertrend one a day
  +217,711 / +89,373.
  Recent: the backtest (worst case) 5 Nov - 2 Dec, 56 trades, +7,037; the account traded on only 7 days since 5 Nov.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
KEYS = ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY")
ORDER = ("RULES", "RULES_ONE_A_DAY", "LIVE_NOW", "LIVE_NOW_FLICKER", "BIG_CANDLE", "SUPERTR", "SUPERTR_ONE_A_DAY",
         "CAMARILLA", "CAMARILLA_ONE_A_DAY")
RECENT_FROM = "2026-11-05"


def sim_touch(A, i, tr, st, touch="close", hold_bars=26):
    """honest_retest.sim with steps, trail and the 2-hour breakeven on, out at T3 - plus, with `touch`, a step that
    takes effect inside the touching candle: "close" - a close back through the new stop exits there at the stop;
    "always" - every step exits there at the stop (unless the candle reached T3); False - honest_retest.sim."""
    import fills
    import opening_window_study as ows
    hi, lo, cl, end = A["hi"], A["lo"], A["cl"], A["end"]
    ce = tr["side"] == "CE"
    tighten = (lambda a, b: max(a, b)) if ce else (lambda a, b: min(a, b))
    past = (lambda c: c > tr["entry"]) if ce else (lambda c: c < tr["entry"])
    back = (lambda c, s: c < s) if ce else (lambda c, s: c > s)
    stop, t1_done, t2_done, be_done = tr["stop"], False, False, False
    tgt = tr.get("t3")
    n = len(cl)
    for j in range(i + 1, min(i + 1 + hold_bars, n)):
        if (lo[j] <= stop) if ce else (hi[j] >= stop):
            return [(fills.stop_fill(A, j, stop, ce), j, 1.0)], "stop", t1_done
        stepped = False
        if not t1_done and ((hi[j] >= tr["t1"]) if ce else (lo[j] <= tr["t1"])):
            t1_done = stepped = True
            stop = tighten(stop, tr["t1"])
        if not t2_done and ((hi[j] >= tr["t2"]) if ce else (lo[j] <= tr["t2"])):
            t2_done = stepped = True
            stop = tighten(stop, tr["t2"])
        step_level = stop
        if t1_done and st[j] == st[j]:
            stop = tighten(stop, st[j])
        if tgt is not None and ((hi[j] >= tgt) if ce else (lo[j] <= tgt)):
            return [(tgt, j, 1.0)], "target", t1_done
        if stepped and (touch == "always" or (touch == "close" and back(cl[j], step_level))):
            return [(step_level, j, 1.0)], "stop", t1_done
        if not t1_done and not be_done and (j - i) >= ows.WAIT_BARS:
            be_done = True
            if not past(cl[j]):
                return [(cl[j], j, 1.0)], "breakeven-close", t1_done
            stop = tighten(stop, tr["entry"])
        if end[j]:
            return [(cl[j], j, 1.0)], "close", t1_done
    last = min(i + hold_bars, n - 1)
    return [(cl[last], last, 1.0)], "close", t1_done


def _double_slippage():
    import index_fit_study as ifs
    ifs._double_slippage()


def _job(job):
    key, kind, v, slip2 = job
    if slip2:
        _double_slippage()
    import honest_retest as hr
    if kind not in ("touch", "flicker"):
        _, got = hr._job((key, kind, v))
        return job, got
    import order_block_study as ob
    import t3_exit_recheck_study as t3

    def walk(A, i, tr, st, _t, step_t2=False, **kw):
        assert sim_touch(A, i, tr, st, touch=False) == hr.sim(A, i, tr, st), "touch off must be honest_retest.sim"
        return sim_touch(A, i, tr, st, touch="close" if kind == "touch" else "always")
    t3.sim = walk
    return job, ob.rules_rows(key, None)


def main():
    import multiprocessing as mp
    import pandas as pd
    import oneperday_study as ops
    import robustness as rb
    import stop_day_study as sds

    jobs = []
    for k in KEYS:
        for slip2 in (False, True):
            jobs += [(k, "exit", "TODAY", slip2), (k, "touch", None, slip2), (k, "flicker", None, slip2),
                     (k, "bc", None, slip2),
                     (k, "iss", "SUPERTR", slip2), (k, "iss", "CAMARILLA", slip2)]
    with mp.get_context("spawn").Pool(processes=6, maxtasksperchild=1) as pool:
        got = dict(pool.map(_job, jobs, chunksize=1))

    s = lambda rows: sorted(rows or [], key=lambda r: pd.Timestamp(r["when"]))
    one = lambda rows: s(ops.first_per_day(rows or []))
    R = {}
    for k in KEYS:
        for slip2 in (False, True):
            rules, touch = s(got[(k, "exit", "TODAY", slip2)]), s(got[(k, "touch", None, slip2)])
            st, cam = s(got[(k, "iss", "SUPERTR", slip2)]), s(got[(k, "iss", "CAMARILLA", slip2)])
            R[(k, slip2)] = {"RULES": rules, "RULES_ONE_A_DAY": one(rules), "LIVE_NOW": one(touch),
                             "LIVE_NOW_FLICKER": one(s(got[(k, "flicker", None, slip2)])), "BIG_CANDLE": s(got[(k, "bc", None, slip2)]),
                             "SUPERTR": st, "SUPERTR_ONE_A_DAY": one(st), "CAMARILLA": cam,
                             "CAMARILLA_ONE_A_DAY": one(cam)}

    def tot(rows):
        r = sds.split(rows)
        return r["is"]["total"], r["oos"]["total"]

    def halves(rows):
        h = rb.by_half(rows)
        return int((h > 0).sum()), int(len(h))

    def mc(rows):
        a = [r for r in rows if r["when"] < sds.SPLIT]
        b = [r for r in rows if r["when"] >= sds.SPLIT]
        return rb.monte_carlo(a)["dd_p95"], rb.monte_carlo(b)["dd_p95"]

    W = 170
    summary = []
    for k in KEYS:
        D, D2 = R[(k, False)], R[(k, True)]
        print("=" * W)
        print(f"{k}   per lot after costs, honest fills, realistic option prices  (to 15 Aug 2025 | held out)")
        print("=" * W)
        for n in ORDER:
            print(sds.line("  " + n, D[n]))
        print(f"  {'':44s} {'double slippage (0.5%)':>26s}   {'half-years in profit':>22s}   {'Monte Carlo 95% worst drop':>30s}   VERDICT")
        for n in ORDER:
            a, b = tot(D[n])
            a2, b2 = tot(D2[n])
            w, of = halves(D[n])
            m1, m2 = mc(D[n])
            fits = a > 0 and b > 0 and a2 > 0 and b2 > 0 and of > 0 and w / of >= rb.STEADY_SHARE
            why = [] if fits else ([("loses " + ("first period" if a <= 0 else "held out"))] if (a <= 0 or b <= 0) else []) \
                + (["not at double slippage"] if (a > 0 and b > 0 and (a2 <= 0 or b2 <= 0)) else []) \
                + (["too few profitable half-years"] if (a > 0 and b > 0 and of and w / of < rb.STEADY_SHARE) else [])
            verdict = "FITS" if fits else "no - " + ", ".join(why)
            print(f"  {n:44s} ₹{a2:>+10,.0f} | ₹{b2:>+9,.0f}   {w:>9} of {of:<3}           ₹{m1:>9,.0f} | ₹{m2:>9,.0f}      {verdict}")
            summary.append((k, n, fits, a, b))
        for n in ("LIVE_NOW", "LIVE_NOW_FLICKER"):
            print(f"  closed how ({n}):", dict(pd.Series([r.get("how") for r in D[n]]).value_counts()))
    print("=" * W)
    print("WHAT THE ACCOUNT RUNS (the two bounds) against what passed, per lot, to 15 Aug 2025 / held out")
    for k in KEYS:
        got_ = {n: (a, b) for kk, n, _, a, b in summary if kk == k}
        f = [(n, a, b) for kk, n, fits, a, b in summary if kk == k and fits]
        print(f"  {k:11s} LIVE_NOW ₹{got_['LIVE_NOW'][0]:+,.0f} / ₹{got_['LIVE_NOW'][1]:+,.0f}, worst case "
              f"₹{got_['LIVE_NOW_FLICKER'][0]:+,.0f} / ₹{got_['LIVE_NOW_FLICKER'][1]:+,.0f}   passed: "
              + ("; ".join(f"{n} ₹{a:+,.0f} / ₹{b:+,.0f}" for n, a, b in f) if f else "nothing"))
    print("=" * W)
    since = pd.Timestamp(RECENT_FROM, tz="Asia/Kolkata")
    print(f"THE BACKTEST'S TRADES FROM {RECENT_FROM} (to set beside the tool's real paper log), per lot after costs")
    for n in ("LIVE_NOW", "LIVE_NOW_FLICKER"):
        print(" ", n)
        for k in KEYS:
            rows = [r for r in R[(k, False)][n] if pd.Timestamp(r["when"]) >= since]
            print(f"    {k:11s} {len(rows):3d} trades  ₹{sum(r['net'] for r in rows):>+9,.0f}   "
                  + "  ".join(f"{pd.Timestamp(r['when']).strftime('%d%b %H:%M')} {r['side']} {r['how'][:5]} {r['net']:+,.0f}"
                              for r in rows))

if __name__ == "__main__":
    main()
