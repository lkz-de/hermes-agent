"""Read trading calls out of a COPY of a Hermes message database. Read-only, offline, repeatable.

    python -m callscorer.extract calls-export.sqlite --out result/
    python -m callscorer.extract state-copy.db --jobs jobs.json --cron-output output/ --tz Europe/Berlin --out result/

Every candidate ends as a call or as a reject with a reason; the numbers are asserted to add up.

Which rows are read (checked against the Hermes source, persistence/sqlite/conversation/_store/messages.py):
- active=1: live. active=0, compacted=1: archived ORIGINALS of a compacted chat, so they are read.
- active=0, compacted=0: undone by the user, or the older copy of a row that was carried over. Not read.
- _compressed_summary=1, or (June schema, no such column) text starting with a known compaction header:
  a summary written by the model. Not read.
The same call seen again (carried copy, forward, quote, cron file of the same run) is counted once, at
the earliest time it was visible.

No hindsight: messages are handled strictly in time order, each one parsed on its own text. A later
message can only become a follow-up event, a duplicate, or (when it is an edit of the same message that
adds the levels) replace the call at the LATER time. No price data is imported here.
"""
import argparse
import csv
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import dataclass, field, asdict, fields as dc_fields
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from .engine import Call
except ImportError:                      # numpy missing: same fields, so reading works without it
    @dataclass
    class Call:
        id: str
        source: str
        posted_at: int
        side: int
        symbol: str = "BTCUSDT"
        entry: float = math.nan
        stop: float = math.nan
        targets: list = field(default_factory=list)
        max_hold_min: int = 1440
        entry_valid_min: int = 1440
        made_up: bool = False
        entry_type: str = "limit"
from .parse_text import parse_message, COINS

SOURCES = ("bitbull", "discord", "scalp_5m", "btc_swing", "bottom")

# FROZEN before any real message was seen. (max_hold_min, entry_valid_min) used when the text names no
# time. No stop and no target is ever invented. A call that names a time keeps its own.
POLICY = {
    "scalp_5m": (60, 60),
    "bitbull": (1440, 1440),
    "discord": (1440, 1440),
    "btc_swing": (14 * 1440, 14 * 1440),
    # A bottom prognosis is a limit buy at the upper end of the zone. It waits until the end of the period
    # the text names (at most 365 days, 90 if it names none) and is held 90 days after it fills.
    "bottom": (90 * 1440, 90 * 1440),
}
DUP_MIN = 6 * 60            # the same levels again within max(hold, 6 h; scalps 2 h) are the same call
MAX_TEXT = 20_000
_KNOWN = {f.name for f in dc_fields(Call)}

SUMMARY_HEADS = ("[CONTEXT COMPACTION", "[CONTEXT SUMMARY]", "[PRIOR CONTEXT", "[Session Arc Summary", "[Your active task list", "[Planning state preserved")
SUMMARY_MARK = "COMPACTION SUMMARY BELOW]"

# flag text -> how unsure it makes us. Not listed = 0: a note, not a reason to look.
WEIGHT = [("stop or target is on the wrong side", 9), ("a set of levels but the source", 9), ("clear call, but the source", 9), ("conditional wording with a full", 8),
          ("reads like an update but also", 8), ("has a full set of levels", 8), ("a question that contains", 6), ("levels without a direction", 7),
          ("large percentage together", 7), ("a number far away", 7), ("could be read two ways", 6), ("number '", 6), ("written by the agent", 5), ("typed by a person", 6),
          ("tentative wording", 5), ("direction not written", 4), ("several coins", 6), ("several stops", 4), ("no level at all", 5), ("short statement", 4),
          ("bare direction word", 2), ("'now' in a longer", 3), ("worded as an open", 5), ("news wording", 4), ("'if price", 5), ("'X to Y'", 5), ("mentions a limit order", 6),
          ("coin not named", 3), ("may describe a chart", 5), ("very wide", 4), ("conditional bottom", 5), ("bottom text with", 3), ("no original", 6),
          ("time zone", 6), ("tool output", 5), ("undone message", 3), ("edit", 4), ("need the fill price", 1)]


@dataclass
class Record:
    """One candidate. `call` is set for calls; otherwise `reason` says why it is none."""
    id: str
    message_id: str
    source: str
    posted_at: int
    text: str
    call: Call = None
    code: str = ""
    reason: str = ""
    duplicate_of: str = ""
    stop_pct: float = None        # percent levels a market entry needs the fill price for
    target_pct: list = field(default_factory=list)
    price_in_text: float = None
    flags: list = field(default_factory=list)
    message: str = ""             # the whole message: a second reader must not see only a piece of it

    @property
    def unsure(self):
        return sum(max((w for k, w in WEIGHT if k in f), default=0) for f in self.flags)

    @property
    def needs_check(self):
        return self.unsure >= 2

    def dict(self):
        d = dict(id=self.id, message_id=self.message_id, source=self.source, posted_at=self.posted_at,
                 posted_utc=_iso(self.posted_at), text=self.text[:600], message=self.message, needs_check=self.needs_check, notes=self.flags)
        if self.call:
            c = self.call
            d.update(side=c.side, symbol=c.symbol, entry=_null(c.entry), entry_type=c.entry_type, stop=_null(c.stop),
                     targets=c.targets, max_hold_min=c.max_hold_min, entry_valid_min=c.entry_valid_min, made_up=c.made_up,
                     stop_pct=self.stop_pct, target_pct=self.target_pct, price_in_text=self.price_in_text)
        else:
            d.update(code=self.code, reason=self.reason, duplicate_of=self.duplicate_of or None)
        return d


