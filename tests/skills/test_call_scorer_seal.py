"""Seal, final scorer and paper-trading log of the call-scorer skill. No network."""
import ast
import json
import re
import sys
from collections import Counter
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pytest.importorskip("cryptography")

SCRIPTS = Path(__file__).resolve().parents[2] / "optional-skills/finance/call-scorer/scripts"
sys.path.insert(0, str(SCRIPTS))
from callscorer import final_scorer as fs, forward, ledger, prices, seal  # noqa: E402
from callscorer.engine import Call, Costs, Market  # noqa: E402
from cryptography.exceptions import InvalidTag  # noqa: E402

T0 = 1_780_272_000_000  # 2026-06-01 00:00 UTC
MIN, HOUR = 60_000, 3_600_000


@pytest.fixture(autouse=True)
def no_network(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise AssertionError("network used")
    monkeypatch.setattr("urllib.request.urlopen", boom)
    monkeypatch.setenv("CALLSCORER_DATA", str(tmp_path / "data"))


def call(i, at, source="a", side=1, **k):
    return Call(id=str(i), source=source, posted_at=at, side=side, max_hold_min=60, **k)


def many(n=60, source="a"):
    return [call(f"{source}{i}", T0 + i * 12 * HOUR, source, stop=90.0 + i) for i in range(n)]


def flat_market(days=60):
    n = days * 1440
    px = 100 + np.sin(np.arange(n) / 700)
    return Market(pd.DataFrame(dict(open=px, high=px + .1, low=px - .1, close=px), index=T0 + np.arange(n) * MIN))


@pytest.fixture
def sealed(tmp_path):
    pub = fs.init(tmp_path / "scorer")
    key = fs.load_key(tmp_path / "scorer", True)
    calls = [call(f"a{i}", T0 + i * 12 * HOUR) for i in range(60)] + [call("b0", T0 + 5 * HOUR, "b", -1)]
    man = seal.seal(calls, key.public_key(), tmp_path / "out")
    assert pub.exists()
    return tmp_path, calls, key, man


def sub(**k):
    return {"name": "Plan A", "definition": {"source": "a", "symbol": "BTCUSDT"},
            "costs": dict(fee=.001, slippage=.0002, delay_s=60, funding=False, inverse=False),
            "thresholds": dict(alpha=.05, min_edge=.0005), "prices_until": "2026-07-30", **k}


def submit(tmp, s, flag=True):
    return fs.submit(s, tmp / "scorer", tmp / "out", flag, get_market=lambda *a: flat_market())


# --- seal -------------------------------------------------------------------

def test_split_is_complete_stratified_and_unreadable(sealed):
    tmp, calls, key, man = sealed
    opened = seal.read_calls(tmp / "out/open.json")
    blob = (tmp / "out/sealed.bin").read_bytes()
    hidden = json.loads(seal.decrypt(blob, key))["calls"]
    assert {c.id for c in opened} | {c["id"] for c in hidden} == {c.id for c in calls}
    assert not {c.id for c in opened} & {c["id"] for c in hidden}
    assert man["sources"]["a"] == {"found": 60, "open": 42, "sealed": 18}
    assert b"posted_at" not in blob
    assert "seed" not in json.dumps(man)
    with pytest.raises(InvalidTag):
        seal.decrypt(blob, fs.X25519PrivateKey.generate())
    with pytest.raises(InvalidTag):
        seal.decrypt(blob[:-1] + bytes([blob[-1] ^ 1]), key)


def test_draw_differs_each_time(tmp_path):
    pub = fs.X25519PrivateKey.generate().public_key()
    for n in "12":
        seal.seal(many(), pub, tmp_path / n, registry=tmp_path / f"r{n}")
    assert (tmp_path / "1/open.json").read_bytes() != (tmp_path / "2/open.json").read_bytes()


def test_same_calls_cannot_be_drawn_twice(sealed):
    tmp, calls, key, _ = sealed
    pub = key.public_key()
    edited = Call(**{**calls[3].dict(), "id": "new", "stop": 91.5, "posted_at": calls[3].posted_at + 3 * MIN})
    for again in (calls, calls[::-1], [calls[0]], [edited]):
        with pytest.raises(seal.SealError, match="already drawn"):
            seal.seal(again, pub, tmp / "again")
        assert not (tmp / "again").exists()
    with pytest.raises(FileExistsError):
        seal.seal([call("z", T0 - 90 * HOUR)], pub, tmp / "out")


@pytest.mark.parametrize("extra", [{"net": .1}, {"outcome": None}, {"exit_price": 5}, {"notes": "won"}])
def test_outcomes_are_refused(extra):
    d = {"id": "1", "source": "a", "posted_at": T0, "side": 1}
    assert seal.check_call(d)
    with pytest.raises(seal.SealError, match="cannot have"):
        seal.check_call({**d, **extra})


@pytest.mark.parametrize("bad", [{"side": 0}, {"side": True}, {"posted_at": T0 // 1000}, {"stop": -1}, {"targets": [None]}])
def test_bad_calls_are_refused(bad):
    with pytest.raises(seal.SealError):
        seal.check_call({"id": "1", "source": "a", "posted_at": T0, "side": 1, **bad})


def test_duplicates_never_straddle_the_split():
    calls = []
    for i in range(80):
        t = T0 + i * 30 * HOUR
        base = 100.0 + i
        calls += [call(f"{i}x", t, entry=base, stop=base * .98, targets=[base * 1.03]),
                  call(f"{i}y", t + 4 * MIN, "b", entry=base * 1.001, stop=base * .981),          # reworded elsewhere
                  call(f"{i}z", t + 9 * HOUR, entry=base, stop=base * .98, targets=[base * 1.03])]  # reposted later
    for s in range(25):
        chosen, _ = seal.split(calls, seal.random.Random(s))
        sides = {}
        for j, c in enumerate(calls):
            sides.setdefault(c.id[:-1], set()).add(j in chosen)
        assert all(len(v) == 1 for v in sides.values())
        n = Counter(calls[j].source for j in chosen)
        assert abs(n["a"] - 48) <= 2 and abs(n["b"] - 24) <= 2


def test_different_calls_are_not_grouped():
    calls = [call(1, T0, stop=90.), call(2, T0 + MIN, side=-1, stop=110.), call(3, T0 + 2 * MIN, stop=80.),
             call(4, T0 + 20 * MIN, stop=90.1), call(5, T0 + 48 * HOUR, stop=90.)]
    assert len(seal.groups(calls)) == 5


# --- ledger -----------------------------------------------------------------

def test_ledger_shows_tampering(tmp_path):
    p = tmp_path / "l"
    for i in range(4):
        head = ledger.append(p, {"n": i})["hash"]
    good = p.read_text().splitlines(True)
    assert ledger.verify(p, head) == head
    for bad in (good[:1] + [good[1].replace('"n":1', '"n":9')] + good[2:], good[:1] + good[2:],
                [good[1], good[0], *good[2:]], good[:-1] + [good[-1][:-9]]):
        p.write_text("".join(bad))
        with pytest.raises(ledger.LedgerError):
            ledger.read(p)
        with pytest.raises(ledger.LedgerError):
            ledger.append(p, {})
    p.write_text("".join(good[:-1]))  # cut at the end: only the noted head shows it
    ledger.read(p)
    with pytest.raises(ledger.LedgerError):
        ledger.verify(p, head)


# --- final scorer -----------------------------------------------------------

def test_one_submission_and_summary_only(sealed):
    tmp, *_ = sealed
    out = submit(tmp, sub())
    assert out["found"] == 18 and out["verdict"]
    assert not any(isinstance(v, (list, dict)) for v in out.values())
    head = ledger.verify(tmp / "scorer/ledger.jsonl", out["ledger_head"])
    renamed, retuned = sub(name="other"), sub(thresholds=dict(alpha=.01, min_edge=0))
    same_name = sub(name=" plan  a", definition={"source": "b", "symbol": "BTCUSDT"})
    for s in (sub(), renamed, retuned):
        with pytest.raises(fs.Refused, match="one attempt"):
            submit(tmp, s)
    with pytest.raises(fs.Refused):
        submit(tmp, same_name)
    assert ledger.verify(tmp / "scorer/ledger.jsonl") == head


def test_interrupted_submission_can_only_be_finished_unchanged(sealed, monkeypatch):
    tmp, *_ = sealed
    real = fs.evaluate
    monkeypatch.setattr(fs, "evaluate", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        submit(tmp, sub())
    monkeypatch.setattr(fs, "evaluate", real)
    with pytest.raises(fs.Refused):
        submit(tmp, sub(thresholds=dict(alpha=.02, min_edge=0)))
    assert submit(tmp, sub())["found"] == 18
    with pytest.raises(fs.Refused):
        submit(tmp, sub())


def test_few_calls_show_no_numbers():
    s = fs.freeze(sub())
    out = fs.evaluate([call(i, T0 + (20 + i) * 24 * HOUR) for i in range(3)], flat_market(), s)
    assert out["scored"] == 3 and set(out) == {"verdict", "found", "scored", "made_up"}


def test_flag_key_and_ledger_are_all_needed(sealed):
    tmp, *_ = sealed
    with pytest.raises(fs.Refused, match="flag"):
        submit(tmp, sub(), flag=False)
    (tmp / "scorer/ledger.jsonl").unlink()  # a wiped ledger gives no second attempt
    with pytest.raises(fs.Refused, match="ledger"):
        submit(tmp, sub())


def test_swapped_sealed_file_is_refused(sealed):
    tmp, _, key, _ = sealed
    submit(tmp, sub())
    seal.seal([call("q", T0 + 900 * HOUR, "c")] + [call(f"r{i}", T0 + (1000 + 9 * i) * HOUR, "c") for i in range(9)],
              key.public_key(), tmp / "out2", registry=tmp / "r2")
    s = sub(name="c", definition={"source": "c", "symbol": "BTCUSDT"})
    with pytest.raises(fs.Refused, match="not the sealed file"):
        fs.submit(s, tmp / "scorer", tmp / "out2", True, get_market=lambda *a: flat_market())


@pytest.mark.parametrize("change", [{"thresholds": {"alpha": .05}}, {"costs": {"fee": 0}}, {"extra": 1},
                                    {"definition": {"source": "a"}}, {"thresholds": {"alpha": .5, "min_edge": 0}}])
def test_submission_must_be_explicit(change):
    with pytest.raises(fs.Refused):
        fs.freeze({**sub(), **change})


def test_date_guard_fires_before_any_request():
    # the autouse fixture fails the test if a request is even attempted
    for a, b in (("2026-11-30", "2026-12-01"), ("2026-12-05", "2026-12-05")):
        with pytest.raises(prices.SealedError):
            fs.fetch("BTCUSDT", a, b)
        with pytest.raises(prices.SealedError):
            fs.market("BTCUSDT", "2026-12-01", b, None, False)


def test_fetch_uses_monthly_then_daily(monkeypatch):
    asked = []

    def get(key):
        asked.append(key)
        if "monthly" in key and "2026-09" in key:
            return None  # not published yet
        days = [key[-14:-4]] if "daily" in key else pd.date_range(key[-11:-4], periods=31).strftime("%Y-%m-%d")
        return "\n".join(f"{pd.Timestamp(d).value // 10**6 + m * MIN},1,2,0.5,1.5,9,0,0,0,0,0,0"
                         for d in days for m in range(1440)).encode()
    monkeypatch.setattr(fs, "_get", get)
    d, _ = fs.fetch("BTCUSDT", "2026-08-01", "2026-10-02", funding=False)
    assert d.close.notna().all() and len(d) == (31 + 30 + 2) * 1440
    kinds = Counter((k.split("/")[3], re.search(r"2026-\d\d", k)[0]) for k in asked)
    assert kinds == {("monthly", "2026-08"): 1, ("monthly", "2026-09"): 1, ("daily", "2026-09"): 30, ("daily", "2026-10"): 2}


# --- paper trading ----------------------------------------------------------

def test_forward_records_only_new_calls_and_scores_later(tmp_path, monkeypatch):
    clock = [T0 + 30 * 24 * HOUR]
    monkeypatch.setattr(ledger, "now_ms", lambda: clock[0])
    log = tmp_path / "paper"
    new = {"id": "1", "source": "a", "posted_at": clock[0] - 30_000, "side": 1, "max_hold_min": 60, "entry_valid_min": 60}
    forward.record(log, new, Costs(funding=False))
    for bad in ({**new, "side": -1}, {**new, "id": "2", "posted_at": clock[0] - 600_000},
                {**new, "id": "3", "posted_at": clock[0] + HOUR}, {**new, "id": "4", "net": 1}):
        with pytest.raises(seal.SealError):
            forward.record(log, bad)
    assert forward.score(log, lambda *a: flat_market(30)) == {"scored": [], "waiting": 1}
    got = forward.score(log, lambda *a: flat_market())["scored"]
    assert got[0]["id"] == "1" and got[0]["entry_ms"] >= clock[0] + 60_000
    assert forward.score(log, lambda *a: flat_market()) == {"scored": [], "waiting": 0}


def test_forward_prices_wait_for_the_final_test(sealed):
    tmp, *_ = sealed
    with pytest.raises(prices.SealedError):
        forward.later_prices(tmp / "scorer", True)
    fs.close(tmp / "scorer", True)
    assert callable(forward.later_prices(tmp / "scorer", True))
    with pytest.raises(fs.Refused, match="closed"):
        submit(tmp, sub())


# --- nothing here can trade -------------------------------------------------

BAD_IMPORTS = {"ccxt", "binance", "lnmarkets", "requests", "httpx", "aiohttp", "urllib3", "http", "socket", "websocket",
               "websockets", "hmac", "subprocess", "importlib", "ctypes", "pycurl", "ssl"}
BAD_TEXT = re.compile(r"/orders?\b|/futures/(new|trade|cross|isolated)|fapi\.|api\.binance|api\.lnmarkets|signature=", re.I)
# Only a file that can reach the network can misuse these; elsewhere they are ordinary words
# (messages are "posted", and the export script looks for keys in order to remove them).
BAD_TEXT_ONLINE = re.compile(r"api[-_]?key|api[-_]?secret|passphrase|^(POST|PUT|PATCH|DELETE)$", re.I)


def trading_risks(source):
    """Everything in one file that could send an order: the only network use allowed is a plain urlopen(url) GET."""
    out = []
    online = "urllib" in source
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, (ast.Import, ast.ImportFrom)) and not getattr(n, "level", 0):
            names = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module]
            out += [m for m in names if m.split(".")[0] in BAD_IMPORTS]
            if isinstance(n, ast.ImportFrom) and n.module.split(".")[0] == "urllib":
                out.append("from urllib import hides the call")
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and (
                BAD_TEXT.search(n.value) or online and BAD_TEXT_ONLINE.search(n.value)):
            out.append(n.value[:60])
        elif isinstance(n, ast.Attribute) and ast.unparse(n.value) == "urllib.request" and n.attr != "urlopen":
            out.append(ast.unparse(n))
        elif isinstance(n, ast.Attribute) and ast.unparse(n) in ("os.system", "os.popen", "os.execv"):
            out.append(ast.unparse(n))
        elif isinstance(n, ast.Call):
            f = ast.unparse(n.func)
            if f in ("eval", "exec", "__import__"):
                out.append(f)
            if f.endswith("urlopen") and (len(n.args) != 1 or {k.arg for k in n.keywords} - {"timeout"}):
                out.append(ast.unparse(n))  # a body would make it a POST
    return out


def test_package_cannot_place_an_order():
    files = list((SCRIPTS / "callscorer").rglob("*.py"))
    assert {"forward.py", "final_scorer.py"} <= {f.name for f in files}
    assert {f.name: r for f in files if (r := trading_risks(f.read_text(encoding="utf-8")))} == {}


@pytest.mark.parametrize("code", ["import ccxt", "import urllib.request\nurllib.request.urlopen(u, data=b'')",
                                  "import urllib.request\nurllib.request.Request(u, method='POST')",
                                  "u = 'https://x/fapi/v1/order'", "import os, urllib.request\nk = os.environ['API_KEY']",
                                  "from urllib.request import urlopen"])
def test_the_scan_itself_catches_trading_code(code):
    assert trading_risks(code)
