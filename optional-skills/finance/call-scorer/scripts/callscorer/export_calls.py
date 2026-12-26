#!/usr/bin/env python3
"""Make a small, read-only copy of the trading messages in your Hermes database.

    python3 export_calls.py                      (default profile, writes hermes-calls-export.sqlite here)
    python3 export_calls.py --all-profiles
    python3 export_calls.py --profile trader --hermes-home /path/to/.hermes --out /some/where.sqlite

Runs on its own: plain Python 3.9+, nothing to install. It opens your database read-only, never writes
inside the Hermes folder, never uses the network, and prints exactly what it copied and what it left out.
Look at the result before you share it: it holds chat text.
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1"
SESSION_COLS = ("id", "source", "created_source", "title", "display_name", "chat_id", "chat_type", "thread_id", "parent_session_id",
                "started_at", "ended_at", "end_reason")
MESSAGE_COLS = ("id", "session_id", "role", "content", "timestamp", "platform_message_id", "observed", "_compressed_summary",
                "active", "compacted", "message_uid", "display_kind", "display_metadata", "tool_calls")
JOB_KEYS = ("id", "name", "prompt", "schedule", "schedule_display", "script", "no_agent", "enabled", "state", "created_at",
            "last_run_at", "next_run_at", "paused_at", "deliver", "timezone")

# Chats and jobs whose NAME says trading: everything the person or agent wrote in them is copied.
NAMES = re.compile(r"bit[\s_-]?bull|scalp|swing|bottom|boden|tiefpunkt|zyklustief|trad(?:e|ing)|signal|\bbtc|bitcoin|crypto|krypto|kurs|futures|\bperps?\b|"
                   r"\blong\b|\bshort\b|\b5[\s_-]?min|\blnm|ln\s?markets|binance|bybit", re.I)
# Everywhere else: only the messages that contain such words together with a number or a coin.
WORDS = re.compile(r"\blong|\bshort|\bbuy|\bsell|\bsold\b|\bbought\b|kauf|\bbottom|\bboden|tiefpunkt|\btiefs?t?(?:stand)?\b|zyklustief|cycle low|talsohle|"
                   r"\bsl\b|\bsl\d|\btps?\d?\b|\bstops?\b|stop[\s_-]?loss|\bstopp|take[\s_-]?profit|\btargets?\b|ziel|\bentr(?:y|ies)\b|einstieg|\bbull|\bbear|bärisch|"
                   r"\btrades?\b|\bposition|\bsignal|\bsetup|bit[\s_-]?bull|scalp|swing|ausgestoppt|liquidat", re.I)
COIN = re.compile(r"\b(?:btc|xbt|bitcoin|eth|ethereum|sol|solana|xrp|doge|ada|bnb|avax|link|ltc|dot)\b|usdt\b|[$#][A-Z]{2,6}\b", re.I)
CALL = re.compile(r"\b(?:long|short|buy|sell|kaufen|verkaufen)\b", re.I)
SENDER = re.compile(r"send|post|publish|discord|telegram", re.I)

SECRETS = [re.compile(p) for p in (
    r"(?<![A-Za-z0-9])(?:sk|pk|rk)[-_][A-Za-z0-9_\-.]{12,}",
    r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat|glpat|hf|r8|npm|pypi|xai|gsk|tvly|exa|pplx|fal|fc|ntn|nvapi|bb_live|dop_v1|doo_v1|lin_api|syt|mem0|brv)[-_][A-Za-z0-9_\-]{10,}",
    r"\bxox[a-z]-[A-Za-z0-9-]{10,}", r"\bxapp-\d-[A-Za-z0-9-]{10,}", r"\bAIza[A-Za-z0-9_\-]{30,}", r"\bya29\.[A-Za-z0-9_\-.]{20,}",
    r"\bGOCSPX-[A-Za-z0-9_-]{8,}", r"\bA(?:KIA|SIA)[A-Z0-9]{16}\b", r"\b\d{8,10}:[A-Za-z0-9_-]{35}(?![\w-])",       # AWS, Telegram bot
    r"\b[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,}",                                              # Discord bot
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)?",                                              # JWT
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
    r"\b(?:lnbc|lntb)[0-9a-z]{50,}\b", r"\b[xyzt]prv[1-9A-HJ-NP-Za-km-z]{50,}\b", r"\bnsec1[0-9a-z]{50,}\b",
    r"https://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\S+", r"https://hooks\.slack\.com/\S+",
    r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)", r"\b[0-9a-fA-F]{40,}\b",
    r"(?<![\w/+=.-])(?=[\w+/-]*[A-Z])(?=[\w+/-]*[a-z])(?=[\w+/-]*\d)[\w+/-]{40,}={0,2}(?![\w/+=-])")]
_IS = r"[\"']?\s*(?:[:=]|\bis\b|\bist\b|\blautet\b)\s*[\"']?"
NAMED_SECRETS = [re.compile(p) for p in (
    r"(?i)((?:api[\s_-]?(?:key|secret)|secret(?:[\s_-]?key)?|(?:access|refresh|auth|bot)[\s_-]?token|passw(?:or)?d|passwort|kennwort|passphrase|private[\s_-]?key)"
    + _IS + r")(?!\[secret)[^\s\"',;}{]{4,}",
    r"(?i)((?:seed(?:[\s_-]?(?:phrase|words))?|mnemonic|recovery phrase)" + _IS + r")(?:[a-z]{3,8}[ ,]+){11,23}[a-z]{3,8}",
    r"(?i)(\btoken" + _IS + r")(?=[^\s\"']*\d)[A-Za-z0-9_.\-]{16,}",          # not 'token: SOLUSDT'
    r"(?i)(\b(?:bearer|basic)\s+)(?=[^\s\"']*\d)[A-Za-z0-9._~+/=-]{12,}")]


def strip_secrets(text):
    """-> (text, how many were removed)"""
    if not isinstance(text, str) or not text:
        return text, 0
    n = 0
    for p in SECRETS:
        text, k = p.subn("[secret removed]", text)
        n += k
    for p in NAMED_SECRETS:
        text, k = p.subn(r"\1[secret removed]", text)
        n += k
    return text, n


def open_readonly(path):
    """Open without creating or changing any file next to the database, not even SQLite's -shm."""
    path = Path(path).resolve()
    wal, shm = Path(f"{path}-wal"), Path(f"{path}-shm")
    tmp = None
    if wal.exists() and wal.stat().st_size:
        if shm.exists():                 # Hermes is running: normal shared reading
            uri = path.as_uri() + "?mode=ro"
        else:                            # leftover log: reading in place would write an index, so use a copy
            tmp = tempfile.TemporaryDirectory(prefix="hermes-export-")
            for p in (path, wal):
                shutil.copy2(p, tmp.name)
            uri = (Path(tmp.name) / path.name).as_uri() + "?mode=ro"
    else:
        uri = path.as_uri() + "?mode=ro&immutable=1"
    db = sqlite3.connect(uri, uri=True, timeout=30)
    db.execute("PRAGMA query_only=ON")
    db.row_factory = sqlite3.Row
    db.text_factory = lambda b: b.decode("utf-8", "replace")
    return db, tmp


