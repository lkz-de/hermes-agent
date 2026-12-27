"""salvage/signal-recent-history: the rest of what the patch promises, each from a Signal message to the model."""

import pytest

import duty_kit
from duty_kit import BOB, Gateway, last_user_text, system_text, until

BLOCK = "[Recent channel messages]"


def group(tag):
    """A group id of this file's own, so tests sharing a gateway never see each other's messages."""
    return f"UHJvbWlzZXM{tag}="


def chatter(gw, where, tag, count):
    """*count* unmentioned messages; returns their texts, none of which is part of another."""
    texts = [f"{tag}-{i:03d}-said" for i in range(count)]
    for text in texts:
        gw.signal.say(text, group=where)
    return texts


def asked_with(gw, where, marker, **kw):
    return last_user_text(gw.ask(marker, group=where, **kw))


@pytest.fixture
def own_gateway(tmp_path_factory, monkeypatch):
    """A gateway with its own Signal settings: ``extra`` for config.yaml, ``env`` for the environment."""
    started = []

    def make(extra=None, env=None, without=()):
        write, clean = duty_kit.write_config, duty_kit.clean_env

        def write_config(home, url, **sections):
            settings = sections["platforms"]["signal"]["extra"]
            settings.update(extra or {})
            for key in without:
                del settings[key]
            write(home, url, **sections)

        monkeypatch.setattr(duty_kit, "write_config", write_config)
        monkeypatch.setattr(duty_kit, "clean_env", lambda base: {**clean(base), **(env or {})})
        gw = Gateway(tmp_path_factory.mktemp("own-gateway"))
        started.append(gw)
        gw.start()
        return gw

    yield make
    for gw in started:
        gw.stop()


def test_unmentioned_messages_are_not_answered(gateway):
    """If this fails, the bot barges into group talk that did not address it."""
    where = group("quiet")
    texts = chatter(gateway, where, "quiet", 2)
    gateway.ask("quiet-marker", group=where)
    turns = [last_user_text(b) for b in gateway.model.requests]
    assert not [t for t in turns if any(x in t for x in texts) and "quiet-marker" not in t]
    assert not any(gateway.signal.heard(x) for x in texts)


def test_a_message_is_attached_only_once(gateway):
    """If this fails, the bot is handed the same old chatter again with every later mention."""
    where = group("once")
    texts = chatter(gateway, where, "once", 2)
    first = asked_with(gateway, where, "once-first-marker")
    assert all(t in first for t in texts)
    second = asked_with(gateway, where, "once-second-marker")
    assert not any(t in second for t in texts), second


def test_each_group_gets_only_its_own_messages(gateway):
    """If this fails, what was said in one group or chat leaks into another, or is lost to it."""
    north, south = group("north"), group("south")
    ours = chatter(gateway, north, "north", 1)[0]
    theirs = chatter(gateway, south, "south", 1)[0]
    direct = last_user_text(gateway.ask("direct-marker"))
    assert ours not in direct and theirs not in direct, direct
    seen_north = asked_with(gateway, north, "north-marker")
    assert ours in seen_north and theirs not in seen_north, seen_north
    seen_south = asked_with(gateway, south, "south-marker")
    assert theirs in seen_south and ours not in seen_south, seen_south


def test_fifty_messages_are_kept_by_default(gateway):
    """If this fails, the bot forgets recent talk too early, or an unbounded backlog floods its prompt."""
    where = group("fifty")
    texts = chatter(gateway, where, "fifty", 53)
    seen = asked_with(gateway, where, "fifty-marker")
    assert [t for t in texts if t in seen] == texts[-50:]


def test_256_groups_are_remembered_and_no_more(gateway):
    """If this fails, a bot in many groups forgets them too early, or its memory grows without bound."""
    groups = [group(f"many{i:03d}") for i in range(257)]
    for i, where in enumerate(groups):
        gateway.signal.say(f"many-{i:03d}-said", group=where)
    kept = asked_with(gateway, groups[1], "many-kept-marker")
    assert "many-001-said" in kept, kept
    dropped = asked_with(gateway, groups[0], "many-dropped-marker")
    assert "many-000-said" not in dropped, dropped


def test_a_slash_command_works_and_drops_the_block(gateway):
    """If this fails, a mentioned command stops working after group chatter, or old chatter resurfaces later."""
    where = group("slash")
    gateway.ask("slash-before-marker", group=where)
    plain = gateway.command("/help", group=where)
    texts = chatter(gateway, where, "slash", 2)
    asked = len(gateway.model.requests)
    after_chatter = gateway.command("/help", group=where)
    assert "/new" in plain and "/new" in after_chatter, after_chatter
    later = asked_with(gateway, where, "slash-after-marker")
    assert not any(t in later for t in texts), later
    assert not any(t in last_user_text(b) for b in gateway.model.requests[asked:] for t in texts)


