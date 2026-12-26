"""The LN Markets exporter only reads, signs like the official SDK, and follows every page."""
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPTS = Path(__file__).parents[2] / "optional-skills/finance/call-scorer/scripts"
sys.path.insert(0, str(SCRIPTS))
import export_lnmarkets as x  # noqa: E402


def test_reads_all_pages_with_get_and_valid_signatures():
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            path, _, q = self.path.partition("?")
            seen.append(path)
            good = self.headers["lnm-access-signature"] == x.signature("s", self.headers["lnm-access-timestamp"], path, "?" + q)
            page = {"data": [{"id": "2"}], "nextCursor": None} if "cursor" in q else {"data": [{"id": "1", "uid": "me"}], "nextCursor": {"id": "1", "value": "a:b"}}
            self.send_response(200 if good else 401)
            self.end_headers()
            self.wfile.write(json.dumps(page).encode())

        def log_message(self, *a):
            pass

    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        rows = x.fetch_all(f"http://127.0.0.1:{s.server_port}/v3/", "futures/isolated/trades/closed", ("k", "s", "p"), pause=0)
    finally:
        s.shutdown()
    assert rows == [{"id": "1"}, {"id": "2"}] and seen == ["/v3/futures/isolated/trades/closed"] * 2


def test_no_other_method_and_only_history_paths():
    src = (SCRIPTS / "export_lnmarkets.py").read_text()
    assert not re.search(r"""method=["'](?!GET)|\bdata=""", src)
    assert all(re.search(r"/(closed|filled|funding-fees)$", p) for p in x.PATHS.values())