def is_trading_text(text):
    if not text:
        return False
    digit, coin = re.search(r"\d", text), COIN.search(text)
    return bool((WORDS.search(text) and (digit or coin)) or (coin and digit))


def as_text(v):
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else "" if v is None else str(v)


def _load(raw, default):
    try:
        v = json.loads(raw) if raw else default
    except (ValueError, TypeError):
        return default
    return v if isinstance(v, type(default)) else default


def small_origin(raw):
    """Chat name and ids only; no user names, no user ids."""
    o = _load(raw, {})
    return json.dumps({k: o[k] for k in ("platform", "chat_id", "chat_name", "chat_topic", "chat_type", "thread_id") if o.get(k)}, ensure_ascii=False)


def small_tool_calls(raw):
    """Keep text the agent SENT with a tool; of any other tool call only the fact that there was one."""
    out = []
    for c in _load(raw, []):
        fn = c.get("function", c) if isinstance(c, dict) else {}
        name = str(fn.get("name", "")) if isinstance(fn, dict) else ""
        out.append({"function": {"name": name, "arguments": fn.get("arguments")}} if SENDER.search(name) else {"function": {"name": "(left out)"}})
    return json.dumps(out, ensure_ascii=False)


def small_metadata(raw):
    keep = {k: v for k, v in _load(raw, {}).items() if "edit" in k.lower()}
    return json.dumps(keep) if keep else None


