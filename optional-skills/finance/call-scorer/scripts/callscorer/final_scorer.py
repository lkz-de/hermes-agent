"""The separate scorer. Run it as its own agent or process, at the very end.

One frozen submission per strategy goes in, a verdict and summary numbers come out, never
a result per call. This is the only place that can open sealed calls or prices from
1 December 2026 on, and only with its private key AND --open-the-seal.

What this protects against: accidents and quiet peeking. On one machine it cannot stop a
determined person who holds the key, edits this file, or downloads the public prices.

Submission: {"name": "...", "definition": {"source": "...", "symbol": "BTCUSDT"},
 "costs": {every field of engine.Costs}, "thresholds": {"alpha": 0.01, "min_edge": 0.0005},
 "prices_until": "2026-12-31"}
"""
import argparse, hashlib, io, json, math, os, urllib.error, urllib.request, zipfile
from dataclasses import fields
from pathlib import Path
import numpy as np, pandas as pd
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from . import ledger, prices
from .engine import Costs, Market
from .seal import SealError, check_call, decrypt, raw
from .stats import score_source

DAY = pd.Timedelta(days=1)
MIN_SHOWN = 5  # with fewer scored calls an average would give single results away


class Refused(RuntimeError):
    pass


# --- key --------------------------------------------------------------------

