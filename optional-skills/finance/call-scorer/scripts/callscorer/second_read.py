"""Compare the rule-based reader with an independent second reading by a language model.

    python -m callscorer.second_read make  EXTRACT_DIR            -> to_read.jsonl
    python -m callscorer.second_read merge EXTRACT_DIR read.jsonl -> agreed.json, disputed.jsonl
    python -m callscorer.second_read final EXTRACT_DIR read.jsonl third.jsonl -> final.json, human.json

Rules alone mistook recaps of finished trades for new calls, which lets hindsight in. So a call
counts only when both readings match on side, coin and every level. The rest goes to a third
reader, who must side with one of them; what is still open goes to the person. The language
model never sees dates or prices, and any level it reports must be written in the message.
"""
import json
import math
import re
import sys
from pathlib import Path

from .parse_text import parse_number

# Rows that are not messages somebody posted: nothing to read twice.
SKIP = {"prompt", "tool", "summary", "inactive"}


def _load(p):
    t = Path(p).read_text(encoding="utf-8")
    return json.loads(t) if t.lstrip().startswith("[") else [json.loads(x) for x in t.splitlines() if x.strip()]


def _dump(p, rows, lines=False):
    Path(p).write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n" if lines
                       else json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")


def num(x):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else float(x)


def key(c):
    """What two readings must share. A percent level counts as itself."""
    pct = lambda v: None if num(v) is None else round(abs(num(v)), 4)
    return (int(c["side"]), c["symbol"], num(c.get("entry")),
            c.get("entry_type") or "limit" if num(c.get("entry")) is not None else None,
            num(c.get("stop")), tuple(sorted(num(t) for t in c.get("targets") or [])),
            pct(c.get("stop_pct")), tuple(sorted(pct(t) for t in c.get("target_pct") or [])))


def numbers_in(text, coin="BTC"):
    out = set()
    for m in re.finditer(r"\d[\d.,']*\d|\d", text):
        k = re.match(r"\s*k\b", text[m.end():], re.I)
        raw = m.group()
        for f in (lambda: parse_number(raw, bool(k), coin)[0], lambda: float(raw.replace(",", "")),
                  lambda: float(raw.replace(".", "").replace(",", "."))):
            try:
                v = f()
            except (ValueError, TypeError):
                continue
            if v is not None:
                out |= {round(v, 6), round(v * 1000, 6)}
    return out


def invented(call, text):
    """Levels the second reader reported that are not in the message."""
    have = numbers_in(text, call["symbol"].replace("USDT", ""))
    want = [call.get("entry"), call.get("stop"), call.get("stop_pct"), *(call.get("targets") or []), *(call.get("target_pct") or [])]
    return [w for w in want if num(w) is not None and round(abs(num(w)), 6) not in have]


def gather(d):
    calls, rejects = _load(Path(d) / "calls.json"), _load(Path(d) / "rejects.json")
    msgs = {}
    for r in [*calls, *rejects]:
        m = msgs.setdefault(r["message_id"], {"message_id": r["message_id"], "source": r["source"],
                                              "text": "", "rule": [], "skip": True, "dup": False})
        if len(r["text"]) > len(m["text"]):
            m["text"] = r["text"]
        if "code" not in r:
            m["rule"].append(r)
            m["skip"] = False
        elif r.get("duplicate_of"):
            m["dup"] = True
        elif r["code"] not in SKIP:
            m["skip"] = False
    return {k: m for k, m in msgs.items() if not m["skip"]}


def compare(msgs, read):
    read = {str(r["message_id"]): r for r in read}
    missing = set(msgs) - set(read)
    if missing:
        raise SystemExit(f"second reading is missing {len(missing)} messages, e.g. {sorted(missing)[:5]}")
    agreed, disputed = [], []
    for mid, m in msgs.items():
        r = read[mid]
        made = [x for c in r["calls"] for x in invented(c, m["text"])]
        a, b = sorted(map(key, m["rule"]), key=repr), sorted(map(key, r["calls"]), key=repr)
        # a repeat of an earlier call is recognised across messages, which the second reader cannot do
        if a == b and not made:
            agreed += m["rule"]
        elif m["dup"] and not m["rule"] and not made:
            continue
        else:
            disputed.append({"message_id": mid, "source": m["source"], "text": m["text"],
                             "readings": sorted([[slim(c) for c in m["rule"]], [slim(c) for c in r["calls"]]], key=repr),
                             "invented": made})
    return agreed, disputed


def slim(c):
    return {k: (num(c.get(k)) if k in ("entry", "stop", "stop_pct") else c.get(k)) for k in
            ("side", "symbol", "entry", "entry_type", "stop", "targets", "stop_pct", "target_pct")}


def main(a):
    if len(a) < 2:
        raise SystemExit(__doc__)
    cmd, d = a[0], Path(a[1])
    msgs = gather(d)
    if cmd == "make":
        _dump(d / "to_read.jsonl", [{k: m[k] for k in ("message_id", "source", "text")} for m in msgs.values()], True)
        print(len(msgs), "messages to read ->", d / "to_read.jsonl")
        return
    agreed, disputed = compare(msgs, _load(a[2]))
    if cmd == "merge":
        _dump(d / "agreed.json", agreed)
        _dump(d / "disputed.jsonl", disputed, True)
        print(len(agreed), "calls agreed,", len(disputed), "messages disputed")
        return
    third = {str(r["message_id"]): r for r in _load(a[3])}
    second = {str(r["message_id"]): r for r in _load(a[2])}
    final, human = list(agreed), []
    stamp = {x["message_id"]: x for x in [*_load(d / "calls.json"), *_load(d / "rejects.json")]}
    for q in disputed:
        mid, t = q["message_id"], third.get(q["message_id"])
        k = lambda cs: sorted(map(key, cs), key=repr)
        m = msgs[mid]
        if t and t.get("sure") and k(t["calls"]) == k(m["rule"]):
            final += m["rule"]
        elif t and t.get("sure") and k(t["calls"]) == k(second[mid]["calls"]) and not q["invented"]:
            base = {x: stamp[mid].get(x) for x in ("message_id", "source", "posted_at", "posted_utc", "text", "made_up")}
            own = {key(c)[:2]: c for c in m["rule"]}
            hold = {"max_hold_min", "entry_valid_min"}
            for n, c in enumerate(second[mid]["calls"], 1):
                from .extract import POLICY
                h, v = POLICY.get(m["source"], (1440, 1440))
                old = own.get(key(c)[:2], {})
                final.append({**base, "id": f"{mid}#r{n}", **slim(c),
                              "max_hold_min": old.get("max_hold_min", h), "entry_valid_min": old.get("entry_valid_min", v)})
        else:
            human.append({**q, "third": t})
    _dump(d / "final.json", final)
    _dump(d / "human.json", human)
    print(len(final), "calls final,", len(human), "messages for the person to check")


if __name__ == "__main__":
    main(sys.argv[1:])
