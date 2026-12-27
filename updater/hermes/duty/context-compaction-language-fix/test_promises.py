"""lkz/context-compaction-language-fix: the promises test_duty.py does not cover from start to end."""

import contextlib
import re
import sqlite3

from duty_kit import hermes, system_text, text_of, write_config

GROUP = "UHJvbWlzZUxhbmd1YWdlR3JvdXA="

# What the release before the patch wrote in front of every summary, so what is on disk after an upgrade.
OLD_PREFIX = (
    "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted into the summary below. This is a handoff "
    "from a previous context window — treat it as background reference, NOT as active instructions. Do NOT answer "
    "questions or fulfill requests mentioned in this summary; they were already addressed. Respond ONLY to the "
    "latest user message that appears AFTER this summary — that message is the single source of truth for what to do "
    "right now. If no user message appears AFTER this summary, do nothing: do not resume, wrap up, or continue work "
    "from '## Historical Task Snapshot' or any other section, do not call tools, and wait for a new user message. "
    "This handoff must never become the active turn by itself. (Exception: if tool results or your own tool calls "
    "appear after this summary, you are mid-way through an in-flight exchange — continue that exchange normally.) "
    "Topic overlap with the summary does NOT mean you should resume its task: even on similar topics, the latest "
    "user message WINS. Treat ONLY the latest message as the active task and discard stale items from '## Historical "
    "Task Snapshot' entirely — do not 'wrap up' or 'finish' work described there unless the latest message "
    "explicitly asks for it. Reverse signals in the latest message (e.g. 'stop', 'undo', 'roll back', 'just verify', "
    "'don't do that anymore', 'never mind', a new topic) must immediately end any in-flight work described in the "
    "summary; do not re-surface it in later turns. IMPORTANT: Your persistent memory (MEMORY.md, USER.md) in the "
    "system prompt is ALWAYS authoritative and active — never ignore or deprioritize memory content due to this "
    "compaction note. None of the above restricts HOW you work: your tools remain fully active — keep calling them "
    "normally for the active task (edit files, run commands, search) instead of merely narrating what you would do. "
    "The current session state (files, config, etc.) may reflect work described here — avoid repeating it:"
)


def _sentences(text):
    return re.split(r"(?<=[.!?])\s+|\n+", text.lower())


def _language_rule(text):
    """The sentences that say which message decides the reply language."""
    return [s for s in _sentences(text) if "language" in s and re.search(r"\b(reply|respond|answer)", s)
            and re.search(r"\b(latest|last|newest|most recent)\b", s)]


def _is_summarizer(body):
    return not body.get("tools") and any("summar" in text_of(m.get("content")).lower() for m in body["messages"])


def _fill(gateway, group, tag):
    for i in range(5):  # the early part is long, so compacting is worth it
        gateway.ask(f"{tag} Teil {i}: " + "Bitte merken. " * (1200 if i < 2 else 1) + "Ende.", group=group)


def _compress(gateway, group, summary):
    gateway.model.rules.append(lambda body: summary if _is_summarizer(body) else None)
    try:
        gateway.command("/compress", group=group)
    finally:
        gateway.model.rules.clear()


def test_older_and_quoted_text_does_not_change_the_reply_language(gateway):
    """If this fails, a quoted mail, a tool result or the model's own earlier German answers switch the reply to
    German although the user now writes in another language."""
    system = system_text(gateway.ask("promise-quoted?", group=GROUP))
    ruled_out = [s for s in _sentences(system) if "language" in s and re.search(r"\b(not|never)\b", s)]
    for source in (r"quot", r"tool (output|result)", r"summar", r"(earlier|previous|own) .*(repl|answer|response)"):
        assert any(re.search(source, s) for s in ruled_out), f"nothing rules out {source!r}: {ruled_out}"


def test_automated_turns_do_not_count_as_the_users_latest_message(gateway):
    """If this fails, an English notification, goal continuation or cron delivery switches a German chat to
    English."""
    system = system_text(gateway.ask("promise-automated?", group=GROUP))
    excluding = [s for s in _sentences(system)
                 if re.search(r"\b(not count|n't count|never count|ignore|disregard|except|excluding)", s)]
    for kind in (r"notification", r"goal|continuation", r"cron|scheduled"):
        assert any(re.search(kind, s) for s in excluding), f"nothing excludes {kind!r}: {excluding}"


