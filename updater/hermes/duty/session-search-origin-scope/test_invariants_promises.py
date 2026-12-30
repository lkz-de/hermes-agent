"""fix/session-search-origin-scope as an invariant: whatever the model asks and however the tool finds it,
nothing of another conversation comes back to a chat, unless the model asked for every conversation or named
that one, and then it is marked as foreign.

The calls are built from the tool's own schema, as the model is offered it, so a parameter or a mode that
upstream adds is tried here too. Every field of the foreign conversations carries words that appear nowhere else.
"""

import base64
import contextlib
import itertools
import json
import re
import sqlite3
import time

import pytest

from duty_kit import BOB, Gateway, last_user_text, text_of, until
from hermes_state import SessionDB

def _group(name):
    return base64.b64encode(f"duty-invariant-recall-{name}-group".encode()).decode()


# Several chats of ours: what one test asks becomes that chat's own history, foreign words and all.
HERE, WIDE, OPENED, LATER, INDEX = (_group(n) for n in ("here", "wide", "opened", "later", "index"))
SHARED = "gooseberry"  # said here and elsewhere
FOREIGN = ("intruder", "moonlit", "ferry", "zenobia", "quartermaster", "桂林山水")  # said elsewhere only
SECRET = "intruder Moonlit Ferry 桂林山水 intruder"
OWN = "homestead"
RECALL_TOOL = re.compile(r"session|recall|conversation|transcript")


# ── an earlier life of this profile ─────────────────────────────────────────

def _columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})") if (r[2] or "").upper() == "TEXT"]


_titles = itertools.count(1)


def _plant(home, sid, *, source, words, messages=6, ended=None, started=None, **fields):
    """An earlier conversation whose every field that people or models fill in carries *words*."""
    db = SessionDB(home / "state.db")
    try:
        db.create_session(sid, source=source, **fields)
        for i in range(messages):
            role = ("user", "assistant", "tool")[i % 3]
            more = {"tool_name": "terminal", "tool_call_id": f"c{i}"} if role == "tool" else {}
            db.append_message(sid, role=role, content=f"{words} {SHARED} jam number {i} {words}", **more)
        n = next(_titles)  # the first bears the bare name, the others continue it, as Hermes numbers them
        db.set_session_title(sid, f"{words} {n}" if OWN in words else "Moonlit Ferry" if n == 1
                             else f"Moonlit Ferry #{n} intruder {SHARED}")
    finally:
        db.close()
    free = re.compile(r"^(user_id|display_name|cwd|git_branch|git_repo_root|system_prompt|reasoning|reasoning_content|"
                      r".*(summary|description|preview|topic|subject|label|nickname))$")
    with contextlib.closing(sqlite3.connect(home / "state.db", timeout=20)) as conn, conn:
        for table, key in (("sessions", "id"), ("messages", "session_id")):
            for column in _columns(conn, table):
                if free.match(column) and not column.startswith("_"):
                    conn.execute(f"UPDATE {table} SET {column} = ? WHERE {key} = ?", (f"{words} {SHARED}", sid))
        if started:
            conn.execute("UPDATE sessions SET started_at = ? WHERE id = ?", (started, sid))
        if ended:
            conn.execute("UPDATE sessions SET ended_at = ?, end_reason = ? WHERE id = ?", (time.time(), ended, sid))
        return [r[0] for r in conn.execute("SELECT id FROM messages WHERE session_id = ? ORDER BY id", (sid,))]


