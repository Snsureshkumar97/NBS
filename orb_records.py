"""Read-only validation for all NIFTY paper ORB journals and verified 15m appends.

An unmatched OPEN cannot be resumed after an observation gap. Only the
current 15m desk can vouch for a position it has watched since entry.
"""
from contextlib import contextmanager
import csv
import datetime as dt
import io
import math
import os
import stat
import threading

import trade_log


TARGET_R = 1.5
TARGET_STATUS = "CLOSED — T1 hit (1.5R premium)"
STOP_STATUS = "CLOSED — stop-loss hit"
EXIT_STATUS = "CLOSED — out at 15:15 (15m ORB, 1.5R)"


def premium_target(entry, stop):
    entry, stop = float(entry), float(stop)
    target = round(entry + TARGET_R * (entry - stop), 2)
    if not (0 < stop < entry < target and math.isfinite(target)):
        raise ValueError("Invalid premium risk")
    return target


class Truncated(ValueError):
    pass


def _number(value):
    x = float(value)
    if not math.isfinite(x):
        raise ValueError
    return x


def _parse(raw, now, targeted=False):
    if not raw.endswith(b"\n"):
        raise Truncated
    if b"\0" in raw:
        raise ValueError
    reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    header = next(reader)
    if header != trade_log.FIELDS:
        raise ValueError
    pending = previous = None
    seen, dates, closed = set(), set(), []
    for fields in reader:
        if len(fields) < len(header):
            raise Truncated
        if len(fields) != len(header):
            raise ValueError
        r = dict(zip(header, fields))
        stamp = dt.datetime.strptime(r["date"]+" "+r["time_ist"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=now.tzinfo)
        tid = r["trade_id"]
        if (not tid.strip() or stamp.strftime("%Y-%m-%d %H:%M:%S") != r["date"]+" "+r["time_ist"]
                or stamp > now or r["index"] != "NIFTY" or r["option_type"] not in ("CE", "PE")
                or r["tracked_on"] not in ("premium", "index") or r["system"] != "orb"):
            raise ValueError
        if previous and stamp < previous:
            raise ValueError
        previous = stamp
        if r["event"] == "OPEN":
            if pending or tid in seen or stamp.date() in dates or r["status"] != "OPEN" or r["exit"] or r["pnl"]:
                raise ValueError
            seen.add(tid)
            if any(_number(r[k]) <= 0 for k in ("entry", "stop", "strike", "lot_size", "lots", "entry_spot")):
                raise ValueError
            if _number(r["lots"]) != 1 or not _number(r["lot_size"]).is_integer():
                raise ValueError
            below = r["tracked_on"] == "premium" or r["option_type"] == "CE"
            if (_number(r["entry"]) - _number(r["stop"])) * (1 if below else -1) <= 0:
                raise ValueError
            if targeted and (r["tracked_on"] != "premium" or r["t2"] or r["t3"] or
                             _number(r["t1"]) != premium_target(_number(r["entry"]), _number(r["stop"]))):
                raise ValueError
            pending = (r, stamp)
        elif r["event"] == "CLOSE":
            if not pending or stamp < pending[1] or not r["status"].startswith("CLOSED"):
                raise ValueError
            frozen = ("trade_id", "strike", "option_type", "tracked_on", "entry", "lots",
                      "lot_size", "stop", "entry_spot", "t1", "t2", "t3")
            if any(r[k] != pending[0][k] for k in frozen):
                raise ValueError
            if _number(r["exit"]) <= 0:
                raise ValueError
            if r["tracked_on"] == "premium":
                expected = round((_number(r["exit"]) - _number(r["entry"])) * _number(r["lot_size"]), 2)
                if _number(r["pnl"]) != expected:
                    raise ValueError
            elif r["pnl"]:
                raise ValueError
            if targeted:
                target = r["status"] == TARGET_STATUS
                stop = r["status"] == STOP_STATUS
                if (stamp.date() != pending[1].date() or
                        (target and _number(r["exit"]) < _number(r["t1"])) or
                        (stop and _number(r["exit"]) > _number(r["stop"])) or
                        (not target and not stop and (r["status"] != EXIT_STATUS or stamp.time() < dt.time(15, 15))) or
                        [r[k] for k in ("t1_hit", "t2_hit", "t3_hit", "sl_hit")] !=
                        [str(target), "False", "False", str(stop)]):
                    raise ValueError
            closed.append(r)
            pending = None
        else:
            raise ValueError
        dates.add(stamp.date())
    if not seen:
        raise Truncated
    _number(sum(float(r["pnl"]) for r in closed if r["pnl"]))
    return pending, dates, closed


class Journal:
    """Never create files. Distinguish a new account from losing a known log."""
    targeted = False

    def __init__(self, path, label):
        self.path, self.label = path, label
        self.seen = False

    def _failure(self, reason):
        return dict(state=reason, blocked=True, record=None,
                    status=f"{self.label} log {reason}. Unresolved. 15m entries blocked pending external reconciliation.")

    def inspect(self, now, active=None):
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            if self.seen or active:
                return self._failure("missing after use"), []
            return dict(state="absent", blocked=False, status="", record=None), []
        except OSError:
            self.seen = True
            return self._failure("unreadable"), []
        self.seen = True
        try:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError
            with open(self.path, "rb") as f:
                pending, dates, closed = _parse(f.read(), now, self.targeted)
        except OSError:
            return self._failure("unreadable"), []
        except Truncated:
            return self._failure("truncated"), []
        except (ValueError, OverflowError, csv.Error, StopIteration):
            return self._failure("malformed or inconsistent"), []
        if active and (not pending or pending[0]["trade_id"] != active["trade_id"]):
            return self._failure("inconsistent with active ticket"), []
        if active and self.targeted:
            # A reused ID alone cannot vouch for a different contract or risk.
            row, stamp = pending
            expected = trade_log._base_row(active, {}, active.get("entry_ts", stamp))
            if any(row[k] != str(expected[k]) for k in (
                    "date", "time_ist", "index", "strike", "option_type", "entry", "entry_spot",
                    "tracked_on", "lots", "lot_size", "stop", "t1")):
                return self._failure("inconsistent with active ticket"), []
        used = now.date() in dates
        state = dict(state="valid", blocked=used,
                     status=f"Already traded today on {self.label}." if used and not active else "")
        if pending and not active:
            row = pending[0]
            state.update(state="unresolved", blocked=True, status=(
                f"{self.label} unresolved OPEN from {row['date']} {row['time_ist']} IST, "
                f"NIFTY {row['strike']} {row['option_type']}. 15m entries blocked pending external reconciliation."))
        pnl = [float(r["pnl"]) for r in closed if r["pnl"]]
        state["record"] = dict(closed=len(closed), priced=len(pnl), wins=sum(x > 0 for x in pnl),
                               net=round(sum(pnl), 2))
        return state, closed


class UnverifiedWrite(Exception):
    """The desk must not publish this trade event."""


class JournalBusy(UnverifiedWrite):
    """Lock denied before any journal write. Only a fresh OPEN can retry."""


class PaperJournal(Journal):
    """Only the 15m journal is writable. Use the shared logger's exact CSV format."""
    targeted = True

    def __init__(self, path, label, *prior):
        super().__init__(path, label)
        self.prior = prior
        self.failure = None
        self._writer = threading.Lock()

    @contextmanager
    def _exclusive(self):
        if not self._writer.acquire(blocking=False):
            raise JournalBusy("15m ORB journal busy")
        try:
            with self._process_lock():
                yield
        finally:
            self._writer.release()

    @contextmanager
    def _process_lock(self):
        """A stable sibling inode also protects creation of the first CSV.

        Every participating process must use the same local lock file. Never
        unlink it on release. The kernel drops the lock when the fd closes.
        """
        import fcntl  # Unsupported platforms fail closed in persist().
        # Serialize with the previous 15m writer as well as this version.
        path = os.path.join(os.path.dirname(self.path), "orb_15m_trades.csv.lock")
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("Invalid ORB lock file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise JournalBusy("15m ORB journal busy") from exc
            if not os.path.samestat(os.fstat(fd), os.lstat(path)):
                raise OSError("ORB lock file changed")
            yield
        finally:
            os.close(fd)

    def inspect(self, now, active=None):
        if self.failure:
            return self._failure(self.failure), []
        return super().inspect(now, active)

    def persist(self, trade, rec, stamp, *, close=None):
        event = "OPEN" if close is None else "CLOSE"
        try:
            if self.failure:
                raise ValueError
            with self._exclusive():
                # The desk's earlier checks are only a snapshot. A different
                # process may have entered or closed before this attempt.
                if close is None:
                    for journal in (*self.prior, self):
                        state, _ = journal.inspect(stamp)
                        if state["blocked"]:
                            raise UnverifiedWrite(state["status"])
                self._append_verified(trade, rec, stamp, event, close)
        except JournalBusy:
            if close is not None:
                # A later observation cannot replace the original exit.
                self.failure = "busy at CLOSE"
            raise
        except UnverifiedWrite:
            raise
        except Exception as exc:
            # Never truncate, retry or compensate an ambiguous append. Even
            # a complete row followed by an exception must not publish a ticket.
            self.failure = f"{event} write unverified"
            raise UnverifiedWrite(self.failure) from exc
        self.seen = True

    def _append_verified(self, trade, rec, stamp, event, close):
        state, _ = self.inspect(stamp, trade if close else None)
        if state["state"] not in ("absent", "valid") or (not close and state["blocked"]):
            raise ValueError
        new = state["state"] == "absent"
        before = b""
        if not new:
            with open(self.path, "rb") as f:
                before = f.read()

        row = trade_log._base_row(trade, rec, stamp)
        row.update(event=event, status=trade["status"])
        if close:
            row.update(exit=close[0], pnl=close[1], sl_hit=trade["sl_hit"],
                       **{k.lower()+"_hit": trade["hit"][k] for k in ("T1", "T2", "T3")})
        buf = io.StringIO(newline="")
        writer = csv.DictWriter(buf, fieldnames=trade_log.FIELDS, extrasaction="ignore")
        if new:
            writer.writeheader()
        writer.writerow(row)
        expected = before + buf.getvalue().encode("utf-8")
        # Reject invalid candidates (including a missing exit price) before writing.
        _parse(expected, stamp, self.targeted)
        if close:
            ok = trade_log.log_close(trade, rec, stamp, *close, path=self.path)
        else:
            ok = trade_log.log_open(trade, rec, stamp, path=self.path)
        if ok is not True:
            raise OSError
        with open(self.path, "r+b") as f:
            os.fsync(f.fileno())
            if f.read() != expected or not os.path.samestat(os.fstat(f.fileno()), os.lstat(self.path)):
                raise OSError
        # Persist the directory entry too, especially on the first OPEN.
        directory = os.open(os.path.dirname(self.path), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
