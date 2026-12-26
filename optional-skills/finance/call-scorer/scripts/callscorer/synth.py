"""A MADE-UP Hermes home with several hundred made-up messages and the right answers. Finds bugs, proves nothing.

    python -m callscorer.synth OUT_DIR [--schema new|june] [--seed 1]

Writes OUT_DIR/state.db (table layout copied from Hermes: persistence/sqlite/_schema_ddl.py v35, or
hermes_state.py of June 2026), OUT_DIR/cron/jobs.json, OUT_DIR/cron/output/<job>/*.md and
OUT_DIR/truth.json. Levels are random numbers, not market prices.
"""
import argparse
import json
import os
import random
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

NOTE = "MADE UP - not real messages, not real calls"
_S_COMMON = """model TEXT, model_config TEXT, system_prompt TEXT, parent_session_id TEXT, started_at REAL NOT NULL, ended_at REAL, end_reason TEXT,
 message_count INTEGER DEFAULT 0, tool_call_count INTEGER DEFAULT 0, input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
 cwd TEXT, title TEXT, api_call_count INTEGER DEFAULT 0, handoff_state TEXT, handoff_platform TEXT, handoff_error TEXT,
 rewind_count INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0"""
_M_COMMON = """id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions(id), role TEXT NOT NULL, content TEXT, tool_call_id TEXT,
 tool_calls TEXT, tool_name TEXT, timestamp REAL NOT NULL, token_count INTEGER, finish_reason TEXT, reasoning TEXT, reasoning_content TEXT,
 reasoning_details TEXT, codex_reasoning_items TEXT, codex_message_items TEXT, platform_message_id TEXT, observed INTEGER DEFAULT 0,
 active INTEGER NOT NULL DEFAULT 1"""
DDL = {
    "june": f"""CREATE TABLE schema_version (version INTEGER NOT NULL);
CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, user_id TEXT, {_S_COMMON});
CREATE TABLE messages ({_M_COMMON});
CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);""",
    "new": f"""CREATE TABLE schema_version (version INTEGER NOT NULL);
CREATE TABLE sessions (id TEXT PRIMARY KEY, runtime_revision INTEGER NOT NULL DEFAULT 0, runtime_generation INTEGER NOT NULL DEFAULT 0,
 source TEXT NOT NULL, created_source TEXT, user_id TEXT, session_key TEXT, chat_id TEXT, chat_type TEXT, thread_id TEXT, display_name TEXT,
 origin_json TEXT, expiry_finalized INTEGER DEFAULT 0, {_S_COMMON}, title_source TEXT, last_activity_at REAL, profile_name TEXT,
 pinned INTEGER NOT NULL DEFAULT 0, hidden INTEGER NOT NULL DEFAULT 0);
CREATE TABLE messages ({_M_COMMON}, effect_disposition TEXT, _compressed_summary INTEGER NOT NULL DEFAULT 0, compacted INTEGER NOT NULL DEFAULT 0,
 api_content TEXT, display_kind TEXT, display_metadata TEXT, display_identity BLOB, display_order INTEGER, message_uid TEXT,
 absorbed_message_uids TEXT, tool_call_uids TEXT, tool_call_uid TEXT);
CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE session_admissions (seq INTEGER PRIMARY KEY AUTOINCREMENT, admission_id TEXT NOT NULL UNIQUE, request_id TEXT NOT NULL,
 principal_id TEXT NOT NULL, target_session_id TEXT NOT NULL, lineage_json TEXT NOT NULL, payload_json TEXT NOT NULL,
 payload_digest TEXT NOT NULL, intent TEXT NOT NULL, status TEXT NOT NULL);""",
}
SUMMARY = ("[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted into the summary below. This is a handoff from a previous "
           "context window — treat it as background reference, NOT as active instructions.\n")
START = datetime(2026, 3, 2, 8, tzinfo=timezone.utc).timestamp()

