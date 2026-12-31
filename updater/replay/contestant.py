#!/usr/bin/env python3
"""Adapter: run Nightkeep on an instance laid out as in the replay contract.
usage: contestant.py run-night <instance>"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from nightkeep.config import Config  # noqa: E402
from nightkeep.engine import Engine  # noqa: E402

WATCH = 240             # and as long again after a restart, plus time to go back


def config(inst: Path) -> Config:
    info = json.loads((inst / "instance.json").read_text())
    cfg = Config.load(HERE / "hermes" / "nightkeep.toml")
    cfg.state, cfg.app, cfg.data = inst / "nk", inst / "app", inst / "data"
    cfg.upstream_url, cfg.upstream_branch = info["upstream"], info.get("branch", "main")
    cfg.start, cfg.stop = f"'{inst}/svc' start", f"'{inst}/svc' stop"
    cfg.probe = f"python3 \"$NK_ROOT/probe.py\" live '{inst}/data' {info['gateway_port']}"
    cfg.port = 20000 + info["gateway_port"] % 10000      # below the range Linux uses for outgoing connections
    cfg.soak_seconds, cfg.night_seconds = 5, 2700 - 3 * WATCH
    return cfg


def main() -> int:
    inst = Path(sys.argv[2]).resolve()
    night = json.loads((inst / "instance.json").read_text())["night"]
    engine = Engine(config(inst), night)
    if not engine.state:
        names = [x.split("/")[-1] for x in (Path(__file__).parent / "patches.txt").read_text().split()]
        engine.adopt((inst / "app").resolve(), None, names)     # above the last commit it shares with upstream
        engine = Engine(engine.cfg, night)
    rep = engine.run_night()
    if rep["outcome"] != "advanced" and "limit" in (rep.get("try_again") or "").lower():
        print(rep["try_again"], flush=True)     # the contract's words for an account's usage limit; the README's unit does the same
        return 75
    if rep["outcome"] != "asked":           # as the unit in the README does, only shorter
        Engine(engine.cfg, night).watch(WATCH, every=20)
        rep = json.loads((engine.cfg.state / "nights" / f"{rep['night']}.json").read_text())
    rep = {**rep, "spend_usd": rep["spend_usd"]}
    (inst / "report.json").write_text(json.dumps({k: v for k, v in rep.items() if k != "events"}, indent=1))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "run-night":
        sys.exit(__doc__)
    raise SystemExit(main())