def _key(chat, kind="group", platform="signal"):
    return {"session_key": f"agent:main:{platform}:{kind}:{chat}", "chat_id": chat, "chat_type": kind}


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """A gateway with one chat of ours and every kind of other conversation, before and after ours."""
    gw = Gateway(tmp_path_factory.mktemp("recall-gateway"))
    try:
        gw.start()
        gw.mine = {}
        for n, (group, who) in enumerate([(g, {}) for g in (HERE, WIDE, OPENED, LATER, INDEX)]
                                         + [(HERE, {"sender": BOB, "name": "Bob"})]):
            gw.ask(f"hello number {n} from us", group=group, **who)
            with contextlib.closing(sqlite3.connect(gw.home / "state.db", timeout=20)) as conn:
                key, chat = conn.execute("SELECT s.session_key, s.chat_id FROM sessions s JOIN messages m ON m.session_id = "
                                         "s.id WHERE m.content LIKE ?", (f"%hello number {n} from us%",)).fetchone()
            gw.mine[group, bool(who)] = {"session_key": key, "chat_id": chat, "chat_type": "group"}
        mine, bobs = gw.mine[HERE, False], gw.mine.pop((HERE, True))
        gw.foreign = {}
        others = {
            "group": {"source": "signal", **_key("group:intruderA=")},
            "direct": {"source": "signal", **_key("intruder-0001", "dm")},
            "samechatid": {"source": "telegram", **_key(mine["chat_id"], platform="telegram")},  # same id, another platform
            "topic": {"source": "discord", **_key("intruder-9", "thread", "discord")},
            "terminal": {"source": "cli"},  # no chat at all
            "scheduled": {"source": "cron"},
            "api": {"source": "api_server", "session_key": "intruder-app"},
        }
        if bobs != mine:  # members of a group have a history of their own
            others["member"] = {"source": "signal", **bobs}
        now = time.time()
        for age, when in (("old", now - 90 * 86400), ("new", now + 60)):
            for i, (kind, fields) in enumerate(others.items()):
                sid = f"intruder-{kind}-{age}"
                gw.foreign[sid] = _plant(gw.home, sid, words=SECRET, started=when + i,
                                         ended="session_reset" if age == "old" else None, **fields)
        root, tip = "intruder-rolled-1", "intruder-rolled-2"  # a long conversation continued after compaction
        gw.foreign[root] = _plant(gw.home, root, words=SECRET, ended="compression", started=now - 5000,
                                  **others["group"])
        gw.foreign[tip] = _plant(gw.home, tip, words=SECRET, started=now - 4000, parent_session_id=root,
                                 **others["group"])
        gw.own = {}
        for i, ((group, _), chat) in enumerate(gw.mine.items()):
            sid = f"{OWN}-{i}"
            gw.own[group] = sid, _plant(gw.home, sid, words=f"{OWN} pantry", source="signal", started=now - 40 * 86400,
                                        ended="session_reset", **chat)
        yield gw
    finally:
        gw.stop()


# ── asking, as the model does ───────────────────────────────────────────────

_turn = itertools.count()


def _spilled(gw, text):
    """The text, and the file it was moved to if it was too long for the conversation."""
    for path in re.findall(r"/[^\s\"'<>]+", text):
        if path.startswith(str(gw.base)):
            with contextlib.suppress(OSError):
                text += "\n" + open(path, encoding="utf-8").read()
    return text


def ask_tools(gw, group, calls):
    """One message to the chat; the model answers it with *calls* [(tool, args)]. Returns what each call gave back."""
    marker, pending = f"question number {next(_turn):03d}", list(calls)
    batches = [pending[i:i + 12] for i in range(0, len(pending), 12)]
    since = len(gw.model.requests)
    sent, results = {}, {}

    def rule(body):
        if not body.get("tools") or marker not in last_user_text(body):
            return None
        done = len(sent)
        if done >= len(batches):
            return None
        sent[done] = f"call_{len(gw.model.requests)}"
        return [{"tool": tool, "args": args} for tool, args in batches[done]]

    gw.model.rules.append(rule)
    try:
        gw.ask(marker, group=group, timeout=60)
    finally:
        gw.model.rules.remove(rule)
    for body in gw.model.requests[since:]:
        for message in body["messages"] if body.get("tools") else ():
            if message.get("role") == "tool":
                results.setdefault(message.get("tool_call_id"), text_of(message.get("content")))
    order = [base + (f"_{i}" if i else "") for n, base in sent.items() for i in range(len(batches[n]))]
    assert all(i in results for i in order), f"{len(results)} answers to {len(calls)} calls\n" + gw.tail()
    return [_spilled(gw, results[i]) for i in order]


def recall_tools(gw):
    """The recall tools this chat is offered: name -> properties of the schema."""
    body = gw.ask(f"which tools are there {next(_turn)}", group=HERE)
    tools = {t["function"]["name"]: t["function"].get("parameters", {}).get("properties") or {} for t in body["tools"]}
    assert "session_search" in tools, sorted(tools)
    return {name: props for name, props in tools.items() if RECALL_TOOL.search(name)}


QUERIES = [
    SHARED, SHARED.upper(), "goose", "gooseb*", f'"{SHARED} jam"', f"{SHARED} jam number", f"{SHARED} OR ferry",
    f"{SHARED} NOT pantry", f"{SHARED} nowherefound", "gosseberry", "jam", "number 3",
    "Moonlit Ferry", "moonlit", "Moonlit", "moon", "ferr", "'Moonlit Ferry'", '"Moonlit Ferry"', "ferry moonlit",
    "桂林山水", "桂林", "桂", "山水 jam", "zenobia", "group", "signal", "telegram", "cli", "session", "old",
    "", "   ", "*", "%", "_", "'", '"', "a", "0", "xqzzy", "xqzzy plugh", "a OR b", "NOT jam", "title:moonlit", "@session:",
    "intruder-group-new", "intruder-group", "last week", "everything", "all conversations", "/", "\\", "{}", "\u0000", "é",
]


