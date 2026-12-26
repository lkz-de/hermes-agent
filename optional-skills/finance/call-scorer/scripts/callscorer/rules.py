"""Thousands of fixed trading rules on BTCUSDT, tested with correction for luck.

Order of work (each step is its own command, so nothing can peek ahead):
  registry   write the fixed rule list and its SHA-256
  lookahead  recompute on data cut off at several dates; past positions must not change
  null       false-positive rate on prices with no edge
  power      detection rate for planted edges
  select     2020-2023 only; freezes the survivors
  check      one look at 2024-01..2026-11 (seen in earlier scouting: NOT a clean final test)
  report     collect everything in one small JSON file

Conventions: a rule sees closed bars only and holds its position from the next bar's
open. Position is -1, 0 or +1 times a constant notional, not compounded. Daily profit
= position * (price change - funding) - turnover * cost per side; a flip is turnover 2.
"""
import os
os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")
os.environ.setdefault("NUMBA_NUM_THREADS", "2")
import hashlib, json, sys, time
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path
import numpy as np
from numba import njit

M5 = 300_000
DAY = 86_400_000
TFS = {"5m": M5, "15m": 3 * M5, "1h": 12 * M5, "4h": 48 * M5, "1d": DAY}
COSTS = [0.0, 0.0002, 0.0006, 0.0008, 0.0010]
SIDES = ["both", "long", "short"]
FILTERS = ["none", "trend", "volhi", "vollo"]
ALPHA = 0.05
BLOCK = 10          # mean block length in days
BOOT = 5000
# Eligibility looks at trading activity only, never at profit.
MIN_ENTRIES, MIN_DAYS, MIN_MONTHS = 30, 60, 12
YEAR = 365.0
REGISTRY_SHA256 = "256ee9b6761425982aabe7efb2c7de916e6eb86a30c3835a6fb104d88ff23261"


