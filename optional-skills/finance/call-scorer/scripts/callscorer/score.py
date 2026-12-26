"""From the reader's final list to one verdict per source.

    python -m callscorer.score prepare final.json -> calls_to_seal.json   (nothing but the calls)
    python -m callscorer.score verdicts open.json --out verdicts.json [--fee 0.001] [--delay 60] [--inverse]

Run `callscorer.seal` between the two. Every call ends as scored or listed with the reason it
cannot be; the counts are asserted. Only the open 70% is used, so these verdicts are provisional
until the final scorer has judged the sealed 30%.
"""
import argparse
import json
import math
from collections import Counter
from pathlib import Path

import pandas as pd

from . import prices, stats
from .engine import Costs, Market
from .seal import FIELDS, check_call


def prepare(rows):
    out = []
    for d in rows:
        k = {a: b for a, b in d.items() if a in FIELDS}
        for n in ("entry", "stop", "stop_pct"):
            if k.get(n) is None:
                k.pop(n, None)
        for n in ("targets", "target_pct"):
            k[n] = k.get(n) or []
        k["entry_type"] = k.get("entry_type") or "limit"
        k["made_up"] = bool(k.get("made_up"))
        check_call(k)
        out.append(k)
    return out


def market(symbol, calls):
    lo = pd.Timestamp(min(c.posted_at for c in calls), unit="ms") - pd.Timedelta(days=16)
    first, last = max(lo.to_period("M"), pd.Period("2020-01", "M")), prices.SEAL_START.tz_localize(None).to_period("M") - 1
    need = pd.Timestamp(max(c.posted_at + (c.max_hold_min + c.entry_valid_min + 1440) * 60_000 for c in calls), unit="ms").to_period("M")
    a, b = str(first), str(min(last, need))
    return Market(prices.load(symbol, a, b), prices.load_funding(symbol, a, b))


def verdicts(calls, costs, alpha=0.05, get_market=market):
    by = {}
    for c in calls:
        by.setdefault(c.source, []).append(c)
    tests = len({(c.source, c.symbol) for c in calls})
    out = {}
    for src, cs in sorted(by.items()):
        # Judged coin by coin: each coin has its own prices. The source verdict is the Bitcoin one if any.
        parts = {}
        for c in cs:
            parts.setdefault(c.symbol, []).append(c)
        reasons, res = Counter(), {}
        for sym, group in parts.items():
            try:
                m = get_market(sym, group)
            except (OSError, ValueError, prices.SealedError) as e:
                reasons[f"no usable price data for {sym} ({type(e).__name__})"] += len(group)
                continue
            s = stats.score_source(group, m, costs, alpha=alpha / tests)
            reasons.update(r["status"] for r in s.pop("rows") if not r["ok"])
            res[sym] = {k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in s.items()}
        scored = sum(r["scored"] for r in res.values())
        assert scored + sum(reasons.values()) == len(cs), "a call went missing"
        main = res.get("BTCUSDT") or max(res.values(), key=lambda r: r["scored"], default={})
        out[src] = dict(found=len(cs), scored=scored, not_scored=dict(reasons), by_symbol=res,
                        verdict=main.get("verdict", "not enough calls to tell"), made_up=sum(c.made_up for c in cs))
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["prepare", "verdicts"])
    p.add_argument("file")
    p.add_argument("--out", required=True)
    p.add_argument("--fee", type=float, default=0.001)
    p.add_argument("--slippage", type=float, default=0.0002)
    p.add_argument("--delay", type=int, default=60)
    p.add_argument("--inverse", action="store_true")
    a = p.parse_args(argv)
    rows = json.loads(Path(a.file).read_text(encoding="utf-8"))
    if a.cmd == "prepare":
        res = prepare(rows)
        print(len(res), "calls ready to seal")
    else:
        rows = rows["calls"] if isinstance(rows, dict) else rows
        res = verdicts([check_call(d) for d in rows], Costs(a.fee, a.slippage, a.delay, True, a.inverse))
        for s, r in res.items():
            print(f"{s:12} found {r['found']:4}  scored {r['scored']:4}  {r['verdict']}{'  (MADE UP)' if r['made_up'] else ''}")
    Path(a.out).write_text(json.dumps(res, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