@dataclass
class Result:
    calls: list
    rejects: list
    followups: list
    summary: dict

    @property
    def records(self):
        return self.calls + self.rejects

    def to_check(self, n=100):
        """The most uncertain ones, calls and rejects, at most n."""
        x = sorted((r for r in self.records if r.needs_check), key=lambda r: (-r.unsure, r.call is None, r.posted_at, r.id))
        seen, first, rest = {}, [], []
        for r in x:                      # at most 15 of one kind before the other kinds had their turn
            k = (r.source, r.code, re.sub(r"'[^']*'", "", " ".join(r.flags)))
            seen[k] = seen.get(k, 0) + 1
            (first if seen[k] <= 15 else rest).append(r)
        return (first + rest)[:n]


def _null(x):
    return None if x is None or x != x else x


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def load_calls(path):
    """calls.json -> [Call], ready for engine.replay. Extra keys the installed Call does not know are dropped."""
    out = []
    for d in json.loads(Path(path).read_text(encoding="utf-8")):
        k = {a: b for a, b in d.items() if a in _KNOWN}
        for n in ("entry", "stop"):
            k[n] = math.nan if k.get(n) is None else k[n]
        out.append(Call(**k))
    return out


def resolve_percent(call, stop_pct, target_pct, fill_price):
    """Turn 'stop 1.2%, target 2%' of a market call into prices once the fill price is known."""
    if stop_pct is not None and call.stop != call.stop:
        call.stop = fill_price * (1 - call.side * stop_pct / 100)
    if target_pct and not call.targets:
        call.targets = [fill_price * (1 + call.side * p / 100) for p in target_pct]
    return call


# ---------------------------------------------------------------- opening
def open_readonly(path):
    """Never creates or changes a file next to the database, not even SQLite's -shm."""
    path = Path(path).resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    wal, shm = Path(f"{path}-wal"), Path(f"{path}-shm")
    base = path.as_uri()
    if wal.exists() and wal.stat().st_size:
        if not shm.exists():             # leftover log without its index: opening it here would write one
            tmp = tempfile.TemporaryDirectory(prefix="callscorer-")
            for p in (path, wal):
                shutil.copy2(p, tmp.name)
            db = sqlite3.connect((Path(tmp.name) / path.name).as_uri() + "?mode=ro", uri=True, factory=_Conn)
            db.tmp = tmp
        else:
            db = sqlite3.connect(base + "?mode=ro", uri=True, factory=_Conn)
    else:
        db = sqlite3.connect(base + "?mode=ro&immutable=1", uri=True, factory=_Conn)
    db.execute("PRAGMA query_only=ON")
    db.row_factory = sqlite3.Row
    db.text_factory = lambda b: b.decode("utf-8", "replace")
    return db


class _Conn(sqlite3.Connection):
    tmp = None


def table_columns(db, table):
    return [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]


def message_text(content):
    """Hermes stores multi-part content as '\\0json:[...]' (hermes_state._encode_content)."""
    if content is None:
        return ""
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")
    content = str(content)
    if content.startswith("\x00json:"):
        try:
            v = json.loads(content[6:])
        except ValueError:
            return content[6:]
        parts = v if isinstance(v, list) else [v]
        return "\n".join(p if isinstance(p, str) else str(p.get("text") or "") for p in parts if isinstance(p, (str, dict)))
    return content


def to_ms(ts):
    if isinstance(ts, str):
        try:
            ts = float(ts)
        except ValueError:
            d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp() * 1000)
    ts = float(ts)
    return int(round(ts if ts > 1e11 else ts * 1000))


def _json(s, default):
    try:
        v = json.loads(s) if isinstance(s, str) and s else default
    except ValueError:
        return default
    return v if isinstance(v, type(default)) else default


def sent_texts(tool_calls):
    """Text the agent sent through a send_message-like tool; it is stored only in the tool arguments."""
    out = []
    for c in _json(tool_calls, []):
        fn = (c.get("function") or c) if isinstance(c, dict) else {}
        if isinstance(fn, dict) and re.search(r"send|post|publish|discord|telegram", str(fn.get("name", "")), re.I):
            a = fn.get("arguments")
            a = _json(a, {}) if isinstance(a, str) else a if isinstance(a, dict) else {}
            out += [str(a[k]) for k in ("message", "content", "text", "body", "caption") if isinstance(a.get(k), str)]
    return out


# ---------------------------------------------------------------- which signal does it belong to
def load_mapping(path=None):
    m = json.loads(Path(path or Path(__file__).with_name("sources.json")).read_text(encoding="utf-8"))["sources"]
    bad = set(m) - set(SOURCES)
    if bad:
        raise ValueError(f"unknown source names in mapping: {sorted(bad)}; allowed: {list(SOURCES)}")
    return m


