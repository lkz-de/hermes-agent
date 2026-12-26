#!/usr/bin/env python3
"""Invent a lived-in HERMES_HOME for demos and tuning. Run with a release's python, from its folder.
usage: HERMES_HOME=<new folder> .venv/bin/python seed_demo.py <gateway_port> <model_port> <api_key>"""
import json
import os
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, os.getcwd())
home = Path(os.environ["HERMES_HOME"])
home.mkdir(parents=True, exist_ok=True)
gw, model, key = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
(home / "config.yaml").write_text(f"""model:
  provider: custom
  default: fake-model
  base_url: http://127.0.0.1:{model}/v1
  api_key: fake-key-for-local-probe
  context_length: 200000
gateway:
  platforms:
    api_server:
      enabled: true
      extra: {{host: 127.0.0.1, port: {gw}}}
""")
(home / ".env").write_text(f"API_SERVER_KEY={key}\n")
(home / "auth.json").write_text(json.dumps({"version": 1, "providers": {"nous": {
    "access_token": "demo-access", "refresh_token": "demo-refresh"}}, "active_provider": "nous"}, indent=2))

from cron.jobs import create_job  # noqa: E402
from hermes_state import SessionDB  # noqa: E402

rng, words = random.Random(7), "please check the backup invoice summary for tuesday and send it to the group when ready".split()
db, now = SessionDB(), time.time()
for i in range(60):
    source = ["signal", "telegram", "cli", "api_server"][i % 4]
    sid = f"demo-{i:03d}"
    db.create_session(sid, source, model="fake-model", user_id=f"user-{i % 5}",
                      chat_id=f"group:demo{i % 3}" if source == "signal" else f"chat-{i % 9}",
                      chat_type="group" if source == "signal" else "dm")
    db.append_messages_batch(sid, [
        {"role": "user" if n % 2 == 0 else "assistant", "content": f"[{i}/{n}] " + " ".join(rng.choices(words, k=60)),
         "timestamp": now - 86400 * (60 - i) + n * 30} for n in range(rng.choice([6, 20, 60, 150]))])
    if i % 3 == 0 and i < 50:
        db.end_session(sid, "user_exit")
for i in range(4):
    create_job(f"summarise inbox {i}", "0 9 * * *", name=f"daily {i}", deliver="local")
print("seeded", home)
