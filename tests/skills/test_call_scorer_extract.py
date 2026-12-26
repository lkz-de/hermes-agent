"""Call extraction: made-up messages only, no network."""
import hashlib
import json
import math
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "optional-skills" / "finance" / "call-scorer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from callscorer import export_calls, synth                      # noqa: E402
from callscorer.extract import POLICY, extract, file_time, load_calls, resolve_percent, write   # noqa: E402
from callscorer.parse_text import parse_message, parse_number   # noqa: E402

T0 = 1_772_000_000
MS = T0 * 1000


def calls(text, **k):
    return [p for p in parse_message(text, MS, **k) if p.kind == "call"]


def one(text, **k):
    c = calls(text, **k)
    assert len(c) == 1, [(p.kind, p.reason) for p in parse_message(text, MS, **k)]
    return c[0]


# ------------------------------------------------------------------ text
@pytest.mark.parametrize("s,k,want", [("97.500", False, 97500), ("97,500", False, 97500), ("97500.5", False, 97500.5), ("97.500,50", False, 97500.5),
                                      ("97,500.50", False, 97500.5), ("97,5", True, 97500), ("97.5", True, 97500), ("97", False, 97000), ("97'500", False, 97500)])
def test_number_formats(s, k, want):
    assert parse_number(s, k)[0] == want


@pytest.mark.parametrize("text,side,entry,etype,stop,targets", [
    ("LONG BTC 97.5k SL 95k TP 100k", 1, 97500, "limit", 95000, [100000]),
    ("BTC Long 10x Hebel, Einstieg 97.200 - 97.600, SL 95.800, Ziele: 99.000 / 100.500", 1, 97600, "limit", 95800, [99000, 100500]),
    ("Short 98-98.5k sl 99.2 tp 97/96", -1, 98000, "limit", 99200, [97000, 96000]),
    ("Long BTC ladder: 97k, 96.5k, 96k. SL 95k. TP 99k", 1, 97000, "limit", 95000, [99000]),
    ("Long BTC now, stop 95k, target 99k", 1, None, "limit", 95000, [99000]),
    ("Long above 98k, SL 97k", 1, 98000, "stop", 97000, []),
    ("Short on a break of 70k, stop 71.2k, target 66k", -1, 70000, "stop", 71200, [66000]),
    ("Buy 97k, sell 100k, SL 95k", 1, 97000, "limit", 95000, [100000]),
    ('{"signal": "LONG", "entry": 97250.0, "stop_loss": 96900, "take_profit": [97600, 98000], "leverage": 10}', 1, 97250, "limit", 96900, [97600, 98000]),
    ("Kaufen BTC Limit 97.500, Stopp 96.000, Ziel 100.000. Nach TP1 SL auf Einstand.", 1, 97500, "limit", 96000, [100000]),
])
def test_one_call(text, side, entry, etype, stop, targets):
    c = one(text)
    assert (c.side, None if math.isnan(c.entry) else c.entry, c.entry_type, c.stop, c.targets) == (side, entry, etype, stop, targets)


@pytest.mark.parametrize("text", [
    "Move stop to entry on the BTC long", "TP1 hit! SL to BE", "BTC long closed at 98,200, +1.8% profit", "Recap: long 97k, target reached",
    "Yesterday we called a long at 97k with SL 95k and TP 99k", "Should I long BTC at 97k?", "If BTC loses 95k I would short with SL 96k and TP 92k",
    "Beispiel: LONG BTC 97k SL 95k TP 99k", "Whales buy 10,000 BTC at $97,000", "Kein Signal. Long erst über 98.000, Short unter 94.000.",
    "long-term holders keep adding at 97k", "Shorts liquidated above 98k", "Nicht shorten, Support bei 96.000 hält", "SL auf 97.000 nachgezogen",
])
def test_not_a_call_but_reported(text):
    ps = parse_message(text, MS)
    assert ps and all(p.kind != "call" and p.reason for p in ps)


