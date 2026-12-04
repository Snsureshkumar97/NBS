#!/usr/bin/env python3
"""
entry_sweep_study.py — every combination of the rules' entry settings, chosen on the past, judged on the held-out year
================================================================================
The user, 4 Dec 2026: "also try all different settings for the votes and risk reward and what all aspects we use to take
trade try all possible settings and try for the better results".

ONE PASS PER INDEX: the rules' reading at EVERY 15-minute candle with every gate open (any lean is a candidate), each
candidate carrying what each gate would have said - the votes for and against, MACD's side, ADX at three speeds, the
signal's room (reach_to_risk), the ticket's reward:risk to T3, the regime / divergence / spread holds - and its own
result: the at-the-money option of the real nearest expiry (pricing.py), the exit walked on 5-minute candles
(exit_5m_study.walk5), every charge, per lot, at 0.25% and at 0.5% slippage. A combination of settings is then a filter
on those candidates, followed by one a day (the day's first that passes) or any number (t1_reentry_study.sequential:
one at a time, the cooldown). The ADX speed changes the gate only (the room is computed on the live fast ADX).

THE GRID (24,960 combinations per index):
  votes            at least / at most against: 4/0 (all), 3/0, 3/1 (today, "tested"), 2/0, 2/1
  MACD veto        on (today) / off
  ADX gate         0 / 15 / 20 (today) / 25 / 30, on ADX with DX over 3 (today) / 6 / 14 (classic)
  signal room      reach_to_risk at least 0 / 0.3 / 0.6 (today) / 1.0
  ticket R:R (T3)  at least 0 / 1.0 (today) / 1.5 / 2.0
  holds            regime + divergence + spread on (today) / off
  trades a day     one (the account) / any
  exit             NOW (out at T1 on the touch - what live does) / IDEA (at T1 stop to entry, then each 5-minute low)
                   / BE_AT_T1 (at T1 stop to entry, nothing more, out at T3 - the best of exit_5m_study.py's five)
FIXED BEFORE ANY RESULT WAS SEEN (4 Dec 2026):
  * choose ONLY on the first period (to 15 Aug 2025), at least 100 trades there; judge on the held-out year
  * a new setting is worth paper only if it beats today's settings held out AND passes the three tests (money in both
    periods; still at double slippage; 60% of half-years in profit)
  * the luck check: do the top 20 first-period combinations do better held out than the average combination? the rank
    correlation between first-period and held-out profit across all combinations
  * today's settings must reproduce exit_5m_study.py's NOW (one a day) except where backtest_intraday.run's min_gap_bars
    skipped a morning's first candles after a late trade the day before (live has no such gap; the sweep neither)

    HOME=<six-year history with the 5-minute files> /usr/bin/python3 entry_sweep_study.py

RESULT (4 Dec 2026, entry_sweep_study_results.txt). Per lot after costs, to 15 Aug 2025 / held out.
  TODAY'S SETTINGS: pooled -468,076 / -74,582 (Nifty -166,944 / -4,737, Bank Nifty -208,106 / -44,317, Sensex -127,563
  / +18,913, Midcap +34,537 / -44,441).
  PER INDEX, CHOSEN ON THE PAST: no index's choice is worth paper. Nifty's best past is itself a loss (-3,119, held out
  -27,112); Bank Nifty +40,490 -> -5,255; Sensex +35,819 -> +5,469 (31 trades; passes the tests, less than today held
  out); Midcap +153,696 -> -9,930.
  ONE SETTING FOR ALL FOUR, chosen on the pooled past: BE_AT_T1, votes 2/1, MACD on, ADX 30 (classic), room 0.3, R:R
  2.0, holds off, any a day: +33,932 / +40,700 on 422 / 168 trades, double slippage +5,294 / +25,848 - money in both
  periods, but about 7 trades a year per index and thin before Aug 2025 (Nifty and Bank Nifty lose there). Half-years
  not checked.
  LUCK CHECK: rank correlation past vs held out +0.36 to +0.67 per index, +0.73 pooled; pooled top 20 held out +22,065
  against -113,293 for every combination - the settings carry real structure, not only luck.
  WHAT CARRIES OVER (median over every combination, better on all four in both periods): the ticket R:R gate higher
  (2.0 best on Nifty, Bank Nifty, Sensex; 1.5-2.0 on Midcap); the exit BE_AT_T1; one a day. Votes, ADX level / speed,
  room, holds, MACD: no consistent direction. Today's settings with R:R 2.0 + BE_AT_T1: -99,599 / +18,758 (807 / 290
  trades) - the loss mostly gone, not a profit.
"""
import itertools
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
KEYS = ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY")
EXITS = ("NOW", "IDEA", "BE_AT_T1")
VOTES = ((4, 0), (3, 0), (3, 1), (2, 0), (2, 1))
MACD = (True, False)
ADX_T = (0, 15, 20, 25, 30)
ADX_S = ("adx3", "adx6", "adx14")
ROOM = (0.0, 0.3, 0.6, 1.0)
RR = (0.0, 1.0, 1.5, 2.0)
HOLDS = (True, False)
DAY = ("one", "any")
TODAY = ((3, 1), True, 20, "adx3", 0.6, 1.0, True, "one")
MIN_TRADES = 100