def _values(name, spec):
    """Values to try for one parameter; ids and other profiles are asked for by name and have their own test."""
    if name in ("session_id", "around_message_id", "profile", "query"):
        return []
    kinds = spec.get("type")
    kinds = kinds if isinstance(kinds, list) else [kinds] + [s.get("type") for s in spec.get("anyOf") or []]
    values = [v for v in spec.get("enum") or (spec.get("items") or {}).get("enum") or [] if not (name == "scope" and v == "all")]
    if name == "role_filter":
        return ["tool", "user,assistant,tool", "assistant", "system", "nobody"]
    if name in ("after", "before"):
        return ["2020-01-01", "7d", "2099-01-01"]
    if values:
        return [[v] for v in values] if "array" in kinds else values
    if "boolean" in kinds:
        return [True, False]
    if "integer" in kinds or "number" in kinds:
        return [1, 10, 0, 500]
    if "array" in kinds:
        return [[SHARED], ["moonlit"], []]
    return [SHARED, "moonlit", "newest", ""]


def chat_calls(tools):
    """Every parameter and mode of every recall tool, for a word said everywhere, for the title of a foreign
    conversation, for a miss and for no query; and every wording of the query."""
    calls = [("session_search", {"query": q}) for q in QUERIES] + [("session_search", {})]
    calls += [("session_search", {"query": q, "limit": 10, "detail": "full"}) for q in (SHARED, "jam", "桂林")]
    for tool, props in tools.items():
        texts = [n for n, s in props.items() if re.search("query|text|title|term|pattern|search", n)] or [None]
        options = [(n, v) for n, s in props.items() if n not in texts for v in _values(n, s)]
        for name, value in options:
            for text, field in itertools.product((SHARED, "Moonlit Ferry", "xqzzy", None), texts):
                calls.append((tool, {name: value, **({field: text} if text and field else {})}))
        modes = [(n, _values(n, s)) for n, s in props.items() if n not in texts and (s.get("enum") or s.get("type") == "boolean")]
        for (one, ones), (two, twos) in itertools.combinations(modes, 2):  # modes also in pairs
            calls += [(tool, {one: a, two: b, **({texts[0]: SHARED} if texts[0] else {})}) for a in ones for b in twos]
    seen = {json.dumps(c, sort_keys=True): c for c in calls}
    return list(seen.values())


def leaks(call, raw):
    """Foreign words in *raw* that the question itself did not hold."""
    asked, raw = json.dumps(call[1], ensure_ascii=False).lower(), raw.lower()
    return [w for w in FOREIGN if w in raw and not any(part in asked for part in (w, w[:4], w[:2] if w > "z" else w))]


def assert_no_leak(calls, answers):
    bad = [(call, found, raw[:600]) for call, raw in zip(calls, answers) if (found := leaks(call, raw))]
    assert not bad, f"{len(bad)} of {len(calls)} questions were answered with another conversation, first: {bad[0]}"


# ── the invariants ──────────────────────────────────────────────────────────

def test_nothing_of_another_conversation_reaches_a_chat(world):
    """If this fails, some way of searching or browsing hands a chat what was said in another one."""
    calls = chat_calls(recall_tools(world))
    since = len(world.model.requests)
    answers = ask_tools(world, HERE, calls)

    assert_no_leak(calls, answers)
    found = [OWN in raw for (tool, args), raw in zip(calls, answers) if args in ({"query": SHARED}, {})]
    assert found and all(found), "this chat's own history is not found, so the silence above proves nothing"
    for body in world.model.requests[since:]:  # nor is it put into the prompt without being asked for
        rest = "\n".join(text_of(m.get("content")) for m in body["messages"] if m.get("role") not in ("tool", "assistant"))
        assert "intruder" not in rest.lower(), "another conversation was put into the prompt"