def test_leverage_is_never_a_price():
    for lev in ("10x", "x20", "Hebel 25", "leverage: 50", "50er Hebel", "Cross 75X"):
        c = one(f"BTC LONG {lev} entry 97k SL 95k TP 99k")
        assert c.levels == [97000, 95000, 99000], lev


def test_two_calls_and_other_coins():
    a, b = calls("1) BTC long 97k SL 95k TP 100k\n2) ETH short 3.450 SL 3.550 TP 3.200")
    assert (a.coin, a.side, b.coin, b.side, b.levels) == ("BTC", 1, "ETH", -1, [3450, 3550, 3200])


def test_percent_levels():
    c = one("Long BTC 100k SL 2% TP 3%")
    assert (c.stop, c.targets) == (98000, [103000])
    c = one("Short BTC now, stop 1.2%, target 2%")
    assert math.isnan(c.stop) and c.stop_pct == 1.2 and c.target_pct == [2]


def test_bottom_prognosis_uses_worse_end_and_named_period():
    c = one("Bottom at 58-60k by October", bottom_source=True)
    assert (c.side, c.entry) == (1, 60000) and math.isnan(c.stop) and c.valid > 90 * 1440


# ------------------------------------------------------------------ database
class DB:
    def __init__(self, tmp, schema="new"):
        self.path = tmp / "state.db"
        self.db = sqlite3.connect(self.path)
        self.db.executescript(synth.DDL[schema])
        self.schema = schema

    def session(self, sid="bb", source="telegram", title="Bitbull calls", **k):
        self._in("sessions", id=sid, source=source, title=title, started_at=T0, **k)

    def msg(self, text, at=0, sid="bb", role="user", **k):
        return str(self._in("messages", session_id=sid, role=role, content=text, timestamp=T0 + at, **k))

    def _in(self, table, **d):
        return self.db.execute(f"INSERT INTO {table} ({','.join(d)}) VALUES ({','.join('?' * len(d))})", list(d.values())).lastrowid

    def run(self, **k):
        self.db.commit()
        return extract(self.path, **k)


FULL = "LONG BTC\nEntry: 97,500\nSL: 95,000\nTP: 100,000"


def test_archived_original_counts_once_and_summary_never(tmp_path):
    d = DB(tmp_path)
    d.session()
    m = d.msg(FULL, active=0, compacted=1)
    d.msg("Summary: Bitbull said " + FULL, 50, _compressed_summary=1)
    d.msg(FULL, 60)
    r = d.run()
    assert [c.message_id for c in r.calls] == [m]
    assert sorted(x.code for x in r.rejects) == ["duplicate", "summary"]


def test_undone_message_does_not_count(tmp_path):
    d = DB(tmp_path)
    d.session()
    d.msg(FULL, active=0, compacted=0)
    r = d.run()
    assert not r.calls and r.rejects[0].code == "inactive"


def test_june_schema_split_chat(tmp_path):
    d = DB(tmp_path, "june")
    d.session(end_reason="compression", ended_at=T0 + 5)
    m = d.msg(FULL)
    d._in("sessions", id="kid", source="telegram", title="Bitbull calls #2", parent_session_id="bb", started_at=T0 + 9 * 86400)
    d.msg("[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted. " + FULL, 9 * 86400, "kid")
    d.msg(FULL, 9 * 86400, "kid")
    r = d.run()
    assert [c.message_id for c in r.calls] == [m]


def test_forward_and_quote_count_once_at_the_earliest_time(tmp_path):
    d = DB(tmp_path)
    d.session()
    d.session("dc", "discord", "chat")
    m = d.msg(FULL, 100)
    d.msg("[Ann] Forwarded from Bitbull:\n" + FULL, 4000, "dc")
    d.msg(f'[Replying to: "{FULL}"]\n\nin!', 5000)
    r = d.run()
    assert [(c.message_id, c.posted_at, c.source) for c in r.calls] == [(m, (T0 + 100) * 1000, "bitbull")]


