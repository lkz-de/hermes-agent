"""Replay one call against 1-minute prices, the way a follower could really have traded it.

Rules, all chosen to be fair or harsh, never kind:
- Nothing happens before posted_at + delay. A market entry fills at the open of the
  first full minute after that, worsened by slippage.
- A limit entry fills only if price trades strictly THROUGH it. Already through it when
  the follower arrives: it is a market order at the open, with slippage, never worse
  than the limit.
- A "stop" entry (long above / short below a level) fills when the level is touched, at
  the level or the open if worse, plus slippage. Not filled in time = no trade.
- Stop and target inside the same minute: the stop is assumed to have come first.
- "Too late" (the price has passed the stop or a target) is tested when a follower enters
  at an open, on both the open and the fill.
- When the entry filled inside a minute (not at its open), a stop can fill in that same
  minute but a target cannot.
- A stop that is jumped fills at the bar's open, not at the stop price. Stops and
  timed exits are market orders and pay slippage. Targets are limit orders and do not.
- Funding is charged at each settlement after the entry minute, up to and including the
  moment of exit. A position opened in a settlement minute counts as opened after it.
- Several targets: equal parts, stop unchanged.
- A call whose whole entry window plus holding time does not fit in the data is not
  scored, even if it closed early: otherwise only the quick outcomes would be counted.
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
    entry_type: str = "limit" # "limit", or "stop" for a breakout entry
    stop: float = math.nan
    targets: list = field(default_factory=list)
    max_hold_min: int = 1440
    entry_valid_min: int = 1440
    made_up: bool = False
    stop_pct: float = math.nan  # "stop 1.2%": distance from the entry, in percent
    target_pct: list = field(default_factory=list)

    def dict(self):
        return asdict(self)


@njit(cache=True)
def core(o, h, l, c, i0, side, limit, is_stop, stop, tgts, hold, valid, slip):
    """-> status, entry index, entry price, exit index / price / reason per equal part.
    Reasons: 1 stop, 2 target, 3 time."""
    n = len(o)
    k = max(len(tgts), 1)
    ex_i = np.full(k, -1, np.int64)
    ex_p = np.full(k, np.nan)
    ex_r = np.zeros(k, np.int64)
    e_i, e_p = -1, np.nan
    pending = not np.isnan(limit)
    has_stop = not np.isnan(stop)
    need = hold + (valid if pending else 0)
    if i0 < 0 or i0 + need > n or np.isnan(o[i0]):
        return NO_DATA, e_i, e_p, ex_i, ex_p, ex_r
    ref = limit if pending else np.nan
    for t in tgts:  # levels that contradict each other or the entry
        if (has_stop and side * (t - stop) <= 0) or (pending and side * (t - ref) <= 0):
            return BAD_LEVELS, e_i, e_p, ex_i, ex_p, ex_r
    if pending and has_stop and side * (limit - stop) <= 0:
        return BAD_LEVELS, e_i, e_p, ex_i, ex_p, ex_r
    at_open = True
    if pending:
        # d > 0: price must still move by d in favour of a stop entry / against a limit entry
        w = side if is_stop else -side
        for i in range(i0, i0 + valid):
            if np.isnan(o[i]):
                return NO_DATA, e_i, e_p, ex_i, ex_p, ex_r
            first = i == i0
            d = w * (o[i] - limit)
            if is_stop:
                if d >= 0:
                    e_i, e_p = i, o[i] * (1 + side * slip)
                elif w * ((h[i] if side > 0 else l[i]) - limit) >= 0:
                    e_i, e_p, at_open = i, limit * (1 + side * slip), False
            elif first and d >= 0:
                px = o[i] * (1 + side * slip)
                e_i, e_p = i, (min(px, limit) if side > 0 else max(px, limit))
            elif d > 0:
                e_i, e_p = i, o[i]
                if has_stop and side * (o[i] - stop) <= 0:
                    # resting order and its stop both jumped: a real loss, not a missed trade
                    px = o[i] * (1 - side * slip)
                    for j in range(k):
                        ex_i[j], ex_p[j], ex_r[j] = i, px, 1
                    return OK, i, limit, ex_i, ex_p, ex_r
            elif w * ((l[i] if side > 0 else h[i]) - limit) > 0:
                e_i, e_p, at_open = i, limit, False
            if e_i >= 0:
                break
        if e_i < 0:
            return NOT_FILLED, e_i, e_p, ex_i, ex_p, ex_r
    else:
        e_i, e_p = i0, o[i0] * (1 + side * slip)
    # A follower who arrives after the stop or a target would not take the trade.
    # Orders that waited were checked against their own level already.
    if at_open:
        if has_stop and side * (min(e_p * side, o[e_i] * side) * side - stop) <= 0:
            return TOO_LATE, -1, np.nan, ex_i, ex_p, ex_r
        for t in tgts:
            if side * (t - e_p) <= 0:
                return TOO_LATE, -1, np.nan, ex_i, ex_p, ex_r
    left = k
    end = e_i + hold
    for i in range(e_i, end):
        if np.isnan(o[i]):
            return NO_DATA, e_i, e_p, ex_i, ex_p, ex_r
        first = i == e_i
        if has_stop:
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
        # A missing month of funding must not pass as "funding was zero".
        self.has_funding = False
        if funding is not None and len(funding):
            t = funding.t.to_numpy()
            t = t[(t >= self.t0) & (t < self.t0 + self.n * MIN)]
            gaps = np.diff(np.r_[self.t0, np.sort(t), self.t0 + self.n * MIN])
            self.has_funding = bool(len(t)) and gaps.max() <= 9 * 3_600_000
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
    if call.max_hold_min < 1 or call.entry_valid_min < 1:
        raise ValueError("holding time and entry window must be at least one minute")
    if call.entry_type not in ("limit", "stop"):
        raise ValueError("entry_type must be limit or stop")
    if costs.funding and not mkt.has_funding:
        raise ValueError("funding asked for but funding data is missing or has gaps")
    if i0 is None:
        i0 = mkt.index_after(call.posted_at + costs.delay_s * 1000)
    # Percent levels are measured from the entry level, or from the first price a follower
    # could get. Levels given as prices win.
    ref = float(call.entry)
    if math.isnan(ref) and 0 <= i0 < mkt.n:
        ref = mkt.o[i0]
    stop, targets = float(call.stop), list(call.targets)
    if math.isnan(stop):
        stop = ref * (1 - call.side * float(call.stop_pct) / 100)
    if not targets and not math.isnan(ref):
        targets = [ref * (1 + call.side * p / 100) for p in call.target_pct]
    tg = np.array([float(x) for x in targets], float)
    if np.isnan(tg).any():
        raise ValueError("a target is not a number")
    st, ei, ep, xi, xp, xr = core(mkt.o, mkt.h, mkt.l, mkt.c, i0, call.side, float(call.entry),
                                  call.entry_type == "stop", stop, tg,
                                  int(call.max_hold_min), int(call.entry_valid_min), costs.slippage)
    out = {"id": call.id, "source": call.source, "status": STATUS[st], "ok": st == OK}
    if st != OK:
        return out
    g = fe = fu = 0.0
    for i, p, r in zip(xi, xp, xr):
        # a timed exit happens at the END of its last minute, so a settlement there counts
        fi = min(i + 1, mkt.n - 1) if r == 3 else i
        a, b, f = part_return(call.side, ep, p, mkt.cum[fi] - mkt.cum[ei], costs)
        g, fe, fu = g + a / len(xi), fe + b / len(xi), fu + f / len(xi)
    names = {1: "stop", 2: "target", 3: "time"}
    out.update(entry_ms=mkt.t0 + int(ei) * MIN, exit_ms=mkt.t0 + int(xi.max()) * MIN, entry_price=float(ep),
               exits=[(mkt.t0 + int(i) * MIN, float(p), names[int(r)]) for i, p, r in zip(xi, xp, xr)],
               gross=float(g), fees=float(fe), funding=float(fu), net=float(g - fe - fu))
    return out
