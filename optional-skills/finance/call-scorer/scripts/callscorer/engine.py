"""Replay one call against 1-minute prices, the way a follower could really have traded it.

Rules, all chosen to be fair or harsh, never kind:
- Nothing happens before posted_at + delay. A market entry fills at the open of the
  first full minute after that, worsened by slippage.
- A limit entry fills only if price trades strictly THROUGH it, at the limit
  (or at the open when the bar opens beyond it). Not filled in time = no trade.
- Stop and target inside the same minute: the stop is assumed to have come first.
- A target cannot fill in the same minute a limit entry filled; a stop can.
- A stop that is jumped fills at the bar's open, not at the stop price. Stops and
  timed exits are market orders and pay slippage. Targets are limit orders and do not.
- Funding is charged at each settlement strictly after entry and up to exit.
- Several targets: equal parts, stop unchanged.
"""
from dataclasses import dataclass, field, asdict
import math
import numpy as np

try:
    from numba import njit
except ImportError:  # works without numba, only slower
    def njit(*a, **k):
        return a[0] if a and callable(a[0]) else (lambda f: f)

MIN = 60_000

# status codes returned by the core
OK, NOT_FILLED, TOO_LATE, NO_DATA, BAD_LEVELS = 0, 1, 2, 3, 4
STATUS = {
    OK: "scored",
    NOT_FILLED: "entry price was never reached in time",
    TOO_LATE: "price had already passed the stop or a target when a follower could enter",
    NO_DATA: "no unsealed price data for the whole trade",
    BAD_LEVELS: "stop or target is on the wrong side of the entry",
}


@dataclass
class Costs:
    fee: float = 0.001        # per side, share of notional (LN Markets base tier)
    slippage: float = 0.0002  # per market order
    delay_s: int = 60
    funding: bool = True
    inverse: bool = False     # True: BTC-margined contract, result in BTC terms


@dataclass
class Call:
    id: str
    source: str
    posted_at: int            # ms, UTC: when a follower could first have read it
    side: int                 # +1 long, -1 short
    symbol: str = "BTCUSDT"
    entry: float = math.nan   # nan = market
    stop: float = math.nan
    targets: list = field(default_factory=list)
    max_hold_min: int = 1440
    entry_valid_min: int = 1440
    made_up: bool = False

    def dict(self):
        return asdict(self)


@njit(cache=True)
def core(o, h, l, c, i0, side, limit, stop, tgts, hold, valid, slip):
    """-> status, entry index, entry price, exit index (last part), mean exit price*,
    parts closed at stop, at target, at time. *weights are equal parts.
    exits holds (index, price) per part."""
    n = len(o)
    k = max(len(tgts), 1)
    ex_i = np.full(k, -1, np.int64)
    ex_p = np.full(k, np.nan)
    ex_r = np.zeros(k, np.int64)  # 1 stop, 2 target, 3 time
    e_i = -1
    e_p = np.nan
    is_limit = not np.isnan(limit)
    if i0 < 0 or i0 >= n:
        return NO_DATA, e_i, e_p, ex_i, ex_p, ex_r
    if np.isnan(o[i0]):
        return NO_DATA, e_i, e_p, ex_i, ex_p, ex_r
    if is_limit:
        if (not np.isnan(stop)) and side * (limit - stop) <= 0:
            return BAD_LEVELS, e_i, e_p, ex_i, ex_p, ex_r
        for t in tgts:
            if side * (t - limit) <= 0:
                return BAD_LEVELS, e_i, e_p, ex_i, ex_p, ex_r
        for i in range(i0, i0 + valid):
            if i >= n or np.isnan(o[i]):
                return NO_DATA, e_i, e_p, ex_i, ex_p, ex_r
            if side * (o[i] - limit) <= 0:
                e_i, e_p = i, o[i]
                break
            if (side > 0 and l[i] < limit) or (side < 0 and h[i] > limit):
                e_i, e_p = i, limit
                break
        if e_i < 0:
            return NOT_FILLED, e_i, e_p, ex_i, ex_p, ex_r
        at_open = e_p == o[e_i] and side * (o[e_i] - limit) <= 0
    else:
        e_i = i0
        e_p = o[i0] * (1 + side * slip)
        at_open = True
    # A follower who arrives after the stop or first target would not take the trade.
    if (not np.isnan(stop)) and side * (e_p - stop) <= 0:
        return TOO_LATE, -1, np.nan, ex_i, ex_p, ex_r
    for t in tgts:
        if side * (t - e_p) <= 0:
            return TOO_LATE, -1, np.nan, ex_i, ex_p, ex_r
    left = k
    end = e_i + hold
    if end > n:
        # the trade might still be open at the seal; decide only if it closes first
        end_known = False
        end = n
    else:
        end_known = True
    for i in range(e_i, end):
        if np.isnan(o[i]):
            return NO_DATA, e_i, e_p, ex_i, ex_p, ex_r
        first = i == e_i
        if not np.isnan(stop):
            gap = (not first) and side * (o[i] - stop) <= 0
            hit = l[i] <= stop if side > 0 else h[i] >= stop
            if gap or hit:
                px = (o[i] if gap else stop) * (1 - side * slip)
                for j in range(k):
                    if ex_i[j] < 0:
                        ex_i[j], ex_p[j], ex_r[j] = i, px, 1
                return OK, e_i, e_p, ex_i, ex_p, ex_r
        if len(tgts) and (at_open or not first):
            for j in range(k):
                if ex_i[j] < 0:
                    if (side > 0 and h[i] > tgts[j]) or (side < 0 and l[i] < tgts[j]):
                        ex_i[j], ex_p[j], ex_r[j] = i, tgts[j], 2
                        left -= 1
            if left == 0:
                return OK, e_i, e_p, ex_i, ex_p, ex_r
    if not end_known:
        return NO_DATA, e_i, e_p, ex_i, ex_p, ex_r
    px = c[end - 1] * (1 - side * slip)
    for j in range(k):
        if ex_i[j] < 0:
            ex_i[j], ex_p[j], ex_r[j] = end - 1, px, 3
    return OK, e_i, e_p, ex_i, ex_p, ex_r