def _install_exit(key, mode, t15, rows_meta):
    """exit_5m_study's 5-minute walk and exact-time pricing, for this worker."""
    import numpy as np
    import pandas as pd
    import exit_5m_study as x5
    import honest_retest as hr
    import pro_study as ps
    import t3_exit_recheck_study as t3
    tz = "Asia/Kolkata"
    f5 = pd.read_csv(os.path.expanduser(f"~/trading-tool-logs/history/{key}_5m_6y.csv"), index_col=0)
    t5 = pd.DatetimeIndex(pd.to_datetime(f5.index, utc=True)).tz_convert(tz)
    o, h, l, c = (f5[x].to_numpy(float) for x in ("Open", "High", "Low", "Close"))
    days = np.asarray(t5.date)
    last = np.r_[days[1:] != days[:-1], True]
    mins = ((t5.hour - 9) * 60 + t5.minute - 15).to_numpy()
    exact = {"i": None, "t": None}
    real_price = ps.price

    def price(key_, df, A, i, tr, legs, sigma, next_expiry_on_expiry_day=False):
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
        p1 = ps.pricing.premium(spot, K, exp, exact["t"], sigma, call)
        sells = max(p1 * (1 - slip), 0.0) * qty * w
        rs = ps.rs
        brokerage = rs.BROKERAGE_PER_ORDER * 2
        txn, sebi = rs.TXN[exch] * (buy + sells), rs.SEBI_PER_RUPEE * (buy + sells)
        cost = brokerage + rs.STT_SELL * sells + txn + sebi + rs.STAMP_BUY * buy + rs.GST * (brokerage + txn + sebi)
        return {"when": when, "exit_time": exact["t"], "net": sells - buy - cost, "expiry_day": exp == when.date(),
                "index": key_}
    ps.price = price

    def walk(A, i, tr, st, _t, step_t2=False, **kw):
        exact["i"] = None
        entry_close = t15[i] + pd.Timedelta(minutes=15)
        p0 = int(t5.searchsorted(entry_close, side="left"))
        if p0 >= len(t5) or days[p0] != t15[i].date() or t5[p0] != entry_close:
            rows_meta["fallback"] += 1
            return hr.sim(A, i, tr, st)
        if tr["side"] == "CE":
            px, p, how, t1d = x5.walk5(o, h, l, c, mins, last, p0, tr, mode)
        else:
            neg = {k: -tr[k] for k in ("entry", "stop", "t1", "t3")}
            px, p, how, t1d = x5.walk5(-o, -l, -h, -c, mins, last, p0, neg, mode)
            px = -px
        j = int(t15.searchsorted(t5[p], side="right")) - 1
        exact["i"], exact["t"] = i, t5[p] + pd.Timedelta(minutes=5)
        rows_meta["how"][i] = how
        return [(px, j, 1.0)], how, t1d
    t3.sim = walk


