#!/usr/bin/env python3
"""Make a copy of HERMES_HOME safe to start: no real accounts, no real model, no scheduled jobs.

Structure stays, so that new code still meets the owner's real settings and history.
usage: sanitize.py <copy> <port>     (run with the release's own python; needs ruamel.yaml)
"""
import json
import re
import sys
from pathlib import Path

from ruamel.yaml import YAML

home, port = Path(sys.argv[1]), int(sys.argv[2])
KEY = "rehearsal-0b5cf1d9c1a24a7e8f3a9d0c7be1f2a34455"
ME, FRIEND, GROUP = "+15550100001", "+15550100002", "cmVoZWFyc2FsLWdyb3VwLWlkLTAwMDAwMDAwMDAwMDA="

yaml = YAML()
path = home / "config.yaml"
cfg = (yaml.load(path.read_text()) if path.exists() else None) or {}
model = cfg.get("model")
if not isinstance(model, dict):
    model = cfg["model"] = {}
for k in ("fallback", "fallbacks", "routes"):
    model.pop(k, None)
model.update(provider="custom", default="fake-model", base_url=f"http://127.0.0.1:{port + 1}/v1",
             api_key="rehearsal-key", context_length=200000)
for k in ("fallback_providers", "fallback_model", "mcp_servers", "smart_model_routing"):
    cfg.pop(k, None)
# the owner's routing rules would rightly refuse the fake provider
if isinstance(cfg.get("routing_policy"), dict):
    cfg["routing_policy"]["enabled"] = False


def quiet(platforms):
    for name, p in platforms.items():
        if isinstance(p, dict):
            p["enabled"] = False
            for k in ("token", "api_key", "extra"):
                if name not in ("signal", "api_server") or k != "extra":
                    p.pop(k, None)


gateway = cfg.setdefault("gateway", {})
for holder in (cfg, gateway):
    if isinstance(holder.get("platforms"), dict):
        quiet(holder["platforms"])
        for name in ("signal", "api_server"):
            holder["platforms"].pop(name, None) if holder is cfg else None
platforms = gateway.setdefault("platforms", {})
for name, extra in (("api_server", {"host": "127.0.0.1", "port": port}),
                    ("signal", {"http_url": f"http://127.0.0.1:{port + 2}", "account": ME})):
    p = platforms.setdefault(name, {})
    p["enabled"] = True
    p.setdefault("extra", {}).update(extra)
with open(path, "w") as f:
    yaml.dump(cfg, f)

(home / ".env").write_text(f"API_SERVER_KEY={KEY}\nSIGNAL_ALLOWED_USERS={FRIEND}\nSIGNAL_GROUP_ALLOWED_USERS=*\n"
                           "SIGNAL_REQUIRE_MENTION=false\nGATEWAY_ALLOW_ALL_USERS=true\n")


def blank(v, key=""):
    if isinstance(v, dict):
        return {k: blank(x, k) for k, x in v.items()}
    if isinstance(v, list):
        return [blank(x, key) for x in v]
    if isinstance(v, str) and re.search(r"token|secret|key|password|credential", key, re.I):
        return v if v.startswith("rehearsal-") else "rehearsal-" + "x" * min(len(v), 40)
    return v


for p in [*home.glob("auth*.json"), *home.glob("**/credentials*.json")]:
    try:
        p.write_text(json.dumps(blank(json.loads(p.read_text())), indent=2))
    except ValueError:
        pass
jobs = home / "cron" / "jobs.json"
if jobs.exists():
    try:
        d = json.loads(jobs.read_text())
        for j in d.get("jobs", d) if isinstance(d, dict) else d:
            if isinstance(j, dict):
                j["enabled"] = False
        jobs.write_text(json.dumps(d, indent=2))
    except ValueError:
        pass
for name in ("gateway.pid", "gateway.lock", "gateway_state.json", "auth.lock"):
    (home / name).unlink(missing_ok=True)
