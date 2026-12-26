"""Paper trading only: write a call down before its outcome exists, score it later.

There is no exchange connection, account or key in this package, so nothing here can
place an order. Records go to an append-only, hash-chained log; costs are frozen with the
call. The time stamp is this computer's clock: it stops hindsight by accident, not
someone who sets the clock back.

Scoring needs prices from 1 December 2026 on, which stay sealed until the final test is
closed with `callscorer.final_scorer close`.
"""
import argparse, json
from dataclasses import asdict, replace
from pathlib import Path
import pandas as pd
from . import final_scorer, ledger
from .engine import MIN, STATUS, NO_DATA, Costs, replay
from .prices import SealedError
from .seal import SealError, check_call, plain

LATE_MS = 120_000   # how old a call may be when it is written down
AHEAD_MS = 5_000    # clock differences


def record(log, call, costs=None):
    """Log one new call. Refuses old or future time stamps and any id used before."""
    c = check_call(call)
    costs = costs or Costs()

    def check(recs):
        age = ledger.now_ms() - c.posted_at
        if age > LATE_MS:
            raise SealError(f"posted_at is {age // 1000} s ago; its outcome may already be known")
        if age < -AHEAD_MS:
            raise SealError("posted_at is in the future")
        if any(r["body"].get("call", {}).get("id") == c.id for r in recs):
            raise SealError(f"{c.id!r} is already logged; records cannot be edited or replaced")
    return ledger.append(log, {"type": "call", "call": plain(c), "costs": asdict(costs)}, check)


def score(log, get_market):
    """Score every logged call whose whole trade is now covered by prices; the rest wait.

    get_market(symbol, first ms, funding) -> engine.Market.
    """
    recs = ledger.read(log)
    done = {r["body"]["id"] for r in recs if r["body"]["type"] == "result"}
    new, waiting, mkts = [], 0, {}
    todo = [r for r in recs if r["body"]["type"] == "call" and r["body"]["call"]["id"] not in done]
    for r in todo:
        # A follower could act on the record only once it existed.
        c = check_call(r["body"]["call"])
        c = replace(c, posted_at=max(c.posted_at, r["at"]))
        costs = Costs(**r["body"]["costs"])
        k = (c.symbol, costs.funding)
        if k not in mkts:
            first = min(x["at"] for x in todo if x["body"]["call"]["symbol"] == c.symbol)
            mkts[k] = get_market(c.symbol, first, costs.funding)
        mkt = mkts[k]
        if mkt is None:
            waiting += 1
            continue
        out = replay(c, mkt, costs)
        horizon = c.posted_at + costs.delay_s * 1000 + (1 + c.max_hold_min + c.entry_valid_min) * MIN
        if out["status"] == STATUS[NO_DATA] and mkt.t0 + mkt.n * MIN < horizon:
            waiting += 1
            continue
        body = {"type": "result", "id": c.id, "source": c.source, "status": out["status"]}
        if out["ok"]:
            body |= {k: float(out[k]) for k in ("entry_price", "gross", "fees", "funding", "net")}
            body |= {k: int(out[k]) for k in ("entry_ms", "exit_ms")}

        def once(recs, i=c.id):
            if any(x["body"]["type"] == "result" and x["body"]["id"] == i for x in recs):
                raise SealError(f"{i!r} is already scored")
        ledger.append(log, body, once)
        new.append(body)
    return {"scored": new, "waiting": waiting}


def later_prices(scorer_dir, open_the_seal):
    """Price source for score(): refused until the final test is closed."""
    key = final_scorer.load_key(scorer_dir, open_the_seal)
    if not final_scorer.is_closed(scorer_dir):
        raise SealedError("prices from 2026-12-01 stay sealed until the final test is closed")

    def get(symbol, first_ms, funding):
        today = pd.Timestamp.now("UTC").normalize()
        # Funding is published by the month, so it limits how far trades can be scored.
        last = (today.replace(day=1) if funding else today) - final_scorer.DAY
        first = pd.Timestamp(first_ms, unit="ms").normalize()
        if first > last.tz_localize(None):
            return None
        return final_scorer.market(symbol, first, last.date(), key, funding)
    return get


def main(argv=None):
    p = argparse.ArgumentParser(prog="callscorer.forward", description="Paper trading log. Places no orders.")
    s = p.add_subparsers(dest="cmd", required=True)
    for name in ("record", "score", "verify"):
        q = s.add_parser(name)
        q.add_argument("--log", required=True)
        if name == "record":
            q.add_argument("call", help="JSON file with one call")
            q.add_argument("--costs", help="JSON file with engine.Costs fields")
        if name == "score":
            q.add_argument("--dir", required=True, help="the final scorer's folder")
            q.add_argument("--open-the-seal", action="store_true")
        if name == "verify":
            q.add_argument("--head", help="a head hash noted earlier")
    a = p.parse_args(argv)
    try:
        if a.cmd == "record":
            costs = Costs(**json.loads(Path(a.costs).read_text())) if a.costs else None
            print(record(a.log, json.loads(Path(a.call).read_text()), costs)["hash"])
        elif a.cmd == "score":
            print(json.dumps(score(a.log, later_prices(a.dir, a.open_the_seal)), indent=1))
        else:
            print(ledger.verify(a.log, a.head))
    except (SealError, SealedError, final_scorer.Refused, ledger.LedgerError) as e:
        p.exit(1, f"refused: {e}\n")


if __name__ == "__main__":
    main()