def test_edit_that_adds_levels_moves_the_call_to_the_later_time(tmp_path):
    d = DB(tmp_path)
    d.session()
    d.msg("LONG BTC 97,500", 0, platform_message_id="7")
    m = d.msg(FULL, 900, platform_message_id="7")
    r = d.run()
    assert [(c.message_id, c.posted_at) for c in r.calls] == [(m, (T0 + 900) * 1000)]
    # an edit after the levels were out cannot improve the call
    d.msg(FULL.replace("95,000", "90,000"), 1800, platform_message_id="7")
    r = d.run()
    assert [c.call.stop for c in r.calls] == [95000]


def test_later_messages_never_change_an_earlier_call(tmp_path):
    d = DB(tmp_path)
    d.session()
    d.msg(FULL)
    before = [c.dict() for c in d.run().calls]
    for i, t in enumerate(["Move stop to entry", "SL hit on the BTC long", "TP is now 120k for the BTC long", "SHORT BTC 99k SL 101k TP 95k"]):
        d.msg(t, 1000 * (i + 1))
    r = d.run()
    assert [c.dict() for c in r.calls][:1] == before
    assert {f["event"] for f in r.followups} >= {"stop_moved", "stopped"} and all(f["refers_to"] == before[0]["id"] for f in r.followups[:2])


def test_cron_prompt_draft_tool_and_silent_runs_are_no_calls(tmp_path):
    d = DB(tmp_path)
    sid = "cron_abc123_20260225_101500"
    d.session(sid, "cron", "BTC scalp monitor · Feb 25 10:15")
    d.msg("Reply like LONG 97k SL 95k TP 99k", 0, sid)
    d.msg("Maybe long 96k SL 95k TP 99k", 1, sid, "assistant", tool_calls='[{"function":{"name":"terminal"}}]')
    d.msg('{"signal":"LONG","entry":96000,"stop":95000}', 2, sid, "tool")
    m = d.msg("LONG entry 97,100, SL 96,900, TP 97,400", 3, sid, "assistant")
    r = d.run()
    assert [(c.message_id, c.source, c.call.max_hold_min) for c in r.calls] == [(m, "scalp_5m", POLICY["scalp_5m"][0])]
    assert {x.code for x in r.rejects} == {"prompt", "draft", "tool"}


def test_unknown_chat_is_listed_not_dropped(tmp_path):
    d = DB(tmp_path)
    d.session("x", "telegram", "private")
    d.msg(FULL, 0, "x")
    r = d.run()
    assert not r.calls and r.rejects[0].code == "unknown_source" and r.rejects[0].needs_check
    r = d.run(mapping={"btc_swing": {"session_ids": ["x"]}})
    assert r.calls[0].source == "btc_swing"


def test_json_round_trip(tmp_path):
    d = DB(tmp_path)
    d.session()
    d.msg("Long BTC now, stop 95k")
    d.msg("Long BTC above 98k, stop 97k, target 101k", 90_000)
    r = d.run()
    write(r, tmp_path / "out")
    raw = json.loads((tmp_path / "out" / "calls.json").read_text())
    assert raw[0]["entry"] is None and raw[0]["message_id"] and raw[0]["source"] == "bitbull" and raw[1]["entry_type"] == "stop"
    a, b = load_calls(tmp_path / "out" / "calls.json")
    assert math.isnan(a.entry) and b.entry_type == "stop"
    assert resolve_percent(a, 1.0, [2.0], 100.0).targets == [102.0]


@pytest.mark.parametrize("schema", ["new", "june"])
def test_made_up_history_and_accounting(tmp_path, schema):
    out = synth.Maker(tmp_path / "h", schema, 1).build()
    r = extract(out / "state.db", out / "cron/jobs.json", out / "cron/output")
    s = synth.score(r, json.loads((out / "truth.json").read_text())["calls"])
    assert s["precision"] > .97 and s["recall"] > .97, s["wrong"][:3]
    assert r.summary["candidates"] == len(r.calls) + len(r.rejects)
    assert r.summary["rows_read"] == r.summary["rows_with_candidates"] + r.summary["rows_without_trading_words"]
    assert all(c.call.made_up for c in r.calls) and all(x.reason and x.message_id for x in r.rejects) and len(r.to_check()) <= 100
    # the export gives the same calls as the full database
    e = export_calls.export(out, tmp_path / "e.sqlite")
    r2 = extract(tmp_path / "e.sqlite")
    assert [c.dict() for c in r2.calls] == [c.dict() for c in r.calls]
    assert e["messages"]["cli"]["left_out"] > 0