def _pass(job):
    """(key, exit, slip2) -> every candidate with its gate readings and its result."""
    key, mode, slip2 = job
    if slip2:
        import index_fit_study as ifs
        ifs._double_slippage()
    import functools
    import pandas as pd
    import backtest_intraday as bt
    import config
    import indicators as ind
    import order_block_study as ob
    import reversal_exit_study as res
    import signal_engine as se
    import t1_reentry_study as t1r
    import tickets
    # every gate open; each one's reading kept
    config.VOTE_OVERRIDES = dict(config.VOTE_OVERRIDES, nse_index={"min_agree": 1, "max_dissent": 9, "adx": 0})
    config.MACD_MUST_AGREE = False
    config._STRICTNESS = {k: dict(s, min_rr=0) for k, s in config._STRICTNESS.items()}
    real_run = bt.run
    bt.run = lambda k, df, gate=None, **kw: real_run(k, df, gate=gate, min_gap_bars=1, **kw)
    t1r.sequential = lambda rows, *a, **k: rows
    feats = {}

    def gate(k, i, rec, df):
        r = dict(rec)
        r["candles"] = df.iloc[:i + 1]
        r["opening_range"] = se.opening_range(r["candles"])
        ce = rec["option_type"] == "CE"
        votes = rec.get("votes") or {}
        macd = votes.get("MACD", 0)
        feats[i] = {
            "agree": sum(1 for v in votes.values() if (v > 0 if ce else v < 0)),
            "dissent": sum(1 for v in votes.values() if (v < 0 if ce else v > 0)),
            "macd_against": bool(macd and ((macd < 0) if ce else (macd > 0))),
            "room": rec.get("reach_to_risk"),
            "rr_t3": tickets.reward_risk_t3(k, rec)[0],
            "holds_ok": (tickets.TicketBook._regime_hold(res._SELF, r) is None
                         and tickets.TicketBook._divergence_hold(res._SELF, r) is None
                         and tickets.TicketBook._spread_hold(res._SELF, r) is None),
        }
        return True
    res.live_gate = gate
    df15 = bt.fetch_history(key, years=3, use_cache=True)
    t15 = pd.DatetimeIndex(df15.index).tz_convert("Asia/Kolkata")
    meta = {"fallback": 0, "how": {}}
    _install_exit(key, mode, t15, meta)
    a6 = ind.adx(df15, config.ADX_LENGTH, 6).to_numpy()
    a14 = ind.adx(df15, config.ADX_LENGTH, None).to_numpy()
    pos = {t: n for n, t in enumerate(df15.index)}

    def make(df, pre):
        a3 = pre["adx"].to_numpy()

        def annotate(i, p):
            p.update(feats[i], adx3=round(float(a3[i]), 1), adx6=round(float(a6[i]), 1),   # the gate reads ADX
                     adx14=round(float(a14[i]), 1), how=meta["how"].get(i, "15m"))           # to 1 decimal
        return None, None, annotate
    rows = ob.rules_rows(key, make)
    keep = ("when", "exit_time", "net", "side", "closed_via", "exit_adx", "t1_exit", "how", "agree", "dissent",
            "macd_against", "room", "rr_t3", "holds_ok", "adx3", "adx6", "adx14")
    out = pd.DataFrame([{k: r.get(k) for k in keep} for r in rows])
    out["index"] = key
    return job, (out, meta["fallback"])


