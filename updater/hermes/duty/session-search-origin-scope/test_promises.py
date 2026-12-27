"""fix/session-search-origin-scope: the promises test_duty.py does not cover."""

import base64
import contextlib
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import urllib.request

import pytest

from duty_kit import (BOB, ROOT, clean_env, hermes, last_user_text, stop_leftovers, system_text, text_of, until,
                      write_config)
from hermes_state import SessionDB


def _group(name):
    return base64.b64encode(f"duty-promise-{name}".encode()).decode()


def _tool_texts(body):
    """The tool results of the current turn only: the history still holds those of earlier turns."""
    messages = body.get("messages") or []
    asked = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=0)
    return [text_of(m.get("content")) for m in messages[asked:] if m.get("role") == "tool"]


def _search_rule(marker, args):
    """The model answers the message carrying *marker* by calling session_search once."""
    def rule(body):
        if body.get("tools") and marker in last_user_text(body) and body["messages"][-1].get("role") != "tool":
            return {"tool": "session_search", "args": args}
        return None
    return rule


def _result(model, marker, since):
    def probe():
        return next((t[-1] for b in model.requests[since:] if marker in last_user_text(b) and (t := _tool_texts(b))), None)
    found = until(probe, 30)
    assert found, f"session_search never answered {marker!r}"
    return json.loads(found)


_asked = [0]


def _config(home, model, **sections):
    """A fresh home's config, with every tool callable by its own name (as in the gateway fixture)."""
    write_config(home, model.url, tools={"tool_search": {"enabled": "off"}}, **sections)


def _recall(gateway, group, args, **who):
    """Send a message to the Signal chat; the model calls session_search. Returns what the tool gave it."""
    _asked[0] += 1
    marker = f"recall number {_asked[0]:03d}"
    rule, since = _search_rule(marker, args), len(gateway.model.requests)
    gateway.model.rules.append(rule)
    try:
        gateway.ask(marker, group=group, **who)
        return _result(gateway.model, marker, since)
    finally:
        gateway.model.rules.remove(rule)


def _sql(home, sql, *params):
    with contextlib.closing(sqlite3.connect(home / "state.db", timeout=10)) as conn, conn:
        return conn.execute(sql, params).fetchall()


def _seed(home, sid, text, *, source="signal", title=None, started_at=None, **fields):
    """An earlier conversation on disk."""
    db = SessionDB(home / "state.db")
    try:
        db.create_session(sid, source=source, **fields)
        message_id = db.append_message(sid, role="user", content=text)
        if title:
            db.set_session_title(sid, title)
    finally:
        db.close()
    if started_at:
        _sql(home, "UPDATE sessions SET started_at = ? WHERE id = ?", started_at, sid)
    return message_id


def _open_chat(gateway, name, **who):
    """Say hello in a new group; returns (group, the session row the gateway wrote for it)."""
    group, hello = _group(name), f"hello from the {name} room"
    gateway.ask(hello, group=group, **who)
    rows = _sql(gateway.home, "SELECT s.id, s.session_key, s.chat_id FROM sessions s JOIN messages m "
                              "ON m.session_id = s.id WHERE m.content LIKE ?", f"%{hello}%")
    assert rows, "the gateway stored no session for the message"
    sid, key, chat_id = rows[0]
    return group, {"id": sid, "key": key, "chat_id": chat_id}


def _earlier(chat, **more):
    return {"session_key": chat["key"], "chat_id": chat["chat_id"], "chat_type": "group", **more}


def _other(name):
    return {"session_key": f"agent:main:signal:group:{name}", "chat_id": f"group:{name}", "chat_type": "group",
            "display_name": f"Room {name}"}


def _ids(result):
    return {r["session_id"] for r in result["results"]}


# ── which chats get which default ───────────────────────────────────────────