def init(folder):
    """Create the key pair and an empty ledger tied to it. Returns the public key's path."""
    d = Path(folder)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    k = X25519PrivateKey.generate()
    fd = os.open(d / "private.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(k.private_bytes_raw().hex())
    pub = raw(k.public_key()).hex()
    (d / "public.key").write_text(pub)
    ledger.append(d / "ledger.jsonl", {"type": "start", "public_key": pub})
    return d / "public.key"


def load_key(folder, open_the_seal=False):
    if open_the_seal is not True:
        raise Refused("sealed material needs the explicit --open-the-seal flag")
    d = Path(folder)
    k = X25519PrivateKey.from_private_bytes(bytes.fromhex((d / "private.key").read_text().strip()))
    recs = ledger.read(d / "ledger.jsonl")
    # A deleted ledger must not hand out a second attempt.
    if not recs or recs[0]["body"].get("public_key") != raw(k.public_key()).hex():
        raise Refused("the ledger is missing or belongs to another key")
    return k


# --- prices -----------------------------------------------------------------

def _get(key):
    """Checked file from the public archive, or None if it is not published."""
    try:
        with urllib.request.urlopen(prices.BASE + key, timeout=60) as r:
            data = r.read()
        with urllib.request.urlopen(prices.BASE + key + ".CHECKSUM", timeout=60) as r:
            want = r.read().decode().split()[0]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    if hashlib.sha256(data).hexdigest() != want:
        raise ValueError(f"checksum mismatch for {key}")
    z = zipfile.ZipFile(io.BytesIO(data))
    return z.read(z.namelist()[0])


def _bars(data):
    d = pd.read_csv(io.BytesIO(data), header=0 if data[:4] == b"open" else None, names=prices.COLS)
    d["t"] = prices._ms(d["t"])
    return d.set_index("t")[["open", "high", "low", "close", "volume"]]


def fetch(symbol, first, last, key=None, funding=True):
    """1-minute futures bars and funding for whole UTC days first..last, kept in memory only.

    A month asked for in full comes from the monthly file, else (or if that is not out
    yet) from daily files. Binance publishes funding by the month only, so with funding
    on, the last month must be complete and published.
    """
    first, last = (pd.Timestamp(x, tz="UTC").normalize() for x in (first, last))
    if last >= prices.SEAL_START and not isinstance(key, X25519PrivateKey):
        raise prices.SealedError("prices from 2026-12-01 need the final scorer's key")
    if first > last or last + DAY > pd.Timestamp.now("UTC"):
        raise ValueError("the date range must be in order and over")
    root, bars, fund = "data/futures/um", [], []
    m0 = first.replace(day=1)
    while m0 <= last:
        m1 = m0 + pd.offsets.MonthEnd(0)
        ym, a, b = m0.strftime("%Y-%m"), max(first, m0), min(last, m1)
        data = _get(f"{root}/monthly/klines/{symbol}/1m/{symbol}-1m-{ym}.zip") if (a, b) == (m0, m1) else None
        if data:
            bars.append(_bars(data))
        else:
            for day in pd.date_range(a, b):
                data = _get(f"{root}/daily/klines/{symbol}/1m/{symbol}-1m-{day:%Y-%m-%d}.zip")
                if not data:
                    raise ValueError(f"{symbol} prices for {day:%Y-%m-%d} are not published")
                bars.append(_bars(data))
        if funding:
            data = _get(f"{root}/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{ym}.zip")
            if not data:
                raise ValueError(f"{symbol} funding for {ym} is not published yet; it comes out when the month is over")
            f = pd.read_csv(io.BytesIO(data))
            f.columns = ["t", "hours", "rate"]
            fund.append(f)
        m0 = m1 + DAY
    t0, t1 = first.value // 10**6, (last + DAY).value // 10**6
    d = pd.concat(bars)
    d = d[~d.index.duplicated()].reindex(np.arange(t0, t1, 60_000))
    f = pd.concat(fund).sort_values("t") if funding else None
    return d, f if f is None else f[(f.t >= t0) & (f.t < t1)]


def market(symbol, first, last, key, funding):
    """Whole history needed: cached open months, plus sealed days from memory."""
    first = max(pd.Timestamp(first, tz="UTC").normalize(), pd.Timestamp("2020-01-01", tz="UTC"))
    last = pd.Timestamp(last, tz="UTC").normalize()
    bars, fund = [], []
    if first < prices.SEAL_START:
        a = first.strftime("%Y-%m")
        b = min(last, prices.SEAL_START - DAY).strftime("%Y-%m")
        bars.append(prices.load(symbol, a, b))
        if funding:
            fund.append(prices.load_funding(symbol, a, b))
    if last >= prices.SEAL_START:
        d, f = fetch(symbol, max(first, prices.SEAL_START).date(), last.date(), key, funding)
        bars.append(d)
        fund.append(f)
    d = pd.concat(bars)
    end = (last + DAY).value // 10**6
    d = d.reindex(np.arange(d.index[0], end, 60_000))
    return Market(d, pd.concat(fund) if funding else None)


# --- submissions ------------------------------------------------------------

def freeze(sub):
    """Check a submission and return its one normal form. Nothing may be left implicit."""
    def exact(d, keys, what):
        if not isinstance(d, dict) or set(d) != set(keys):
            raise Refused(f"{what} must have exactly {sorted(keys)}")
        return d

    def num(x, lo, hi):
        if type(x) not in (int, float) or not lo <= x <= hi:
            raise Refused(f"{x!r} is outside {lo}..{hi}")
        return float(x)

    exact(sub, ["name", "definition", "costs", "thresholds", "prices_until"], "a submission")
    d = exact(sub["definition"], ["source", "symbol"], "definition")
    c = exact(sub["costs"], [f.name for f in fields(Costs)], "costs")
    t = exact(sub["thresholds"], ["alpha", "min_edge"], "thresholds")
    if not all(isinstance(x, str) and x.strip() for x in (sub["name"], *d.values())):
        raise Refused("name, source and symbol must be text")
    if type(c["funding"]) is not bool or type(c["inverse"]) is not bool:
        raise Refused("funding and inverse must be true or false")
    if type(c["delay_s"]) is not int:
        raise Refused("delay_s must be whole seconds")
    until = pd.Timestamp(sub["prices_until"])
    if until != until.normalize() or until.tz is not None:
        raise Refused("prices_until must be a plain date")
    if c["funding"] and until != until + pd.offsets.MonthEnd(0):
        raise Refused("with funding on, prices_until must be the last day of a month")
    return {"name": " ".join(sub["name"].split()).casefold(), "definition": dict(d),
            "costs": {"fee": num(c["fee"], 0, 0.1), "slippage": num(c["slippage"], 0, 0.1),
                      "delay_s": int(num(c["delay_s"], 0, 86_400)), "funding": c["funding"], "inverse": c["inverse"]},
            "thresholds": {"alpha": num(t["alpha"], 1e-6, 0.05), "min_edge": num(t["min_edge"], 0, 1)},
            "prices_until": str(until.date())}


def _allowed(recs, sub, sealed_sha):
    """Raise unless this is the strategy's first submission, or the same one cut short."""
    bodies = [r["body"] for r in recs]
    if any(b["type"] == "close" for b in bodies):
        raise Refused("the final test is closed")
    subs = [b for b in bodies if b["type"] == "submission"]
    if subs and subs[0]["sealed_sha256"] != sealed_sha:
        raise Refused("this is not the sealed file earlier submissions were scored on")
    h = ledger.digest(sub)
    done = {b["submission_sha256"] for b in bodies if b["type"] == "result"}
    for b in subs:
        same = b["name"] == sub["name"] or b["definition_sha256"] == ledger.digest(sub["definition"])
        if same and (b["submission_sha256"] != h or h in done):
            raise Refused(f"{sub['name']!r} or its definition was already submitted; each strategy gets one attempt")
        if same:
            return True  # interrupted before a result was recorded: finish it
    return False


def evaluate(calls, mkt, sub):
    """Summary only."""
    t = sub["thresholds"]
    s = score_source(calls, mkt, Costs(**sub["costs"]), alpha=t["alpha"], min_edge=t["min_edge"])
    out = {"verdict": s["verdict"], "found": s["found"], "scored": s["scored"],
           "made_up": sum(c.made_up for c in calls)}
    if s["scored"] >= MIN_SHOWN:
        for k in ("mean", "lo", "hi", "total", "gross", "win", "random_mean", "p_random", "hold", "total_per_capital", "most_open", "blocks"):
            v = float(s[k])
            out[k] = round(v, 6) if math.isfinite(v) else None
    return out


def submit(sub, folder, sealed, open_the_seal=False, get_market=market):
    """Score one frozen strategy on the sealed calls, once."""
    key, log, sealed = load_key(folder, open_the_seal), Path(folder) / "ledger.jsonl", Path(sealed)
    sub = freeze(sub)
    blob = (sealed / "sealed.bin").read_bytes()
    sha = ledger.digest(blob)
    if sha != json.loads((sealed / "manifest.json").read_text())["sealed_sha256"]:
        raise Refused("sealed.bin does not match its manifest")
    _allowed(ledger.read(log), sub, sha)
    calls = [check_call(d) for d in json.loads(decrypt(blob, key))["calls"]]
    calls = [c for c in calls if {"source": c.source, "symbol": c.symbol} == sub["definition"]]
    if not calls:
        raise Refused("no sealed calls match this definition; the attempt was not used")
    # Prices first, so a missing file does not use up the attempt. 16 days: random entries need them.
    first = pd.Timestamp(min(c.posted_at for c in calls), unit="ms") - 16 * DAY
    mkt = get_market(sub["definition"]["symbol"], first, sub["prices_until"], key, sub["costs"]["funding"])
    h = ledger.digest(sub)

    def check(recs):
        if _allowed(recs, sub, sha):
            raise _Resume
    try:
        ledger.append(log, {"type": "submission", "name": sub["name"], "submission_sha256": h, "submission": sub,
                            "definition_sha256": ledger.digest(sub["definition"]), "sealed_sha256": sha}, check)
    except _Resume:
        pass
    out = evaluate(calls, mkt, sub)
    rec = ledger.append(log, {"type": "result", "name": sub["name"], "submission_sha256": h, **out},
                        lambda recs: _allowed(recs, sub, sha))
    return {"name": sub["name"], **out, "submission_sha256": h, "ledger_head": rec["hash"]}


class _Resume(Exception):
    pass


def is_closed(folder):
    return any(r["body"]["type"] == "close" for r in ledger.read(Path(folder) / "ledger.jsonl"))


def close(folder, open_the_seal=False):
    """End the final test for good. After this, forward.py may use the later prices."""
    load_key(folder, open_the_seal)

    def check(recs):
        if any(r["body"]["type"] == "close" for r in recs):
            raise Refused("already closed")
    return ledger.append(Path(folder) / "ledger.jsonl", {"type": "close"}, check)["hash"]


def main(argv=None):
    p = argparse.ArgumentParser(prog="callscorer.final_scorer", description="Separate scorer for the sealed final test.")
    s = p.add_subparsers(dest="cmd", required=True)
    for name in ("init", "submit", "close", "verify"):
        q = s.add_parser(name)
        q.add_argument("--dir", required=True, help="the scorer's own folder (key and ledger)")
        if name in ("submit", "close"):
            q.add_argument("--open-the-seal", action="store_true")
        if name == "submit":
            q.add_argument("submission")
            q.add_argument("--sealed", required=True, help="folder written by callscorer.seal")
        if name == "verify":
            q.add_argument("--head", help="a head hash noted earlier")
    a = p.parse_args(argv)
    try:
        if a.cmd == "init":
            print(init(a.dir))
        elif a.cmd == "submit":
            print(json.dumps(submit(json.loads(Path(a.submission).read_text()), a.dir, a.sealed, a.open_the_seal), indent=1))
        elif a.cmd == "close":
            print(close(a.dir, a.open_the_seal))
        else:
            print(ledger.verify(Path(a.dir) / "ledger.jsonl", a.head))
    except (Refused, SealError, ledger.LedgerError, prices.SealedError) as e:
        p.exit(1, f"refused: {e}\n")


if __name__ == "__main__":
    main()
