"""Binance public archive prices, with a hard seal on the final-test period.

Everything from SEAL_START on belongs to the separate scoring agent. This module
refuses to request it: the check sits in front of the network call, so a typo in a
date range fails instead of quietly leaking the final test.
"""
import hashlib, io, os, sys, urllib.request, zipfile
from pathlib import Path
import numpy as np, pandas as pd

# The official archive bucket behind data.binance.vision.
BASE = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/"
SEAL_START = pd.Timestamp("2026-12-01", tz="UTC")
COLS = ["t", "open", "high", "low", "close", "volume", "ct", "qv", "n", "tb", "tq", "ig"]


class SealedError(RuntimeError):
    pass


def data_dir():
    # Never default to the current directory: a cache inside a checkout gets committed.
    home = os.environ.get("HERMES_HOME") or Path.home() / ".hermes"
    d = Path(os.environ.get("CALLSCORER_DATA") or Path(home) / "cache" / "call-scorer")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _month(m):
    p = pd.Period(m, "M")
    if p.end_time.tz_localize("UTC") >= SEAL_START:
        raise SealedError(f"{m} is sealed: prices from {SEAL_START.date()} are for the separate scorer only")
    return str(p)


def _fetch(key):
    def get(k):
        with urllib.request.urlopen(BASE + k, timeout=60) as r:
            return r.read()
    raw = get(key)
    want = get(key + ".CHECKSUM").decode().split()[0]
    got = hashlib.sha256(raw).hexdigest()
    if want != got:
        raise ValueError(f"checksum mismatch for {key}")
    z = zipfile.ZipFile(io.BytesIO(raw))
    return z.read(z.namelist()[0])


def _ms(s):
    s = s.astype("int64")
    return s.where(s < 10**14, s // 1000)  # spot files switched to microseconds in 2025


def fetch_klines(symbol, month, market="futures/um"):
    month = _month(month)
    out = data_dir() / f"{market.replace('/', '-')}-{symbol}-1m-{month}.parquet"
    if not out.exists():
        raw = _fetch(f"data/{market}/monthly/klines/{symbol}/1m/{symbol}-1m-{month}.zip")
        head = 0 if raw[:4] == b"open" else None
        d = pd.read_csv(io.BytesIO(raw), header=head, names=COLS)
        d["t"] = _ms(d["t"])
        d[["t", "open", "high", "low", "close", "volume"]].to_parquet(out)
    return out


def fetch_funding(symbol, month):
    month = _month(month)
    out = data_dir() / f"funding-{symbol}-{month}.parquet"
    if not out.exists():
        d = pd.read_csv(io.BytesIO(_fetch(
            f"data/futures/um/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{month}.zip")))
        d.columns = ["t", "hours", "rate"]
        d.to_parquet(out)
    return out


def load(symbol="BTCUSDT", start="2020-01", end="2026-11", market="futures/um"):
    """1-minute bars on a gap-free grid. Missing minutes stay NaN; they are never invented."""
    months = pd.period_range(start, end, freq="M")
    d = pd.concat([pd.read_parquet(fetch_klines(symbol, str(m), market)) for m in months])
    d = d.drop_duplicates("t").set_index("t").sort_index()
    full = np.arange(d.index[0], d.index[-1] + 60_000, 60_000)
    d = d.reindex(full)
    if full[-1] >= SEAL_START.value // 10**6:
        raise SealedError("sealed rows present in price data")
    return d


def load_funding(symbol="BTCUSDT", start="2020-01", end="2026-11"):
    return pd.concat([pd.read_parquet(fetch_funding(symbol, str(m)))
                      for m in pd.period_range(start, end, freq="M")]).sort_values("t")


if __name__ == "__main__":
    from concurrent.futures import ThreadPoolExecutor
    sym = sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT"
    start = sys.argv[2] if len(sys.argv) > 2 else "2020-01"
    ms = [str(m) for m in pd.period_range(start, "2026-11", freq="M")]
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda m: fetch_klines(sym, m), ms))
        list(ex.map(lambda m: fetch_funding(sym, m), ms))
    d, f = load(sym, start), load_funding(sym, start)
    print(sym, len(d), "minutes, missing", int(d.close.isna().sum()),
          pd.to_datetime(d.index[[0, -1]], unit="ms").tolist(), "funding rows", len(f),
          pd.to_datetime(f.t.iloc[[0, -1]], unit="ms").tolist())