class Mapper:
    def __init__(self, mapping):
        self.m = mapping
        self.names = {s: [re.compile(p, re.I) for p in v.get("names", [])] for s, v in mapping.items()}

    def by_name(self, text, only=None):
        if text:
            for s, ps in self.names.items():
                if (only is None or s in only) and any(p.search(str(text)) for p in ps):
                    return s
        return ""

    def by_id(self, key, *values):
        vals = {str(v) for v in values if v not in (None, "")}
        for s, v in self.m.items():
            if vals & {str(x) for x in v.get(key, [])}:
                return s
        return ""

    def tool_rows(self, source):
        return bool(self.m.get(source, {}).get("read_tool_rows"))

    def session(self, s, job):
        o = s["origin"]
        hit = (self.by_id("session_ids", s["id"]) or self.by_id("cron_job_ids", s["job_id"])
               or self.by_id("chat_ids", s["chat_id"], s["thread_id"], o.get("chat_id"), o.get("thread_id")))
        if hit:
            return hit
        if s["job_id"] or s["platform"] == "cron":
            return self.by_name(job.get("name")) or self.by_name(s["title"]) or self.by_name(str(job.get("prompt") or "")[:400])
        chat = " ".join(str(x) for x in (s["display_name"], o.get("chat_name"), o.get("chat_topic")) if x)
        # Session titles in a Discord chat are written by the model from the talk; only Bitbull is taken from them.
        plat = next((x for x, v in self.m.items() if s["platform"] in v.get("platforms", [])), "")
        return self.by_name(chat, None if not plat else set(self.m) - {"discord"}) or self.by_name(s["title"], {"bitbull"} if plat else None) or plat


# ---------------------------------------------------------------- reading rows
def read_sessions(db):
    cols = set(table_columns(db, "sessions"))
    want = [c for c in ("id", "source", "created_source", "title", "display_name", "chat_id", "chat_type", "thread_id", "session_key",
                        "origin_json", "parent_session_id", "started_at", "end_reason") if c in cols]
    out = {}
    for r in db.execute(f"SELECT {', '.join(want)} FROM sessions"):
        d = {c: r[c] for c in want}
        s = {k: d.get(k) or "" for k in ("id", "title", "display_name", "chat_id", "thread_id", "session_key", "parent_session_id", "end_reason")}
        s["platform"] = str(d.get("created_source") or d.get("source") or "").lower()
        if "cron" in (str(d.get("source")).lower(), s["platform"]) or s["id"].startswith("cron_"):
            s["platform"] = "cron"
        s["origin"] = _json(d.get("origin_json"), {})
        s["started_at"] = to_ms(d["started_at"]) if d.get("started_at") else 0
        m = re.match(r"cron_(.+?)_\d{8}_\d{6}", s["id"])
        s["job_id"] = m.group(1) if m else ""
        out[s["id"]] = s
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "session_jobs" in tables:                 # written by export_calls.py
        for r in db.execute("SELECT session_id, job_id FROM session_jobs"):
            if r[0] in out:
                out[r[0]]["job_id"], out[r[0]]["platform"] = str(r[1]), "cron"
    if "session_admissions" in tables:
        for r in db.execute("SELECT target_session_id, request_id FROM session_admissions WHERE request_id LIKE 'cron:%'"):
            s, p = out.get(r[0]), str(r[1]).split(":")
            if s and len(p) > 1 and not s["job_id"]:
                s["job_id"], s["platform"] = p[1], "cron"
    # A compressed chat goes on in a child session that has no chat fields of its own in older databases.
    for s in out.values():
        seen, p = {s["id"]}, out.get(s["parent_session_id"])
        while p and p["id"] not in seen:
            seen.add(p["id"])
            for k in ("chat_id", "thread_id", "display_name", "job_id", "title"):
                s[k] = s[k] or p[k]
            s["origin"] = s["origin"] or p["origin"]
            s["root"] = p["id"]
            if p["platform"] == "cron":
                s["platform"] = "cron"
            p = out.get(p["parent_session_id"])
        s.setdefault("root", s["id"])
    return out


@dataclass
class Msg:
    id: str
    ts: int
    order: int
    role: str
    text: str
    session: dict
    source: str
    skip: tuple = ()             # (code, reason, *flags) when the whole row must not be read
    pmid: str = ""
    uid: str = ""
    job_text: bool = False       # from a cron output file
    flags: list = field(default_factory=list)


def _edit_time(meta, ts):
    for k in ("edited_at", "edit_timestamp", "edited_timestamp", "edit_date", "last_edited_at"):
        if meta.get(k):
            try:
                return max(ts, to_ms(meta[k]))
            except (ValueError, TypeError):
                pass
    return ts


