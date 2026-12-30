"""lkz/context-compaction-language-fix: every answer to the user is written with the language rule in sight.

Two invariants. Whatever model, platform, option, provider protocol or command leads to an answer, the request for
it tells the model to reply in the language of the user's latest message. And whenever a part of the conversation
was replaced by a summary, whatever made the summary, the message with the summary says the same.
"""

import contextlib
import inspect
import json
import re
import threading

import pytest

from duty_kit import Gateway, last_user_text, system_text, text_of, until, write_config

SUMMARY = "Zusammenfassung-4477: Wir haben den Hafenplan besprochen."
QUESTION = "and-now-in-English?"


def _pins_reply_language(text):
    """One sentence ties the reply's language to the newest message of the user."""
    return any("language" in s and re.search(r"\b(reply|replies|respond|answer)", s)
               and re.search(r"\b(latest|last|newest|most recent)\b", s) and "user" in s
               for s in re.split(r"(?<=[.:])\s+", text.lower()))


def _instructions(body):
    """The system prompt, wherever the protocol of the request puts it."""
    return "\n".join([system_text(body), text_of(body.get("system")), text_of(body.get("instructions"))])


def _is_summarizer(body):
    return not body.get("tools") and any("summar" in text_of(m.get("content")).lower() for m in body.get("messages") or [])


@pytest.fixture
def agent(hermes_home, fake_model, tmp_path, monkeypatch):
    """Builds an agent of the checkout under test, with sections of config.yaml and options of its own."""
    monkeypatch.chdir(tmp_path)  # some options write files where the agent works
    write_config(hermes_home, fake_model.url)
    from run_agent import AIAgent

    def make(config=None, **options):
        write_config(hermes_home, fake_model.url, **(config or {}))
        return AIAgent(**{**dict(base_url=f"{fake_model.url}/v1", api_key="duty-placeholder", provider="custom",
                                 model="fake-model", quiet_mode=True, max_iterations=3), **options})
    return make


def _switches():
    """Every platform, on/off option of the constructor and on/off setting of the agent, all toolsets, and some models."""
    from gateway.config import Platform
    from hermes_cli.config import DEFAULT_CONFIG
    from run_agent import AIAgent
    from toolsets import TOOLSETS

    options = inspect.signature(AIAgent.__init__).parameters.values()
    yield {}
    yield from ({p.name: not p.default} for p in options if isinstance(p.default, bool))
    # each platform, toolset and model at least once, several in one go
    platforms = ["cli", "tui", "desktop", "cron", *(p.value for p in Platform)]
    toolsets = [[], *([name] for name in TOOLSETS)]
    models = ["gpt-5.6", "claude-opus-5", "gemini-3-pro", "qwen4", "grok-5", "kimi-k3", "some-new-model"]
    for i in range(max(len(platforms), len(toolsets))):
        yield {"platform": platforms[i % len(platforms)], "model": models[i % len(models)],
               "enabled_toolsets": toolsets[i % len(toolsets)]}
    yield from ({"platform": p} for p in platforms)
    yield {"ephemeral_system_prompt": "Answer in one line."}
    flipped = {s: {k: not v for k, v in DEFAULT_CONFIG[s].items() if isinstance(v, bool)} for s in ("agent", "display", "memory")}
    yield from ({"config": {"agent": {k: v}}} for k, v in flipped["agent"].items())
    yield {"config": flipped}


def test_every_kind_of_agent_is_told_the_language_rule(agent, fake_model):
    """If this fails, some platform, model, toolset or setting leads to answers without the language rule."""
    without = []
    for options in _switches():
        since = len(fake_model.requests)
        agent(**options).run_conversation(QUESTION)
        asked = [b for b in fake_model.requests[since:] if QUESTION in last_user_text(b)]
        assert asked, f"{options}: nothing was asked"
        without += [options for b in asked if not _pins_reply_language(_instructions(b))]
    assert not without, f"no language rule with {without}"


@pytest.mark.parametrize("protocol", ["codex_responses", "anthropic_messages"])
def test_every_provider_protocol_carries_the_language_rule(agent, fake_model, protocol):
    """If this fails, a model that speaks another protocol than chat completions never gets the language rule."""
    one = agent(api_mode=protocol)

    def ask():  # the fake model answers in another protocol, so only the question counts
        with contextlib.suppress(Exception):
            one.run_conversation(QUESTION)

    talk = threading.Thread(target=ask, daemon=True)
    talk.start()
    body = until(lambda: next((b for b in fake_model.requests if QUESTION in json.dumps(b)), None), 20)
    one.interrupt()
    talk.join(10)
    assert body, "nothing was asked"
    assert _pins_reply_language(_instructions(body)), f"no language rule in {sorted(body)}"


def _history(parts, start=0):
    """A conversation whose long messages are worth compacting; each names itself."""
    return [m for i in range(start, start + parts) for m in (
        {"role": "user", "content": f"Teil-{i}-9911: " + "Bitte merken. " * (1500 if i % 12 < 9 else 1) + "Ende."},
        {"role": "assistant", "content": f"Gut, Teil {i}."})]


def _compactions():
    """Every way to set up compaction that the settings know of, and what a summarizer may answer."""
    from hermes_cli.config import DEFAULT_CONFIG

    yield "default", {}, SUMMARY
    for name, value in DEFAULT_CONFIG["compression"].items():
        if isinstance(value, bool):
            yield f"{name}={not value}", {name: not value}, SUMMARY
        elif isinstance(value, int) and not re.search("second|timeout", name):
            yield f"{name}=1", {name: 1}, SUMMARY
    for mode in ("lean", "legacy"):
        yield f"tail_mode={mode}", {"tail_mode": mode}, SUMMARY
    for reply in ("", "None", f"## Historical Task Snapshot\n{SUMMARY}", f"```\n{SUMMARY}\n```", f"[CONTEXT SUMMARY]: {SUMMARY}"):
        yield f"summarizer says {reply!r}", {}, reply


