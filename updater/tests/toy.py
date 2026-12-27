"""A toy open-source project: a tiny web service with a SQLite file, two owner patches, a scripted upstream."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

APP = '''import json, sqlite3, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from greet import greeting
data, port = sys.argv[1], int(sys.argv[2])
db = sqlite3.connect(data + "/app.db")
db.execute("create table if not exists notes (id integer primary key, body text)")
db.commit()
# MIGRATE
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        db.execute("insert into notes (body) values (?)", ("hit " + self.path,)); db.commit()
        out = greeting(self.path.strip("/")).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)
HTTPServer(("127.0.0.1", port), H).serve_forever()
'''
GREET = '''PREFIX = "hello"


def decorate(text):
    return text


def greeting(name):
    return decorate(PREFIX + " " + name)
'''
TEST = '''from greet import greeting


def test_greeting():
    assert "ann" in greeting("ann")
'''
CONFIG = '''[project]
name = "toy"
state = "{root}/state"
app = "{root}/app"
data = "{root}/data"
[upstream]
url = "{root}/upstream"
[commands]
test = "PYTHONPATH=. {py} -m pytest -q -rfE -p no:cacheprovider $NK_TESTS"
start = "(setsid {py} {root}/app/app.py {root}/data {port} >{root}/log 2>&1 </dev/null & echo $! > {root}/pid)"
stop = "kill $(cat {root}/pid) 2>/dev/null; sleep 0.2; true"
probe = "{py} {root}/probe.py {port}"
rehearse_start = "exec {py} app.py $NK_DATA $NK_PORT"
rehearse_probe = "{py} {root}/probe.py $NK_PORT"
[limits]
start_timeout = 6
soak_seconds = 0
rehearse_seconds = {stay}
night_seconds = 3000
port = {rport}
[resolver]
resolver = "{resolver}"
'''
PROBE = '''import sys, urllib.request
o = urllib.request.build_opener(urllib.request.ProxyHandler({}))
t = o.open("http://127.0.0.1:%s/ann" % sys.argv[1], timeout=2).read().decode()
sys.exit(0 if "ann" in t else "bad answer: " + t)
'''


def free():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def block() -> int:
    """100 rehearsal ports of its own for each test, also when tests run in parallel."""
    worker = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0")[2:])
    block.n = getattr(block, "n", 0) + 1
    return int(os.environ.get("NK_TEST_PORTS", 20000)) + 1500 * (worker % 8) + 100 * (block.n % 15)


class Toy:
    def __init__(self, root: Path, resolver="", stay=0):
        self.root, self.port = root, free()
        self.up = root / "upstream"
        self.up.mkdir()
        git(self.up, "init", "-q", "-b", "main")
        (self.up / "tests").mkdir()
        self.commit("start", {"app.py": APP, "greet.py": GREET, "tests/test_greet.py": TEST})
        mine = root / "mine"
        git(root, "clone", "-q", str(self.up), "mine")
        self.patch(mine, "shout", {"greet.py": GREET.replace("return text", "return text.upper()").replace(
            "ann", "ann")}, 'from greet import greeting\n\n\ndef test_shout():\n    assert greeting("bob") == greeting("bob").upper()\n')
        self.patch(mine, "polite", {"greet.py": (mine / "greet.py").read_text().replace('"hello"', '"good day"')},
                   'from greet import PREFIX\n\n\ndef test_polite():\n    assert PREFIX == "good day"\n')
        (root / "probe.py").write_text(PROBE.replace('"ann" in t', '"ANN" in t.upper()'))
        (root / "data").mkdir()
        c = sqlite3.connect(root / "data" / "app.db")
        c.execute("create table notes (id integer primary key, body text)")
        c.executemany("insert into notes (body) values (?)", [(f"old {i}",) for i in range(50)])
        c.commit()
        c.close()
        (root / "data" / "auth.json").write_text(json.dumps({"token": "secret", "n": [1, 2]}))
        self.config = root / "nightkeep.toml"
        self.config.write_text(CONFIG.format(root=root, py=sys.executable, port=self.port, rport=block(), resolver=resolver, stay=stay))
        self.nk("adopt", str(mine))
        self.engine_start()

    def patch(self, mine, name, files, test):
        for k, v in files.items():
            (mine / k).write_text(v)
        (mine / "tests" / f"test_{name}.py").write_text(test)
        git(mine, "add", "-A")
        git(mine, "commit", "-q", "-m", name)

    def commit(self, subject, files):
        for k, v in files.items():
            (self.up / k).write_text(v)
        git(self.up, "add", "-A")
        git(self.up, "commit", "-q", "-m", subject)
        return git(self.up, "rev-parse", "HEAD")

    def edit(self, subject, name, old, new):
        text = (self.up / name).read_text()
        assert old in text
        return self.commit(subject, {name: text.replace(old, new)})

    def nk(self, *args, env=None):
        here = Path(__file__).resolve().parent.parent
        return subprocess.run([sys.executable, "-m", "nightkeep", "-c", str(self.config), *args], cwd=here,
                              env={**os.environ, **(env or {})}, capture_output=True, text=True)

    def engine_start(self):
        subprocess.run(["bash", "-c", f"(setsid {sys.executable} {self.root}/app/app.py {self.root}/data {self.port} "
                        f">{self.root}/log 2>&1 </dev/null & echo $! > {self.root}/pid)"], check=True)

    def night(self, label, **env):
        r = self.nk("--night", label, "run", env=env)
        p = self.root / "state" / "nights" / f"{label}.json"
        return json.loads(p.read_text()) if p.exists() else {"crashed": r.stdout + r.stderr}

    def ask(self):
        import urllib.request
        o = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return o.open(f"http://127.0.0.1:{self.port}/ann", timeout=3).read().decode()

    def rows(self):
        c = sqlite3.connect(self.root / "data" / "app.db")
        try:
            return [r[0] for r in c.execute("select body from notes order by id")]
        finally:
            c.close()

    def close(self):
        subprocess.run(["bash", "-c", f"kill $(cat {self.root}/pid)"], capture_output=True)