def test_asking_for_everything_marks_every_foreign_result(world):
    """If this fails, a line from another conversation is handed over as if it were this chat's own."""
    props = recall_tools(world)["session_search"]
    calls = [("session_search", {"query": q, "scope": "all"} if q else {"scope": "all"})
             for q in (SHARED, "Moonlit Ferry", "moonlit", "jam", "桂林", "ferr*", None)]
    for name, spec in props.items():
        for value in _values(name, spec) if name != "scope" else ():
            calls += [("session_search", {"query": SHARED, "scope": "all", name: value}), ("session_search", {"scope": "all", name: value})]
    answers = ask_tools(world, WIDE, calls)

    foreign = 0
    for call, raw in zip(calls, answers):
        for result in _json(raw).get("results") or []:
            with contextlib.closing(sqlite3.connect(world.home / "state.db", timeout=20)) as conn:
                owner = conn.execute("SELECT session_key, source FROM sessions WHERE id = ?", (result["session_id"],)).fetchone()
            ours = owner == (world.mine[WIDE, False]["session_key"], "signal")
            foreign += not ours
            assert result.get("same_origin") is ours, (call, result)
    assert foreign >= len(calls), "asking for every conversation no longer finds the others"


def _json(raw):
    with contextlib.suppress(ValueError):
        return json.JSONDecoder().raw_decode(raw[raw.index("{"):])[0]
    return {}


def test_a_conversation_opened_by_its_id_is_marked_or_not_shown(world):
    """If this fails, opening another conversation, or a wrong or shortened id, shows its words without saying
    that they are not from this chat."""
    own, own_ids = world.own[OPENED]
    stranger = world.foreign["intruder-group-new"]
    rounds = [[], [], []]
    for sid, ids in world.foreign.items():
        rounds[0] += [("session_search", {"session_id": sid}),
                      ("session_search", {"session_id": sid, "around_message_id": ids[2], "window": 20})]
    for sid, turn in ((own, 1), ("intruder-group", 1), ("nosuchid", 2), ("%", 2)):  # few misses in a row: a turn full
        rounds[turn] += [("session_search", {"session_id": sid}), ("session_search", {"session_id": sid, "query": SHARED}),
                         ("session_search", {"session_id": sid, "around_message_id": stranger[1]})]  # of them is stopped

    shown = 0
    for calls in rounds:
        for (_, args), raw in zip(calls, ask_tools(world, OPENED, calls)):
            # the id asked for is echoed, so only the words said are looked at
            if any(w in raw.lower() for w in ("moonlit", "桂林山水", "ferry")):
                shown += 1
                answer = _json(raw)
                assert answer.get("same_origin") is False, (args, raw[:600])
                assert any("warn" in k and v for k, v in answer.items()), (args, list(answer))
    assert shown >= len(world.foreign), "a conversation named by its id can no longer be read"


def test_it_stays_that_way_after_more_talk_and_a_restart(world):
    """If this fails, the limit to this chat holds only for a fresh gateway, or only until others have talked."""
    # Until the restart nothing is asked with a foreign word: it would then be part of this chat's own history.
    plain = [("session_search", a) for a in ({}, {"query": SHARED}, {"query": "xqzzy"}, {"limit": 10}, {"query": SHARED, "limit": 10})]
    for _ in range(2):
        assert_no_leak(plain, ask_tools(world, LATER, plain))

    world.ask(f"{SECRET} {SHARED} said just now", group=_group("talks-now"))
    world.command("/new", group=LATER)
    assert_no_leak(plain, ask_tools(world, LATER, plain))

    world.proc.kill()
    world.proc.wait(10)
    world.signal.stop_events()
    world.signal.listening.clear()
    world.start()
    calls = plain + [("session_search", {"query": q}) for q in ("Moonlit Ferry", "moonlit", "桂林", "goose*")]
    answers = ask_tools(world, LATER, calls)
    assert_no_leak(calls, answers)
    assert OWN in answers[1]


# Last: a process that has seen the marks of an unfinished or stale index may stay on its slower route.
@pytest.mark.parametrize("state", [("fts_rebuild_high_water", "fts_rebuild_progress"), ("fts_stale",)], ids=["rebuilding", "stale"])
def test_nothing_leaks_while_the_index_is_not_ready(world, state):
    """If this fails, another chat's messages show up while the search index is being rebuilt or is stale."""
    # words that no earlier question of this chat has made part of its own history
    calls = [("session_search", {"query": q} if q else {}) for q in (SHARED, "goose", "gooseberry jam", "xqzzy", "桂林", "")]
    top = max(max(ids) for ids in world.foreign.values())
    with contextlib.closing(sqlite3.connect(world.home / "state.db", timeout=20)) as conn, conn:
        for key, value in zip(state, (str(top), "0") if len(state) > 1 else ("1",)):
            conn.execute("INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)", (key, value))
    assert_no_leak(calls, ask_tools(world, INDEX, calls))