def read_messages(db, sessions, mapper, jobs):
    cols = set(table_columns(db, "messages"))
    need = {"id", "session_id", "role", "content", "timestamp"}
    if not need <= cols:
        raise ValueError(f"this is not a Hermes message database (messages table lacks {sorted(need - cols)})")
    opt = [c for c in ("active", "compacted", "_compressed_summary", "platform_message_id", "message_uid", "display_kind",
                       "display_metadata", "tool_calls", "observed") if c in cols]
    out, orphans = [], 0
    for r in db.execute(f"SELECT id, session_id, role, content, timestamp{''.join(', ' + c for c in opt)} FROM messages ORDER BY id"):
        o = {c: r[c] for c in opt}
        s = sessions.get(r["session_id"])
        if s is None:
            orphans += 1
            s = dict(id=r["session_id"], title="", display_name="", chat_id="", thread_id="", session_key="", parent_session_id="", end_reason="",
                     platform="", origin={}, started_at=0, job_id="", root=r["session_id"])
            sessions[s["id"]] = s
        if "mapped" not in s:
            s["mapped"] = mapper.session(s, jobs.get(s["job_id"], {}))
        text, role = message_text(r["content"]), str(r["role"])
        ts = _edit_time(_json(o.get("display_metadata"), {}), to_ms(r["timestamp"]))
        head = text.lstrip()
        skip = ()
        if o.get("_compressed_summary") or head.startswith(SUMMARY_HEADS) or SUMMARY_MARK in text:
            skip = ("summary", "a summary the agent wrote when it shortened the chat; the original messages are read instead")
        elif not (1 if o.get("active") is None else o["active"]) and not o.get("compacted"):
            skip = ("inactive", "undone, or an older copy of a row that was carried over; the live row counts", "undone message")
        elif role in ("system", "session_meta", "developer"):
            skip = ("system", "an internal instruction, not a message anyone posted")
        elif role == "tool":
            if not mapper.tool_rows(s["mapped"]):
                skip = ("tool", "raw tool output the agent read, not a message it posted (switch on read_tool_rows for this source if calls arrive this way)", *([] if s["platform"] == "cron" else ["tool output"]))
        elif role == "user" and s["platform"] == "cron":
            skip = ("prompt", "the job's own instructions, not its result")
        elif role == "user" and re.match(r"/\w", head):
            skip = ("prompt", "a command typed to the agent, not a call")
        elif role == "assistant" and s["platform"] == "cron" and _json(o.get("tool_calls"), []):
            skip = ("draft", "a working note the agent wrote before it was finished; it was never delivered")
        if s["platform"] == "cron" and role == "assistant" and not skip and _silent(text):
            skip = ("silent", "the job marked this run as silent, so nobody received it")
        base = dict(ts=ts, order=len(out), role=role, session=s, source=s["mapped"], pmid=str(o.get("platform_message_id") or ""), uid=str(o.get("message_uid") or ""))
        out.append(Msg(id=str(r["id"]), text=text, skip=skip, **base))
        if role == "assistant" and (o.get("active", 1) or o.get("compacted")):
            for i, x in enumerate(sent_texts(o.get("tool_calls")), 1):
                out.append(Msg(id=f"{r['id']}:sent{i}", text=x, **{**base, "pmid": "", "uid": ""}))
    return out, orphans


def _silent(text):
    ls = [x.strip().strip("*`").upper() for x in text.strip().splitlines() if x.strip()]
    return bool(ls) and bool({ls[0], ls[-1]} & {"[SILENT]", "SILENT", "NO_REPLY", "NO REPLY"})


# ---------------------------------------------------------------- cron files
def load_jobs(path):
    if not path:
        return {}
    d = json.loads(Path(path).read_text(encoding="utf-8-sig"), strict=False)
    return {str(j.get("id")): j for j in (d.get("jobs", []) if isinstance(d, dict) else d) if isinstance(j, dict)}


def cron_answer(doc):
    """The delivered part of a cron/output file (cron/scheduler_prompt.py, both layouts), or None."""
    if re.search(r"(?m)^\*\*Status:\*\* (?:silent|BLOCKED|script failed)", doc[:1500]) or "(FAILED)" in doc.split("\n", 1)[0]:
        return None
    m = re.search(r"(?m)^\*\*Prompt Characters:\*\* (\d+)\n## Prompt\n\n", doc)
    if m:
        doc = doc[m.end() + int(m.group(1)):]
        m = re.search(r"(?m)^\*\*Response Characters:\*\* \d+\n## Response\n\n", doc)
        return doc[m.end():].strip() if m else None
    if "## Response" in doc:
        return doc.rpartition("## Response")[2].strip()
    if "**Mode:** no_agent" in doc and "\n---\n" in doc:
        return doc.split("\n---\n", 1)[1].strip()
    return None


def _offsets(jobs):
    """[(UTC ms, offset)] from the ISO times Hermes writes into jobs.json."""
    out = []
    for j in jobs.values():
        for k in ("created_at", "last_run_at", "next_run_at", "paused_at"):
            try:
                d = datetime.fromisoformat(str(j.get(k)))
            except ValueError:
                continue
            if d.tzinfo:
                out.append((d.timestamp() * 1000, d.utcoffset()))
    return out


def file_time(name, mtime, tz, offsets):
    """File names carry local time without a zone. -> (ms UTC, sure). Best evidence first: the file's own
    change time when it agrees with the name to 2 minutes for some whole quarter-hour zone, then --tz,
    then the offset in jobs.json nearest in time. Otherwise UTC, marked unsure."""
    m = re.search(r"(\d{4})-(\d\d)-(\d\d)_(\d\d)-(\d\d)-(\d\d)", name)
    if not m:
        return (int(mtime * 1000), False) if mtime else (None, False)
    d = datetime(*map(int, m.groups()))
    naive = d.replace(tzinfo=timezone.utc).timestamp()
    if mtime:
        off = naive - mtime
        q = round(off / 900) * 900
        if abs(off - q) <= 120 and -12 * 3600 <= q <= 14 * 3600:
            return int((naive - q) * 1000), True
    if tz:
        return int(d.replace(tzinfo=tz).timestamp() * 1000), True
    if offsets:
        near = min(offsets, key=lambda x: abs(x[0] - naive * 1000))
        return int((naive - near[1].total_seconds()) * 1000), abs(near[0] - naive * 1000) < 14 * 86400_000
    return int(naive * 1000), False