def test_every_summary_stands_beside_the_language_rule(agent, fake_model):
    """If this fails, some way of compacting leaves a summary without the rule, and a German summary pulls the
    answers to an English question back into German."""
    fake_model.counts = lambda body: len(json.dumps(body)) // 4  # so the agent sees when the context is full
    summary, seen, compacted = [""], 0, []
    fake_model.rules.append(lambda b: summary[0] if _is_summarizer(b) else None)

    def check(name):
        nonlocal seen
        done, seen = fake_model.requests[seen:], len(fake_model.requests)
        for body in done:
            if _is_summarizer(body) or not _instructions(body).strip():
                continue
            talk = [text_of(m.get("content")) for m in body["messages"] if m.get("role") not in ("system", "developer")]
            carriers = [t for t in talk if SUMMARY in t]
            for text in carriers:
                assert _pins_reply_language(text.split(SUMMARY)[0]), f"{name}: a summary without the rule: {text[:600]!r}"
            if not any("Teil-0-9911" in t for t in talk):  # the beginning is gone, so something stands for it
                assert any(_pins_reply_language(t) for t in talk), \
                    f"{name}: compacted without the rule: {[t[:200] for t in talk]}"
                compacted.append(name)

    for name, settings, reply in _compactions():
        summary[0] = reply
        config = {"compression": {"protect_first_n": 0, "protect_last_n": 2, "threshold_tokens": 20000, **settings}}
        try:
            one = agent(config=config)
            talk = one.run_conversation("vorher?", conversation_history=_history(12))["messages"]
            talk = one.run_conversation(QUESTION, conversation_history=talk)["messages"]
        except Exception as exc:  # a setting may demand something that is not here
            print(f"{name}: {type(exc).__name__}: {exc}")
            seen = len(fake_model.requests)
            continue
        check(name)
        if True in settings.values():  # what is off by default may also work where nothing is near its limit
            small = [{**m, "content": m["content"].replace("Bitte merken. " * 1500, "Bitte merken. " * 200)} for m in _history(8)]
            one = agent(config={"compression": {"protect_first_n": 0, "protect_last_n": 2, **settings}})
            for question in ("vorher?", "weiter?", QUESTION):
                small = one.run_conversation(question, conversation_history=small)["messages"]
            check(f"{name}, a small conversation")
        if name in ("default", "tail_mode=legacy"):  # it goes on, is compacted again, and is taken up by a new agent
            for round_ in (1, 2):
                talk = [*talk, *_history(12, start=12 * round_)]
                one = agent(config=config)
                for question in ("weiter?", QUESTION):
                    talk = one.run_conversation(question, conversation_history=talk)["messages"]
                check(f"{name}, round {round_ + 1}")
    assert len(set(compacted)) >= 6, f"hardly anything was compacted: {compacted}"


def test_every_way_to_an_answer_in_a_chat_is_told_the_language_rule(tmp_path_factory):
    """If this fails, a new or compacted chat, a side question, a background task, a goal or a restarted gateway
    answers without the language rule."""
    gw = Gateway(tmp_path_factory.mktemp("language"))
    group = "TGFuZ3VhZ2VJbnZhcmlhbnRz"
    gw.model.rules += [lambda b: SUMMARY if _is_summarizer(b) and "language-first" in json.dumps(b) and "titl" not in
                       _instructions(b).lower() else None,
                       lambda b: {"tool": "delegate_task", "args": {"goal": "language-subagent: count to three"}}
                       if "language-delegate?" in text_of(b["messages"][-1].get("content")) else None]
    try:
        gw.start()
        gw.ask("language-first? " + "Bitte merken. " * 1200 + "Ende.", group=group)
        gw.ask("language-second? " + "Bitte merken. " * 1200 + "Ende.", group=group)
        gw.ask("language-third?", group=group)
        gw.command("/compress the harbour", group=group)
        body = gw.ask("language-compacted?", group=group)
        carriers = [t for m in body["messages"] if SUMMARY in (t := text_of(m.get("content")))]
        assert carriers, "the compacted chat does not carry its summary\n" + gw.tail()
        assert all(_pins_reply_language(t.split(SUMMARY)[0]) for t in carriers), carriers[0][:1500]

        for text, needle in (("language-delegate?", "language-subagent"), ("/bg language-bg?", "language-bg?"),
                             ("/btw language-btw?", "language-btw?"), ("/queue language-queue?", "language-queue?")):
            since = len(gw.model.requests)
            gw.signal.say(text, group=group, mention=True)
            # what comes back to the chat, or a helper that works for it
            assert until(lambda: any(needle in json.dumps(b["messages"][-2:]) and (b.get("tools") or gw.signal.heard(str(b.get("duty_reply"))))
                                     for b in gw.model.requests[since:]), 30), f"{text}: nothing was asked\n" + gw.tail()
        gw.ask("language-direct?")
        gw.command("/new")  # not in the group, where the helpers may still have something to say
        gw.ask("language-new?")
        gw.proc.kill()
        gw.proc.wait(10)
        gw.signal.stop_events()
        gw.signal.listening.clear()
        gw.start()
        gw.ask("language-restarted?")
        for body in gw.model.requests:
            reply = body.get("duty_reply")
            if body.get("tools") or isinstance(reply, str) and reply.startswith("noted") and gw.signal.heard(reply):
                assert _pins_reply_language(_instructions(body)), \
                    f"no language rule for {last_user_text(body)[:200]!r}: {_instructions(body)[:600]!r}"
    finally:
        gw.stop()