class Frame:
    """One pass's candidates, sorted, with each gate's mask ready."""

    def __init__(self, F, F2=None):
        import numpy as np
        import pandas as pd
        import stop_day_study as sds
        F = F.sort_values("when").reset_index(drop=True)
        self.F = F
        self.net = F["net"].to_numpy(float)
        self.net2 = F["when"].map(F2.set_index("when")["net"]).to_numpy(float) if F2 is not None else None
        self.first = (F["when"] < sds.SPLIT).to_numpy()
        self.day = F["when"].dt.date.to_numpy()
        self.when = pd.to_datetime(F["when"], utc=True).astype("int64").to_numpy()
        self.exit = pd.to_datetime(F["exit_time"], utc=True).astype("int64").to_numpy()
        self.side = (F["side"] == "CE").to_numpy()
        self.target = (F["closed_via"] == "target").to_numpy()
        self.xadx = F["exit_adx"].to_numpy(float)
        self.t1x = F["t1_exit"].to_numpy(bool)
        room = pd.to_numeric(F["room"], errors="coerce").to_numpy(float)
        rr = pd.to_numeric(F["rr_t3"], errors="coerce").to_numpy(float)
        ones = np.ones(len(F), bool)
        self.m_votes = {v: ((F["agree"] >= v[0]) & (F["dissent"] <= v[1])).to_numpy() for v in VOTES}
        self.m_macd = {True: ~F["macd_against"].to_numpy(bool), False: ones}
        self.m_adx = {(t, sp): (F[sp].to_numpy(float) >= t) if t else ones for t in ADX_T for sp in ADX_S}
        self.m_room = {x: (np.isnan(room) | (room >= x)) if x else ones for x in ROOM}
        self.m_rr = {x: (np.isnan(rr) | (rr >= x)) if x else ones for x in RR}
        self.m_hold = {True: F["holds_ok"].to_numpy(bool), False: ones}

    def select(self, v, mc, at, asp, ro, r3, ho, d):
        """The candidates a combination takes, in order."""
        import numpy as np
        import config
        m = (self.m_votes[v] & self.m_macd[mc] & self.m_adx[(at, asp if at else "adx3")] & self.m_room[ro]
             & self.m_rr[r3] & self.m_hold[ho])
        idx = np.flatnonzero(m)
        if not len(idx):
            return idx
        if d == "one":
            dd = self.day[idx]
            return idx[np.r_[True, dd[1:] != dd[:-1]]]
        # t1_reentry_study.sequential, variant "A" (as rules_rows), on arrays
        base = config.REENTRY_COOLDOWN_MIN * 60 * 10 ** 9
        amin = config.ADX_TREND_THRESHOLD
        when, ext, side, tgt, xadx, t1x = self.when, self.exit, self.side, self.target, self.xadx, self.t1x
        open_until = None
        last = {True: None, False: None}
        out = []
        for i in idx.tolist():
            w = when[i]
            if open_until is not None and w < open_until:
                continue
            pr = last[side[i]]
            if pr is not None:
                waived = (pr[1] and pr[2] >= amin) or (pr[3] and pr[2] >= amin)
                if w < pr[0] + (0 if waived else base):
                    continue
            out.append(i)
            open_until = ext[i]
            last[side[i]] = (ext[i], tgt[i], xadx[i], t1x[i])
        return np.array(out, int)


def combos():
    for v, mc, at, asp, ro, r3, ho, d in itertools.product(VOTES, MACD, ADX_T, ADX_S, ROOM, RR, HOLDS, DAY):
        if at == 0 and asp != "adx3":
            continue                                  # no ADX gate: the speed does not matter
        yield v, mc, at, asp, ro, r3, ho, d