def test_the_system_prompt_does_not_change_with_the_backfill(gateway):
    """If this fails, every backfill breaks the prompt cache, so each mention gets slower and costlier."""
    where = group("stable")
    before = gateway.ask("stable-first-marker", group=where)
    texts = chatter(gateway, where, "stable", 2)
    with_block = gateway.ask("stable-second-marker", group=where)
    assert all(t in last_user_text(with_block) for t in texts)
    assert system_text(with_block) == system_text(before)


def _assert_keeps_last_four(gw, tag):
    where = group(tag)
    texts = chatter(gw, where, tag, 7)
    seen = asked_with(gw, where, f"{tag}-marker")
    assert [t for t in texts if t in seen] == texts[-4:], seen


def test_the_limit_setting_is_honoured(own_gateway):
    """If this fails, history_backfill_limit does not control how much group talk the bot is given."""
    _assert_keeps_last_four(own_gateway(extra={"history_backfill_limit": 4}), "keylimit")


def test_the_limit_variable_is_honoured(own_gateway):
    """If this fails, SIGNAL_HISTORY_BACKFILL_LIMIT does not control how much group talk the bot is given."""
    _assert_keeps_last_four(own_gateway(env={"SIGNAL_HISTORY_BACKFILL_LIMIT": "4"}), "envlimit")


def _assert_nothing_attached(gw, tag):
    where = group(tag)
    texts = chatter(gw, where, tag, 3)
    seen = asked_with(gw, where, f"{tag}-marker")
    assert BLOCK not in seen and not any(t in seen for t in texts), seen


def test_the_setting_turns_backfill_off(own_gateway):
    """If this fails, a user who set history_backfill: false still has group talk sent to the model."""
    _assert_nothing_attached(own_gateway(extra={"history_backfill": False}), "keyoff")


def test_the_variable_turns_backfill_off(own_gateway):
    """If this fails, a user who set SIGNAL_HISTORY_BACKFILL=false still has group talk sent to the model."""
    _assert_nothing_attached(own_gateway(env={"SIGNAL_HISTORY_BACKFILL": "false"}), "envoff")


def test_a_limit_of_zero_turns_backfill_off(own_gateway):
    """If this fails, a user who set the limit to 0 still has group talk sent to the model."""
    _assert_nothing_attached(own_gateway(extra={"history_backfill_limit": 0}), "zero")


def test_backfill_works_with_require_mention_from_the_environment(own_gateway):
    """If this fails, users who set SIGNAL_REQUIRE_MENTION=true get a bot that is blind to the group's talk."""
    gw = own_gateway(env={"SIGNAL_REQUIRE_MENTION": "true"}, without=("require_mention",))
    where = group("envmention")
    texts = chatter(gw, where, "envmention", 2)
    seen = asked_with(gw, where, "envmention-marker")
    assert BLOCK in seen and all(t in seen for t in texts), seen


def test_nothing_changes_without_require_mention(own_gateway):
    """If this fails, a bot that answers every message starts repeating earlier ones as missed history."""
    gw = own_gateway(extra={"require_mention": False})
    where = group("open")
    for marker in ("open-first-marker", "open-second-marker"):
        gw.signal.say(marker, group=where)
        body = until(lambda: gw.model.find(marker))
        assert body, "an unmentioned message was not answered\n" + gw.tail()
        assert BLOCK not in last_user_text(body)
        assert until(lambda: gw.signal.heard(body["duty_reply"])), gw.tail()
    assert BLOCK not in asked_with(gw, where, "open-third-marker")


def test_buffered_messages_stay_in_memory_and_are_gone_after_a_restart(own_gateway):
    """If this fails, talk that never addressed the bot is stored on disk or outlives a restart."""
    gw = own_gateway()
    where = group("restart")
    texts = chatter(gw, where, "restart", 2)
    gw.ask("restart-elsewhere-marker", group=group("elsewhere"))  # so the two above have been read
    stored = [str(p) for p in gw.base.rglob("*")
              if p.is_file() and p.suffix != ".log" and any(t.encode() in p.read_bytes() for t in texts)]
    assert not stored

    gw.proc.kill()
    gw.proc.wait(10)
    duty_kit.stop_leftovers(gw.base)
    gw.signal.stop_events()  # ends the old event stream so it cannot swallow the next message
    gw.signal.listening.clear()
    gw.start()
    seen = asked_with(gw, where, "restart-marker")
    assert not any(t in seen for t in texts), seen
