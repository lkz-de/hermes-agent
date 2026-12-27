"""Command line: adopt, promises, check, run, watch, back, status."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .config import Config
from .engine import Engine
from .util import Stop, lock, read_json


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="nightkeep", description=__doc__)
    ap.add_argument("-c", "--config", default="nightkeep.toml")
    ap.add_argument("--night", help="label for this run (default: today)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("adopt", help="take over an existing install; its own commits become the patches")
    p.add_argument("checkout", type=Path)
    p.add_argument("--base", help="upstream commit the patches sit on (default: found by git)")
    p.add_argument("--names", help="file with one patch name per line, oldest first")
    p = sub.add_parser("promises", help="have a test written for each promise a change makes; read them afterwards")
    p.add_argument("change", nargs="*", help="default: all of them")
    p.add_argument("--usd", type=float, default=2.0, help="at most this much per change and try (default: 2)")
    sub.add_parser("check", help="test the setup itself: probe, rehearsal, and whether each change's tests prove anything")
    sub.add_parser("run", help="one night: take in upstream, prove it, switch, go back if unhealthy")
    p = sub.add_parser("watch", help="keep probing after a switch and go back if it stops working")
    p.add_argument("--for", dest="seconds", type=float, default=3600)
    sub.add_parser("back", help="go back one version now")
    p = sub.add_parser("status", help="what runs, since when, and what happened to each patch")
    p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    cfg = Config.load(a.config)
    try:
        if a.cmd == "adopt":
            names = Path(a.names).read_text().split() if a.names else None
            Engine(cfg, a.night).adopt(a.checkout.resolve(), a.base, names)
        elif a.cmd in ("check", "promises"):
            with lock(cfg.state / "lock"):
                e = Engine(cfg, a.night)
                found = e.check() if a.cmd == "check" else e.promises(a.change, a.usd)
            print("\n".join(("ok    " if ok else "FAIL  ") + text for ok, text in found))
            return 0 if all(ok for ok, _ in found) else 1
        elif a.cmd == "run":
            r = Engine(cfg, a.night).run_night()
            return 2 if r["outcome"] == "asked" else 75 if r["try_again"] else 0    # 75: worth another try in an hour
        elif a.cmd == "watch":
            said = Engine(cfg, a.night).watch(a.seconds)
            print(said)
            return 2 if said == "asked" else 0
        elif a.cmd == "back":
            with lock(cfg.state / "lock"):
                e = Engine(cfg, a.night)
                ok = e.go_to_previous()
            print("went back" if ok else "no earlier version to go back to")
            return 0 if ok else 1
        else:
            status(cfg, a.json)
    except Stop as e:
        print(f"nightkeep: {e}")
        return 1
    return 0


def status(cfg: Config, as_json: bool) -> None:
    state = read_json(cfg.state / "state.json", {})
    nights = [read_json(p) for p in sorted((cfg.state / "nights").glob("*.json"))]
    if as_json:
        print(json.dumps({"state": state, "nights": nights}, indent=1))
        return
    cur = state.get("current")
    if not cur:
        print("nothing adopted yet")
        return
    print(f"running: upstream {cur['base'][:12]} since {cur['night']} with {len(state['original'])} patches: "
          + ", ".join(state["original"]))
    for n in nights[-14:]:
        changed = ", ".join(f"{k} {v}" for k, v in n["patches"].items() if v != "kept")
        print(f"{n['night']}  {n['outcome']:9} {n['seconds']:6.0f}s ${n['spend_usd']:.2f}  {n['reason'] or changed}")