def _evaluate(task):
    """(key, exit, frame, frame at double slippage) -> one row per combination: trades and totals per period."""
    key, mode, F, F2 = task
    import numpy as np
    X = Frame(F, F2)
    out = []
    for c in combos():
        sel = X.select(*c)
        f = X.first[sel]
        out.append({"key": key, "exit": mode, "votes": f"{c[0][0]}/{c[0][1]}", "macd": c[1], "adx": c[2],
                    "adx_speed": c[3] if c[2] else "-", "room": c[4], "rr": c[5], "holds": c[6], "day": c[7],
                    "n1": int(f.sum()), "n2": int((~f).sum()),
                    "p1": float(X.net[sel][f].sum()), "p2": float(X.net[sel][~f].sum()),
                    "q1": float(np.nansum(X.net2[sel][f])), "q2": float(np.nansum(X.net2[sel][~f]))})
    return out


def main():
    import multiprocessing as mp
    import numpy as np
    import pandas as pd
    import robustness as rb
    import stop_day_study as sds
    ctx = mp.get_context("spawn")
    jobs = [(k, e, s2) for k in KEYS for e in EXITS for s2 in (False, True)]
    with ctx.Pool(processes=6, maxtasksperchild=1) as pool:
        P = dict(pool.map(_pass, jobs, chunksize=1))
    print("candidates per pass (fallback to the 15-minute walk):",
          {f"{k} {e}{' x2' if s2 else ''}": (len(P[(k, e, s2)][0]), P[(k, e, s2)][1]) for k, e, s2 in jobs})
    with ctx.Pool(processes=6, maxtasksperchild=1) as pool:
        G = pool.map(_evaluate, [(k, e, P[(k, e, False)][0], P[(k, e, True)][0]) for k in KEYS for e in EXITS],
                     chunksize=1)
    rows = [r for g in G for r in g]
    T = pd.DataFrame(rows)
    T.to_csv(os.path.join(os.environ.get("SWEEP_OUT") or os.path.dirname(os.path.abspath(__file__)), "entry_sweep_grid.csv.gz"),
                              index=False, compression="gzip")
    knobs = ["exit", "votes", "macd", "adx", "adx_speed", "room", "rr", "holds", "day"]
    tv = TODAY

    def is_today(r):
        return (r["votes"] == f"{tv[0][0]}/{tv[0][1]}" and r["macd"] == tv[1] and r["adx"] == tv[2]
                and r["adx_speed"] == tv[3] and r["room"] == tv[4] and r["rr"] == tv[5] and r["holds"] == tv[6]
                and r["day"] == tv[7] and r["exit"] == "NOW")

    frames = {}

    def rows_of(key, r):
        if (key, r["exit"]) not in frames:
            frames[(key, r["exit"])] = Frame(P[(key, r["exit"], False)][0])
        X = frames[(key, r["exit"])]
        v = tuple(int(x) for x in r["votes"].split("/"))
        sel = X.select(v, bool(r["macd"]), int(r["adx"]), r["adx_speed"], float(r["room"]), float(r["rr"]),
                       bool(r["holds"]), r["day"])
        return X.F.iloc[sel].to_dict("records")

    def tests(key, r):
        tr = rows_of(key, r)
        h = rb.by_half(tr)
        ok = r["p1"] > 0 and r["p2"] > 0 and r["q1"] > 0 and r["q2"] > 0 and len(h) and (h > 0).mean() >= rb.STEADY_SHARE
        return ok, int((h > 0).sum()), len(h)

    def desc(r):
        return (f"exit {r['exit']:4s} votes {r['votes']} MACD {'on ' if r['macd'] else 'off'} ADX {r['adx']:>2}"
                f"{'' if not r['adx'] else ' (' + r['adx_speed'] + ')'} room {r['room']:.1f} R:R {r['rr']:.1f} "
                f"holds {'on ' if r['holds'] else 'off'} {r['day']} a day")

    W = 170
    for key in KEYS:
        S = T[T["key"] == key].copy()
        base = S[S.apply(is_today, axis=1)].iloc[0]
        ok, w, of = tests(key, base)
        print("=" * W)
        print(f"{key}   {len(S):,} combinations   per lot after costs (to 15 Aug 2025 | held out)   [n trades]")
        print("=" * W)
        print(f"  TODAY'S SETTINGS  {desc(base)}")
        print(f"     ₹{base['p1']:>+10,.0f} [{base['n1']}] | ₹{base['p2']:>+9,.0f} [{base['n2']}]   double slippage "
              f"₹{base['q1']:+,.0f} | ₹{base['q2']:+,.0f}   half-years {w} of {of}")
        E = S[S["n1"] >= MIN_TRADES].sort_values("p1", ascending=False)
        best = E.iloc[0]
        ok, w, of = tests(key, best)
        beats = best["p2"] > base["p2"]
        print(f"  CHOSEN ON THE PAST (best first-period profit, {len(E):,} combinations with {MIN_TRADES}+ trades)")
        print(f"     {desc(best)}")
        print(f"     ₹{best['p1']:>+10,.0f} [{best['n1']}] | ₹{best['p2']:>+9,.0f} [{best['n2']}]   double slippage "
              f"₹{best['q1']:+,.0f} | ₹{best['q2']:+,.0f}   half-years {w} of {of}")
        print(f"     VERDICT: {'WORTH PAPER' if (ok and beats) else 'NO'} - held out {'beats' if beats else 'does not beat'}"
              f" today's (₹{best['p2'] - base['p2']:+,.0f}); three tests {'passed' if ok else 'failed'}")
        top = E.head(20)
        rho = E[["p1", "p2"]].rank().corr().iloc[0, 1]
        print(f"  LUCK CHECK: top 20 by the past, held out on average ₹{top['p2'].mean():+,.0f} (best of them "
              f"₹{top['p2'].max():+,.0f}, worst ₹{top['p2'].min():+,.0f}); every combination ₹{E['p2'].mean():+,.0f}; "
              f"rank correlation past vs held out {rho:+.2f}; held out in profit: {(E['p2'] > 0).mean():.0%} of combinations")
        print("  each setting on its own (median over every combination with it: past | held out)")
        for kn in knobs:
            g = E.groupby(kn)[["p1", "p2"]].median()
            print(f"     {kn:10s} " + "   ".join(f"{i}: ₹{a:+,.0f} | ₹{b:+,.0f}" for i, (a, b) in g.iterrows()))
    print("=" * W)
    key_cols = knobs
    Pool_ = T.groupby(key_cols)[["n1", "n2", "p1", "p2", "q1", "q2"]].sum().reset_index()
    base = Pool_[Pool_.apply(is_today, axis=1)].iloc[0]
    E = Pool_[Pool_["n1"] >= 4 * MIN_TRADES].sort_values("p1", ascending=False)
    best = E.iloc[0]
    print("ONE SETTING FOR ALL FOUR (chosen on the four indices' past, pooled)")
    print(f"  TODAY'S SETTINGS  ₹{base['p1']:>+10,.0f} | ₹{base['p2']:>+9,.0f}   double slippage ₹{base['q1']:+,.0f} | ₹{base['q2']:+,.0f}")
    print(f"  CHOSEN            {desc(best)}")
    print(f"                    ₹{best['p1']:>+10,.0f} | ₹{best['p2']:>+9,.0f}   double slippage ₹{best['q1']:+,.0f} | ₹{best['q2']:+,.0f}")
    for key in KEYS:
        r = T[(T["key"] == key)].set_index(key_cols).loc[tuple(best[c] for c in key_cols)]
        print(f"     {key:11s} ₹{r['p1']:>+10,.0f} | ₹{r['p2']:>+9,.0f}")
    top = E.head(20)
    rho = E[["p1", "p2"]].rank().corr().iloc[0, 1]
    print(f"  LUCK CHECK: top 20 held out on average ₹{top['p2'].mean():+,.0f}; every combination ₹{E['p2'].mean():+,.0f}; "
          f"rank correlation {rho:+.2f}; held out in profit {(E['p2'] > 0).mean():.0%}")


if __name__ == "__main__":
    main()