# ---------------------------------------------------------------- one row -> the bodies it holds
_STAMP = re.compile(r"^\s*\[(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d{4}-\d\d-\d\d \d\d:\d\d:\d\d[^\]]*\]\s*")
_CRON_HEAD = re.compile(r"^\s*(?:\[Cron delivery: (?P<a>[^\]\n]*)\]|Cronjob Response: (?P<b>[^\n]*)(?:\n\(job_id: [^)\n]*\))?(?:\n-{3,})?)\s*\n?", re.I)
_TAG = re.compile(r"^\s*(?:\[unverified\]\s*)?\[([^\]\n:]{1,60})\]\s*:?\s*")
_FWD = re.compile(r"^\s*[\[(]?(?:forwarded(?: message)?(?: from)?|fwd|fw|weitergeleitet(?:e nachricht)?(?: von)?)\b[:\s]*(?P<who>[^\n\]:)]{0,60})[\]):]*\s*", re.I)
_REPLY = re.compile(r'\[Replying to[^"\n]*"(?P<q>.*?)"\]\s*', re.S)
_NOTE_TAGS = re.compile(r"^(?:new message|recent channel messages|context around|messages prefixed|important|system|note|image|voice|silent|x|\W)", re.I)


def bodies(text):
    """[(kind, author, body)] with kind post, forward, quote, cron or backfill."""
    out = []
    text = _STAMP.sub("", text)
    while _STAMP.match(text):
        text = _STAMP.sub("", text)
    if text.lstrip().startswith(("[Messages prefixed with", "[Context around", "[Recent channel messages]")) and "[New message]\n" in text:
        ctx, text = text.split("[New message]\n", 1)
        cur = None
        for ln in ctx.split("\n"):           # one message may span lines; each starts with [name]
            m = _TAG.match(ln)
            if ln.startswith(("[Messages prefixed", "[Context around", "[Recent channel")):
                cur = None
            elif m:
                cur = ["backfill", m.group(1), ln[m.end():]]
                out.append(cur)
            elif cur:
                cur[2] += "\n" + ln
        out = [tuple(x) for x in out]
    for m in _REPLY.finditer(text):
        out.append(("quote", "", m.group("q")))
    text = _REPLY.sub("", text)
    quoted = [ln.lstrip()[1:].strip() for ln in text.split("\n") if ln.lstrip().startswith(">")]
    if quoted:
        out.append(("quote", "", "\n".join(quoted)))
        text = "\n".join(ln for ln in text.split("\n") if not ln.lstrip().startswith(">"))
    kind, author = "post", ""
    m = _CRON_HEAD.match(text)
    if m:
        kind, author, text = "cron", m.group("a") or m.group("b") or "", text[m.end():]
        text = re.sub(r"\n+To stop or manage this job.*$", "", text, flags=re.S | re.I)
    else:
        m = _TAG.match(text)
        if m and not _NOTE_TAGS.match(m.group(1)) and m.group(1).upper() not in COINS and not re.search(r"\d|usdt|long|short|signal|update|edit", m.group(1), re.I):
            author, text = m.group(1), text[m.end():]
        m = _FWD.match(text)
        if m:
            kind, author, text = "forward", m.group("who").strip() or author, text[m.end():]
    if text.strip():
        out.append((kind, author, text))
    return out


_EDIT = re.compile(r"^\W*(?:edit(?:ed)?|bearbeitet|korrektur|correction|corrected|korrigiert)\b|\((?:edited|bearbeitet)[^)\n]{0,20}\)|\[(?:edited|bearbeitet)[^\]\n]{0,20}\]", re.I | re.M)
_EDIT_AT = re.compile(r"\b(?:edit(?:ed)?|bearbeitet)\b[^\d\n]{0,12}(\d{1,2}):(\d{2})(?:\s?(UTC|GMT|Z))?", re.I)
_LEAD = re.compile(r"^\W*([\w .\-]{2,30}?)\s*(?:[:|–—-]|\bsignal\b|\bcall\b|\balert\b|\bsays?\b|\bsagt\b)", re.I)