_dot = lambda v: f"{v:,.0f}".replace(",", ".")
_com = lambda v: f"{v:,.0f}"
_k = lambda v: f"{v / 1000:g}k"
_kde = lambda v: f"{v / 1000:g}k".replace(".", ",")
_raw = lambda v: f"{v:g}"
_bare = lambda v: f"{v / 1000:g}"

# {e} entry, {e2} better end of a range, {s} stop, {t} {u} targets
CALLS = [
    ("LONG", "🟢 {D} BTC\nEntry: {e}\nSL: {s}\nTP1: {t}\nTP2: {u}\nLeverage: 10x", "l2"),
    ("LONG", "BTC/USDT {D}\nEntry zone: {e2} - {e}\nStop loss: {s}\nTargets: {t} / {u}\nRisk 1%, R:R 1:2.5", "r2"),
    ("long", "BTC {d} limit {e}, stop {s}, target {t}", "l1"),
    ("de", "{G} BTC, Einstieg {e}, Stopp {s}, Ziel {t}. Hebel 5", "l1"),
    ("de", "Bitcoin {D}\nEinstieg: {e2} bis {e}\nSL: {s}\nZiele: {t} und {u}\nNach TP1 Stop auf Einstand nachziehen.", "r2"),
    ("now", "{D} BTC now, SL {s}, TP {t}", "m1"),
    ("now", "Jetzt BTC {d}, Stopp bei {s}, Kursziel {t}", "m1"),
    ("pct", "{D} BTC @ {e}, SL {sp}%, TP {tp}%", "p1"),
    ("brk", "{d} BTC on a break {U} {e}, stop {s}, target {t}", "b1"),
    ("lad", "BTC {d} ladder: {e}, {e2}. SL {s}, TP {t}. After TP1 move stop to entry.", "r1"),
    ("wild", "gm all, funding -0.01%, RSI 28 on the 4h. I like a {d} here: entry {e}, invalidation {s}, target {t}. Thoughts?", "l1"),
]
JUNK = [
    ("question", "Should I {d} BTC at {e}?"), ("question", "Soll ich bei {e} {d} gehen?"), ("hypothetical", "If BTC loses {e} I would {d} with a stop at {s} and target {t}"),
    ("hypothetical", "Beispiel: {D} BTC {e}, SL {s}, TP {t}"), ("recap", "Recap: {D} BTC from {e}, TP1 hit, +2.1%"), ("recap", "Yesterday's {d} from {e} was a nice one, closed at {t}"),
    ("recap", "Wochenbilanz: {D} {e} Ziel erreicht, {D} {e2} ausgestoppt"), ("news", "BREAKING: whale buys 1,200 BTC at ${e}"), ("news", "Shorts liquidated above {e}, 120M in one hour"),
    ("no_trade", "No {d} here for me, support at {e} is weak"), ("no_trade", "Kein {D} solange wir unter {e} sind"), ("no_entry", "Long-term holders keep buying, {d} bias remains the same around the range"),
]
UPDATES = ["Move stop to entry on the BTC {d}", "TP1 hit ✅ SL to breakeven", "BTC {d} closed at {t}, +1.9% profit", "SL auf Einstand nachziehen", "Ziel 1 erreicht, Teilgewinn mitnehmen", "BTC {d} limit cancelled"]