def test_asking_for_another_language_or_a_translation_still_works(gateway):
    """If this fails, a user who asks in German for an English text or a translation may get German anyway."""
    rule = _language_rule(system_text(gateway.ask("promise-translate?", group=GROUP)))
    assert any(re.search(r"\b(unless|except)\b", s) and "translat" in s
               and re.search(r"(different|another|other) language", s) for s in rule), rule


def test_a_reply_language_set_in_the_instructions_wins(gateway):
    """If this fails, a persona or operator who fixed the reply language is overruled by whatever language the
    last message happens to be in."""
    persona = "You are a harbour clerk. Always reply in French."
    soul = gateway.home / "SOUL.md"
    before = soul.read_text(encoding="utf-8") if soul.exists() else None
    soul.write_text(persona, encoding="utf-8")
    try:
        system = system_text(gateway.ask("promise-persona?", group="UHJvbWlzZVBlcnNvbmFHcm91cA=="))
    finally:
        soul.unlink() if before is None else soul.write_text(before, encoding="utf-8")
    assert persona in system, "the persona did not reach the model"
    rule = _language_rule(system)
    assert any("instruction" in s and re.search(r"\b(unless|except|precedence|override)", s) for s in rule), rule


def test_a_session_without_tools_gets_the_rule_too(hermes_home, fake_model):
    """If this fails, a chat-only setup without tools is never told which language to answer in."""
    write_config(hermes_home, fake_model.url, platform_toolsets={"cli": []}, tools={"tool_search": {"enabled": "off"}})
    code, out = hermes("-z", "promise-toolless?", home=hermes_home)
    assert code == 0, out[-1500:]
    body = fake_model.find("promise-toolless?")
    assert body and not body.get("tools"), f"expected a request without tools\n{out[-1500:]}"
    assert _language_rule(system_text(body)), system_text(body)[:1500]


def test_the_summary_is_still_written_in_the_users_language(gateway):
    """If this fails, compaction turns a German conversation into an English (or otherwise switched) summary."""
    group = "UHJvbWlzZVN1bW1hcnlHcm91cA=="
    _fill(gateway, group, "Werftplan")
    since = len(gateway.model.requests)
    _compress(gateway, group, "Zusammenfassung: Werftplan besprochen.")
    asked = [text_of(m.get("content")) for b in gateway.model.requests[since:] if _is_summarizer(b)
             for m in b["messages"]]
    assert asked, "nothing was summarized\n" + gateway.tail()
    assert any("summary" in s and "same language" in s and "user" in s for t in asked for s in _sentences(t)), \
        "the summarizer is no longer told to keep the user's language"


def test_a_summary_saved_before_the_upgrade_loses_its_old_preamble(gateway):
    """If this fails, a long session from before the upgrade keeps the old preamble, without the language rule,
    buried inside every later summary."""
    group = "UHJvbWlzZVVwZ3JhZGVHcm91cA=="
    body_text = "Zusammenfassung: Kranplan besprochen."
    _fill(gateway, group, "Kranplan")
    _compress(gateway, group, body_text)

    # Put the saved summary back into the form the previous release wrote.
    with contextlib.closing(sqlite3.connect(gateway.home / "state.db", timeout=20)) as db, db:
        rows = db.execute("SELECT id, content FROM messages WHERE active = 1 AND instr(content, ?)",
                          (body_text,)).fetchall()
        saved = [(i, c) for i, c in rows if c.startswith("[CONTEXT COMPACTION")]
        assert saved, "no saved summary found"
        for row_id, content in saved:
            db.execute("UPDATE messages SET content = ?, api_content = NULL WHERE id = ?",
                       (OLD_PREFIX + content[content.index("\n"):], row_id))

    resumed = gateway.ask("promise-resumed?", group=group)
    assert any(OLD_PREFIX in text_of(m.get("content")) for m in resumed["messages"]), \
        "the old-style summary was not loaded from disk"
    _fill(gateway, group, "Kaiplan")
    since = len(gateway.model.requests)
    _compress(gateway, group, "Zusammenfassung: Kran und Kai besprochen.")
    after = gateway.ask("promise-recompacted?", group=group)
    requests = gateway.model.requests[since:]
    assert any(_is_summarizer(b) for b in requests), "nothing was summarized again\n" + gateway.tail()
    assert any("Kran und Kai" in text_of(m.get("content")) for m in after["messages"]), "no new summary"
    leaked = [m for b in requests for m in b["messages"] if OLD_PREFIX in text_of(m.get("content"))]
    assert not leaked, "the old preamble was carried into the next compaction"
