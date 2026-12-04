#!/usr/bin/env python3
"""
exit_t2_ladder_study.py — the user's ladder: at T1 the stop to entry, at T2 the stop to T1, out at T3
================================================================================
The user, 4 Dec 2026, right after RULES_EXIT "breakeven_t1" was committed (4f0d3aa, not yet restarted): "can we change
after it reaches t2 the stop loss moves to t1 and after it reaches t3 it exit".

ENTRIES: the rules as they run after 4f0d3aa - exit_5m_study.py's, with the reward:risk gate now 2.0 (tickets.py's own
_reward_hold reads config), one a day, the at-the-money option of the real nearest expiry priced by pricing.py, every
charge, per lot. EXITS: exit_5m_study.walk5 on 5-minute index candles, the same rules of the walk.
FIXED BEFORE ANY RESULT WAS SEEN (4 Dec 2026), the same trades under each exit:
  NOW        what live ran until 4f0d3aa: out at T1 on the touch, at T3 if that candle reached it
  BE_AT_T1   4f0d3aa's: at T1 the stop to entry, nothing more, out at T3
  LADDER     the user's: at T1 the stop to entry, at T2 the stop to T1, out at T3
All three keep the 2-hour breakeven before T1. LADDER is BETTER than BE_AT_T1 only if it makes more in BOTH periods (to
15 Aug 2025 / held out), still at double slippage (0.5% a side); half-years and the Monte Carlo 95% worst drop shown.

    HOME=<six-year history, with <KEY>_5m_6y.csv beside the 15-minute files> /usr/bin/python3 exit_t2_ladder_study.py

RESULT (4 Dec 2026, exit_t2_ladder_study_results.txt). One a day, per lot after costs, gate 2.0, to 15 Aug 2025 / held out:
  pooled NOW -142,838 / -12,364; BE_AT_T1 -104,581 / +19,502; LADDER -95,571 / +22,521 -> LADDER BETTER than BE_AT_T1 in
  both periods (+9,010 / +3,019; double slippage +8,988 / +3,011), held-out drawdown 71,083 against 87,449. Small: better
  half-years 7 of 13. Per index: Bank Nifty (+10,097 / +2,439) and Sensex (+2,441 / +1,354) better in both periods; Nifty
  (-4,436 / +3,866) and Midcap (+908 / -4,640) one each. Average win / loss: BE_AT_T1 +3,397 / -1,244 (275 won of 1,094),
  LADDER +2,988 / -1,280 (311 won). Still a loss before Aug 2025. Switched on: config.RULES_EXIT "breakeven_t1_t2".
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import exit_5m_study as e5

KEYS = e5.KEYS
MODES = ("NOW", "BE_AT_T1", "LADDER")


def main():
    import multiprocessing as mp
    import numpy as np
    import pandas as pd
    import config
    import oneperday_study as ops
    import robustness as rb
    import stop_day_study as sds

    assert config.min_reward_risk_t3("NIFTY") == 2.0, "the entries this study is for have the 2.0 gate"
    jobs = [(k, m, s2) for k in KEYS for m in MODES for s2 in (False, True)]
    with mp.get_context("spawn").Pool(processes=6, maxtasksperchild=1) as pool:
        got = dict(pool.map(e5._job, jobs, chunksize=1))
    one = lambda rows: sorted(ops.first_per_day(rows), key=lambda r: pd.Timestamp(r["when"]))
    R = {j: one(got[j][0]) for j in jobs}

    def tot(rows):
        r = sds.split(rows)
        return r["is"]["total"], r["oos"]["total"]

    W = 170
    for scope, keys in tuple((k, (k,)) for k in KEYS) + (("ALL FOUR POOLED", KEYS),):
        print("=" * W)
        st = [got[(k, "LADDER", False)][1] for k in keys]
        print(f"{scope}   one a day, per lot after costs, reward:risk gate 2.0  (to 15 Aug 2025 | held out)   "
              f"5-minute walk: {sum(x['walked'] for x in st):,} trades, fallback to 15-minute {sum(x['fallback'] for x in st)}")
        print("=" * W)
        D = {m: sorted([r for k in keys for r in R[(k, m, False)]], key=lambda r: pd.Timestamp(r["when"])) for m in MODES}
        D2 = {m: sorted([r for k in keys for r in R[(k, m, True)]], key=lambda r: pd.Timestamp(r["when"])) for m in MODES}
        for m in MODES:
            print(sds.line("  " + m, D[m]))
        print(f"  {'':44s} {'double slippage (0.5%)':>26s}   {'half-years in profit':>21s}  {'better than BE_AT_T1':>20s}   "
              f"{'Monte Carlo 95% worst drop':>28s}   closed how")
        hb = rb.by_half(D["BE_AT_T1"])
        for m in MODES:
            a2, b2 = tot(D2[m])
            h = rb.by_half(D[m])
            both = h.index.intersection(hb.index)
            better = int((h[both] > hb[both]).sum())
            m1 = rb.monte_carlo([r for r in D[m] if r["when"] < sds.SPLIT])["dd_p95"]
            m2 = rb.monte_carlo([r for r in D[m] if r["when"] >= sds.SPLIT])["dd_p95"]
            how = pd.Series([r.get("how") for r in D[m]]).value_counts()
            print(f"  {m:44s} ₹{a2:>+10,.0f} | ₹{b2:>+9,.0f}   {int((h > 0).sum()):>8} of {len(h):<3}     "
                  f"{'-' if m == 'BE_AT_T1' else f'{better} of {len(both)}':>18s}     ₹{m1:>9,.0f} | ₹{m2:>9,.0f}     "
                  + ", ".join(f"{k} {v}" for k, v in how.items()))
        a0, b0 = tot(D["BE_AT_T1"])
        a02, b02 = tot(D2["BE_AT_T1"])
        a, b = tot(D["LADDER"])
        a2, b2 = tot(D2["LADDER"])
        ok = a > a0 and b > b0 and a2 > a02 and b2 > b02
        print(f"  VERDICT LADDER vs BE_AT_T1: ₹{a - a0:+,.0f} / ₹{b - b0:+,.0f} (double slippage ₹{a2 - a02:+,.0f} / "
              f"₹{b2 - b02:+,.0f})  ->  {'BETTER' if ok else 'NOT better in both periods'}")
        for m in MODES:
            w = [r["net"] for r in D[m] if r["net"] > 0]
            lo = [r["net"] for r in D[m] if r["net"] <= 0]
            if w and lo:
                print(f"  {m:10s} average win / loss ₹{np.mean(w):+,.0f} / ₹{np.mean(lo):+,.0f}  ({len(w)} won of {len(D[m])})")


if __name__ == "__main__":
    main()