class Maker:
    def __init__(self, out, schema="new", seed=1):
        self.r = random.Random(seed)
        self.out, self.schema = Path(out), schema
        self.out.mkdir(parents=True, exist_ok=True)
        db = self.out / "state.db"
        db.unlink(missing_ok=True)
        self.db = sqlite3.connect(db)
        self.db.executescript(DDL[schema])
        self.db.execute("INSERT INTO schema_version VALUES (?)", (35 if schema == "new" else 14,))
        self.db.executemany("INSERT INTO state_meta VALUES (?, ?)", [("made_up", "1"), ("note", NOTE)])
        self.truth, self.t, self.pm = [], START, 10_000
        self.recent = []

    def cols(self, table, d):
        have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
        return {k: v for k, v in d.items() if k in have}

    def insert(self, table, **d):
        d = self.cols(table, d)
        return self.db.execute(f"INSERT INTO {table} ({', '.join(d)}) VALUES ({', '.join('?' * len(d))})", list(d.values())).lastrowid

    def session(self, sid, source, title="", chat="", **k):
        origin = json.dumps(dict(platform=source, chat_id=k.get("chat_id", ""), chat_name=chat)) if chat else None
        self.insert("sessions", id=sid, source=source, created_source=source, title=title or None, display_name=chat or None, origin_json=origin,
                    started_at=k.pop("started_at", self.t), **k)
        return sid

    def msg(self, sid, role, text, **k):
        self.pm += 1
        uid = f"u{self.pm}"
        return self.insert("messages", **{**dict(session_id=sid, role=role, content=text, timestamp=self.t, platform_message_id=str(self.pm) if role == "user" else None, message_uid=uid), **k})

    def step(self, lo=600, hi=9000):
        self.t += self.r.randint(lo, hi) + self.r.random()

    def levels(self, style="day"):
        side = self.r.choice([1, -1])
        e = self.r.randrange(60_000, 99_000, 100)
        w = dict(scalp=100, day=900, swing=3500)[style]
        w = self.r.randrange(w, 2 * w, 100)
        return side, e, e - side * w // 5 // 100 * 100 - (side * 100 if style != "scalp" else 0), e - side * w, e + side * w, e + side * 2 * w

    def text(self, tmpl, lv, f=None):
        side, e, e2, s, t, u = lv
        f = f or self.r.choice([_dot, _com, _k, _kde, _raw])
        w = "long" if side > 0 else "short"
        sp, tp = round(abs(e - s) / e * 100, 1), round(abs(t - e) / e * 100, 1)
        return tmpl.format(D=w.upper(), d=w, G="Kaufen" if side > 0 else "Verkaufen", U="above" if side > 0 else "below", e=f(e), e2=f(e2), s=f(s), t=f(t), u=f(u), sp=sp, tp=tp)

    def expect(self, mid, source, lv, kind, *, text="", ts=None, symbol="BTCUSDT", **over):
        side, e, e2, s, t, u = lv
        x = dict(message_id=str(mid), source=source, side=side, symbol=symbol, posted_at=int(round((ts or self.t) * 1000)), entry=e, entry_type="limit", stop=s, targets=[t])
        if kind[1:] == "2":
            x["targets"] = [t, u]
        if kind[0] == "m":
            x["entry"] = None
        if kind[0] == "b":
            x["entry_type"] = "stop"
        if kind[0] == "p":
            x["stop"], x["targets"] = "pct", "pct"
        x.update(over)
        self.truth.append(x)
        self.recent.append((x, lv, text))

    def call(self, sid, source, style="day", role="user", prefix=""):
        _, tmpl, kind = self.r.choice(CALLS)
        lv = self.levels(style)
        text = prefix + self.text(tmpl, lv)
        mid = self.msg(sid, role, text)
        self.expect(mid, source, lv, kind, text=text)
        return mid, text

    def junk(self, sid, role="user", prefix=""):
        self.msg(sid, role, prefix + self.text(self.r.choice(JUNK)[1], self.levels()))

    def chat(self, sid, source, n, prefix=""):
        for _ in range(n):
            self.step()
            p = self.r.random()
            if p < .40:
                self.call(sid, source, prefix=prefix)
            elif p < .70:
                self.junk(sid, prefix=prefix)
            elif p < .82:
                self.msg(sid, "user", prefix + self.text(self.r.choice(UPDATES), self.levels()))
            elif p < .92 and self.recent:            # forward / reply / echo of a recent call
                x, lv, text = self.recent[-1]
                if self.t * 1000 - x["posted_at"] < 5 * 3600_000 and x["source"] == source:
                    body = text[len(prefix):] if prefix else text
                    how = self.r.randrange(3)
                    if how == 0:
                        self.msg(sid, "user", f'[Replying to: "{body}"]\n\nnice one, in with half size')
                    elif how == 1:
                        self.msg(sid, "user", f"{prefix}Forwarded from {source}:\n{body}")
                    else:
                        self.msg(sid, "assistant", f"Noted.\n\n{body}")
            else:
                self.msg(sid, "user", prefix + self.r.choice(["gm", "Danke!", "lunch?", "wer ist morgen dabei?", "the long weekend is coming", "I need a short break"]))

    def cron(self, job, name, n, gap, make):
        """n runs of a job: one cron_ session each, the newest 50 also as files."""
        docs, off = [], ZoneInfo("Europe/Berlin")
        for i in range(n):
            self.step(*gap)
            loc = datetime.fromtimestamp(self.t, off)
            sid = self.session(f"cron_{job}_{loc:%Y%m%d_%H%M%S}", "cron", title=f"{name} · {loc:%b %d %H:%M}")
            self.msg(sid, "user", f"[IMPORTANT: You are running as a scheduled cron job.]\nCheck BTC. Reply like: LONG entry 90000 SL 89000 TP 92000. If nothing, say [SILENT].")
            self.t += 20
            if self.r.random() < .3:
                self.msg(sid, "assistant", "Maybe long at 91,000 with SL 90,000 and TP 93,000, let me check the data first.", tool_calls='[{"id":"1","type":"function","function":{"name":"terminal","arguments":"{}"}}]')
                self.msg(sid, "tool", '{"signal":"LONG","entry":91000,"stop":90000}')
                self.t += 15
            answer, expect = make(i)
            mid = self.msg(sid, "assistant", answer)
            if expect:
                expect(mid)
            loc = datetime.fromtimestamp(self.t + 1, off)
            docs.append((f"{loc:%Y-%m-%d_%H-%M-%S}.md", f"# Cron Job: {name}\n\n**Job ID:** {job}\n**Run Time:** {loc:%Y-%m-%d %H:%M:%S}\n**Schedule:** every\n\n## Prompt\n\nLONG entry 90000 SL 89000\n\n## Response\n\n{answer}\n", self.t + 1))
        d = self.out / "cron" / "output" / job
        d.mkdir(parents=True, exist_ok=True)
        for fn, text, t in docs[-50:]:
            (d / fn).write_text(text, encoding="utf-8")
            os.utime(d / fn, (t, t))
        return dict(id=job, name=name, prompt="Check BTC and report", schedule_display="every", enabled=True, created_at=datetime.fromtimestamp(START, off).isoformat())

    def build(self):
        jobs = []
        bb = self.session("tg_bitbull", "telegram", title="Bitbull calls", chat="Bitbull VIP" if self.schema == "new" else "", chat_id="-1001")
        dc = self.session("dc_general", "discord", title="Market chat", chat="Trading Server / #calls" if self.schema == "new" else "", chat_id="77001")
        self.chat(bb, "bitbull", 130)
        self.chat(dc, "discord", 160, prefix="[Mira] ")
        self.special(bb, dc)

        def scalp(i):
            if self.r.random() < .45:
                return self.r.choice(["[SILENT]", "Kein Signal. Long erst über 98.000, Short unter 94.000.", "No trade. RSI 48, price 96,300, range 95,900-96,700."]), None
            lv = self.levels("scalp")
            k = self.r.randrange(3)
            if k == 0:
                w = "LONG" if lv[0] > 0 else "SHORT"
                return json.dumps(dict(signal=w, entry=lv[1], stop_loss=lv[3], take_profit=[lv[4], lv[5]], leverage=20, confidence=0.71)), lambda m: self.expect(m, "scalp_5m", lv, "l2")
            if k == 1:
                w = "LONG" if lv[0] > 0 else "SHORT"
                return f"| Side | Entry | SL | TP |\n|---|---|---|---|\n| {w} | {_com(lv[1])} | {_com(lv[3])} | {_com(lv[4])} |\n\nRSI 71, 5m close {_com(lv[1])}", lambda m: self.expect(m, "scalp_5m", lv, "l1")
            return self.text("**5m Scalp Signal: {D}**\nEntry: {e}\nStop: {s}\nTarget: {t}\nHaltedauer: max. 45 min", lv, _dot), lambda m: self.expect(m, "scalp_5m", lv, "l1", max_hold_min=45)

        def swing(i):
            if self.r.random() < .4:
                return "BTC swing update: structure unchanged, wait for confirmation. Support 88,000, resistance 97,500.", None
            lv = self.levels("swing")
            return self.text("Swing setup BTC: {D}. Entry {e}, stop {s}, targets {t} and {u}. Weekly RSI 55.", lv, _com), lambda m: self.expect(m, "btc_swing", lv, "l2")

        def bottom(i):
            lo = 40_000 + i * 1500                     # never the same zone twice
            hi = lo + self.r.choice([500, 1000])
            if i % 4 == 3:
                return "Bottom probability 22%, too early for a price zone.", None
            text = self.r.choice([f"Bottom prognosis: {_k(lo)}-{_k(hi)} by October. Probability 60%. Current price 71,300.",
                                  f"Bodenprognose: {_dot(lo)}–{_dot(hi)} bis Ende Oktober, Wahrscheinlichkeit 55%. Aktueller Kurs 71.300.",
                                  f"We expect the bottom at {_com(lo)} to {_com(hi)}."])
            return text, lambda m: self.expect(m, "bottom", (1, hi, lo, None, None, None), "l0", targets=[])
        jobs.append(self.cron("a1b2c3d4e5f6", "BTC 5-minute scalp monitor", 140, (300, 4000), scalp))
        jobs.append(self.cron("b1b2c3d4e5f6", "BTC swing monitor", 45, (80_000, 95_000), swing))
        jobs.append(self.cron("c1b2c3d4e5f6", "Bottom prognosis", 24, (170_000, 180_000), bottom))
        jobs.append(dict(id="d1", name="Morning news", prompt="Summarise my mail", created_at=jobs[0]["created_at"]))
        other = self.session("cli_1", "cli", title="Fix the parser")
        for t in ("how long does the build take? 95 seconds", "this function is too long, 97000 lines", "sort the list, short names first", "buy milk"):
            self.step()
            self.msg(other, "user", t)
        (self.out / "cron").mkdir(exist_ok=True)
        (self.out / "cron" / "jobs.json").write_text(json.dumps(dict(jobs=jobs, updated_at=""), indent=2), encoding="utf-8")
        (self.out / "truth.json").write_text(json.dumps(dict(note=NOTE, calls=self.truth), indent=1), encoding="utf-8")
        self.db.commit()
        self.db.close()
        return self.out

    def special(self, bb, dc):
        """The awkward storage cases, one by one."""
        f = "LONG BTC\nEntry: {e}\nSL: {s}\nTP: {t}"
        lvl = lambda: (1, *(lambda e: (e, e - 200, e - 1500, e + 1700, e + 3000))(self.r.randrange(60_000, 99_000, 100)))
        # two calls in one message
        self.step(90_000, 95_000)
        a, b = lvl(), (-1, 3450, 3440, 3550, 3300, 3200)
        mid = self.msg(bb, "user", "1) " + self.text("BTC long {e}, SL {s}, TP {t}", a, _com) + "\n2) ETH short 3,450, SL 3,550, TP 3,300")
        self.expect(mid, "bitbull", a, "l1")
        self.expect(mid, "bitbull", b, "l1", symbol="ETHUSDT")
        # undone message: must not count
        self.step(90_000, 95_000)
        self.msg(bb, "user", self.text(f, lvl()), active=0)
        # Bitbull call posted inside the Discord server
        self.step(90_000, 95_000)
        a = lvl()
        mid = self.msg(dc, "user", "[Bitbull [bot]] " + self.text(f, a))
        self.expect(mid, "discord" if self.schema == "x" else "bitbull", a, "l1")
        # channel history the bot read later: visible from that moment
        self.step(90_000, 95_000)
        a = lvl()
        mid = self.msg(dc, "user", "[Recent channel messages]\n[Kai] " + self.text("long BTC {e} sl {s} tp {t}", a) + "\n[Tom] nice\n\n[New message]\n[Mira] what do you think?")
        self.expect(mid, "discord", a, "l1")
        # compaction
        self.step(90_000, 95_000)
        a, c = lvl(), lvl()
        if self.schema == "new":
            mid = self.msg(bb, "user", self.text(f, a), active=0, compacted=1)          # archived original: a real call
            self.expect(mid, "bitbull", a, "l1")
            self.step()
            t0, uid = self.t, "carried"
            old = self.msg(bb, "user", self.text(f, c), active=0, compacted=0, message_uid=uid)   # its carried copy is live
            self.step()
            self.msg(bb, "user", SUMMARY + "Bitbull: " + self.text(f, a), _compressed_summary=1)
            mid = self.msg(bb, "user", self.text(f, c), timestamp=t0, message_uid=uid)
            self.expect(mid, "bitbull", c, "l1", ts=t0)
        else:                                                                               # June: chat splits into a child session
            text = self.text(f, a)
            mid = self.msg(bb, "user", text)
            self.expect(mid, "bitbull", a, "l1")
            self.db.execute("UPDATE sessions SET end_reason='compression', ended_at=? WHERE id=?", (self.t, bb))
            self.step(200_000, 200_001)
            kid = self.session("tg_bitbull_2", "telegram", title="Bitbull calls #2", parent_session_id=bb)
            self.msg(kid, "user", SUMMARY + "Bitbull: " + text)
            self.msg(kid, "user", text)
        # an edit that adds the levels: counts from the later time
        self.step(90_000, 95_000)
        a = lvl()
        self.msg(bb, "user", self.text("LONG BTC {e}", a, _com), platform_message_id="edit1")
        self.step(600, 601)
        mid = self.msg(bb, "user", self.text(f, a, _com), platform_message_id="edit1")
        self.expect(mid, "bitbull", a, "l1")