def test_browsing_in_a_chat_lists_only_that_chat(gateway):
    """If this fails, asking "what did we talk about lately" in a group lists other people's conversations."""
    group, chat = _open_chat(gateway, "browse")
    _seed(gateway.home, "browse_here", "browse own note", **_earlier(chat))
    _seed(gateway.home, "browse_there", "browse foreign note", **_other("browse-b"))

    assert _ids(_recall(gateway, group, {})) == {"browse_here"}
    assert "browse_there" in _ids(_recall(gateway, group, {"scope": "all", "limit": 10}))


def test_a_direct_message_recalls_only_that_direct_message(gateway):
    """If this fails, a private chat is answered with what was said in a group or another DM."""
    hello = "hello in private from the second person"
    gateway.ask(hello, sender=BOB, name="Bob")
    key, chat_id = _sql(gateway.home, "SELECT s.session_key, s.chat_id FROM sessions s JOIN messages m "
                                      "ON m.session_id = s.id WHERE m.content LIKE ?", f"%{hello}%")[0]
    _seed(gateway.home, "dm_here", "the tamarind code here", session_key=key, chat_id=chat_id, chat_type="dm")
    _seed(gateway.home, "dm_there", "the tamarind code elsewhere", **_other("dm-b"))

    result = _recall(gateway, None, {"query": "tamarind"}, sender=BOB, name="Bob")

    assert _ids(result) == {"dm_here"}


def test_two_members_of_one_group_keep_separate_recall(gateway):
    """If this fails, what one member told the agent in their own thread of a group is handed to another."""
    group, chat = _open_chat(gateway, "members")
    hello = "hello from the second member"
    gateway.ask(hello, group=group, sender=BOB, name="Bob")
    key, chat_id = _sql(gateway.home, "SELECT s.session_key, s.chat_id FROM sessions s JOIN messages m "
                                      "ON m.session_id = s.id WHERE m.content LIKE ?", f"%{hello}%")[0]
    bob = {"key": key, "chat_id": chat_id}
    assert bob["key"] != chat["key"], "the two members share one session key, nothing to tell apart"
    _seed(gateway.home, "member_alice", "the quince plan of the first member", **_earlier(chat))
    _seed(gateway.home, "member_bob", "the quince plan of the second member", **_earlier(bob))

    assert _ids(_recall(gateway, group, {"query": "quince"})) == {"member_alice"}


def test_a_delegated_subagent_recalls_the_chat_it_works_for(gateway):
    """If this fails, handing work to a subagent in a group lets it read every other conversation."""
    group, chat = _open_chat(gateway, "delegate")
    _seed(gateway.home, "delegate_here", "the medlar list of this room", **_earlier(chat))
    _seed(gateway.home, "delegate_there", "the medlar list of another room", **_other("delegate-b"))
    goal = "look up the medlar list for me"

    def start(body):
        if "please hand off the medlar" in last_user_text(body) and body["messages"][-1].get("role") != "tool":
            return {"tool": "delegate_task", "args": {"goal": goal}}
        return None

    rules, since = [start, _search_rule(goal, {"query": "medlar"})], len(gateway.model.requests)
    gateway.model.rules.extend(rules)
    try:
        gateway.ask("please hand off the medlar", group=group)
        result = _result(gateway.model, goal, since)
    finally:
        for rule in rules:
            gateway.model.rules.remove(rule)

    assert _ids(result) == {"delegate_here"}


