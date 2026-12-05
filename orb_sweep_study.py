#!/usr/bin/env python3
"""
orb_sweep_study.py — the opening range breakout on the Indian indices, every reasonable setting
================================================================================
The user, 5 Dec 2026, after pasting an Opening Range Breakout bot written for Delta Exchange (BTC / gold, a 15-minute
range from the session open, a 1-minute close beyond it, stop at the range's other side or its middle, target 2 x risk,
one trade a day, out at the session end): "can you try this for indianmarket" - then "with different possible scenerio
till we be profitable".

Already known (index_fit_study.py, 4 Dec): ORB15 / ORB30 on 15-minute closes lose on Nifty, Bank Nifty and Sensex in
the first period, and on Midcap held out.

THE WALK: 5-minute index candles (Zerodha, 3 Aug 2020 - 3 Dec 2026; Midcap from 21 Jan 2022) - no 1-minute history, so
the breakout is a 5-minute (or 15-minute) close. The at-the-money option of the real nearest expiry, bought at the
breakout candle's close and sold at the exit, priced by pricing.py on the day's sigma (indian_strategies_study.opt_net:
0.25% slippage a side, every Zerodha charge), per lot at today's lot sizes. After the entry, each 5-minute candle: the
stop first (filled at the open when it opens past it), then the target; otherwise out at the 15:15 close. One trade a
day per index.

THE SETTINGS (every combination, 4,050 per index):
  RANGE   5 / 15 / 30 / 45 / 60 minutes from 09:15                      (pasted: 15)
  TF      the breakout candle: 5-minute or 15-minute close               (pasted: 1-minute)
  STOP    far = the range's other side; mid = its middle; candle = the breakout candle's other end   (pasted: far / mid)
  TARGET  1 / 1.5 / 2 / 3 x risk, or none (out at 15:15)                (pasted: 2)
  LAST    no entry after 11:00 / 12:30 / 15:00                          (pasted: the session end)
  GAP     any side; only with the opening gap (CE on a gap up, PE on a gap down); only against it
  WIDTH   any range; only a narrow one / only a wide one (narrower / wider than the median of the previous 60 days'
          same-length range, each as a share of the previous 20 days' average daily range - nothing from the future)
The first breakout the filters allow is the trade; one a day.

FIXED BEFORE ANY RESULT WAS SEEN (5 Dec 2026). With this many settings some will make money in any period by luck, so
the choice is made on the years to 15 Aug 2025 only and judged on the year after:
  PER INDEX  the setting with the most profit to 15 Aug 2025 (at least 100 trades in that period).
  ONE FOR ALL the setting with the most profit to 15 Aug 2025 pooled over the four indices.
  A choice PASSES only if it makes money held out, both periods still in profit at double slippage (0.5% a side), and
  in at least 60% of its half-years (robustness.STEADY_SHARE) - the same bar as index_fit_study.py.
  Also shown: the pasted setting itself (range 15, stop far and mid, target 2, last 15:00, any gap / width), the share
  of all settings that made money held out, and the median per value of each knob in each period.
Compared with the tool as it runs from 992604e (exit_t2_ladder_study.py, LADDER, one a day, R:R 2): Nifty -49,958 /
+7,548, Bank Nifty -26,846 / +39,296, Sensex +6,882 / +6,137, Midcap -25,649 / -30,460, pooled -95,571 / +22,521.

    HOME=<six-year history with <KEY>_5m_6y.csv> /usr/bin/python3 orb_sweep_study.py

RESULT (5 Dec 2026, orb_sweep_study_results.txt). Per lot after costs, to 15 Aug 2025 / held out:
  THE PASTED RULES (range 15, stop the other side or the middle, target 2x, out at the close) lose on Nifty, Bank Nifty
  and Sensex in both periods (Nifty -243,563 / -73,260); Midcap makes money first and loses held out (-112,535).
  CHOSEN ON THE PAST, per index:
    NIFTY   range 60, 15-minute close, stop the breakout candle's other end, no target (out 15:15), a wide range only:
            +143,009 / +10,482 (double slippage +125,809 / +4,931), 9 of 13 half-years, 30% won - PASSES; the next 9
            best to Aug 2025 mostly made money held out too (median of the 10 +11,895). Tool now -49,958 / +7,548.
    SENSEX  range 5, 15-minute close, stop the candle's other end, no target, no entry after 11:00, a narrow range only:
            +136,788 / +35,788 (+117,438 / +30,132), 9 of 13 - PASSES; but the next 9 best mostly lost held out (median
            of the 10 -3,915): likely luck. Tool now +6,882 / +6,137.
    BANKNIFTY fails (+164,730 / +1,101; -5,731 held out at double slippage). MIDCPNIFTY fails (+347,280 / -58,371;
            all 10 best lost held out).
  ONE SETTING FOR ALL FOUR (range 60, 15-minute close, candle stop, no target, wide range): +385,720 / -35,059 - fails
  (Nifty and Midcap make money held out, Bank Nifty -69,633 and Sensex -5,450 do not).
  Across all settings: made money held out 25% / 35% / 27% / 15% (Nifty / Bank Nifty / Sensex / Midcap). Medians by
  knob: a wide range only (-20,254 / -19,177 against -266,737 / -119,084 for any), no target (out at the close), a
  longer range and the candle stop lose least. 4,050 settings an index: about one of the four choices would make
  money held out by chance alone, so two passes is weak evidence - Nifty's the stronger (its neighbours agree).
"""
import itertools
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
KEYS = ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY")
RANGES = (5, 15, 30, 45, 60)
TFS = (5, 15)
STOPS = ("far", "mid", "candle")
TARGETS = (1.0, 1.5, 2.0, 3.0, 0.0)
LASTS = ("11:00", "12:30", "15:00")
GAPS = ("any", "with", "against")
WIDTHS = ("any", "narrow", "wide")
MIN_TRADES = 100
OPEN_MIN, EXIT_MIN = 9 * 60 + 15, 15 * 60 + 15
TOOL = {"NIFTY": (-49958, 7548), "BANKNIFTY": (-26846, 39296), "SENSEX": (6882, 6137), "MIDCPNIFTY": (-25649, -30460),
        "POOLED": (-95571, 22521)}