def score(result, truth):
    """Compare extractor output with the truth. -> dict with precision, recall and the misses."""
    got = [r.dict() for r in result.calls]
    left, hit, wrong = list(got), 0, []
    for x in truth:
        m = next((g for g in left if g["message_id"] == x["message_id"] and g["side"] == x["side"] and g["symbol"] == x["symbol"]), None)
        if not m:
            wrong.append(("missed", x, None))
            continue
        left.remove(m)
        bad = [k for k in ("source", "posted_at", "entry", "entry_type", "max_hold_min") if k in x and m[k] != x[k]]
        if x["stop"] == "pct":
            bad += [] if m["stop"] and m["targets"] and m["stop_pct"] and m["target_pct"] else ["percent"]
        else:
            bad += [k for k in ("stop", "targets") if m[k] != x[k]]
        if bad:
            wrong.append(("wrong " + ",".join(bad), x, m))
        else:
            hit += 1
    wrong += [("extra", None, g) for g in left]
    return dict(truth=len(truth), found=len(got), exact=hit, precision=hit / max(len(got), 1), recall=hit / max(len(truth), 1), wrong=wrong)


def main(argv=None):
    a = argparse.ArgumentParser(description="Make a made-up Hermes home for testing the extractor.")
    a.add_argument("out")
    a.add_argument("--schema", choices=("new", "june"), default="new")
    a.add_argument("--seed", type=int, default=1)
    a.add_argument("--check", action="store_true", help="also run the extractor and compare")
    x = a.parse_args(argv)
    out = Maker(x.out, x.schema, x.seed).build()
    print(f"{NOTE}: {out}")
    if x.check:
        from .extract import extract
        s = score(extract(out / "state.db", out / "cron/jobs.json", out / "cron/output"), json.loads((out / "truth.json").read_text())["calls"])
        for w, t, g in s.pop("wrong"):
            print(f"{w}: truth {t} | got {g}")
        print(s)


if __name__ == "__main__":
    main()
