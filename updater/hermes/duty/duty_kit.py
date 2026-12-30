"""What the duty tests stand on: a fake model, a fake Signal daemon, and a real gateway between them.

A duty test says what one of the owner's patches is FOR, as seen from outside: a chat message goes in,
and we look at what the model was sent, what the chat received, or what is on disk. Run from the root
of a release checkout with that checkout's own Python; nothing here touches the real home, a real
network or a real credential. The only sockets are two fakes on 127.0.0.1.
"""

import contextlib
import ctypes
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path.cwd().resolve()  # the release checkout under test

BOT = "+15550100000"  # reserved fictional number range
ALICE = "00000000-0000-4000-8000-00000000000a"
BOB = "00000000-0000-4000-8000-00000000000b"

_SECRETISH = re.compile(
    r"(_API_KEY|_TOKEN|_SECRET|_PASSWORD|_CREDENTIALS?|_ACCESS_KEY.*|_KEY_ID)$|^(HERMES|SIGNAL|GATEWAY|OPENAI|"
    r"ANTHROPIC|OPENROUTER|AWS|AZURE|GOOGLE|GEMINI|CLAUDE|NOUS)_", re.I)
_PROXY = re.compile(r"^(https?|all|ftp|no)_proxy$", re.I)


def clean_env(base: Path) -> dict:
    """This process's environment without credentials, proxies or Hermes settings; both homes under *base*.
    HERMES_HOME is not HOME/.hermes on purpose: Hermes refuses to open that one's database under pytest."""
    env = {k: v for k, v in os.environ.items()
           if not _SECRETISH.search(k) and not _PROXY.match(k) and not k.startswith("PYTEST_")}
    env.update(HOME=str(base / "home"), HERMES_HOME=str(base / "hermes-home"), PYTHONPATH=str(ROOT), TZ="UTC", LANG="C.UTF-8",
               NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    # Everything else goes to a proxy that is not there, so a subprocess has no network either.
    env.update(dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"),
                             "http://127.0.0.1:9"))
    return env


def until(probe, timeout=45.0, every=0.03):
    """Poll *probe* until it returns something truthy; returns the last value either way."""
    deadline = time.monotonic() + timeout
    while not (value := probe()) and time.monotonic() < deadline:
        time.sleep(every)
    return value


# ── a model that remembers what it was sent ─────────────────────────────────

def text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return "" if content is None else str(content)


def last_user_text(body) -> str:
    return next((text_of(m.get("content")) for m in reversed(body.get("messages") or []) if m.get("role") == "user"), "")


def system_text(body) -> str:
    return "\n".join(text_of(m.get("content")) for m in body.get("messages") or []
                     if m.get("role") in ("system", "developer"))


class _Quiet(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_a):
        pass

    def _send(self, data, ctype="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")


