#!/usr/bin/env python3
"""
index_fit_study.py — which strategy suits which index (six years, honest fills, realistic option prices)
================================================================================
The user, 4 Dec 2026: "the markets which we have nifty banknifty sensex and midcpnifty all doest help these strategies we
use like rsi vwap and others can you see which market is good for which" - then "yes" to re-checking the 29 Oct
candidates (honest_retest_results.txt: Supertrend / Camarilla on Midcap, the big candle on Sensex and Nifty, nothing on
Bank Nifty) with data to today.

THE SAME WALK AS honest_retest.py (its _job, unchanged): 15-minute candles from 4 Aug 2020 (Midcap from 21 Jan 2022) to
3 Dec 2026, the at-the-money option of the real nearest expiry priced by pricing.py, stops filled honestly (fills.py),
0.25% slippage a side, every charge, per lot at today's lot sizes, one ticket at a time per index. First period to
15 Aug 2025, then held out.

SYSTEMS, each index: RULES (3 of 4 votes, the gates, the stop steps at T1/T2, out at T3 - what the tool runs), COIN
(the rules' gates and exit with a coin for the direction - the control, it must lose), TV_RATING, TREND_RIDER (Nifty /
Bank Nifty), CAMARILLA, SUPERTR, ORB15, ORB30, BIG_CANDLE.

FIXED BEFORE ANY RESULT WAS SEEN (4 Dec 2026). A system FITS an index only if ALL of:
  1. it makes money in both periods at 0.25% slippage
  2. it still makes money in both periods at DOUBLE slippage (0.5% a side)
  3. it makes money in at least 60% of the half-years it traded in (robustness.STEADY_SHARE)
Also shown, not part of the test: the Monte Carlo 95% worst drop of each period (robustness.monte_carlo). Camarilla,
Supertrend and the ORBs were chosen after looking (22 Oct) - a FITS for them is a candidate for paper, not proof.

    HOME=<six-year history> /usr/bin/python3 index_fit_study.py

RESULT (4 Dec 2026, full report in index_fit_study_results.txt). The coin loses everywhere, as it must.
  RULES lose on every index, both periods (Nifty -196,878 / -53,811, Bank Nifty -321,992 / -59,895, Sensex -188,295 /
  -32,036, Midcap -31,855 / -33,028); 1-4 profitable half-years of 13 (Midcap 4 of 10). Tested as plain rules: any
  number of tickets a day, nearest expiry, no levels check.
  FITS (all three tests):
    NIFTY       BIG_CANDLE +61,489 / +22,041 (8 of 13 half-years; 62 held-out trades)
    BANKNIFTY   nothing (Supertrend +113,718 first period, -28,748 held out)
    SENSEX      BIG_CANDLE +20,972 / +31,384 (9 of 13; 52 held-out trades; first period thin, +9,925 at double slippage)
    MIDCPNIFTY  SUPERTR +209,145 / +88,152 (9 of 10; +170,099 / +67,946 at double slippage);
                CAMARILLA +167,555 / +35,475 (8 of 10); BIG_CANDLE +126,194 / +14,490 (8 of 10)
  ORB15/ORB30 on Midcap: strong first period, lose held out. TV_RATING / TREND_RIDER lose the first period everywhere.
  NOT PROOF: the big candle (26 Oct) and Camarilla / Supertrend (22 Oct) were picked after looking at data that
  includes most of the held-out period, so only trades after ~29 Oct are truly unseen. Midcap options are thin (real
  slippage may exceed 0.5%). Candidates for paper, not for live.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
KEYS = ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY")
ISS = ("CAMARILLA", "SUPERTR", "ORB15", "ORB30")
ORDER = ("RULES", "COIN", "TV_RATING", "TREND_RIDER") + ISS + ("BIG_CANDLE",)


def _double_slippage():
    """Every harness sets pro_study.SLIP = 0.0025 inside its own run (big_candle_study to its own `slip`). Pin it at
    0.005 for this process: pro_study's functions read the module global, everyone else reads the attribute - both
    see 0.005, and their own assignments are ignored."""
    import types
    import pro_study as ps
    ps.__dict__["SLIP"] = 0.005

    class Pinned(types.ModuleType):
        @property
        def SLIP(self):
            return 0.005

        @SLIP.setter
        def SLIP(self, _v):
            pass
    ps.__class__ = Pinned


def _job(job):
    key, kind, v, slip2 = job
    if slip2:
        _double_slippage()
    import honest_retest as hr
    _, got = hr._job((key, kind, v))
    return job, got


def main():
    import multiprocessing as mp
    import pandas as pd
    import robustness as rb
    import stop_day_study as sds

    jobs = []
    for k in KEYS:
        for slip2 in (False, True):
            jobs += [(k, "exit", "TODAY", slip2), (k, "tv", None, slip2), (k, "bc", None, slip2)]
            jobs += [(k, "iss", n, slip2) for n in ISS]
        jobs.append((k, "entry", "COIN_A_ONLY", False))
    with mp.get_context("spawn").Pool(processes=6, maxtasksperchild=1) as pool:
        got = dict(pool.map(_job, jobs, chunksize=1))

    s = lambda rows: sorted(rows or [], key=lambda r: pd.Timestamp(r["when"]))
    R = {}
    for k in KEYS:
        for slip2 in (False, True):
            tv = got[(k, "tv", None, slip2)]
            d = {"RULES": s(got[(k, "exit", "TODAY", slip2)]), "TV_RATING": s(tv["TV_RATING"]),
                 "BIG_CANDLE": s(got[(k, "bc", None, slip2)]), **{n: s(got[(k, "iss", n, slip2)]) for n in ISS}}
            if tv["TREND_RIDER"] is not None:
                d["TREND_RIDER"] = s(tv["TREND_RIDER"])
            if not slip2:
                d["COIN"] = s(got[(k, "entry", "COIN_A_ONLY", False)])
            R[(k, slip2)] = d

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
            if n in D:
                print(sds.line("  " + n, D[n]))
        print(f"  {'':44s} {'double slippage (0.5%)':>26s}   {'half-years in profit':>22s}   {'Monte Carlo 95% worst drop':>30s}   VERDICT")
        for n in ORDER:
            if n not in D or n == "COIN":
                continue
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
            summary.append((k, n, fits, a, b, a2, b2, w, of))
    print("=" * W)
    print("WHAT FITS WHERE (all three tests passed)")
    for k in KEYS:
        f = [(n, a, b) for kk, n, fits, a, b, *_ in summary if kk == k and fits]
        print(f"  {k:11s} " + ("; ".join(f"{n} ₹{a:+,.0f} / ₹{b:+,.0f}" for n, a, b in f) if f else "nothing"))


if __name__ == "__main__":
    main()