def read_timezone(home):
    """The one line 'timezone: Europe/Berlin' of config.yaml; nothing else of that file is used."""
    try:
        with open(home / "config.yaml", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"timezone:\s*[\"']?([A-Za-z_]+/[A-Za-z_/+-]+|UTC)[\"']?\s*(?:#.*)?$", line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return ""


def export(home, out, profile="default"):
    """Copy one profile. Returns the report as a dict."""
    home, out = Path(home).expanduser().resolve(), Path(out).expanduser().resolve()
    state = home / "state.db"
    if not state.is_file():
        raise SystemExit(f"No database found at {state}. Use --hermes-home to point at your Hermes folder.")
    for h in (home, Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser().resolve(), (Path.home() / ".hermes").resolve()):
        if h in out.parents:
            raise SystemExit(f"Refusing to write inside the Hermes folder ({h}). Choose another place with --out.")
    if out.exists():
        raise SystemExit(f"{out} already exists. Delete it or choose another name with --out.")

    jobs = {}
    jf = home / "cron" / "jobs.json"
    if jf.is_file():
        d = json.loads(jf.read_text(encoding="utf-8-sig", errors="replace"), strict=False)
        jobs = {str(j.get("id")): j for j in (d.get("jobs", []) if isinstance(d, dict) else d) if isinstance(j, dict)}
    trading_job = {i for i, j in jobs.items() if NAMES.search(f"{j.get('name') or ''} {j.get('script') or ''}") or is_trading_text(str(j.get("prompt") or ""))}

    secrets = 0

    def clean(v):
        nonlocal secrets
        v, n = strip_secrets(v)
        secrets += n
        return v

    src, tmp = open_readonly(state)
    partial = out.with_name(out.name + ".partial")
    partial.unlink(missing_ok=True)
    os.close(os.open(partial, os.O_CREAT | os.O_WRONLY, 0o600))      # chat text: readable by you alone
    dst = sqlite3.connect(partial)
    try:
        src.execute("BEGIN")                                         # one consistent view of a running Hermes
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        have_s = [r[1] for r in src.execute("PRAGMA table_info(sessions)")]
        have_m = [r[1] for r in src.execute("PRAGMA table_info(messages)")]
        if not {"id", "source"} <= set(have_s) or not {"id", "session_id", "role", "content", "timestamp"} <= set(have_m):
            raise SystemExit(f"{state} does not look like a Hermes database.")
        mc = [c for c in MESSAGE_COLS if c in have_m]
        sc = [c for c in (*SESSION_COLS, "origin_json") if c in have_s]
        dst.execute(f"CREATE TABLE sessions ({', '.join(c + (' TEXT PRIMARY KEY' if c == 'id' else '') for c in sc)})")
        dst.execute(f"CREATE TABLE messages ({', '.join(c + (' INTEGER PRIMARY KEY' if c == 'id' else '') for c in mc)})")
        dst.execute("CREATE TABLE cron_jobs (job_id TEXT PRIMARY KEY, job_json TEXT)")
        dst.execute("CREATE TABLE cron_output (job_id TEXT, file_name TEXT, mtime REAL, content TEXT)")
        dst.execute("CREATE TABLE session_jobs (session_id TEXT PRIMARY KEY, job_id TEXT)")
        dst.execute("CREATE TABLE export_meta (key TEXT PRIMARY KEY, value TEXT)")

        sessions, admitted = {}, {}
        if "session_admissions" in tables:
            for r in src.execute("SELECT target_session_id, request_id FROM session_admissions WHERE request_id LIKE 'cron:%'"):
                admitted[r[0]] = str(r[1]).split(":")[1]
        for r in src.execute(f"SELECT {', '.join(sc)} FROM sessions"):
            s = dict(r)
            m = re.match(r"cron_(.+?)_\d{8}_\d{6}", str(s["id"]))
            chat = small_origin(s.get("origin_json"))
            s["_named"] = bool((m.group(1) if m else admitted.get(s["id"])) in trading_job
                               or NAMES.search(" ".join(as_text(s.get(k)) for k in ("title", "display_name")) + " " + chat))
            if "origin_json" in s:
                s["origin_json"] = chat
            sessions[s["id"]] = s
        for s in sessions.values():                                  # a compressed chat continues in a child session
            seen, p = set(), sessions.get(s.get("parent_session_id"))
            while p and p["id"] not in seen and not s["_named"]:
                seen.add(p["id"])
                s["_named"], p = p["_named"], sessions.get(p.get("parent_session_id"))

        stats, used, times = {}, set(), []
        for r in src.execute(f"SELECT {', '.join(mc)} FROM messages ORDER BY id"):
            d = dict(r)
            s = sessions.get(d["session_id"])
            st = stats.setdefault(as_text(s["source"]) if s else "(no session)", dict(copied=0, left_out=0))
            text, sent = as_text(d["content"]), small_tool_calls(d.get("tool_calls"))
            if d["role"] in ("user", "assistant"):
                keep = bool(s and s["_named"]) or is_trading_text(text) or is_trading_text(sent)
            else:                                                    # tool output: only what looks like a call
                keep = d["role"] == "tool" and bool(CALL.search(text) and re.search(r"\d{2}", text) and re.search(
                    r"\b(?:sl|tp\d?|stop|target|entry|einstieg|ziel)\b", text, re.I))
                text = text[:20000]
            if not keep:
                st["left_out"] += 1
                continue
            st["copied"] += 1
            used.add(d["session_id"])
            d["content"] = clean(text)
            if "tool_calls" in d:
                d["tool_calls"] = clean(sent) if d["tool_calls"] else None
            if "display_metadata" in d:
                d["display_metadata"] = small_metadata(d["display_metadata"])
            dst.execute(f"INSERT INTO messages VALUES ({', '.join('?' * len(mc))})", [d[c] for c in mc])
            try:
                times.append(float(d["timestamp"]))
            except (TypeError, ValueError):
                pass
        for i in list(used):                                         # parents, so continued chats can be recognised
            p = sessions.get(i)
            while p and p.get("parent_session_id") in sessions and p["parent_session_id"] not in used:
                used.add(p["parent_session_id"])
                p = sessions[p["parent_session_id"]]
        for i in used & set(sessions):
            s = sessions[i]
            dst.execute(f"INSERT INTO sessions VALUES ({', '.join('?' * len(sc))})",
                        [clean(s[c]) if c in ("title", "display_name", "origin_json") else s[c] for c in sc])
            if i in admitted:
                dst.execute("INSERT INTO session_jobs VALUES (?, ?)", (i, admitted[i]))
        for i in trading_job:
            dst.execute("INSERT INTO cron_jobs VALUES (?, ?)", (i, clean(json.dumps({k: jobs[i][k] for k in JOB_KEYS if k in jobs[i]}, ensure_ascii=False))))
        files_in, files_out, folder = {}, 0, home / "cron" / "output"
        for f in sorted(folder.glob("*/*.md")) if folder.is_dir() else []:
            text = f.read_text(encoding="utf-8", errors="replace")
            if f.parent.name in trading_job or NAMES.search(text[:200]) or is_trading_text(text.rpartition("## Response")[2]):
                dst.execute("INSERT INTO cron_output VALUES (?, ?, ?, ?)", (f.parent.name, f.name, f.stat().st_mtime, clean(text)))
                files_in[f.parent.name] = files_in.get(f.parent.name, 0) + 1
            else:
                files_out += 1
        made_up = "state_meta" in tables and src.execute("SELECT 1 FROM state_meta WHERE key='made_up' AND value='1'").fetchone()
        dst.executemany("INSERT INTO export_meta VALUES (?, ?)", dict(
            export_version=VERSION, profile=profile, timezone=read_timezone(home), made_up="1" if made_up else "0",
            exported_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            left_out=json.dumps({k: v["left_out"] for k, v in stats.items()})).items())
        dst.commit()
    except BaseException:
        dst.close()
        partial.unlink(missing_ok=True)
        raise
    finally:
        src.close()
        if tmp:
            tmp.cleanup()
    dst.close()
    os.replace(partial, out)

    def day(t):
        return datetime.fromtimestamp(t if t < 1e11 else t / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    named = {re.sub(r" · \w+ \d+ \d\d:\d\d$", " (job runs)", clean(as_text(s.get("title") or s.get("display_name"))))[:70] for i, s in sessions.items() if i in used and s["_named"]} - {""}
    return dict(profile=profile, database=str(state), written=str(out), size_kb=round(out.stat().st_size / 1024), sessions=len(used & set(sessions)),
                messages=stats, first=day(min(times)) if times else None, last=day(max(times)) if times else None,
                jobs=[jobs[i].get("name") or i for i in jobs if i in trading_job], jobs_left_out=[jobs[i].get("name") or i for i in jobs if i not in trading_job],
                cron_files=files_in, cron_files_left_out=files_out, secrets_removed=secrets, named=sorted(named))


def show(r):
    print(f"\nProfile {r['profile']}: read {r['database']} (read-only)")
    print(f"Written: {r['written']} ({r['size_kb']} KB)")
    print(f"Messages from {r['first']} to {r['last']}, {r['sessions']} chats and job runs")
    print(f"\n  {'came from':<20}{'copied':>9}{'left out':>10}")
    for k, v in sorted(r["messages"].items()):
        print(f"  {k:<20}{v['copied']:>9}{v['left_out']:>10}")
    print(f"\nScheduled jobs copied: {', '.join(r['jobs']) or 'none'}")
    if r["jobs_left_out"]:
        print(f"Scheduled jobs left out: {', '.join(r['jobs_left_out'])}")
    print(f"Saved job results: {sum(r['cron_files'].values())} copied, {r['cron_files_left_out']} left out")
    if any(n >= 50 for n in r["cron_files"].values()):
        print("  Note: Hermes keeps only the newest 50 results per job by default; older runs are read from the database.")
    print(f"Passwords, keys and tokens blanked out: {r['secrets_removed']} (check for others yourself)")
    if r["named"]:
        more = f"; and {len(r['named']) - 25} more" if len(r["named"]) > 25 else ""
        print("Copied in full because of their name: " + "; ".join(r["named"][:25]) + more)
    print("Is a trading chat or job missing above? Then tell us its name; nothing else is needed.")


def main(argv=None):
    a = argparse.ArgumentParser(description="Copy the trading messages of your Hermes database into a small file. Read-only, offline.")
    a.add_argument("--hermes-home", help="Hermes folder (default: $HERMES_HOME or ~/.hermes)")
    a.add_argument("--profile", help="name of a Hermes profile")
    a.add_argument("--all-profiles", action="store_true", help="one file per profile")
    a.add_argument("--out", default="hermes-calls-export.sqlite")
    x = a.parse_args(argv)
    home = Path(x.hermes_home or os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()
    root = home.parent.parent if home.parent.name == "profiles" else home
    names = sorted(p.name for p in (root / "profiles").glob("*") if (p / "state.db").is_file())
    out = Path(x.out)
    if x.all_profiles:
        todo = [("default", root, out)] if (root / "state.db").is_file() else []
        todo += [(n, root / "profiles" / n, out.with_name(f"{out.stem}-{n}{out.suffix}")) for n in names]
        if not todo:
            raise SystemExit(f"No Hermes database found in {root}.")
    elif x.profile:
        todo = [(x.profile, root if x.profile == "default" else root / "profiles" / x.profile, out)]
    else:
        todo = [("default" if home == root else home.name, home, out)]
    for name, h, o in todo:
        show(export(h, o, name))
    rest = [n for n in names if n not in {t[0] for t in todo}]
    if rest:
        print(f"\nOther profiles exist and were not read: {', '.join(rest)} (use --all-profiles)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