# ---------------------------------------------------------------- the pass over all messages
class Pass:
    def __init__(self, mapper, made_up):
        self.mapper, self.made_up = mapper, made_up
        self.calls, self.rejects, self.followups = [], [], []
        self.live = {}            # (symbol, side) -> [Record]
        self.by_pmid = {}
        self.texts = {}           # normalised text -> first message id
        self.n = {}
        self.candidates = 0
        self.rows_with, self.rows_without = 0, 0
        self.none_by_source = {}

    def source_of(self, msg, kind, author, body):
        s = msg.source
        named = self.mapper.by_name(author)
        if kind == "cron":
            return named or s
        if named and (not s or s == "discord" or kind == "forward"):
            return named
        if not s or s == "discord":
            m = _LEAD.match(body)
            lead = self.mapper.by_name(m.group(1) if m else "", {"bitbull"} if s else None)
            if lead:
                return lead
        if not s:
            return self.mapper.by_name(body[:80], {"bitbull"}) or ""
        return s

    def record(self, msg, source, text, **k):
        i = self.n[msg.id] = self.n.get(msg.id, 0) + 1
        self.candidates += 1
        return Record(id=f"{msg.id}#{i}", message_id=msg.id, source=source or "unknown", posted_at=msg.ts, text=text.strip(), flags=list(msg.flags), message=msg.text.strip(), **k)

    def reject(self, r, code, reason, *flags, dup=""):
        r.code, r.reason, r.duplicate_of, r.call = code, reason, dup, None
        r.flags += [f for f in flags if f not in r.flags]
        self.rejects.append(r)
        return r

    def handle(self, msg):
        before = self.candidates
        if msg.skip:
            code, reason, *flags = msg.skip
            ps = [p for p in parse_message(msg.text[:MAX_TEXT], msg.ts, "BTC", msg.source == "bottom") if p.trading or msg.source]
            if ps:
                r = self.record(msg, msg.source, msg.text[:600])
                self.reject(r, code, reason, *(flags if any(p.kind == "call" and len(p.levels) > 1 for p in ps) else []))
        else:
            for kind, author, body in bodies(msg.text):
                self.body(msg, kind, author, body)
        if self.candidates > before:
            self.rows_with += 1
        else:
            self.rows_without += 1
            k = msg.source or "unknown"
            self.none_by_source[k] = self.none_by_source.get(k, 0) + 1

    def body(self, msg, kind, author, body):
        source = self.source_of(msg, kind, author, body)
        ts = msg.ts
        edited = bool(_EDIT.search(body))
        note = []
        m = _EDIT_AT.search(body)
        if m and int(m[1]) < 24 and int(m[2]) < 60:
            d = datetime.fromtimestamp(ts / 1000, timezone.utc).replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
            late = int(d.timestamp() * 1000)
            if 0 < late - ts < 12 * 3600_000:
                ts = late
                note.append("edit time taken from the text" + ("" if m[3] else "; time zone assumed UTC"))
        if len(body) > MAX_TEXT:
            if parse_message(body[MAX_TEXT:2 * MAX_TEXT], ts):
                self.reject(self.record(msg, source, body[MAX_TEXT:MAX_TEXT + 600]), "too_long", f"only the first {MAX_TEXT} characters of a message are read; this is from the rest", "clear call, but the source text is too long")
            body = body[:MAX_TEXT]
        pieces = parse_message(body, ts, "BTC", source == "bottom")
        if not source:
            pieces = [p for p in pieces if p.trading]
        key = re.sub(r"\W+", " ", body.lower()).strip()
        for i, p in enumerate(pieces):
            r = self.record(msg, source, p.text)
            r.posted_at = ts
            r.flags += note + p.flags
            if p.kind != "call":
                self.reject(r, p.kind, p.reason)
                if p.event:
                    self.follow(r, p)
                continue
            self.call(msg, r, p, kind, edited, f"{key}|{i}")

    def last(self, source, symbol, side, ts):
        """Latest earlier call this can refer to."""
        xs = [r for (sym, sd), rs in self.live.items() for r in rs
              if r.source == source and (not symbol or sym == symbol) and (not side or sd == side)
              and ts - r.posted_at <= (r.call.max_hold_min + r.call.entry_valid_min) * 60_000]
        return max(xs, key=lambda r: r.posted_at, default=None)

    def follow(self, r, p, call=None):
        c = call or self.last(r.source, f"{p.coin}USDT" if p.coin else "", p.side, r.posted_at)
        self.followups.append(dict(message_id=r.message_id, posted_at=r.posted_at, source=r.source, event=p.event or "levels_added",
                                   value=_null(p.event_value), refers_to=c.id if c else None, text=r.text[:300]))

    def call(self, msg, r, p, kind, edited, key):
        src = r.source
        if src == "unknown":
            return self.reject(r, "unknown_source", "a call, but nothing says which signal it belongs to; add its chat or job id to sources.json",
                               *(["clear call, but the source is unknown"] if len(p.levels) > 1 else []))
        coin = p.coin
        if not coin:
            coin = "BTC"
            if src == "discord" or (p.levels and min(p.levels) < 5000):
                r.flags.append("coin not named: BTC assumed")
        elif coin != "BTC" and coin not in COINS.values():
            r.flags.append(f"coin not named in our list: {coin}")
        hold, valid = POLICY["bottom" if p.prognosis else src]
        hold, valid = p.hold or hold, p.valid or valid
        c = Call(id=r.id, source=src, posted_at=r.posted_at, side=p.side, symbol=f"{coin}USDT", entry=float(p.entry), stop=float(p.stop),
                 targets=[float(t) for t in p.targets], max_hold_min=int(hold), entry_valid_min=int(valid), made_up=self.made_up, entry_type=p.entry_type)
        r.call, r.stop_pct, r.target_pct, r.price_in_text = c, _null(p.stop_pct), p.target_pct, _null(p.ref)

        old = self.by_pmid.get((msg.session["platform"], msg.session["chat_id"] or msg.session["root"], msg.pmid)) if msg.pmid else None
        old = next((x for x in old or [] if x.call and x.call.side == c.side and x.call.symbol == c.symbol), None)
        same_id = old is not None
        dup, relation = (old, self.relation(old, r)) if old else self.find(r, p, kind, key, msg)
        if dup:
            if relation == "more" and (same_id or edited) and not (dup.call.stop == dup.call.stop or dup.call.targets or dup.stop_pct):
                # The levels became visible only with the edit: the call counts from the later time.
                self.calls.remove(dup)
                self.live[(dup.call.symbol, dup.call.side)].remove(dup)
                self.reject(dup, "edited", "first version of a message that was edited; the levels came with the edit, so the call counts from the later time", dup=r.id)
                r.flags.append("edit added the levels; later time used")
            elif relation == "more" or (relation == "other" and same_id):
                self.follow(r, p, dup)
                return self.reject(r, "update", "adds or changes levels of a call that was already posted; the first version counts", dup=dup.id)
            elif relation != "other":
                return self.reject(r, "duplicate", f"the same call as {dup.id}, seen again", dup=dup.id)
        if kind == "quote":
            return self.reject(r, "quote", "quotes an earlier message; a quote is not a new call", "quoted call with no original in the log")
        if msg.role == "assistant" and src in ("bitbull", "discord") and msg.session["platform"] != "cron" and kind == "post":
            r.flags.append("written by the agent itself in this chat, not by the channel")
        if msg.role == "user" and src in ("scalp_5m", "btc_swing", "bottom") and kind == "post":
            if len(p.levels) < 2 and not (p.prognosis and src == "bottom"):
                return self.reject(r, "person", "typed by a person in the monitor's chat, not sent by the monitor", "typed by a person")
            r.flags.append("typed by a person or forwarded into the monitor's chat")
        self.calls.append(r)
        self.live.setdefault((c.symbol, c.side), []).append(r)
        self.texts.setdefault(key, r)
        if msg.pmid:
            self.by_pmid.setdefault((msg.session["platform"], msg.session["chat_id"] or msg.session["root"], msg.pmid), []).append(r)

    @staticmethod
    def levels(r):
        c = r.call
        d = {("e",): c.entry, ("s",): c.stop, **{("t", i): t for i, t in enumerate(c.targets)}}
        if r.stop_pct and c.stop != c.stop:
            d[("sp",)] = r.stop_pct
        if r.target_pct and not c.targets:
            d.update({("tp", i): t for i, t in enumerate(r.target_pct)})
        return {k[0]: [v for q, v in d.items() if q[0] == k[0] and v == v] for k, v in d.items() if v == v}

    def relation(self, a, b):
        """b against the earlier a: same, less (b only repeats part of a), more (b adds levels), other."""
        near = lambda x, xs: any(abs(x - y) <= 5e-4 * abs(y) for y in xs)
        A, B = self.levels(a), self.levels(b)
        fa, fb = [v for x in A.values() for v in x], [v for x in B.values() for v in x]
        if a.price_in_text and not A.get("e"):
            fa.append(a.price_in_text)
        in_a = all(near(v, fa) for v in fb)
        in_b = all(near(v, fb) for x in A.values() for v in x)
        if in_a and in_b:
            return "same"
        if in_a:
            return "less"
        if in_b:
            return "more"
        return "other"

    def find(self, r, p, kind, key, msg):
        c, best = r.call, None
        rootseen = self.texts.get(key)
        if rootseen and rootseen.call and rootseen.call.side == c.side:
            # Copied rows of a chat that was split by compression may carry the time of the split.
            copied = msg.session["parent_session_id"] and msg.session["started_at"] and msg.ts - msg.session["started_at"] < 10_000 and msg.ts >= msg.session["started_at"] - 10_000
            if copied:
                return rootseen, "same"
        for o in reversed(self.live.get((c.symbol, c.side), [])):
            age = (r.posted_at - o.posted_at) / 60_000
            same_src = o.source == r.source
            window = max(o.call.max_hold_min, 1440 if not same_src else 120 if r.source == 'scalp_5m' else DUP_MIN, 7 * 1440 if kind in ("quote", "forward") else 0)
            if age > window:
                continue
            rel = self.relation(o, r)
            nb, na = sum(map(len, self.levels(r).values())), sum(map(len, self.levels(o).values()))
            if nb == 0 and rel in ("same", "less"):
                # "LONG BTC" again: the same alert only when it follows at once, or restates a call with levels
                if same_src and age <= (30 if na == 0 else 60):
                    return o, rel
                continue
            if rel == "same" and (same_src or nb >= 2 or kind in ("quote", "forward", "cron")):
                return o, rel
            if rel == "less" and (same_src or nb >= 2) and (nb >= 2 or age <= 1440):
                return o, rel
            if rel == "more" and same_src and na >= 1 and best is None and age <= 1440:
                best = (o, rel)
        return best or (None, "")


