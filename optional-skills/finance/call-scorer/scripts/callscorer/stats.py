"""Is a source's result better than luck, than random entries, and than holding Bitcoin?

Calls from one source overlap and repeat the same bet, so they are not independent.
Treating them as if they were made worthless multi-day sources look good 10-19% of the
time in simulation. Everything here therefore works on blocks of time, not single calls.
"""
import math
from dataclasses import replace
import numpy as np
from .engine import replay, MIN

DAY = 86_400_000
MIN_BLOCKS = 10
MIN_EVEN_BLOCKS = 8


def block_interval(x, entry_ms, longest_hold_ms, alpha=0.05):
    """Mean with a t interval over blocks of twice the longest PLANNED holding time (at least a
    day); the realised time would be shorter for losers and bias the result.
    Under MIN_BLOCKS blocks there is no interval, so no verdict."""
    from scipy.stats import t
    x = np.asarray(x, float)
    size = max(1, math.ceil(2 * longest_hold_ms / DAY)) * DAY
    u, g = np.unique(np.asarray(entry_ms) // size, return_inverse=True)
    k, m = len(u), x.mean()
    b = np.bincount(g)
    e = np.bincount(g, x - m)
    # Most calls in one burst are one bet, however long the record is. No spread at all
    # (say, every call stopped out) says nothing about the calls that would not be.
    if k < MIN_BLOCKS or b.sum() ** 2 / (b ** 2).sum() < MIN_EVEN_BLOCKS or np.ptp(x) < 1e-3:
        return m, math.nan, math.nan, k
    se = math.sqrt(k / (k - 1) * (e ** 2).sum()) / len(x)
    q = t.ppf(1 - alpha / 2, k - 1)
    return m, m - q * se, m + q * se, k


def random_means(calls, mkt, costs, reps, seed=0, window_days=15):
    """Mean result when ALL calls are moved by one common random offset.

    One offset for all keeps the source's own clustering. Levels move as percentages of
    the price a follower would have seen; direction and holding time stay.
    """
    i0 = np.array([mkt.index_after(c.posted_at + costs.delay_s * 1000) for c in calls])
    need = np.array([c.max_hold_min + c.entry_valid_min for c in calls])
    w = window_days * 1440
    lo, hi = -min(w, int(i0.min())), min(w, int((mkt.n - need - i0).min()))
    if hi <= lo:
        return np.array([])
    out = []
    for d in np.random.default_rng(seed).integers(lo, hi, reps):
        r = []
        for c, i in zip(calls, i0):
            k = mkt.o[i + d] / mkt.o[i]
            if not np.isfinite(k):
                continue
            t = replay(replace(c, entry=c.entry * k, stop=c.stop * k, targets=[t * k for t in c.targets]),
                       mkt, costs, i0=int(i + d))
            if t["ok"]:
                r.append(t["net"])
        if r:
            out.append(np.mean(r))
    return np.array(out)


def most_open(rows):
    """Largest number of positions open at the same time."""
    ev = sorted([(r["entry_ms"], 1) for r in rows] + [(r["exit_ms"] + MIN, -1) for r in rows])
    now = top = 0
    for _, d in ev:
        now += d
        top = max(top, now)
    return top


def score_source(calls, mkt, costs, reps=None, seed=0, alpha=0.05, min_edge=0.0005):
    """alpha should already be divided by the number of sources judged together."""
    # Too few random repetitions could never reach a small alpha.
    reps = max(reps or 0, math.ceil(20 / alpha))
    rows = [replay(c, mkt, costs) for c in calls]
    good = [(c, r) for c, r in zip(calls, rows) if r["ok"]]
    out = {"found": len(calls), "scored": len(good), "rows": rows}
    if not good:
        return {**out, "verdict": "not enough calls to tell"}
    ok = [r for _, r in good]
    net = np.array([r["net"] for r in ok])
    mean, lo, hi, blocks = block_interval(
        net, [r["entry_ms"] for r in ok], max(c.max_hold_min for c, _ in good) * MIN, alpha)
    if not lo > 0:
        reps = min(reps, 200)  # shown for information; only a possible "keep" needs a fine p
    # A trend rule moved by a few days still rides the same trend, so slow sources get a wider window.
    window = min(90, max(15, 10 * max(c.max_hold_min for c, _ in good) // 1440))
    rm = random_means([c for c, _ in good], mkt, costs, reps, seed, window)
    p = (1 + (rm >= mean).sum()) / (1 + len(rm))
    a, b = min(r["entry_ms"] for r in ok), max(r["exit_ms"] for r in ok)
    ia, ib = (a - mkt.t0) // MIN, (b - mkt.t0) // MIN
    # In bitcoin terms, holding bitcoin earns nothing by definition.
    hold = 0.0 if costs.inverse else float(mkt.c[ib] / mkt.o[ia] - 1 - 2 * costs.fee)
    top = most_open(ok)
    out.update(mean=float(mean), lo=float(lo), hi=float(hi), blocks=blocks,
               gross=float(np.mean([r["gross"] for r in ok])), win=float((net > 0).mean()),
               total=float(net.sum()), most_open=top, total_per_capital=float(net.sum() / top), hold=hold,
               random_mean=float(rm.mean()) if len(rm) else math.nan, p_random=float(p), start=a, end=b)
    out["verdict"] = verdict(out, alpha, min_edge)
    return out


def verdict(s, alpha, min_edge):
    """keep: clearly above zero and above random entries, and more than holding on the same capital.
    switch off: even the optimistic end of the range is below a useful edge."""
    if not np.isfinite(s["lo"]):
        return "not enough calls to tell"
    if s["lo"] > 0 and s["p_random"] < alpha:
        return "keep (paper only)" if s["total_per_capital"] > s["hold"] else "beats luck, but not holding Bitcoin"
    return "switch off" if s["hi"] < min_edge else "not enough calls to tell"
