#!/usr/bin/env python3
"""Stand-ins for the outside world in a rehearsal: a model and a Signal server.

model  (PORT+1): answers PONG-<x> to PING-<x>; /control/seen shows how much history each call carried
signal (PORT+2): signal-cli's HTTP daemon; /control/inject delivers a message, /control/sent lists replies
"""
import json
import queue
import re
import sys
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SEEN, SENT, INBOX = [], [], queue.Queue()


class Base(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")

    def send(self, data, ctype="application/json"):
        data = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Model(Base):
    def do_GET(self):
        if self.path == "/control/seen":
            return self.send(SEEN)
        self.send({"object": "list", "data": [{"id": "fake-model", "object": "model", "context_length": 200000}]})

    def do_POST(self):
        body = self.body()
        msgs = [m for m in body.get("messages") or [] if isinstance(m, dict)]
        text = json.dumps([m.get("content") for m in msgs if m.get("role") == "user"][-1:])
        code = re.findall(r"PING-([0-9a-f]+)", text)
        answer = f"PONG-{code[-1]}" if code else "ok"
        if code:
            SEEN.append({"code": code[-1], "messages": sum(m.get("role") in ("user", "assistant") for m in msgs)})
        base = {"id": "c1", "created": int(time.time()), "model": body.get("model") or "fake-model"}
        usage = {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}
        if not body.get("stream"):
            return self.send({**base, "object": "chat.completion", "usage": usage, "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": answer}}]})
        chunks = [({"role": "assistant", "content": ""}, None), ({"content": answer}, None), ({}, "stop")]
        out = "".join("data: " + json.dumps({**base, "object": "chat.completion.chunk", "usage": usage if end else None,
                      "choices": [{"index": 0, "delta": d, "finish_reason": end}]}) + "\n\n" for d, end in chunks)
        self.send((out + "data: [DONE]\n\n").encode(), "text/event-stream")


class Signal(Base):
    def do_GET(self):
        if self.path == "/control/sent":
            return self.send(SENT)
        if not self.path.startswith("/api/v1/events"):
            return self.send({"versions": ["v1"]})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            while True:
                try:
                    self.wfile.write(b"data:" + json.dumps(INBOX.get(timeout=5)).encode() + b"\n\n")
                except queue.Empty:
                    self.wfile.write(b":\n\n")
                self.wfile.flush()
        except OSError:
            pass

    def do_POST(self):
        body = self.body()
        if self.path == "/control/inject":
            INBOX.put(body)
            return self.send({"ok": True})
        if str(body.get("method", "")).startswith("send") and "message" in (body.get("params") or {}):
            SENT.append(body["params"])
        self.send({"jsonrpc": "2.0", "id": body.get("id"), "result": {"timestamp": int(time.time() * 1000), "results": []}})


if __name__ == "__main__":
    port = int(sys.argv[1])
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", port + 1), Model).serve_forever, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", port + 2), Signal).serve_forever()
