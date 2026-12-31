#!/usr/bin/env python3
"""Does this gateway really do its job? Exit 0 only if every reply arrives.

probe.py live <HERMES_HOME> <port>        one question to the real service
probe.py rehearsal <HERMES_HOME> <port>   new chat, streaming, an old conversation with its history,
                                          a Signal message in and out, and the reply stored in the database
"""
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid

mode, home, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fail(text):
    print("PROBE FAILED:", text)
    sys.exit(1)


def http(url, body=None, headers=None, timeout=30):
    req = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None,
                                 {"Content-Type": "application/json", **(headers or {})})
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.read().decode()
    except urllib.error.HTTPError as e:
        fail(f"{url}: HTTP {e.code} {e.read()[:300]!r}")
    except OSError as e:
        fail(f"{url}: {e}")


def key():
    env = os.path.join(home, ".env")
    text = open(env).read() if os.path.exists(env) else ""
    m = re.search(r"^API_SERVER_KEY=['\"]?([^'\"\n]+)", text, re.M)
    return m.group(1) if m else os.environ.get("API_SERVER_KEY", "")


def ask(what, stream=False, session=None):
    code = uuid.uuid4().hex[:10]
    head = {"Authorization": f"Bearer {key()}"}
    if session:
        head["X-Hermes-Session-Id"] = session
    out = http(f"http://127.0.0.1:{port}/v1/chat/completions",
               {"model": "hermes-agent", "stream": stream, "messages": [{"role": "user", "content":
                f"Automatic health check. The code is PING-{code}. Reply with PONG- followed by the same code."}]},
               head, 45)
    if stream:
        text = ""
        for ln in out.splitlines():
            if ln.startswith("data: {"):
                for c in json.loads(ln[6:]).get("choices") or []:
                    text += (c.get("delta") or {}).get("content") or ""
    else:
        text = json.loads(out)["choices"][0]["message"]["content"] or ""
    if f"PONG-{code}" not in text:
        fail(f"{what}: no answer to the question, got {text[:200]!r}")
    return code


def db(sql, *args):
    path = os.path.join(home, "state.db")
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


if mode == "rehearsal" and not os.path.exists(home + ".service"):
    fail("the service has not been started yet")
http(f"http://127.0.0.1:{port}/health", timeout=3)
if mode == "live":
    ask("live question", session="nightkeep-health")
    sys.exit(0)

code = ask("new chat")
ask("streaming chat", stream=True)
for _ in range(20):
    if db("select 1 from messages where role='assistant' and content like ?", f"%PONG-{code}%"):
        break
    time.sleep(0.25)
else:
    fail("the reply was not stored in state.db")

old = db("""select s.id, count(*) n from sessions s join messages m on m.session_id = s.id
            where m.role in ('user','assistant') and m.active = 1 and s.ended_at is null
            and s.source = 'api_server' and s.id not like 'nightkeep%' group by s.id having n between 4 and 200 order by n desc limit 2""")
for sid, n in old:
    code = ask(f"old conversation {sid}", session=sid)
    seen = [s for s in json.loads(http(f"http://127.0.0.1:{port + 1}/control/seen")) if s["code"] == code]
    if not seen or max(s["messages"] for s in seen) < 3:
        fail(f"old conversation {sid} has {n} messages, but the model was given {seen}")

now = int(time.time() * 1000)
groups = [None, "cmVoZWFyc2FsLWdyb3VwLWlkLTAwMDAwMDAwMDAwMDA="]
for group in groups:
    code = uuid.uuid4().hex[:10]
    message = {"timestamp": now, "message": f"PING-{code}"}
    if group:
        message["groupInfo"] = {"groupId": group, "type": "DELIVER"}
    http(f"http://127.0.0.1:{port + 2}/control/inject", {"envelope": {
        "source": "+15550100002", "sourceNumber": "+15550100002", "sourceName": "Rehearsal", "timestamp": now,
        "sourceUuid": "5f0c7a52-0000-4000-8000-000000000002", "dataMessage": message}})
    now += 1000
    for _ in range(80):
        sent = [s for s in json.loads(http(f"http://127.0.0.1:{port + 2}/control/sent")) if f"PONG-{code}" in s["message"]]
        if sent:
            break
        time.sleep(0.25)
    else:
        fail(f"Signal {'group' if group else 'direct'} message got no reply")
    if group and sent[0].get("groupId") != group:
        fail(f"the reply to a Signal group went to {sent[0]}")
print("ok")