def test_scheduled_jobs_still_recall_everything(hermes_home, fake_model):
    """If this fails, a scheduled job no longer finds what was said in chats."""
    _config(hermes_home, fake_model)
    _seed(hermes_home, "from_a_chat", "the sorrel harvest date", **_other("cli-b"))
    fake_model.rules.append(_search_rule("when is the sorrel", {"query": "sorrel"}))

    def run(*args):
        code, out = hermes(*args, home=hermes_home)
        assert code == 0, out

    run("cron", "create", "every 1h", "when is the sorrel harvest, scheduled", "--deliver", "local")
    job_id = json.loads((hermes_home / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"][0]["id"]
    since = len(fake_model.requests)
    run("cron", "run", job_id)
    run("cron", "tick")
    assert "from_a_chat" in _ids(_result(fake_model, "when is the sorrel harvest, scheduled", since))


def test_an_api_server_conversation_still_recalls_everything(hermes_home, fake_model, tmp_path):
    """If this fails, an app talking to the API server loses recall across its owner's conversations."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    key = "duty-placeholder-api-key-0123456789abcdef"
    _config(hermes_home, fake_model, platforms={"api_server": {"enabled": True, "extra": {
        "host": "127.0.0.1", "port": port, "key": key}}})
    _seed(hermes_home, "api_earlier", "the lovage order number", source="api_server", session_key="other-app")
    fake_model.rules.append(_search_rule("what is the lovage order", {"query": "lovage"}))
    base = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def up():
        with contextlib.suppress(OSError):
            return opener.open(f"{base}/health", timeout=2).status == 200
        return proc.poll() is not None

    with (tmp_path / "api.log").open("wb") as log:
        proc = subprocess.Popen([sys.executable, str(ROOT / "hermes"), "gateway", "run"], cwd=ROOT,
                                env=clean_env(tmp_path), stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    try:
        assert until(up, 60) and proc.poll() is None, (tmp_path / "api.log").read_text(errors="replace")[-2000:]
        opener.open(urllib.request.Request(
            f"{base}/v1/chat/completions",
            data=json.dumps({"model": "fake-model", "messages": [
                {"role": "user", "content": "what is the lovage order"}]}).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                     "X-Hermes-Session-Key": "this-app"}), timeout=45).read()
        result = _result(fake_model, "what is the lovage order", 0)
    finally:
        proc.kill()
        proc.wait(10)
        stop_leftovers(tmp_path)

    assert "api_earlier" in _ids(result)


def test_a_tui_conversation_still_recalls_everything(hermes_home, fake_model, tmp_path):
    """If this fails, the owner in the TUI or desktop app no longer finds what was said in chats."""
    _config(hermes_home, fake_model)
    _seed(hermes_home, "tui_from_chat", "the borage seed supplier", **_other("tui-b"))
    fake_model.rules.append(_search_rule("who sells the borage", {"query": "borage"}))
    replies, seen = {}, []

    with (tmp_path / "tui.log").open("wb") as log:
        proc = subprocess.Popen([sys.executable, "-m", "tui_gateway.entry"], cwd=ROOT, env=clean_env(tmp_path),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)

    def read():
        for line in proc.stdout:
            seen.append(line)
            with contextlib.suppress(ValueError):
                message = json.loads(line)
                if "id" in message:
                    replies[message["id"]] = message

    threading.Thread(target=read, daemon=True).start()

    def call(number, method, params):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        reply = until(lambda: replies.get(number), 45)
        assert reply and "result" in reply, f"{method} failed: {reply} {seen[-5:]}"
        return reply["result"]

    try:
        sid = call(1, "session.create", {})["session_id"]
        call(2, "prompt.submit", {"session_id": sid, "text": "who sells the borage"})
        result = _result(fake_model, "who sells the borage", 0)
    finally:
        proc.kill()
        proc.wait(10)
        stop_leftovers(tmp_path)

    assert "tui_from_chat" in _ids(result)


def test_an_explicit_chat_scope_outside_a_chat_returns_nothing(hermes_home, fake_model):
    """If this fails, asking for "this chat only" where there is no chat silently returns everybody's history."""
    _config(hermes_home, fake_model)
    _seed(hermes_home, "not_a_chat_of_mine", "the chervil password", **_other("closed-b"))
    for n, args in enumerate(({"query": "chervil", "scope": "chat"}, {"scope": "chat"})):
        marker = f"closed question {n}"
        fake_model.rules.append(_search_rule(marker, args))
        code, out = hermes("chat", "-q", marker, home=hermes_home)
        assert code == 0, out
        assert _result(fake_model, marker, 0)["results"] == []


# ── what a chat is told ─────────────────────────────────────────────────────

def test_the_model_is_offered_the_scope_choice_and_told_about_foreign_results(gateway):
    """If this fails, the model cannot ask for other conversations, or relays them without knowing what they are."""
    body = gateway.ask("anything to tell me about scopes?", group=_group("schema"))

    tool = next(t["function"] for t in body["tools"] if t["function"]["name"] == "session_search")
    assert set(tool["parameters"]["properties"]["scope"]["enum"]) == {"chat", "all"}
    assert "same_origin" in system_text(body)


def test_searching_everything_labels_each_result_and_puts_this_chat_first(gateway):
    """If this fails, the model cannot tell where a recalled line came from, or another chat's buries this one's."""
    group, chat = _open_chat(gateway, "labels")
    _seed(gateway.home, "labels_there", "angelica angelica angelica", **_other("labels-b"))
    _seed(gateway.home, "labels_here", "a long note which mentions angelica only once among many other words",
          **_earlier(chat, display_name="Team"))

    result = _recall(gateway, group, {"query": "angelica", "scope": "all"})

    assert [(r["session_id"], r["same_origin"]) for r in result["results"]] == [
        ("labels_here", True), ("labels_there", False)]
    own, foreign = (r["origin"] for r in result["results"])
    for label, name in ((own, "Team"), (foreign, "Room labels-b")):
        assert {"signal", "group", name} <= set(label.values()), label
    assert "group:labels-b" not in json.dumps([own, foreign]), "a raw chat id is shown as provenance"
    assert result.get("notice"), "nothing warns that another conversation's results are shown"


def test_reading_another_chats_session_by_id_works_but_warns(gateway):
    """If this fails, an explicit read is refused, or another chat's transcript passes for this chat's."""
    group, chat = _open_chat(gateway, "read")
    anchor = _seed(gateway.home, "read_there", "the marjoram transcript", **_other("read-b"))
    _seed(gateway.home, "read_here", "our own marjoram notes", **_earlier(chat))

    for args in ({"session_id": "read_there"}, {"session_id": "read_there", "around_message_id": anchor}):
        foreign = _recall(gateway, group, args)
        assert "the marjoram transcript" in json.dumps(foreign["messages"])
        assert foreign["same_origin"] is False
        assert any("warn" in k and v for k, v in foreign.items()), foreign.keys()
    own = _recall(gateway, group, {"session_id": "read_here"})
    assert own["same_origin"] is True and not any("warn" in k for k in own)


def test_recall_from_another_profile_is_not_narrowed_to_this_chat(gateway):
    """If this fails, asking for another profile's history from a chat finds nothing."""
    other = gateway.home / "profiles" / "dutyother"
    other.mkdir(parents=True, exist_ok=True)
    try:
        _seed(other, "profile_hit", "the savory schedule", **_other("profile-b"))
        result = _recall(gateway, _group("profile"), {"query": "savory", "profile": "dutyother"})
        assert _ids(result) == {"profile_hit"}
    finally:
        shutil.rmtree(other)  # the gateway is shared: a second profile changes how it treats new chats


def test_conversations_stored_without_a_chat_are_found_only_on_request(gateway):
    """If this fails, old history of unknown origin shows up in a group, or can no longer be reached at all."""
    group, _ = _open_chat(gateway, "legacy")
    _seed(gateway.home, "legacy_row", "the hyssop memo")

    assert _ids(_recall(gateway, group, {"query": "hyssop"})) == set()
    assert _ids(_recall(gateway, group, {"query": "hyssop", "scope": "all"})) == {"legacy_row"}


# ── every route stays inside the chat ───────────────────────────────────────

@pytest.mark.parametrize("name,query,text,extra", [
    ("cjk-short", "桂林", "关于桂林的记录", {}),
    ("cjk-long", "大别山项目", "关于大别山项目的记录", {}),
    ("tool-role", "purslane", "the purslane output", {"role_filter": "user,tool"}),
])
def test_other_ways_of_matching_text_stay_in_this_chat(gateway, name, query, text, extra):
    """If this fails, a search in Chinese or through tool output leaks another chat."""
    group, chat = _open_chat(gateway, name)
    _seed(gateway.home, f"{name}_here", text, **_earlier(chat))
    _seed(gateway.home, f"{name}_there", text, **_other(f"{name}-b"))

    assert _ids(_recall(gateway, group, {"query": query, **extra})) == {f"{name}_here"}


def test_search_during_an_index_rebuild_stays_in_this_chat(gateway):
    """If this fails, another chat's messages leak while the search index is being rebuilt."""
    group, chat = _open_chat(gateway, "rebuild")
    _seed(gateway.home, "rebuild_here", "the lemongrass note", **_earlier(chat))
    last = _seed(gateway.home, "rebuild_there", "the lemongrass note", **_other("rebuild-b"))
    _sql(gateway.home, "INSERT OR REPLACE INTO state_meta (key, value) VALUES ('fts_rebuild_high_water', ?), "
                       "('fts_rebuild_progress', '0')", str(last))
    try:
        assert _ids(_recall(gateway, group, {"query": "lemongrass"})) == {"rebuild_here"}
    finally:
        _sql(gateway.home, "DELETE FROM state_meta WHERE key IN ('fts_rebuild_high_water', 'fts_rebuild_progress')")


def test_a_title_search_picks_this_chats_session(gateway):
    """If this fails, naming a conversation by its title opens another chat's conversation of that name."""
    group, chat = _open_chat(gateway, "title")
    _seed(gateway.home, "title_here", "first words", title="Orchard Plan", started_at=1000, **_earlier(chat))
    _seed(gateway.home, "title_there", "other words", title="Orchard Plan #3", started_at=2000, **_other("title-b"))

    assert _ids(_recall(gateway, group, {"query": "Orchard Plan"})) == {"title_here"}


def test_without_a_session_key_the_chat_and_platform_decide_before_any_limit(gateway):
    """If this fails, a chat known only by its id sees another platform's chat with the same id, or newer
    foreign conversations crowd its own out of the list and of the title match."""
    group, chat = _open_chat(gateway, "chatid")
    def recall(args):
        # the gateway fills the key in again on every turn, so it is taken away before each one
        def forget_key(body):
            _sql(gateway.home, "UPDATE sessions SET session_key = NULL WHERE id = ?", chat["id"])

        gateway.model.rules.insert(0, forget_key)
        try:
            return _recall(gateway, group, args)
        finally:
            gateway.model.rules.remove(forget_key)

    same_id = {"chat_id": chat["chat_id"], "chat_type": "group"}
    _seed(gateway.home, "chatid_here", "the fenugreek note", title="Cellar List", started_at=1000, **same_id)
    for n in range(40):
        _seed(gateway.home, f"chatid_tg_{n}", "the fenugreek note", source="telegram", started_at=5000 + n,
              title="Cellar List #7" if n == 0 else None, **same_id)

    assert _ids(recall({"limit": 4})) == {"chatid_here"}
    assert _ids(recall({"query": "fenugreek"})) == {"chatid_here"}
    assert _ids(recall({"query": "Cellar List"})) == {"chatid_here"}


# Last: once a process has seen its index marked stale it stays on the fallback route.
def test_search_with_a_stale_index_stays_in_this_chat(gateway):
    """If this fails, another chat's messages leak whenever the search index is out of order."""
    group, chat = _open_chat(gateway, "stale")
    _seed(gateway.home, "stale_here", "the calendula note", **_earlier(chat))
    _seed(gateway.home, "stale_there", "the calendula note", **_other("stale-b"))
    _sql(gateway.home, "INSERT OR REPLACE INTO state_meta (key, value) VALUES ('fts_stale', '1')")
    try:
        assert _ids(_recall(gateway, group, {"query": "calendula"})) == {"stale_here"}
    finally:
        _sql(gateway.home, "DELETE FROM state_meta WHERE key = 'fts_stale'")