def extract(db_path, jobs_path=None, cron_output=None, mapping=None, tz=None, made_up=None):
    """The whole job. cron_output: folder with <job_id>/<time>.md. tz: IANA name of the Hermes machine."""
    db = open_readonly(db_path)
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        meta = dict(db.execute("SELECT key, value FROM export_meta").fetchall()) if "export_meta" in tables else {}
        if made_up is None:
            made_up = meta.get("made_up") == "1" or ("state_meta" in tables and bool(
                db.execute("SELECT 1 FROM state_meta WHERE key='made_up' AND value='1'").fetchone()))
        jobs = load_jobs(jobs_path)
        docs = []
        if "cron_jobs" in tables:
            jobs = {**{str(r[0]): _json(r[1], {}) for r in db.execute("SELECT job_id, job_json FROM cron_jobs")}, **jobs}
        if "cron_output" in tables:
            docs += [(str(r[0]), r[1], r[2], r[3]) for r in db.execute("SELECT job_id, file_name, mtime, content FROM cron_output")]
        if cron_output:
            have = {(j, n) for j, n, _, _ in docs}
            for f in sorted(Path(cron_output).glob("*/*.md")):
                if (f.parent.name, f.name) not in have:
                    docs.append((f.parent.name, f.name, f.stat().st_mtime, f.read_text(encoding="utf-8", errors="replace")))
        mapper = Mapper(mapping if isinstance(mapping, dict) else load_mapping(mapping))
        sessions = read_sessions(db)
        msgs, orphans = read_messages(db, sessions, mapper, jobs)
    finally:
        db.close()
    zone = None
    if tz or meta.get("timezone"):
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(tz or meta["timezone"])
    norm = lambda s: re.sub(r"\s+", " ", s).strip()
    in_db = {}
    for m in msgs:
        if m.session["platform"] == "cron" and m.role == "assistant" and not m.skip:
            in_db.setdefault((m.session["job_id"], norm(m.text)), m.id)
    offsets, empty_docs = _offsets(jobs), 0
    for job_id, name, mtime, doc in sorted(docs, key=lambda d: (d[0], d[1])):
        answer = cron_answer(doc)
        ts, sure = file_time(name, mtime, zone, offsets)
        if not answer or ts is None:
            empty_docs += 1
            continue
        job = jobs.get(job_id, {})
        s = dict(id=f"cron_{job_id}", title=str(job.get("name") or ""), display_name="", chat_id="", thread_id="", session_key="", parent_session_id="",
                 end_reason="", platform="cron", origin={}, started_at=0, job_id=job_id, root=f"cron_{job_id}")
        if not s["title"]:
            h = re.match(r"# Cron Job: (.+)", doc)
            s["title"] = h.group(1) if h else ""
        s["mapped"] = mapper.session(s, job)
        twin = in_db.get((job_id, norm(answer)))
        skip = ("duplicate", f"the saved file of a run that is already in the message database (message {twin})") if twin else \
               ("silent", "the job marked this run as silent, so nobody received it") if _silent(answer) else ()
        msgs.append(Msg(id=f"cron/output/{job_id}/{name}", ts=ts, order=len(msgs), role="assistant", text=answer, session=s, source=s["mapped"],
                        skip=skip, job_text=True, flags=[] if sure or twin else ["time zone of the file name is a guess"]))
    # an older copy of a carried row can only lend its earlier time to the live row with the same identity
    first = {}
    for m in msgs:
        if m.uid and m.role != "tool" and ":" not in m.id:
            first[m.uid] = min(first.get(m.uid, m.ts), m.ts)
    for m in msgs:
        if m.uid and not m.skip:
            m.ts = min(m.ts, first.get(m.uid, m.ts))
    run = Pass(mapper, bool(made_up))
    for m in sorted(msgs, key=lambda m: (m.ts, m.order)):
        run.handle(m)
    # ---- 100 % accounting
    ids = [r.id for r in run.calls + run.rejects]
    assert run.candidates == len(run.calls) + len(run.rejects), "a candidate was lost"
    assert len(set(ids)) == len(ids), "a candidate was counted twice"
    assert all(r.reason for r in run.rejects), "a reject has no reason"
    assert run.rows_with + run.rows_without == len(msgs), "a row was lost"
    count = lambda xs: dict(sorted(((k, xs.count(k)) for k in set(xs)), key=lambda x: (-x[1], x[0])))
    ts = [m.ts for m in msgs]
    summary = dict(made_up=bool(made_up), rows_read=len(msgs), rows_with_candidates=run.rows_with, rows_without_trading_words=run.rows_without,
                   rows_without_by_source=run.none_by_source, candidates=run.candidates, calls=len(run.calls), rejects=len(run.rejects),
                   calls_by_source=count([r.source for r in run.calls]), rejects_by_reason=count([r.code for r in run.rejects]),
                   rejects_by_source=count([r.source for r in run.rejects]), follow_up_events=len(run.followups),
                   needs_human_check=sum(r.needs_check for r in run.calls + run.rejects), sessions=len(sessions),
                   sessions_by_source=count([s.get("mapped") or f"none ({s['platform'] or 'missing'})" for s in sessions.values()]),
                   rows_whose_session_is_missing=orphans, cron_files=len(docs), cron_files_without_a_result=empty_docs,
                   first_message=_iso(min(ts)) if ts else None, last_message=_iso(max(ts)) if ts else None,
                   policy={k: dict(max_hold_min=a, entry_valid_min=b) for k, (a, b) in POLICY.items()})
    return Result(run.calls, run.rejects, run.followups, summary)