def _hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _build(key):
    """Every candidate trade: per day, range, candle, side (its first breakout), stop and target - net per lot at 0.25%
    and 0.5% slippage, with what the filters need."""
    import numpy as np
    import pandas as pd
    import backtest_intraday as bt
    import index_candidates_study as ics
    import indian_strategies_study as iss
    import pro_study as ps
    import regime_study as rs
    if key == "MIDCPNIFTY":
        real = ps._scheduled
        ps._scheduled = lambda k, d, real=real: ics._monthly(d) if k == key else real(k, d)
    df = bt.fetch_history(key, years=3, use_cache=True)
    nifty = bt.fetch_history("NIFTY", years=3, use_cache=True)
    nrv = np.log(rs.daily_close(nifty)).diff().rolling(20).std() * math.sqrt(252)
    sig = rs.features(df, rs.load_vix(), nrv)["sigma"]
    sig_day = sig.groupby(sig.index.date).first().to_dict()
    days15 = set(df.index.date)

    f5 = pd.read_csv(os.path.expanduser(f"~/trading-tool-logs/history/{key}_5m_6y.csv"), index_col=0)
    t5 = pd.DatetimeIndex(pd.to_datetime(f5.index, utc=True)).tz_convert("Asia/Kolkata")
    O, H, L, C = (f5[x].to_numpy(float) for x in ("Open", "High", "Low", "Close"))
    mins = (t5.hour * 60 + t5.minute).to_numpy()
    dates = np.asarray(t5.date)
    starts = np.r_[0, np.where(dates[1:] != dates[:-1])[0] + 1]
    ends = np.r_[starts[1:], len(dates)]
    daily_rng, prev_close, open_ = {}, {}, {}
    dl = []
    for s0, e0 in zip(starts, ends):
        d = dates[s0]
        dl.append(d)
        daily_rng[d] = H[s0:e0].max() - L[s0:e0].min()
        open_[d] = O[s0]
    for n in range(1, len(dl)):
        prev_close[dl[n]] = C[ends[n - 1] - 1]
    adr = pd.Series(daily_rng).shift(1).rolling(20).mean().to_dict()      # previous 20 days' average daily range

    rows = []
    width_hist = {r: [] for r in RANGES}
    for s0, e0 in zip(starts, ends):
        d = dates[s0]
        if mins[s0] != OPEN_MIN or d not in prev_close or d not in days15:
            continue
        s = sig_day.get(d)
        if s is None or not (s == s) or s <= 0:
            continue
        m = mins[s0:e0]
        gap = open_[d] - prev_close[d]
        for R in RANGES:
            k = R // 5
            if e0 - s0 <= k or m[k - 1] != OPEN_MIN + R - 5:
                continue
            rh, rl = H[s0:s0 + k].max(), L[s0:s0 + k].min()
            wr = (rh - rl) / adr[d] if adr.get(d) == adr.get(d) and adr.get(d) else None
            past = width_hist[R][-60:]
            narrow = None if (wr is None or len(past) < 60) else wr < float(np.median(past))
            if wr is not None:
                width_hist[R].append(wr)
            for tf in TFS:
                # the breakout candles: (end minute, close, high, low, index of the last 5-minute bar in it)
                cands = []
                if tf == 5:
                    for p in range(s0 + k, e0):
                        cands.append((mins[p] + 5, C[p], H[p], L[p], p))
                else:
                    first = OPEN_MIN + 15 * math.ceil(R / 15)
                    for st in range(first, EXIT_MIN, 15):
                        idx = [p for p in range(s0 + k, e0) if st <= mins[p] < st + 15]
                        if len(idx) == 3:
                            cands.append((st + 15, C[idx[-1]], H[idx].max(), L[idx].min(), idx[-1]))
                for side in ("CE", "PE"):
                    hit = next((c for c in cands if c[0] <= _hm("15:00")
                                and (c[1] > rh if side == "CE" else c[1] < rl)), None)
                    if hit is None:
                        continue
                    end_m, c, ch, cl_, p_last = hit
                    t_in = t5[p_last] + pd.Timedelta(minutes=5)
                    for stop_kind in STOPS:
                        if stop_kind == "far":
                            stop = rl if side == "CE" else rh
                        elif stop_kind == "mid":
                            stop = (rh + rl) / 2
                        else:
                            stop = cl_ if side == "CE" else ch
                        risk = (c - stop) if side == "CE" else (stop - c)
                        if risk <= 0:
                            continue
                        for tgt in TARGETS:
                            target = None if not tgt else (c + tgt * risk if side == "CE" else c - tgt * risk)
                            px, q = None, p_last
                            for q in range(p_last + 1, e0):
                                if mins[q] + 5 > EXIT_MIN:
                                    q -= 1
                                    px = C[q]
                                    break
                                if (L[q] <= stop) if side == "CE" else (H[q] >= stop):
                                    px = min(stop, O[q]) if side == "CE" else max(stop, O[q])
                                    break
                                if target is not None and ((H[q] >= target) if side == "CE" else (L[q] <= target)):
                                    px = target
                                    break
                            if px is None:
                                px = C[q]
                            if q <= p_last:
                                continue
                            t_out = t5[q] + pd.Timedelta(minutes=5)
                            net = {}
                            for slip in (0.0025, 0.005):
                                ps.SLIP = slip
                                net[slip] = iss.opt_net(key, days15, t_in, t_out, float(c), float(px), side, float(s))
                            if net[0.0025] is None:
                                continue
                            rows.append((d, R, tf, side, stop_kind, tgt, end_m, gap, narrow, t_in,
                                         net[0.0025], net[0.005]))
    out = pd.DataFrame(rows, columns=["day", "R", "tf", "side", "stop", "tgt", "end_m", "gap", "narrow", "when",
                                      "net", "net2"])
    out["key"] = key
    return key, out