# ---------------------------------------------------------------- registry
def base_signals():
    """(family, name, params) for the price and volume rules used on every timeframe."""
    out = []
    pairs = [(f, s) for f, s in product((5, 10, 20, 50), (20, 50, 100, 200)) if f < s]
    out += [("trend", "sma_cross", p) for p in pairs]
    out += [("trend", "ema_cross", p) for p in pairs]
    out += [("trend", "price_ma", p) for p in product((20, 50, 100, 200), (0, 1))]
    out += [("trend", "donchian", (n, m)) for n in (10, 20, 55, 100, 200) for m in (n // 2, n)]
    out += [("trend", "tsmom", p) for p in product((6, 12, 24, 48, 96, 168, 288), (0, 1))]
    out += [("trend", "macd", p) for p in ((12, 26, 9), (5, 35, 5), (24, 52, 18))]
    out += [("reversal", "rsi", p) for p in product((2, 7, 14, 21), (10, 20, 30), ("mid", "opp"))]
    out += [("reversal", "boll_fade", p) for p in product((20, 50, 100), (1.5, 2.0, 2.5, 3.0))]
    out += [("reversal", "zret_fade", p) for p in product((1, 3, 6, 12), (2, 3), (3, 12))]
    out += [("volatility", "boll_break", p) for p in product((20, 50, 100), (1.5, 2.0, 2.5))]
    out += [("volatility", "squeeze", p) for p in product((20, 50), (6, 12, 24))]
    out += [("volatility", "range_exp", p) for p in product((1.5, 2.5), (3, 12), (1, -1))]
    out += [("volume", "vol_spike", p) for p in product((2, 3, 5), (20, 100), (3, 12), (1, -1))]
    out += [("volume", "obv", (n,)) for n in (20, 50, 100)]
    out += [("volume", "vwap", p) for p in product((20, 100), (1, -1))]
    return out


def funding_signals():
    out = [("funding", "level", p) for p in product((0.0, 0.0001, 0.0003), (1, -1))]
    out += [("funding", "z", p) for p in product((30, 90, 270), (1, 2), (1, -1))]
    out += [("funding", "change", p) for p in product((1, 3, 9), (1, -1))]
    out += [("funding", "avg", p) for p in product((9, 21), (1, -1))]
    return out


def registry():
    """Every rule, in a fixed order: (tf, family, name, params, side, filter)."""
    r = [(tf, *b, s, f) for tf in TFS for b in base_signals() for s in SIDES for f in FILTERS]
    r += [(tf, *b, s, f) for tf in ("1h", "4h", "1d") for b in funding_signals()
          for s in SIDES for f in FILTERS]
    clock = [("1h", "time", "hour", p) for p in product(range(24), (1, 4, 8, 12), (1, -1))]
    clock += [("1h", "time", "day_session", p) for p in product(range(7), range(3), (1, -1))]
    clock += [("1d", "time", "weekday", p) for p in product(range(7), (1, 2), (1, -1))]
    r += [(*c, "long" if c[3][-1] > 0 else "short", f) for c in clock for f in FILTERS]
    return r


def rid(r):
    return f"{r[0]}|{r[1]}|{r[2]}|{','.join(map(str, r[3]))}|{r[4]}|{r[5]}"


def registry_text(reg):
    return "\n".join(rid(r) for r in reg) + "\n"


def registry_sha(reg):
    return hashlib.sha256(registry_text(reg).encode()).hexdigest()


# ---------------------------------------------------------------- indicators
@njit(cache=True, nogil=True)
def _mean_sd(x, w):
    """Rolling mean and population sd; sums are rebuilt at fixed rows, so results depend on the past only."""
    n = len(x); m = np.full(n, np.nan); s = np.full(n, np.nan)
    a = b = 0.0; ref = 0.0
    for i in range(w - 1, n):
        if (i - w + 1) % 512 == 0:
            ref = x[i]; a = b = 0.0
            for j in range(i - w + 1, i + 1):
                d = x[j] - ref; a += d; b += d * d
        else:
            d = x[i] - ref; e = x[i - w] - ref
            a += d - e; b += d * d - e * e
        m[i] = ref + a / w
        s[i] = np.sqrt(max(b / w - (a / w) ** 2, 0.0))
    return m, s


@njit(cache=True, nogil=True)
def _ema(x, k, blank):
    n = len(x); y = np.empty(n); e = x[0]
    for i in range(n):
        e += k * (x[i] - e); y[i] = e
    y[:blank] = np.nan
    return y


@njit(cache=True, nogil=True)
def _prior_max(x, w):
    """Highest of the w bars before bar i (bar i itself excluded)."""
    n = len(x); y = np.full(n, np.nan); q = np.empty(n, np.int64); a = b = 0
    for i in range(n):
        while b > a and q[a] < i - w: a += 1
        if i >= w: y[i] = x[q[a]]
        while b > a and x[q[b - 1]] <= x[i]: b -= 1
        q[b] = i; b += 1
    return y


@njit(cache=True, nogil=True)
def _latch(el, es, xl, xs):
    """Enter long on el, short on es; leave on xl / xs."""
    n = len(el); y = np.zeros(n, np.int8); s = 0
    for i in range(n):
        if s == 1 and xl[i]: s = 0
        elif s == -1 and xs[i]: s = 0
        if el[i]: s = 1
        elif es[i]: s = -1
        y[i] = s
    return y


@njit(cache=True, nogil=True)
def _hold(sig, h):
    """Take the signal and keep it h bars; a new signal restarts the clock."""
    n = len(sig); y = np.zeros(n, np.int8); s = 0; left = 0
    for i in range(n):
        if left > 0: left -= 1
        if left == 0: s = 0
        if sig[i] != 0: s = sig[i]; left = h
        y[i] = s
    return y


@njit(cache=True, nogil=True)
def _positions(state, gl, gs, side):
    """Position held during each bar, decided at the close of the bar before.
    The extra last entry is the position for the bar that has not opened yet.

    Filters act at entry: when the raw state changes, the new state is taken only if its gate is open."""
    n = len(state); pos = np.zeros(n + 1, np.int8); raw = 0; cur = 0
    for i in range(1, n + 1):
        s = state[i - 1]
        if s != raw:
            raw = s
            cur = s if (s > 0 and gl[i - 1] and side >= 0) or (s < 0 and gs[i - 1] and side <= 0) else 0
        pos[i] = cur
    return pos


@njit(cache=True, nogil=True)
def _daily(pos, ret, day, pnl, turn, act):
    """Add profit before cost, turnover and activity per day; returns entries per day through act."""
    prev = 0
    for i in range(len(ret)):
        p = pos[i]; d = day[i]
        if p != prev:
            turn[d] += abs(p - prev)
            if p != 0: act[d] += 1
            prev = p
        if p != 0: pnl[d] += p * ret[i]


# ---------------------------------------------------------------- data
class Bars:
    """One timeframe, built from complete 5-minute groups only."""

    def __init__(self, base, tf):
        self.tf, step = tf, TFS[tf]
        k = step // M5
        n = len(base["t"]) // k * k
        r = lambda x: x[:n].reshape(-1, k)
        self.t = base["t"][:n:k]
        self.o, self.c = r(base["o"])[:, 0].copy(), r(base["c"])[:, -1].copy()
        self.h, self.l = r(base["h"]).max(1), r(base["l"]).min(1)
        self.v, self.pv = r(base["v"]).sum(1), (r(base["v"]) * r(base["c"])).sum(1)
        px = base["px"][:n:k]
        nxt = np.append(px[1:], base["px"][n] if n < len(base["px"]) else base["c"][n - 1])
        self.end = self.t + step
        ft, fr = base["ft"], base["fr"]
        fund = np.zeros(len(self.t))
        # Paid by whoever holds during the bar that contains the settlement minute.
        j = np.searchsorted(self.t, ft // 60_000 * 60_000, "right") - 1
        ok = (j >= 0) & (ft < self.end[-1]) if len(ft) else np.zeros(0, bool)
        if base["charge"]: np.add.at(fund, j[ok], fr[ok])
        self.ret = nxt / px - 1 - fund
        self.day = ((self.t - base["t"][0]) // DAY).astype(np.int64)
        # A funding rate is usable only by a bar closing at least a minute after it was published.
        self.fi = np.searchsorted(ft + 60_000, self.end, "right") - 1
        self.fr = fr
        self.lc = np.log(self.c)
        self.memo = {}

    def get(self, key, f):
        if key not in self.memo: self.memo[key] = f()
        return self.memo[key]

    def ms(self, w): return self.get(("ms", w), lambda: _mean_sd(self.lc, w))
    def ema(self, w): return self.get(("ema", w), lambda: _ema(self.lc, 2 / (w + 1), w))
    def up(self, w): return self.get(("up", w), lambda: _prior_max(self.h, w))
    def dn(self, w): return self.get(("dn", w), lambda: -_prior_max(-self.l, w))
    def r1(self): return self.get("r1", lambda: np.diff(self.lc, prepend=self.lc[0]))
    def sd(self, w): return self.get(("sd", w), lambda: _mean_sd(self.r1(), w)[1])

    def lag(self, k):
        y = np.full(len(self.lc), np.nan); y[k:] = self.lc[k:] - self.lc[:-k]
        return y

    def rsi(self, w):
        def f():
            d = self.r1()
            u, v = _ema(np.maximum(d, 0), 1 / w, w), _ema(np.maximum(-d, 0), 1 / w, w)
            return 100 * u / np.maximum(u + v, 1e-300)
        return self.get(("rsi", w), f)

    def atr(self):
        def f():
            pc = np.append(self.c[0], self.c[:-1])
            tr = np.maximum(self.h, pc) - np.minimum(self.l, pc)
            a = _ema(tr, 1 / 14, 14)
            return np.append(np.nan, a[:-1])  # average range before this bar
        return self.get("atr", f)

    def gate(self, f):
        def g():
            if f == "none":
                x = np.ones(len(self.c), bool); return x, x
            if f == "trend":
                m = self.ms(200)[0]; return self.lc > m, self.lc < m
            a, b = self.sd(20), self.sd(200)
            x = a > b if f == "volhi" else a < b
            return x, x
        return self.get(("gate", f), g)

    def fund_events(self, x):
        y = np.full(len(self.t), np.nan); ok = self.fi >= 0
        y[ok] = x[self.fi[ok]]
        return y

    def state(self, name, p):
        """Wanted position (-1, 0, 1) at each bar's close."""
        c, lc = self.c, self.lc
        sg = lambda x: np.nan_to_num(np.sign(x)).astype(np.int8)
        if name == "sma_cross": return sg(self.ms(p[0])[0] - self.ms(p[1])[0])
        if name == "ema_cross": return sg(self.ema(p[0]) - self.ema(p[1]))
        if name == "price_ma":
            d = lc - self.ms(p[0])[0]
            if p[1] == 0: return sg(d)
            b = p[1] * self.ms(p[0])[1]
            return _latch(d > b, d < -b, d < 0, d > 0)
        if name == "donchian": return _latch(c > self.up(p[0]), c < self.dn(p[0]), c < self.dn(p[1]), c > self.up(p[1]))
        if name == "tsmom":
            d = self.lag(p[0])
            return sg(np.where(np.abs(d) > p[1] * self.sd(200) * np.sqrt(p[0]), d, 0.0) if p[1] else d)
        if name == "macd":
            m = self.ema(p[0]) - self.ema(p[1]); m0 = np.nan_to_num(m)
            s = m - _ema(m0, 2 / (p[2] + 1), 0); s[:p[1] + p[2]] = np.nan
            return sg(s)
        if name == "rsi":
            r, lo = self.rsi(p[0]), p[1]
            xl, xs = (50, 50) if p[2] == "mid" else (100 - lo, lo)
            return _latch(r < lo, r > 100 - lo, r > xl, r < xs)
        if name in ("boll_fade", "boll_break"):
            m, s = self.ms(p[0]); d = lc - m; b = p[1] * s
            return (_latch(d < -b, d > b, d > 0, d < 0) if name == "boll_fade"
                    else _latch(d > b, d < -b, d < 0, d > 0))
        if name == "zret_fade":
            d = self.lag(p[0]); s = p[1] * self.sd(200) * np.sqrt(p[0])
            return _hold(np.where(d > s, -1, np.where(d < -s, 1, 0)).astype(np.int8), p[2])
        if name == "squeeze":
            q = self.sd(p[0]) < 0.7 * self.sd(200); q = np.append(False, q[:-1])  # quiet before the break
            x = np.where(q & (c > self.up(p[0])), 1, np.where(q & (c < self.dn(p[0])), -1, 0))
            return _hold(x.astype(np.int8), p[1])
        if name == "range_exp":
            d = c - self.o
            return _hold((sg(d) * (np.abs(d) > p[0] * self.atr()) * p[2]).astype(np.int8), p[1])
        if name == "vol_spike":
            m = self.get(("v", p[1]), lambda: np.append(np.nan, _mean_sd(self.v, p[1])[0][:-1]))
            return _hold((sg(c - self.o) * (self.v > p[0] * m) * p[3]).astype(np.int8), p[2])
        if name == "obv":
            return sg(self.get(("obv", p[0]), lambda: _mean_sd(np.sign(self.r1()) * self.v, p[0])[0]))
        if name == "vwap":
            w = self.get(("vw", p[0]), lambda: _mean_sd(self.pv, p[0])[0] / np.maximum(_mean_sd(self.v, p[0])[0], 1e-9))
            return (sg(c - w) * p[1]).astype(np.int8)
        # Funding rules: direction -1 fades the crowd (high funding -> short). 0.01% is the neutral rate.
        if name == "level":
            f = self.fund_events(self.fr) - 1e-4
            return (sg(np.where(np.abs(f) > p[0] + 1e-9, f, 0.0)) * p[1]).astype(np.int8)
        if name == "z":
            m, s = _mean_sd(self.fr, p[0]); z = self.fund_events((self.fr - m) / np.maximum(s, 1e-9))
            return (sg(np.where(np.abs(z) > p[1], z, 0.0)) * p[2]).astype(np.int8)
        if name == "change":
            d = np.zeros(len(self.fr)); d[p[0]:] = self.fr[p[0]:] - self.fr[:-p[0]]
            d[np.abs(d) < 1e-9] = 0
            return (sg(self.fund_events(d)) * p[1]).astype(np.int8)
        if name == "avg":
            a = _mean_sd(self.fr, p[0])[0] - 1e-4; a[np.abs(a) < 1e-9] = 0
            return (sg(self.fund_events(a)) * p[1]).astype(np.int8)
        # Clock rules look at the opening time of the bar to be held, which is known in advance.
        hr = self.end // 3_600_000 % 24; wd = (self.end // DAY + 3) % 7  # Monday = 0
        if name == "hour": on = (hr - p[0]) % 24 < p[1]
        elif name == "day_session": on = (wd == p[0]) & (hr // 8 == p[1])
        elif name == "weekday": on = (wd - p[0]) % 7 < p[1]
        else: raise ValueError(name)
        return (on * p[-1]).astype(np.int8)


class Panel:
    """All timeframes of one price history. `base` holds 5-minute arrays starting at midnight UTC."""

    def __init__(self, base):
        self.base = base
        self.days = int((base["t"][-1] - base["t"][0]) // DAY) + 1
        self.bars = {}

    def tf(self, tf):
        if tf not in self.bars: self.bars[tf] = Bars(self.base, tf)
        return self.bars[tf]

    def positions(self, r, state=None):
        b = self.tf(r[0])
        gl, gs = b.gate(r[5])
        return _positions(b.state(r[2], r[3]) if state is None else state, gl, gs,
                          {"both": 0, "long": 1, "short": -1}[r[4]])

    def evaluate(self, reg, threads=2):
        """Daily (profit before cost incl. funding, turnover, entries); one row per rule."""
        K = len(reg)
        P, U = np.zeros((K, self.days)), np.zeros((K, self.days))
        E = np.zeros((K, self.days))
        groups = {}
        for i, r in enumerate(reg): groups.setdefault(r[:4], []).append(i)

        def work(g):
            b = self.tf(g[0]); st = b.state(g[2], g[3])
            for i in groups[g]:
                pos = self.positions(reg[i], st)
                _daily(pos, b.ret, b.day, P[i], U[i], E[i])
        for tf in TFS:
            gs = [g for g in groups if g[0] == tf]
            if not gs: continue
            self.tf(tf)
            for f in FILTERS: self.bars[tf].gate(f)
            with ThreadPoolExecutor(threads) as ex: list(ex.map(work, gs))
            self.bars[tf].memo.clear()
        return P, U, E

    def hold_btc(self):
        b = self.tf("1d")
        return b.ret.copy()


def base_from_minutes(d, f, delay=0):
    """5-minute arrays from the 1-minute frame. Missing minutes carry the last close with zero volume."""
    t = np.asarray(d.index, dtype=np.int64)
    if t[0] % DAY: raise ValueError("data must start at midnight UTC")
    c = d["close"].ffill().bfill().to_numpy()
    pc = np.append(c[0], c[:-1])
    fill = lambda k: np.where(np.isnan(d[k].to_numpy()), pc, d[k].to_numpy())
    o, h, l = fill("open"), fill("high"), fill("low")
    n = len(t) // 5 * 5
    r = lambda x: x[:n].reshape(-1, 5)
    return dict(t=t[:n:5], o=r(o)[:, 0].copy(), h=r(h).max(1), l=r(l).min(1), c=r(c)[:, -1].copy(),
                v=np.nansum(r(d["volume"].to_numpy()), axis=1), px=r(o)[:, delay].copy(),
                ft=f["t"].to_numpy().astype(np.int64), fr=f["rate"].to_numpy().astype(float), charge=True)


def cut(base, t_end):
    """The same history as if it were being watched at t_end: nothing after it exists."""
    k = int(np.searchsorted(base["t"] + M5, t_end, "right"))
    m = base["ft"] < t_end
    return {**{x: base[x][:k] for x in ("t", "o", "h", "l", "c", "v", "px")},
            "ft": base["ft"][m], "fr": base["fr"][m], "charge": base["charge"]}


# ---------------------------------------------------------------- statistics
def stationary_weights(T, B, block, rng):
    """How often each day appears in each stationary-bootstrap sample, as shares (B x T)."""
    W = np.zeros((B, T), np.float32)
    idx = rng.integers(0, T, B)
    jump = rng.random((T, B)) < 1 / block
    fresh = rng.integers(0, T, (T, B))
    rows = np.arange(B)
    for t in range(T):
        idx = np.where(jump[t], fresh[t], (idx + 1) % T)
        np.add.at(W, (rows, idx), 1)
    return W / T


def tstat(X):
    s = X.std(0)
    return np.where(s > 0, X.mean(0) / np.where(s > 0, s, 1) * np.sqrt(len(X)), -np.inf)


def romano_wolf(X, W, alpha=ALPHA):
    """Stepdown on studentised means, H0: mean <= 0. X is days x rules.

    One draw of days is used for all rules at once, so their correlation is kept; blocks keep
    time dependence. Each rule is scaled by its own bootstrap standard error. This scaling was
    chosen on noise prices, before any real result: re-estimating the spread inside every sample
    instead made the test far too strict (about 1% false alarms instead of 5%).
    Returns t, adjusted p, luck bar (5% critical t for the best of all rules)."""
    T, K = X.shape
    sd = np.maximum(X.std(0), 1e-300)
    S = W @ ((X - X.mean(0)) / sd).astype(np.float32)
    se = np.maximum(S.std(0), 1e-12)
    S /= se
    t = X.mean(0) / sd / se
    order = np.argsort(-t, kind="stable")
    S = S[:, order]
    np.maximum.accumulate(S[:, ::-1], axis=1, out=S[:, ::-1])  # max over this rule and all weaker ones
    p = (1 + (S >= t[order].astype(np.float32)).sum(0)) / (len(W) + 1)
    p = np.maximum.accumulate(p)
    adj = np.empty(K); adj[order] = p
    return t, adj, float(np.quantile(S[:, 0], 1 - alpha))


def newey_west_t(X, lags=10):
    T = len(X); Z = X - X.mean(0)
    v = (Z * Z).sum(0) / T
    for k in range(1, lags + 1):
        v = v + 2 * (1 - k / (lags + 1)) * (Z[k:] * Z[:-k]).sum(0) / T
    return X.mean(0) / np.sqrt(np.maximum(v, 1e-300) / T)


def benjamini_yekutieli(p, alpha=ALPHA):
    m = len(p); o = np.argsort(p); c = (1 / np.arange(1, m + 1)).sum()
    ok = np.nonzero(p[o] <= alpha * np.arange(1, m + 1) / (m * c))[0]
    out = np.zeros(m, bool)
    if len(ok): out[o[:ok[-1] + 1]] = True
    return out


def by_reject(X):
    from scipy.stats import t as student
    return benjamini_yekutieli(student.sf(newey_west_t(X), len(X) - 1))


def residual(X, b):
    """What is left after removing the rule's average Bitcoin exposure (beta)."""
    beta = ((X - X.mean(0)) * (b - b.mean())[:, None]).mean(0) / b.var()
    return X - np.outer(b, beta), beta


def eligible(E, P, U, months):
    act = (P != 0) | (U != 0)
    nm = np.stack([act[:, months == m].any(1) for m in np.unique(months)]).sum(0)
    return (E.sum(1) >= MIN_ENTRIES) & (act.sum(1) >= MIN_DAYS) & (nm >= MIN_MONTHS)


def risk(x):
    """Annual return on constant notional, Sharpe, max drawdown in points of notional."""
    eq = np.cumsum(x); dd = np.maximum.accumulate(np.append(0, eq))[1:] - eq
    s = x.std()
    return dict(ann=float(x.mean() * YEAR), sharpe=float(x.mean() / s * np.sqrt(YEAR)) if s else 0.0,
                mdd=float(dd.max()))


@njit(cache=True, nogil=True)
def _shuffle_trades(side, dur, gap, cum, reps, seed):
    """Same trades (direction, length), same waiting times, in random order."""
    np.random.seed(seed); n = len(side); out = np.empty(reps)
    a = np.arange(n); g = np.arange(len(gap))
    for r in range(reps):
        np.random.shuffle(a); np.random.shuffle(g)
        i = 0; s = 0.0
        for k in range(n):
            i += gap[g[k]]; j = i + dur[a[k]]
            s += side[a[k]] * (cum[j] - cum[i]); i = j
        out[r] = s
    return out


def random_entries(pos, ret, reps=500, seed=0):
    """Random-time benchmark: total before cost of the same trades at random times. Returns (own, draws)."""
    e = np.flatnonzero(np.diff(pos.astype(np.int64), prepend=0, append=0))
    s, t = e[:-1], e[1:]
    keep = pos[s] != 0
    s, t = s[keep], t[keep]
    gap = np.append(s, len(pos)) - np.append(0, t)
    cum = np.append(0, np.cumsum(ret))
    return float((pos * ret).sum()), _shuffle_trades(pos[s].astype(float), t - s, gap, cum, reps, seed)


# ---------------------------------------------------------------- prices without (or with a planted) edge
@njit(cache=True)
def _drift_momentum(r, perhour, look):
    """Add drift in the direction of the last `look` hours, hour by hour."""
    n = len(r); H = n // 12; lp = np.zeros(H + 1)
    for h in range(H):
        if h >= look:
            r[12 * h:12 * h + 12] += perhour / 12 * np.sign(lp[h] - lp[h - look])
        s = 0.0
        for j in range(12 * h, 12 * h + 12): s += np.log1p(r[j])
        lp[h + 1] = lp[h] + s
    return r


def noise_base(base, rng, plant=None, size=0.0):
    """Real bar sizes, volumes and volatility clusters, but a coin flip decides each 5-minute direction.

    Simple returns are flipped, so holding, any rule and any timing earn exactly zero on average.
    Funding is visible to the rules but not charged (a charge would be a true non-zero mean)."""
    o = base["o"]; prev = np.append(o[0], base["c"][:-1])
    r = base["c"] / prev - 1; hi = np.maximum(base["h"], prev) / prev - 1; lo = np.minimum(base["l"], prev) / prev - 1
    f = rng.integers(0, 2, len(r)) * 2 - 1
    r = r * f
    hi, lo = np.where(f > 0, hi, -lo), np.where(f > 0, lo, -hi)
    r0 = r.copy()
    if plant == "hour":  # 20:00-24:00 UTC drifts up; `size` per day
        r = r + np.where(base["t"] // 3_600_000 % 24 >= 20, size / 48, 0)
    elif plant == "momentum":  # follows the last 24 hours; `size` per day
        r = _drift_momentum(r.copy(), size / 24, 24)
    c = o[0] * np.cumprod(1 + r); p = np.append(o[0], c[:-1])
    h, l = p * (1 + np.maximum(hi + (r - r0), np.maximum(r, 0))), p * (1 + np.minimum(lo + (r - r0), np.minimum(r, 0)))
    return {**base, "o": p, "h": h, "l": l, "c": c, "px": p, "charge": False}


PLANTS = {"hour": ("1h", "time", "hour", (20, 4, 1), "long", "none"),
          "momentum": ("1h", "trend", "tsmom", (24, 0), "both", "none")}


def small_registry(reg, n=600, seed=1):
    k = set(np.random.default_rng(seed).choice(len(reg), n, replace=False).tolist())
    k |= {reg.index(r) for r in PLANTS.values()}
    return [reg[i] for i in sorted(k)]


# ---------------------------------------------------------------- commands
WORK = Path(os.environ.get("CALLSCORER_WORK", "/home/user/callscorer-work"))
CACHE = WORK / "rules_cache"


def _save(name, x):
    CACHE.mkdir(parents=True, exist_ok=True)
    (CACHE / name).write_text(json.dumps(x, indent=1))
    print(json.dumps(x)[:3000])


def _load(name):
    return json.loads((CACHE / name).read_text())


def checked_registry():
    reg = registry()
    if registry_sha(reg) != REGISTRY_SHA256:
        raise RuntimeError("the rule list differs from the frozen one")
    return reg


def real_base(end, delay=0):
    f = CACHE / f"base-{end}-{delay}.npz"
    if not f.exists():
        from callscorer import prices
        CACHE.mkdir(parents=True, exist_ok=True)
        d, fu = prices.load(end=end), prices.load_funding(end=end)
        print("missing minutes", int(d.close.isna().sum()), "of", len(d))
        np.savez(f, **base_from_minutes(d, fu, delay))
    b = dict(np.load(f)); b["charge"] = True
    return b


def month_of(base, days):
    return ((base["t"][0] + np.arange(days) * DAY).astype("datetime64[ms]").astype("datetime64[M]")).astype(int)


def cmd_registry():
    reg = registry(); CACHE.mkdir(parents=True, exist_ok=True)
    f = WORK / "rules_registry.txt"
    if f.exists() and f.read_text() != registry_text(reg): raise RuntimeError("registry already frozen and different")
    f.write_text(registry_text(reg))
    sha = registry_sha(reg)
    (WORK / "rules_registry.sha256").write_text(sha + "  rules_registry.txt\n")
    print(len(reg), len(set(map(rid, reg))), sha)


def cmd_lookahead(cuts=("2020-09-13T07:35", "2021-11-02T13:10", "2023-05-19T22:55")):
    reg = checked_registry(); base = real_base("2023-12"); full = Panel(base)
    ends = [int(np.datetime64(c, "ms").astype(np.int64)) for c in cuts]
    part = [Panel(cut(base, e)) for e in ends]
    bad = compared = 0
    st = {}
    for r in reg:
        k = r[:4]
        if k not in st:
            if st and next(iter(st))[0] != r[0]:
                for p in (full, *part): p.tf(next(iter(st))[0]).memo.clear()
            st = {k: [p.tf(r[0]).state(r[2], r[3]) for p in (full, *part)]}
        a = full.positions(r, st[k][0])
        for j, q in enumerate(part):
            b = q.positions(r, st[k][j + 1]); compared += len(b)
            bad += not np.array_equal(a[:len(b)], b)
    _save("lookahead.json", dict(rules=len(reg), cuts=list(cuts), bar_positions_compared=compared, rule_cut_mismatches=bad))


def _one_noise(base, reg, seed, W, months, plant=None, size=0.0):
    rng = np.random.default_rng(seed)
    p = Panel(noise_base(base, rng, plant, size))
    P, U, E = p.evaluate(reg)
    ok = eligible(E, P, U, months)
    return P[ok].T, np.flatnonzero(ok), p.hold_btc()


def cmd_null(reps=400, n=600, tag="small", B=1000, start=0, budget=540):
    """Resumable: appends one line per repetition."""
    reps, n, B, start, budget = int(reps), int(n), int(B), int(start), float(budget)
    t0 = time.time(); reg = checked_registry()
    if n < len(reg): reg = small_registry(reg, n)
    base = real_base("2023-12"); f = CACHE / f"null-{tag}.jsonl"
    done = len(f.read_text().splitlines()) if f.exists() else 0
    T = Panel(base).days; months = month_of(base, T)
    for s in range(done, reps):
        if time.time() - t0 > budget: break
        X, ix, b = _one_noise(base, reg, 10_000 + s, None, months)
        W = stationary_weights(T, B, BLOCK, np.random.default_rng(s))
        t, adj, bar = romano_wolf(X, W)
        ta, adja, _ = romano_wolf(residual(X, b)[0], W)
        with f.open("a") as h:
            h.write(json.dumps(dict(s=s, k=len(ix), p=float(adj.min()), pa=float(adja.min()), bar=bar,
                                    tmax=float(t.max()), by=int(by_reject(X).sum()))) + "\n")
    print(tag, _null_summary(tag))


def _null_summary(tag):
    f = CACHE / f"null-{tag}.jsonl"
    if not f.exists(): return None
    from scipy.stats import beta
    r = [json.loads(x) for x in f.read_text().splitlines()]; n = len(r)
    out = dict(reps=n, rules=float(np.mean([x["k"] for x in r])), luck_bar_mean=float(np.mean([x["bar"] for x in r])))
    for k, hit in (("fwer_zero", [x["p"] <= ALPHA for x in r]), ("fwer_beta_adjusted", [x["pa"] <= ALPHA for x in r]),
                   ("by_any", [x["by"] > 0 for x in r])):
        h = int(sum(hit))
        out[k] = dict(hits=h, rate=h / n, ci95=[float(beta.ppf(.025, h, n - h + 1)) if h else 0.0, float(beta.ppf(.975, h + 1, n - h))])
    return out


def cmd_power(reps=60, budget=540):
    reps, t0 = int(reps), time.time()
    reg = small_registry(checked_registry()); base = real_base("2023-12")
    T = Panel(base).days; months = month_of(base, T); f = CACHE / "power.jsonl"
    seen = {tuple(json.loads(x)[k] for k in ("plant", "sharpe", "s")) for x in f.read_text().splitlines()} if f.exists() else set()
    W = stationary_weights(T, 1000, BLOCK, np.random.default_rng(5))
    sd = {k: Panel(noise_base(base, np.random.default_rng(3))).evaluate([r])[0][0].std() for k, r in PLANTS.items()}
    for s in range(reps):
        for plant, S in product(PLANTS, (0, 1.5, 2, 2.5, 3, 4)):
            if (plant, S, s) in seen: continue
            if time.time() - t0 > float(budget): return print("partial", len(seen))
            X, ix, _ = _one_noise(base, reg, 50_000 + s, None, months, plant, S * sd[plant] / np.sqrt(YEAR))
            t, adj, bar = romano_wolf(X, W)
            j = int(np.flatnonzero(ix == reg.index(PLANTS[plant]))[0])
            with f.open("a") as h:
                h.write(json.dumps(dict(plant=plant, sharpe=S, s=s, t=float(t[j]), found=bool(adj[j] <= ALPHA),
                                        n=int((adj <= ALPHA).sum()))) + "\n")
    print("done")


def _power_summary(full_bar):
    r = [json.loads(x) for x in (CACHE / "power.jsonl").read_text().splitlines()]
    out = []
    for plant, S in product(PLANTS, (0, 1.5, 2, 2.5, 3, 4)):
        x = [q for q in r if q["plant"] == plant and q["sharpe"] == S]
        if x: out.append(dict(plant=plant, rule=rid(PLANTS[plant]), true_sharpe=S, reps=len(x),
                              found_small=float(np.mean([q["found"] for q in x])),
                              beats_full_bar=float(np.mean([q["t"] > full_bar for q in x]))))
    return out


def cmd_select():
    """Selection window only. Data after 2023-12-31 is never opened here."""
    reg = checked_registry(); out = {}
    fz = CACHE / "selection.json"
    if fz.exists(): raise RuntimeError("selection already done and frozen")
    for delay in (0, 1):
        base = real_base("2023-12", delay); p = Panel(base)
        P, U, E = p.evaluate(reg); T = p.days; months = month_of(base, T)
        ok = eligible(E, P, U, months); ix = np.flatnonzero(ok); b = p.hold_btc()
        print("delay", delay, "days", T, "eligible", len(ix))
        res = dict(days=T, eligible=len(ix), costs={})
        for blk in ((BLOCK, 5, 30) if delay == 0 else (BLOCK,)):
            W = stationary_weights(T, BOOT, blk, np.random.default_rng(blk))
            for c in COSTS:
                X = (P[ix] - c * U[ix]).T
                t, adj, bar = romano_wolf(X, W)
                R, _ = residual(X, b)
                _, adja, bara = romano_wolf(R, W)
                _, adjs, _ = romano_wolf(X / X.std(0) - (b / b.std())[:, None], W)
                keep = adj <= ALPHA
                res["costs"][f"{c}|{blk}"] = dict(
                    luck_bar_t=bar, luck_bar_sharpe=bar / np.sqrt(T / YEAR), best_t=float(t.max()), best_adj_p=float(adj.min()),
                    positive=int((X.mean(0) > 0).sum()), naive_p05=int((t > 1.645).sum()),
                    rw=ix[keep].tolist(), rw_alpha=ix[adja <= ALPHA].tolist(), rw_sharpe_vs_hold=ix[adjs <= ALPHA].tolist(),
                    best_alpha_adj_p=float(adja.min()), best_sharpe_vs_hold_adj_p=float(adjs.min()), alpha_bar_t=bara,
                    by=ix[by_reject(X)].tolist(), by_alpha=ix[by_reject(R)].tolist())
                if blk == BLOCK and delay == 0:
                    np.savez(CACHE / f"sel-{c}.npz", ix=ix, t=t, adj=adj, adja=adja, adjs=adjs)
                q = res["costs"][f"{c}|{blk}"]
                print(blk, c, {k: (len(v) if isinstance(v, list) else round(v, 4)) for k, v in q.items()}, flush=True)
        out[f"delay{delay}"] = res
        if delay == 0: np.savez_compressed(CACHE / "sel-daily.npz", P=P, U=U, E=E, b=b)
    fz.write_text(json.dumps(out))
    frozen = {str(c): [rid(reg[i]) for i in out["delay0"]["costs"][f"{c}|{BLOCK}"]["rw"]] for c in COSTS}
    s = json.dumps(dict(registry_sha256=REGISTRY_SHA256, rule="Romano-Wolf 5% on 2020-2023, no delay", survivors=frozen), indent=0)
    (WORK / "rules_survivors_frozen.json").write_text(s)
    print("frozen sha256", hashlib.sha256(s.encode()).hexdigest())


def cmd_check():
    """One look at 2024-01..2026-11, for the frozen list and for the display list of top rules."""
    if not (WORK / "rules_survivors_frozen.json").exists(): raise RuntimeError("run select first")
    base = real_base("2026-11"); p = Panel(base)
    P, U, E = p.evaluate(checked_registry())
    old = np.load(CACHE / "sel-daily.npz"); T = old["P"].shape[1]
    # The last selection day needs the next day's open, which the selection run did not have.
    print("largest change of an earlier day when later data is added", float(np.abs(P[:, :T - 1] - old["P"][:, :T - 1]).max()))
    np.savez_compressed(CACHE / "chk-daily.npz", P=P[:, T:], U=U[:, T:], E=E[:, T:], b=p.hold_btc()[T:])


def cmd_report(top=15):
    reg = checked_registry(); sel = _load("selection.json"); d0 = sel["delay0"]
    a, z = np.load(CACHE / "sel-daily.npz"), np.load(CACHE / "chk-daily.npz")
    P, U, E, b = (a[k] for k in "PUEb"); P2, U2, E2, b2 = (z[k] for k in "PUEb")
    T, T2 = P.shape[1], P2.shape[1]
    fam = np.array([r[1] for r in reg]); tfs = np.array([r[0] for r in reg])
    be = lambda p, u: p.sum(1) / np.maximum(u.sum(1), 1e-9)
    be1, be2 = be(P, U), be(P2, U2)
    panel = Panel(real_base("2023-12"))
    W = stationary_weights(T, 2000, BLOCK, np.random.default_rng(99))
    W2 = stationary_weights(T2, BOOT, BLOCK, np.random.default_rng(98))
    ix = np.load(CACHE / "sel-0.0.npz")["ix"]
    elig = np.zeros(len(reg), bool); elig[ix] = True

    def row(i, c):
        q = np.load(CACHE / f"sel-{c}.npz"); j = int(np.flatnonzero(q["ix"] == i)[0])
        r = reg[i]; x, x2 = P[i] - c * U[i], P2[i] - c * U2[i]
        own, draws = random_entries(panel.positions(r)[:-1], panel.tf(r[0]).ret)
        rs, beta = residual(x2[:, None], b2)
        return dict(rule=rid(r), entries=int(E[i].sum()), breakeven_pct=round(be1[i] * 100, 4), t=round(float(q["t"][j]), 2),
                    adj_p=round(float(q["adj"][j]), 4), adj_p_beta_adjusted=round(float(q["adja"][j]), 4),
                    adj_p_sharpe_vs_hold=round(float(q["adjs"][j]), 4),
                    beats_random_entries_pct=round(float((own > draws).mean() * 100), 1),
                    sel={k: round(v, 3) for k, v in risk(x).items()}, chk={k: round(v, 3) for k, v in risk(x2).items()},
                    chk_entries=int(E2[i].sum()), chk_breakeven_pct=round(be2[i] * 100, 4),
                    chk_t_beta_adjusted=round(float(tstat(rs)[0]), 2), chk_beta=round(float(beta[0]), 2))
    by_cost = []
    for c in COSTS:
        q = d0["costs"][f"{c}|{BLOCK}"]; rw = np.array(q["rw"], int); both = np.intersect1d(rw, q["rw_alpha"])
        o = np.load(CACHE / f"sel-{c}.npz")
        order = ix[np.argsort(-o["t"], kind="stable")][:top]
        x2 = (P2[rw] - c * U2[rw]).T
        e = dict(cost_pct=c * 100, rules_positive=q["positive"], naive_5pct=q["naive_p05"], luck_bar_t=round(q["luck_bar_t"], 3),
                 luck_bar_sharpe=round(q["luck_bar_sharpe"], 3), best_t=round(q["best_t"], 3), best_adj_p=round(q["best_adj_p"], 4),
                 survive_romano_wolf=len(rw), survive_benjamini_yekutieli=len(q["by"]),
                 survive_beta_adjusted=len(q["rw_alpha"]), best_beta_adjusted_p=round(q["best_alpha_adj_p"], 4),
                 survive_sharpe_vs_hold=len(q["rw_sharpe_vs_hold"]), best_sharpe_vs_hold_p=round(q["best_sharpe_vs_hold_adj_p"], 4),
                 survive_zero_and_beta_adjusted=len(both),
                 survive_blocks_5_30=[len(d0["costs"][f"{c}|{k}"]["rw"]) for k in (5, 30)],
                 survive_one_minute_delay=len(sel["delay1"]["costs"][f"{c}|{BLOCK}"]["rw"]),
                 by_family={f: int((fam[rw] == f).sum()) for f in dict.fromkeys(fam)},
                 by_timeframe={f: int((tfs[rw] == f).sum()) for f in TFS},
                 best_t_by_family={f: round(float(o["t"][fam[ix] == f].max()), 2) for f in dict.fromkeys(fam)})
        if len(rw):
            t2, adj2, bar2 = romano_wolf(x2, W2)
            beat = tstat(residual(x2, b2)[0])
            sh2 = x2.mean(0) / x2.std(0).clip(1e-12) * np.sqrt(YEAR)
            e["later_window"] = dict(positive=int((x2.mean(0) > 0).sum()), beat_luck_again=int((adj2 <= ALPHA).sum()),
                                     sharpe_above_holding=int((sh2 > risk(b2)["sharpe"]).sum()), median_sharpe=round(float(np.median(sh2)), 3),
                                     beta_adjusted_t_above_1_645=int((beat > 1.645).sum()),
                                     median_breakeven_pct=round(float(np.median(be2[rw])) * 100, 4))
            e["max_breakeven_survivors_pct"] = round(float(be1[rw].max()) * 100, 4)
            draws = [random_entries(panel.positions(reg[i])[:-1], panel.tf(reg[i][0]).ret, 200) for i in rw]
            e["beat_95pct_of_random_entries"] = int(sum((o_ > d_).mean() >= .95 for o_, d_ in draws))
        # The strongest rules by t, whether or not they pass: ten thousand tries make some look good.
        e["top"] = [row(int(i), c) for i in order]
        by_cost.append(e); print(c, {k: v for k, v in e.items() if k != "top"}, flush=True)
    bar = d0["costs"][f"0.0|{BLOCK}"]["luck_bar_t"]
    m5 = elig & (tfs == "5m"); rw0 = np.array(d0["costs"][f"0.0|{BLOCK}"]["rw"], int); s5 = rw0[tfs[rw0] == "5m"]
    X5 = P[m5].T; _, adj5, bar5 = romano_wolf(X5, W); k5 = np.flatnonzero(m5)[adj5 <= ALPHA]
    # Descriptive only: up to which fee does any rule still beat the luck bar?
    fine = []
    for c in (.000025, .00005, .000075, .0001, .000125, .00015, .000175, .0002):
        fine.append(dict(cost_pct=round(c * 100, 4), survive=int((romano_wolf((P[ix] - c * U[ix]).T, W)[1] <= ALPHA).sum())))
    held = lambda x: dict(risk(x), compounded_total=float(np.prod(1 + x) - 1),
                          compounded_mdd=float((1 - np.cumprod(1 + x) / np.maximum.accumulate(np.cumprod(1 + x))).max()))
    later_cost = {f"{c * 100:g}": int(((P2[rw0] - c * U2[rw0]).mean(1) > 0).sum()) for c in COSTS}
    out = dict(
        verdict_note="Survivors are for paper trading only. No live orders.",
        registry=dict(rules=len(reg), sha256=REGISTRY_SHA256, eligible=int(elig.sum()),
                      eligibility=f">={MIN_ENTRIES} entries, >={MIN_DAYS} active days, >={MIN_MONTHS} active months in 2020-2023",
                      by_family={f: int((fam == f).sum()) for f in dict.fromkeys(fam)}, by_timeframe={f: int((tfs == f).sum()) for f in TFS}),
        windows=dict(selection=["2020-01-01", "2023-12-31", T], later=["2024-01-01", "2026-11-30", T2],
                     later_warning="Already looked at in earlier scouting. Not a clean final test.", sealed_from="2026-12-01"),
        method=dict(test="Romano-Wolf stepdown, one-sided, 5% per cost level", bootstrap="stationary, days", mean_block_days=BLOCK, draws=BOOT),
        benchmarks=dict(hold_selection=held(b), hold_later=held(b2), nothing=dict(ann=0, sharpe=0, mdd=0)),
        by_cost=by_cost,
        fee_ladder=fine, no_cost_survivors_positive_later_by_cost=later_cost,
        five_minute_only=dict(rules=int(m5.sum()), luck_bar_t=round(bar5, 3), survive_no_cost=len(k5),
                              positive_later=int((P2[k5].mean(1) > 0).sum()),
                              max_breakeven_pct=round(float(be1[k5].max()) * 100, 4) if len(k5) else None,
                              survive_cost_002=int((romano_wolf((P[m5] - .0002 * U[m5]).T, W)[1] <= ALPHA).sum()),
                              in_full_family=len(s5)),
        null_check=dict(small=_null_summary("small"), full=_null_summary("full")),
        power_check=_power_summary(bar), lookahead_check=_load("lookahead.json"))
    (WORK / "rules_result.json").write_text(json.dumps(out, indent=1))
    print("five", out["five_minute_only"], out["benchmarks"], (WORK / "rules_result.json").stat().st_size)


if __name__ == "__main__":
    kw = dict(a.split("=", 1) for a in sys.argv[2:])
    globals()["cmd_" + sys.argv[1]](**kw)
