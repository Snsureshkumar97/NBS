"""Independent POSIX writers, private synthetic account, no server or provider."""
import csv
import datetime as dt
import fcntl
import multiprocessing as mp
import os
from pathlib import Path
import tempfile
import time


def writer(home, closing, gate, result, held):
    os.environ["TRADING_TOOL_HOME"] = home
    os.environ["TRADING_TOOL_LOGS"] = home
    from orb_records import JournalBusy, PaperJournal, UnverifiedWrite
    journal = PaperJournal(os.path.join(home, "orb_15m_1p5r_trades.csv"), "15m")
    stamp = dt.datetime(2026, 12, 7, 10, 45, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))
    trade = dict(trade_id="NIFTY-20261207-104500", index="NIFTY", strike=22500, option_type="CE",
                 entry_ltp=120., entry_spot=22510., use_premium=True, lots=1, lot_size=65,
                 premium_sl=90., premium_targets=[165.], system="orb", status="OPEN")
    close = None
    if closing:
        trade.update(sl_hit=True, hit=dict(T1=False,T2=False,T3=False), status="CLOSED — stop-loss hit")
        stamp += dt.timedelta(minutes=3)
        close = (90., -1950.)
    for attempt in range(2 if held else 1):
        gate.wait(timeout=10)
        started = time.monotonic()
        try:
            journal.persist(trade, {}, stamp, close=close)
            answer = "accepted"
        except JournalBusy:
            answer = "busy"
        except UnverifiedWrite:
            answer = "blocked"
        result.send((answer, time.monotonic()-started))


def race(home, closing, expected, held=False):
    context = mp.get_context("spawn")
    path = Path(home, "orb_15m_1p5r_trades.csv")
    before = path.read_bytes() if path.exists() else None
    children = []
    gate = context.Barrier(3)
    with open(Path(home, "orb_15m_trades.csv.lock"), "a+b") as lock:
        if held:
            fcntl.flock(lock, fcntl.LOCK_EX)
        for _ in range(2):
            reader, sender = context.Pipe(duplex=False)
            child = context.Process(target=writer, args=(home, closing, gate, sender, held))
            child.start()
            children.append((child, reader))
        if held:
            gate.wait(timeout=10)
            for _, reader in children:
                assert reader.poll(2), "feed worker waited for the lock"
                answer, elapsed = reader.recv()
                assert answer == "busy" and elapsed < 0.5, (answer, elapsed)
            assert (path.read_bytes() if path.exists() else None) == before
    # Release both writers together. After a denied CLOSE neither desk can
    # retry. After a denied OPEN the winner must be seen by the other desk.
    gate.wait(timeout=10)
    answers = []
    for child, reader in children:
        child.join(10)
        assert child.exitcode == 0 and reader.poll(1)
        answers.append(reader.recv()[0])
    assert answers.count("accepted") == expected, answers
    if held and closing:
        assert answers == ["blocked", "blocked"], answers
    with path.open(newline="") as f:
        events = [r["event"] for r in csv.DictReader(f)]
    if not expected:
        assert path.read_bytes() == before
    else:
        assert events == (["OPEN","CLOSE"] if closing else ["OPEN"]), events


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        race(home, False, 1, held=True)
        race(home, True, 0, held=True)
        race(home, True, 1)
        race(home, False, 0, held=True)
        print("PASS held locks return promptly, OPEN retries recheck, CLOSE contention stays unresolved")
    with tempfile.TemporaryDirectory() as home:
        race(home, False, 1)
        race(home, True, 1)
        race(home, False, 0)
        print("PASS simultaneous OPEN, simultaneous CLOSE and same-day restart")