def _select(g, last, gapf, width):
    """One setting's trades from one (range, candle, stop, target) group: the first breakout the filters allow, a day."""
    x = g[g["end_m"] <= _hm(last)]
    if gapf == "with":
        x = x[((x["side"] == "CE") & (x["gap"] > 0)) | ((x["side"] == "PE") & (x["gap"] < 0))]
    elif gapf == "against":
        x = x[((x["side"] == "CE") & (x["gap"] < 0)) | ((x["side"] == "PE") & (x["gap"] > 0))]
    if width == "narrow":
        x = x[x["narrow"] == True]                                                 # noqa: E712
    elif width == "wide":
        x = x[x["narrow"] == False]                                                # noqa: E712
    return x.sort_values(["day", "end_m"]).drop_duplicates("day", keep="first")


def _grid(T, split):
    """Every setting's totals: -> DataFrame indexed by the seven knobs."""
    import pandas as pd
    out = {}
    groups = dict(tuple(T.groupby(["R", "tf", "stop", "tgt"])))
    for R, tf, stop, tgt in itertools.product(RANGES, TFS, STOPS, TARGETS):
        g = groups.get((R, tf, stop, tgt))
        for last, gapf, width in itertools.product(LASTS, GAPS, WIDTHS):
            x = _select(g, last, gapf, width) if g is not None else None
            if x is None or not len(x):
                out[(R, tf, stop, tgt, last, gapf, width)] = (0.0, 0.0, 0.0, 0.0, 0, 0)
                continue
            f = (x["when"] < split).to_numpy()
            out[(R, tf, stop, tgt, last, gapf, width)] = (x["net"][f].sum(), x["net"][~f].sum(), x["net2"][f].sum(),
                                                          x["net2"][~f].sum(), int(f.sum()), int((~f).sum()))
    idx = pd.MultiIndex.from_tuples(list(out), names=["R", "tf", "stop", "tgt", "last", "gapf", "width"])
    return pd.DataFrame(list(out.values()), index=idx,
                        columns=["total_is", "total_oos", "total2_is", "total2_oos", "n_is", "n_oos"])


