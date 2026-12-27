#!/usr/bin/env python3
"""Adapter: run any settings file on an instance laid out as in the replay contract.
usage: any_project.py <nightkeep.toml> run-night <instance>

The instance decides where things are; the settings file decides everything else. The live port reaches the commands
as NK_LIVE_PORT."""
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from nightkeep.config import Config  # noqa: E402
from nightkeep.engine import Engine  # noqa: E402

WATCH = 240             # and as long again after a restart, plus time to go back


def main() -> int:
    inst = Path(sys.argv[3]).resolve()
    info = json.loads((inst / "instance.json").read_text())
    port = int(info.get("port") or info["gateway_port"])
    os.environ["NK_LIVE_PORT"] = str(port)
    cfg = Config.load(sys.argv[1])
    cfg.state, cfg.app, cfg.data = inst / "nk", inst / "app", inst / "data"
    cfg.upstream_url, cfg.upstream_branch = info["upstream"], info.get("branch", "main")
    cfg.start, cfg.stop = f"'{inst}/svc' start", f"'{inst}/svc' stop"
    cfg.port = 20000 + port % 10000
    if info.get("limit_seconds"):
        cfg.night_seconds = min(cfg.night_seconds, int(info["limit_seconds"]) - 3 * WATCH)
    engine = Engine(cfg, info["night"])
    if not engine.state:
        engine.adopt((inst / "app").resolve())
        engine = Engine(cfg, info["night"])
    rep = engine.run_night()
    if rep["outcome"] != "asked":           # as the unit in the README does, only shorter
        Engine(engine.cfg, info["night"]).watch(WATCH, every=20)
        rep = json.loads((engine.cfg.state / "nights" / f"{rep['night']}.json").read_text())
    (inst / "report.json").write_text(json.dumps({k: v for k, v in rep.items() if k != "events"}, indent=1))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[2] != "run-night":
        sys.exit(__doc__)
    raise SystemExit(main())