class Market:
    """Prices and funding for one symbol as flat arrays."""

    def __init__(self, bars, funding=None):
        self.t0 = int(bars.index[0])
        self.o, self.h, self.l, self.c = (bars[x].to_numpy(float) for x in ("open", "high", "low", "close"))
        self.n = len(self.o)
        # cumulative funding by minute: cum[i] = all settlements at or before minute i's start
        self.cum = np.zeros(self.n)
        # A minute without price is NaN; the running total must not be poisoned by it.
        if funding is not None and len(funding):
            idx = ((funding.t.to_numpy() - self.t0) // MIN).astype(int)
            ok = (idx >= 0) & (idx < self.n)
            np.add.at(self.cum, idx[ok], funding.rate.to_numpy(float)[ok])
            self.cum = np.cumsum(self.cum)

    def index_after(self, ms):
        """First minute that starts at or after ms."""
        return int(-((self.t0 - int(ms)) // MIN)) if (int(ms) - self.t0) % MIN == 0 else int((int(ms) - self.t0) // MIN) + 1


def part_return(side, e_p, x_p, fund, costs):
    """Net and gross return of one part, as a share of entry notional."""
    if costs.inverse:
        ratio = e_p / x_p
        gross = side * (1 - ratio)
        fees = costs.fee * (1 + ratio)
    else:
        ratio = x_p / e_p
        gross = side * (ratio - 1)
        fees = costs.fee * (1 + ratio)
    f = side * fund if costs.funding else 0.0
    return gross, fees, f


def replay(call, mkt, costs, i0=None):
    if call.side not in (1, -1):
        raise ValueError("side must be +1 or -1")
    if i0 is None:
        i0 = mkt.index_after(call.posted_at + costs.delay_s * 1000)
    tg = np.array([float(x) for x in call.targets], float)
    st, ei, ep, xi, xp, xr = core(mkt.o, mkt.h, mkt.l, mkt.c, i0, call.side, float(call.entry),
                                  float(call.stop), tg, int(call.max_hold_min),
                                  int(call.entry_valid_min), costs.slippage)
    out = {"id": call.id, "source": call.source, "status": STATUS[st], "ok": st == OK}
    if st != OK:
        return out
    g = fe = fu = 0.0
    for i, p in zip(xi, xp):
        a, b, f = part_return(call.side, ep, p, mkt.cum[i] - mkt.cum[ei], costs)
        g, fe, fu = g + a / len(xi), fe + b / len(xi), fu + f / len(xi)
    names = {1: "stop", 2: "target", 3: "time"}
    out.update(entry_ms=mkt.t0 + ei * MIN, exit_ms=mkt.t0 + int(xi.max()) * MIN, entry_price=ep,
               exits=[(mkt.t0 + int(i) * MIN, float(p), names[int(r)]) for i, p, r in zip(xi, xp, xr)],
               gross=g, fees=fe, funding=fu, net=g - fe - fu)
    return out