def main():
    import multiprocessing as mp
    import numpy as np
    import pandas as pd
    import robustness as rb
    import stop_day_study as sds

    with mp.get_context("spawn").Pool(processes=4) as pool:
        built = dict(pool.map(_build, KEYS))
    split = pd.Timestamp(sds.SPLIT)
    split = split.tz_localize("Asia/Kolkata") if split.tzinfo is None else split
    combo = ["R", "tf", "stop", "tgt", "last", "gapf", "width"]
    grids = {k: _grid(built[k], split) for k in KEYS}
    out_dir = os.environ.get("SWEEP_OUT")
    if out_dir:
        pd.concat(grids, names=["key"]).to_csv(os.path.join(out_dir, "orb_sweep_grid.csv.gz"))

    def rows_of(k, setting):
        T = built[k]
        g = T[(T["R"] == setting[0]) & (T["tf"] == setting[1]) & (T["stop"] == setting[2]) & (T["tgt"] == setting[3])]
        x = _select(g, *setting[4:])
        return [{"when": w, "net": n, "net2": n2} for w, n, n2 in zip(x["when"], x["net"], x["net2"])]

    def report(label, rows, tool=None):
        rows = sorted(rows, key=lambda r: r["when"])
        a = [r for r in rows if r["when"] < split]
        b = [r for r in rows if r["when"] >= split]
        A, B = sum(r["net"] for r in a), sum(r["net"] for r in b)
        A2, B2 = sum(r["net2"] for r in a), sum(r["net2"] for r in b)
        h = rb.by_half(rows) if rows else pd.Series(dtype=float)
        share = (h > 0).mean() if len(h) else 0
        m1 = rb.monte_carlo(a)["dd_p95"] if a else 0
        m2 = rb.monte_carlo(b)["dd_p95"] if b else 0
        ok = A > 0 and B > 0 and A2 > 0 and B2 > 0 and share >= rb.STEADY_SHARE
        win = lambda xs: (100 * sum(r["net"] > 0 for r in xs) / len(xs)) if xs else 0
        print(f"  {label:58s} {len(a):>4} {win(a):>3.0f}% ₹{A:>+10,.0f} | {len(b):>3} {win(b):>3.0f}% ₹{B:>+9,.0f}   "
              f"double slip ₹{A2:>+10,.0f} | ₹{B2:>+9,.0f}   half-years {int((h > 0).sum())} of {len(h)}   "
              f"MC95 ₹{m1:>8,.0f} | ₹{m2:>8,.0f}   {'PASSES' if ok else 'fails'}"
              + (f"   (tool now ₹{tool[0]:+,} | ₹{tool[1]:+,})" if tool else ""))
        return ok

    name = lambda s: (f"range {s[0]} tf {s[1]} stop {s[2]} target {s[3] if s[3] else 'none'} last {s[4]} "
                      f"gap {s[5]} width {s[6]}")
    W = 200
    print("=" * W)
    print("OPENING RANGE BREAKOUT, one a day, ATM option of the nearest expiry, per lot after costs   "
          "trades / win% / total to 15 Aug 2025 | held out")
    print("=" * W)
    pasted = [(15, 5, "far", 2.0, "15:00", "any", "any"), (15, 5, "mid", 2.0, "15:00", "any", "any"),
              (15, 15, "far", 2.0, "15:00", "any", "any")]
    for k in KEYS:
        g = grids[k]
        print(f"\n{k}   {len(g):,} settings; made money held out: {100 * (g['total_oos'] > 0).mean():.0f}%; in both "
              f"periods: {100 * ((g['total_is'] > 0) & (g['total_oos'] > 0)).mean():.0f}%")
        for s in pasted:
            report("pasted-like: " + name(s), rows_of(k, s))
        elig = g[g["n_is"] >= MIN_TRADES]
        best = elig["total_is"].idxmax()
        report("CHOSEN ON THE PAST: " + name(best), rows_of(k, best), TOOL[k])
        top = elig.sort_values("total_is", ascending=False).head(10)
        print(f"    the 10 best to Aug 2025, held out: " + ", ".join(f"{v:+,.0f}" for v in top["total_oos"])
              + f"   (median {top['total_oos'].median():+,.0f})")
        hind = g[g["n_oos"] >= 40]["total_oos"].idxmax()
        print(f"    (hindsight only - the best held-out setting, not a choice: {name(hind)}: "
              f"{g.loc[hind, 'total_is']:+,.0f} | {g.loc[hind, 'total_oos']:+,.0f})")

    print("\n" + "=" * W)
    pool_g = sum(grids[k] for k in KEYS)
    elig = pool_g[pool_g["n_is"] >= 4 * MIN_TRADES]
    best = elig["total_is"].idxmax()
    print(f"ONE SETTING FOR ALL FOUR   {len(pool_g):,} settings; made money held out pooled: "
          f"{100 * (pool_g['total_oos'] > 0).mean():.0f}%")
    report("CHOSEN ON THE PAST, pooled: " + name(best), [r for k in KEYS for r in rows_of(k, best)], TOOL["POOLED"])
    for k in KEYS:
        report(f"   {k}", rows_of(k, best), TOOL[k])
    print("\nMEDIAN OVER ALL SETTINGS, POOLED, BY EACH KNOB (to 15 Aug 2025 | held out)")
    flat = pool_g.reset_index()
    for col in combo:
        med = flat.groupby(col)[["total_is", "total_oos"]].median()
        print(f"  {col:6s} " + "   ".join(f"{v}: {r.total_is:+,.0f} | {r.total_oos:+,.0f}" for v, r in med.iterrows()))


if __name__ == "__main__":
    main()
