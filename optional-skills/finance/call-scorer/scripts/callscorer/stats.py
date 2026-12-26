"""Is a source's result better than luck, than random entries, and than holding Bitcoin?"""
import numpy as np
from dataclasses import replace
from .engine import replay, MIN


def cluster_boot(x, day, reps=4000, seed=0, alpha=0.05):
    """Mean and interval, resampling whole days: calls on one day share one market move."""
    x = np.asarray(x, float)
    u, g = np.unique(day, return_inverse=True)
    s = np.bincount(g, x)
    n = np.bincount(g)
    if len(u) < 5:
        return x.mean(), np.nan, np.nan
    r = np.random.default_rng(seed).integers(0, len(u), (reps, len(u)))
    m = s[r].sum(1) / n[r].sum(1)
    return x.mean(), *np.quantile(m, [alpha / 2, 1 - alpha / 2])


def random_twin(call, mkt, costs, rng, window_days=15):
    """Same side, distances and holding time, at a random minute near the real call.

    Levels are moved as percentages of the price when the real follower could enter.
    """
    i0 = mkt.index_after(call.posted_at + costs.delay_s * 1000)
    w = window_days * 1440
    lo = max(0, i0 - w)
    hi = min(mkt.n - call.max_hold_min - call.entry_valid_min - 1, i0 + w)
    if hi <= lo:
        return None
    j = int(rng.integers(lo, hi))
    ref, new = mkt.o[i0], mkt.o[j]
    if not (np.isfinite(ref) and np.isfinite(new)):
        return None
    k = new / ref
    c = replace(call, entry=call.entry * k, stop=call.stop * k, targets=[t * k for t in call.targets])
    return replay(c, mkt, costs, i0=j)


def score_source(calls, mkt, costs, reps=200, seed=0, alpha=0.05, min_edge=0.0005):
    """alpha should already be divided by the number of sources judged together."""
    rows = [replay(c, mkt, costs) for c in calls]
    good = [(c, r) for c, r in zip(calls, rows) if r["ok"]]
    out = {"found": len(calls), "scored": len(good), "rows": rows}
    if not good:
        return {**out, "verdict": "not enough calls to tell"}
    net = np.array([r["net"] for _, r in good])
    day = np.array([r["entry_ms"] // 86_400_000 for _, r in good])
    mean, lo, hi = cluster_boot(net, day, seed=seed, alpha=alpha)
    rng = np.random.default_rng(seed)
    # Each repetition replaces every call by one random twin that did fill (the real call
    # filled too); compare whole-source means.
    def twin(c, tries=40):
        for _ in range(tries):
            t = random_twin(c, mkt, costs, rng)
            if t and t["ok"]:
                return t["net"]
        return np.nan
    sims = np.array([[twin(c) for c, _ in good] for _ in range(reps)])
    rmean = np.nanmean(sims, 1)
    p = (1 + (rmean >= mean).sum()) / (1 + len(rmean))
    a = min(r["entry_ms"] for _, r in good)
    b = max(r["exit_ms"] for _, r in good)
    ia, ib = (a - mkt.t0) // MIN, (b - mkt.t0) // MIN
    hold = mkt.c[ib] / mkt.o[ia] - 1 - 2 * costs.fee
    out.update(mean=mean, lo=lo, hi=hi, total=float(net.sum()), gross=float(np.mean([r["gross"] for _, r in good])),
               win=float((net > 0).mean()), random_mean=float(np.nanmean(rmean)), p_random=float(p),
               hold=float(hold), start=int(a), end=int(b))
    out["verdict"] = verdict(out, alpha, min_edge)
    return out


def verdict(s, alpha, min_edge):
    """keep: clearly above zero, above random entries and above holding.
    switch off: even the optimistic end of the range is below a useful edge."""
    if not np.isfinite(s["lo"]):
        return "not enough calls to tell"
    if s["lo"] > 0 and s["p_random"] < alpha and s["total"] > s["hold"]:
        return "keep (paper only)"
    if s["hi"] < min_edge:
        return "switch off"
    return "not enough calls to tell"
