#!/usr/bin/env python3
"""Save your own LN Markets trade history to one file. It only reads.

    python3 export_lnmarkets.py            -> lnmarkets-export.json

Make an API key with the READ permission only, never Trade or Withdraw. The script asks for the
key, secret and passphrase on your screen, keeps them in memory, and writes none of them down.
Every request is a GET. Plain Python 3.9+, nothing to install.
Request signing and paths follow LN Markets' own SDK (@ln-markets/sdk 2.3.1).
"""
import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://api.lnmarkets.com/v3/"
PATHS = {
    "isolated_closed": "futures/isolated/trades/closed",
    "isolated_funding": "futures/isolated/funding-fees",
    "cross_filled": "futures/cross/orders/filled",
    "cross_funding": "futures/cross/funding-fees",
    "perp_isolated_closed": "perp/isolated/trades/closed",
    "perp_isolated_funding": "perp/isolated/funding-fees",
}


def signature(secret, timestamp, path, query):
    return base64.b64encode(hmac.new(secret.encode(), f"{timestamp}get{path}{query}".encode(), hashlib.sha256).digest()).decode()


def get(base, path, params, cred):
    q = urllib.parse.urlencode(params)
    url = base + path + (f"?{q}" if q else "")
    u = urllib.parse.urlsplit(url)
    ts = str(int(time.time() * 1000))
    key, secret, phrase = cred
    req = urllib.request.Request(url, method="GET", headers={
        "lnm-access-key": key, "lnm-access-passphrase": phrase, "lnm-access-timestamp": ts,
        "lnm-access-signature": signature(secret, ts, u.path, f"?{u.query}" if u.query else ""),
        "User-Agent": "call-scorer-export"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def fetch_all(base, path, cred, pause=1.0):
    rows, cursor, seen = [], None, set()
    while True:
        p = {"limit": 100}
        if isinstance(cursor, dict):
            p.update({f"cursor[{k}]": v for k, v in cursor.items()})
        elif cursor:
            p["cursor"] = cursor
        page = get(base, path, p, cred)
        rows += [{k: v for k, v in r.items() if k != "uid"} for r in page["data"]]
        cursor = page.get("nextCursor")
        mark = json.dumps(cursor, sort_keys=True)
        if not cursor or mark in seen:
            return rows
        seen.add(mark)
        time.sleep(pause)


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--out", default="lnmarkets-export.json")
    x = a.parse_args(argv)
    if os.path.exists(x.out):
        raise SystemExit(f"{x.out} already exists. Delete it or choose another name with --out.")
    cred = (input("API key (Read permission only): ").strip(), getpass.getpass("Secret: ").strip(), getpass.getpass("Passphrase: ").strip())
    out = {"exported_at": int(time.time() * 1000), "errors": {}}
    for name, path in PATHS.items():
        try:
            out[name] = fetch_all(BASE, path, cred)
            print(f"{name:24}{len(out[name]):>7} rows")
        except urllib.error.HTTPError as e:
            out["errors"][name] = e.code
            print(f"{name:24} not available (HTTP {e.code})")
    with os.fdopen(os.open(x.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
        json.dump(out, f, indent=1)
    print(f"Written: {x.out}. You can delete the API key now.")


if __name__ == "__main__":
    main()