class _Server:
    def __init__(self, handler):
        self._http = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._http.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._http.server_address[1]}"
        threading.Thread(target=self._http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self._http.shutdown()
        self._http.server_close()


class FakeModel(_Server):
    """OpenAI-compatible endpoint. ``rules`` maps a request to a reply: text, ``{"tool": name, "args": {}}``,
    or a list of such tool calls for one turn. ``counts`` tells how many tokens a request had."""

    def __init__(self):
        self.counts = lambda body: 10
        self.requests, self.rules = [], []
        model = self

        class Handler(_Quiet):
            def do_GET(self):
                self._send({"object": "list", "data": [
                    {"id": "fake-model", "object": "model", "context_length": 200000}]})

            def do_POST(self):
                body = self._body()
                model.requests.append(body)
                reply = next((r for rule in list(model.rules) if (r := rule(body)) is not None),
                             f"noted {len(model.requests)}.")
                body["duty_reply"] = reply
                message = {"role": "assistant", "content": reply}
                calls = [reply] if isinstance(reply, dict) else reply if isinstance(reply, list) else []
                if calls:
                    message = {"role": "assistant", "content": None, "tool_calls": [{
                        "index": i, "id": f"call_{len(model.requests)}" + (f"_{i}" if i else ""), "type": "function",
                        "function": {"name": call["tool"], "arguments": json.dumps(call["args"])}}
                        for i, call in enumerate(calls)]}
                finish = "tool_calls" if calls else "stop"
                base = {"id": "c1", "created": int(time.time()), "model": body.get("model") or "fake-model"}
                tokens = model.counts(body)
                usage = {"prompt_tokens": tokens, "completion_tokens": 3, "total_tokens": tokens + 3}
                if not body.get("stream"):
                    return self._send({**base, "object": "chat.completion", "usage": usage, "choices": [
                        {"index": 0, "finish_reason": finish, "message": message}]})
                chunks = [{"choices": [{"index": 0, "delta": message, "finish_reason": None}]},
                          {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": usage}]
                out = "".join("data: " + json.dumps({**base, "object": "chat.completion.chunk", **c}) + "\n\n"
                              for c in chunks)
                self._send((out + "data: [DONE]\n\n").encode(), "text/event-stream")

        super().__init__(Handler)

    def find(self, needle, *, since=0):
        """The first request whose newest user message contains *needle*."""
        return next((b for b in self.requests[since:] if needle in last_user_text(b)), None)


def stop_leftovers(base: Path):
    """Kill every process whose own environment names a Hermes home under *base*. A plain `hermes -z` starts
    a detached gateway that would otherwise stay for minutes."""
    mark = b"HERMES_HOME=" + os.fsencode(str(base)) + b"/"
    for _ in range(3):  # a process may be starting another one while we look
        found = []
        for proc in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(OSError):
                if int(proc.name) != os.getpid() and any(e.startswith(mark) for e in (proc / "environ").read_bytes().split(b"\0")):
                    found.append(int(proc.name))
        if not found:
            return
        for pid in found:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.05)


def _die_with_parent():
    with contextlib.suppress(Exception):  # Linux only: the gateway goes even if pytest itself is killed
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)


def hermes(*args, home: Path, timeout=120):
    """Run the checkout's ``hermes`` command against *home*; returns (exit code, everything it printed)."""
    done = subprocess.run([sys.executable, str(ROOT / "hermes"), *args], cwd=ROOT, env=clean_env(home.parent),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout + done.stderr


def write_config(hermes_home: Path, model_url: str, **sections):
    """A config.yaml whose only model is the fake one (JSON is YAML, so no parser is needed)."""
    cfg = {"model": {"provider": "custom", "default": "fake-model", "base_url": f"{model_url}/v1",
                     "api_key": "duty-placeholder"},
           "gateway": {"unmanaged_idle_exit_seconds": 15}, **sections}
    (hermes_home / ".no-bundled-skills").touch()  # nothing here needs them, and seeding takes seconds
    (hermes_home / "config.yaml").write_text(json.dumps(cfg, indent=1), encoding="utf-8")


# ── a Signal daemon and a real gateway ──────────────────────────────────────

class FakeSignal(_Server):
    """signal-cli's HTTP daemon: health check, event stream in, JSON-RPC out."""

    def __init__(self):
        self.sent, self._events, self.listening = [], queue.Queue(), threading.Event()
        self._ts = int(time.time() * 1000)
        daemon = self

        class Handler(_Quiet):
            def do_GET(self):
                if "/events" not in self.path:
                    return self._send({"ok": True})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                daemon.listening.set()
                with contextlib.suppress(OSError):
                    while (item := daemon._events.get()) is not None:
                        self.wfile.write(f"data: {json.dumps(item)}\n\n".encode())
                        self.wfile.flush()

            def do_POST(self):
                body = self._body()
                if body.get("method") == "send":
                    daemon.sent.append(body.get("params") or {})
                self._send({"jsonrpc": "2.0", "id": body.get("id"), "result": {"timestamp": daemon._stamp()}})

        super().__init__(Handler)

    def _stamp(self):
        self._ts += 1
        return self._ts

    def say(self, text, *, group=None, sender=ALICE, name="Alice", mention=False):
        ts = self._stamp()
        data = {"message": f"@{BOT} {text}" if mention else text, "timestamp": ts}
        if group:
            data["groupInfo"] = {"groupId": group, "groupName": "Team"}
        self._events.put({"envelope": {"sourceUuid": sender, "source": sender, "sourceName": name, "timestamp": ts,
                                       "dataMessage": data}})

    def heard(self, needle, *, since=0):
        """The first message the bot sent that contains *needle*."""
        return next((m for m in self.sent[since:] if needle in str(m.get("message") or "")), None)

    def stop_events(self):
        self._events.put(None)

    def close(self):
        self.stop_events()
        super().close()


class Gateway:
    def __init__(self, base: Path, **config):
        """*config*: sections of config.yaml that differ from the ones in ``start``."""
        self.base, self.home = base, base / "hermes-home"
        self.home.mkdir()
        (base / "home").mkdir()
        self.model, self.signal, self.log = FakeModel(), FakeSignal(), base / "gateway.log"
        self.proc, self.config = None, config

    def ask(self, text, *, group=None, timeout=45.0, **kw):
        """Send *text* (unique per test); return the model request it caused, once its answer is in the chat."""
        sent, seen = len(self.signal.sent), len(self.model.requests)
        self.signal.say(text, group=group, mention=bool(group), **kw)

        def answered():
            # requests without tools are side jobs (a chat title, a summary) that quote the message
            return next((b for b in self.model.requests[seen:] if b.get("tools") and text in last_user_text(b)
                         and isinstance(b.get("duty_reply"), str)
                         and self.signal.heard(b["duty_reply"], since=sent)), None)

        body = until(answered, timeout)
        assert body, f"the message {text!r} was not answered\n" + self.tail()
        return body

    def command(self, text, *, group=None, timeout=45.0):
        """Send a slash command and return the first message the bot sent back."""
        sent = len(self.signal.sent)
        self.signal.say(text, group=group, mention=bool(group))
        assert until(lambda: len(self.signal.sent) > sent, timeout), f"no answer to {text!r}\n" + self.tail()
        return str(self.signal.sent[sent].get("message") or "")

    def start(self):
        write_config(self.home, self.model.url, **{**dict(
            platforms={"signal": {"enabled": True, "extra": {
                "http_url": self.signal.url, "account": BOT, "require_mention": True,
                "allow_admin_from": [ALICE], "group_allow_admin_from": [ALICE]}}},
            display={"busy_input_mode": "queue"},  # a quick next message waits for its turn
            approvals={"destructive_slash_confirm": False},  # /new does not ask back
            compression={"protect_first_n": 0, "protect_last_n": 2},  # a short chat can be compacted
            tools={"tool_search": {"enabled": "off"}}), **self.config})  # every tool callable by its own name
        env = clean_env(self.base)
        env.update(SIGNAL_GROUP_ALLOWED_USERS="*", SIGNAL_ALLOWED_USERS="*", GATEWAY_ALLOW_ALL_USERS="true",
                   SIGNAL_HOME_CHANNEL=ALICE)
        with self.log.open("wb") as log:
            self.proc = subprocess.Popen([sys.executable, str(ROOT / "hermes"), "gateway", "run"], cwd=ROOT, env=env,
                                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                         preexec_fn=_die_with_parent)
        ok = until(lambda: self.signal.listening.is_set() or self.proc.poll() is not None, 90)
        if not ok or self.proc.poll() is not None:
            pytest.fail("the gateway did not start, so no patch could be judged:\n" + self.tail(), pytrace=False)

    def tail(self, n=2500):
        return self.log.read_text(errors="replace")[-n:]

    def stop(self):
        if self.proc and self.proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(self.proc.pid, signal.SIGKILL)  # a throwaway home: nothing worth draining
            self.proc.wait(10)
        stop_leftovers(self.base)
        self.signal.close()
        self.model.close()