# ------------------------------------------------------------------ export
def _tree(p):
    return {str(f.relative_to(p)): (hashlib.sha256(f.read_bytes()).hexdigest(), f.stat().st_mtime_ns) for f in p.rglob("*") if f.is_file()}


@pytest.mark.parametrize("wal", ["none", "live", "leftover"])
def test_reading_changes_nothing(tmp_path, wal):
    home = tmp_path / "home"
    home.mkdir()
    d = DB(home)
    d.session()
    d.db.commit()
    if wal != "none":
        d.db.execute("PRAGMA journal_mode=WAL")
    d.msg(FULL)
    d.db.commit()
    if wal == "leftover":
        import shutil
        copy = tmp_path / "copy"
        copy.mkdir()
        for f in ("state.db", "state.db-wal"):
            shutil.copy2(home / f, copy / f)
        home = copy
    before = {k: v for k, v in _tree(home).items() if not k.endswith("-shm")}
    names = set(_tree(home))
    export_calls.export(home, tmp_path / "e.sqlite")
    assert len(extract(home / "state.db").calls) == 1 and len(extract(tmp_path / "e.sqlite").calls) == 1
    after = _tree(home)
    assert set(after) == names and {k: v for k, v in after.items() if not k.endswith("-shm")} == before


def test_export_refuses_hermes_folder_and_strips_secrets(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    d = DB(home)
    d.session()
    key = "sk-" + "abcDEF123456" * 3
    d.msg(f"LONG BTC 97k SL 95k, my api key: hunter2hunter2 and {key}, token: BTCUSDT")
    d.db.commit()
    with pytest.raises(SystemExit):
        export_calls.export(home, home / "x.sqlite")
    r = export_calls.export(home, tmp_path / "e.sqlite")
    text = sqlite3.connect(tmp_path / "e.sqlite").execute("SELECT content FROM messages").fetchone()[0]
    assert "hunter2" not in text and key not in text and "97k SL 95k" in text and "BTCUSDT" in text and r["secrets_removed"] == 2


def test_export_runs_alone(tmp_path):
    home = tmp_path / "home" / "profiles" / "trader"
    home.mkdir(parents=True)
    d = DB(home)
    d.session()
    d.msg(FULL)
    d.db.commit()
    script = tmp_path / "export_calls.py"
    script.write_text((SCRIPTS / "callscorer" / "export_calls.py").read_text(encoding="utf-8"), encoding="utf-8")
    p = subprocess.run([sys.executable, "-I", str(script), "--hermes-home", str(tmp_path / "home"), "--all-profiles", "--out", str(tmp_path / "e.sqlite")],
                       capture_output=True, text=True, cwd=tmp_path)
    assert p.returncode == 0, p.stderr
    assert (tmp_path / "e-trader.sqlite").exists() and "telegram" in p.stdout


def test_no_network_no_prices():
    for n in ("extract", "parse_text", "export_calls"):
        src = (SCRIPTS / "callscorer" / f"{n}.py").read_text(encoding="utf-8")
        assert not re.search(r"^\s*(?:import|from)\s+(?:\S*prices|urllib|requests|socket|http|pandas|numpy)", src, re.M)


def test_file_time_prefers_evidence():
    assert file_time("2026-07-01_12-00-00.md", 1782900000 + 5, None, []) == (1782900000000, True)      # 10:00 UTC, UTC+2
    assert file_time("2026-07-01_12-00-00.md", None, None, [])[1] is False