def write(res, out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    dump = lambda name, x: (out / name).write_text(json.dumps(x, indent=1, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    dump("calls.json", [r.dict() for r in res.calls])
    dump("rejects.json", [r.dict() for r in res.rejects])
    dump("followups.json", res.followups)
    dump("summary.json", res.summary)
    with open(out / "check.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["id", "utc", "source", "read as", "why unsure", "text", "your answer (right / wrong / fix)"])
        safe = lambda s: "'" + s if s[:1] in "=+-@" else s       # never a spreadsheet formula
        for r in res.to_check():
            c = r.call
            got = (f"{'LONG' if c.side > 0 else 'SHORT'} {c.symbol} entry {'market' if c.entry != c.entry else c.entry} {c.entry_type if c.entry == c.entry else ''} "
                   f"stop {_null(c.stop) or 'none'} targets {c.targets or 'none'}") if c else f"no call: {r.reason}"
            w.writerow([r.id, _iso(r.posted_at), r.source, got, "; ".join(r.flags), safe(r.text[:500]), ""])


def main(argv=None):
    a = argparse.ArgumentParser(description="Read trading calls from a copy of the Hermes message database (read-only).")
    a.add_argument("db", help="calls export made by export_calls.py, or a copy of state.db")
    a.add_argument("--jobs", help="cron/jobs.json")
    a.add_argument("--cron-output", help="cron/output folder")
    a.add_argument("--map", help="your edited sources.json")
    a.add_argument("--tz", help="time zone of the machine Hermes runs on, e.g. Europe/Berlin (only for cron files)")
    a.add_argument("--out", default="call-extract", help="folder for the results")
    x = a.parse_args(argv)
    res = extract(x.db, x.jobs, x.cron_output, x.map, x.tz)
    write(res, x.out)
    json.dump(res.summary, sys.stdout, indent=1, ensure_ascii=False)
    print(f"\nwritten to {os.path.abspath(x.out)}: calls.json, rejects.json, followups.json, check.csv, summary.json")


if __name__ == "__main__":
    main()
