"""Append-only log, one JSON record per line, each carrying the hash of the one before.

Changing, removing or reordering a record breaks the chain and every later read fails.
Two things a chain alone cannot show: records cut off the END, and a log rebuilt from
scratch. Keep the printed head hash somewhere else and pass it to verify() for that.
"""
import fcntl, hashlib, json, os, time
from pathlib import Path


class LedgerError(RuntimeError):
    pass


def now_ms():
    return time.time_ns() // 1_000_000


def canon(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def digest(x):
    return hashlib.sha256(x if isinstance(x, bytes) else canon(x)).hexdigest()


def _parse(text):
    if text and not text.endswith("\n"):
        raise LedgerError("last record is incomplete")
    recs, prev = [], "0" * 64
    for i, line in enumerate(text.splitlines()):
        try:
            r = json.loads(line)
            h = r.pop("hash")
            ok = r["seq"] == i and r["prev"] == prev and digest(r) == h
        except (ValueError, KeyError, TypeError, AttributeError):
            ok = False
        if not ok:
            raise LedgerError(f"record {i} was changed, removed or reordered")
        recs.append({**r, "hash": h})
        prev = h
    return recs


def read(path):
    path = Path(path)
    return _parse(path.read_text(encoding="utf-8")) if path.exists() else []


def verify(path, head=None):
    """Head hash of an intact log. Give a head noted earlier to detect a cut or rebuilt log."""
    if not Path(path).exists():
        raise LedgerError(f"no log at {path}")
    recs = read(path)
    if head and head not in [r["hash"] for r in recs]:
        raise LedgerError("the noted head is missing: records were cut off or the log was rebuilt")
    return recs[-1]["hash"] if recs else "0" * 64


def append(path, body, check=None):
    """Add one record. check(records) runs under the same lock and may raise to refuse."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        recs = _parse(f.read())
        if check:
            check(recs)
        r = {"seq": len(recs), "prev": recs[-1]["hash"] if recs else "0" * 64, "at": now_ms(), "body": body}
        r["hash"] = digest(r)
        f.write(canon(r).decode() + "\n")
        f.flush()
        os.fsync(f.fileno())
    return r
