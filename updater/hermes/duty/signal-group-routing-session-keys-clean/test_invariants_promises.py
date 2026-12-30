"""fix/signal-group-routing-session-keys-clean: whatever is meant for a Signal group arrives in exactly that group.

The invariant: however a group is named (a target the user wrote, a stored job, a session key) and whichever part
of Hermes sends, the Signal daemon is asked to send to that group's id, unchanged. No message goes to a chat named
"group", to a shortened id, to another group or to nobody.
"""

import asyncio
import base64
import dataclasses
import importlib
import inspect
import json
import pkgutil
import re
from unittest.mock import MagicMock

from duty_kit import ALICE, BOB, BOT, FakeSignal, Gateway, hermes, text_of, until, write_config


def _id(data):
    return base64.b64encode(data).decode()


# Ids as Signal makes them: 32 bytes in base64. The letters '+', '/' and '=' and look-alikes are what breaks parsers.
IDS = [
    _id(bytes(range(0xF8, 0x100)) * 4),  # '+' and '/' all over
    _id(b"\xff" * 32),  # '//////…'
    _id(b"\xfb\xef\xbe" * 10 + b"\xfb\xef"),  # '++++…'
    _id(bytes(32)),  # 'AAAA…'
    _id(bytes(31) + b"\x01"),  # the same start as the one above
    _id(b"duty group 1234567890 thread:42!"),
]


def _group_in(daemon, text):
    """The recipients of every message that holds *text*."""
    return [(m.get("groupId"), m.get("recipient")) for m in daemon.sent if text in str(m.get("message") or "")]


def _assert_only_real_groups(daemon, people=()):
    for m in daemon.sent:
        assert m.get("groupId") in IDS or (not m.get("groupId") and m.get("recipient") in [[p] for p in people] + list(people)), \
            f"sent to nobody's chat: {m}"


def _settings(daemon):
    return {"signal": {"enabled": True, "extra": {"http_url": daemon.url, "account": BOT}}}


def _keys(group_id):
    """Every session key the gateway may build for a chat in this group."""
    from gateway.config import Platform
    from gateway.session import SessionSource, build_session_key

    for sender in (ALICE, BOB, "+15550100001", None):
        for per_user in (False, True):
            for profile in (None, "work"):
                yield build_session_key(
                    SessionSource(platform=Platform.SIGNAL, chat_id=f"group:{group_id}", chat_type="group", user_id=sender),
                    group_sessions_per_user=per_user, profile=profile)


def _parsers(first_parameters):
    """Every function of the gateway, cron and the tools that takes just such a text and, by its name, takes it apart."""
    import cron
    import gateway
    import tools

    for package in (gateway, cron, tools):
        for info in pkgutil.iter_modules(package.__path__, package.__name__ + "."):
            try:
                module = importlib.import_module(info.name)
            except Exception:
                continue  # an optional dependency
            for name, function in vars(module).items():
                if not inspect.isfunction(function) or inspect.iscoroutinefunction(function) or function.__module__ != info.name:
                    continue
                if not re.search(r"(^|_)(parse|split|decode|derive|recover|chat|origin|route|target)(_|$)", name):
                    continue
                wanted = [p for p in inspect.signature(function).parameters.values() if p.default is p.empty
                          and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
                if len(wanted) == 1 and wanted[0].name in first_parameters:
                    yield f"{info.name}.{name}", function


def _chat_ids(value):
    """The chat ids in whatever a function returned."""
    if dataclasses.is_dataclass(value):
        value = {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        return [v for k, v in value.items() if k == "chat_id" and v] + [c for v in value.values() for c in _chat_ids(v)]
    return [c for v in value for c in _chat_ids(v)] if isinstance(value, (list, tuple)) else []


def test_a_written_group_is_read_back_unchanged(hermes_home):
    """If this fails, some part of the gateway takes the id of a Signal group for something else: a chat named
    'group', a topic of it, or a member."""
    from gateway.delivery import DeliveryTarget

    for group_id in IDS:
        for platform in ("signal", "Signal", "SIGNAL"):
            target = DeliveryTarget.parse(f"{platform}:group:{group_id}")
            assert (target.chat_id, target.thread_id) == (f"group:{group_id}", None), target
            again = DeliveryTarget.parse(target.to_string())
            assert (again.platform, again.chat_id) == (target.platform, target.chat_id), target.to_string()

    looked = 0
    for name, function in _parsers({"session_key", "key", "target", "deliver", "delivery"}):
        for group_id in IDS:
            texts = list(_keys(group_id)) if "key" in str(inspect.signature(function)) else [f"signal:group:{group_id}"]
            for text in texts:
                try:
                    found = _chat_ids(function(text))
                except Exception:
                    continue  # not made for such a text
                looked += bool(found)
                assert set(found) <= {f"group:{group_id}"}, f"{name}({text!r}) finds the chat {found}"
    assert looked, "no function reads a chat from a session key any more"


def test_a_message_sent_to_a_group_reaches_it(hermes_home):
    """If this fails, `hermes send` or the agent's send_message tool loses messages to some Signal groups."""
    daemon = FakeSignal()
    try:
        write_config(hermes_home, "http://127.0.0.1:9", platforms=_settings(daemon))
        from tools.send_message_tool import send_message_tool

        for n, group_id in enumerate(IDS):
            for form in (f"signal:group:{group_id}", f"Signal:group:{group_id}", f" signal:group:{group_id} "):
                text = f"note {n} {len(form)} {form[0]}."
                said = send_message_tool({"action": "send", "target": form, "message": text})
                assert _group_in(daemon, text) == [(group_id, None)], f"{form!r}: {said}"
        code, out = hermes("send", "--to", f"signal:group:{IDS[2]}", "--subject", "[CI]", "from the shell", home=hermes_home)
        assert code == 0 and _group_in(daemon, "from the shell") == [(IDS[2], None)], out
        _assert_only_real_groups(daemon)
    finally:
        daemon.close()


def test_scheduled_jobs_reach_the_groups_they_name(hermes_home):
    """If this fails, a scheduled report or its failure notice does not show up in the Signal group chosen for it,
    whether the group was written down, is where the job was made, or is the home channel."""
    daemon = FakeSignal()
    scripts = hermes_home / "scripts"
    scripts.mkdir()
    try:
        write_config(hermes_home, "http://127.0.0.1:9", platforms={"signal": {
            **_settings(daemon)["signal"], "home_channel": {"platform": "signal", "chat_id": f"group:{IDS[5]}", "name": "Home"}}})
        from cron.jobs import create_job, trigger_job

        def origin(group_id):
            return {"platform": "signal", "chat_id": f"group:{group_id}", "chat_name": "Team", "chat_type": "group", "user_id": ALICE}

        wanted = {}
        for name, groups, fails, settings in (
            ("one", [IDS[0]], False, {"deliver": f"signal:group:{IDS[0]}"}),
            ("several", IDS[1:4], False, {"deliver": ",".join(f"signal:group:{i}" for i in IDS[1:4])}),
            ("origin", [IDS[4]], False, {"deliver": "origin", "origin": origin(IDS[4])}),
            ("elsewhere", [IDS[3]], False, {"deliver": f"signal:group:{IDS[3]}", "origin": origin(IDS[4])}),
            ("home", [IDS[5]], False, {"deliver": "signal"}),
            ("failing", [IDS[0]], True, {"deliver": f"signal:group:{IDS[0]}"}),
            ("failing-elsewhere", [IDS[2]], True, {"deliver": "local", "failure_deliver": f"signal:group:{IDS[2]}"}),
        ):
            (scripts / f"{name}.sh").write_text(f"echo report-{name}-end\nexit {int(fails)}\n", encoding="utf-8")
            job = create_job(None, "every 4h", name=f"job-{name}", script=f"{name}.sh", no_agent=True, **settings)
            trigger_job(job["id"])
            wanted[name] = sorted((i, None) for i in groups)
        code, out = hermes("cron", "tick", home=hermes_home)
        assert code == 0, out
        until(lambda: len(daemon.sent) >= sum(map(len, wanted.values())), 5)
        got = {name: sorted(_group_in(daemon, f"report-{name}-end")) for name in wanted}
        assert got == wanted, out
        _assert_only_real_groups(daemon)
    finally:
        daemon.close()


def test_the_gateways_own_messages_find_the_group_by_its_session_key(hermes_home):
    """If this fails, after a restart that lost where a chat came from, a background result, a subagent's result or
    a notice about interrupted work goes to a chat named 'group', or to the wrong group."""
    daemon = FakeSignal()

    async def run():
        from gateway.config import Platform, load_gateway_config
        from gateway.run import GatewayRunner

        config = load_gateway_config()
        runner = GatewayRunner(config)
        for group_id in IDS:
            for key in _keys(group_id):
                for kind in ("completion", "watch_match", "async_delegation", "heartbeat", "some_new_event"):
                    source = runner._build_process_event_source({"type": kind, "session_key": key, "session_id": "proc_duty"})
                    assert source is not None and source.chat_id == f"group:{group_id}", f"{kind}, {key}: {source}"
                event = {"type": "async_delegation", "session_key": key}
                runner._enrich_async_delegation_routing(event)
                assert event.get("chat_id") == f"group:{group_id}", event

        adapter = runner._create_adapter(Platform.SIGNAL, config.platforms[Platform.SIGNAL])
        assert await adapter.connect()
        runner.adapters[Platform.SIGNAL] = adapter
        runner._restart_drain_timeout = 0.1
        for n, group_id in enumerate(IDS):  # work in progress in every group, each with another kind of key
            keys = [k for k in _keys(group_id) if k.startswith("agent:main:")]
            runner._running_agents[keys[n % len(keys)]] = MagicMock()
        try:
            await runner.stop()
        finally:
            daemon.stop_events()
            await adapter.disconnect()

    try:
        write_config(hermes_home, "http://127.0.0.1:9", platforms=_settings(daemon))
        asyncio.run(run())
        assert {m.get("groupId") for m in daemon.sent} == set(IDS), daemon.sent
        _assert_only_real_groups(daemon)
    finally:
        daemon.close()


def test_what_an_agent_in_a_group_sets_off_stays_in_the_right_group(tmp_path_factory):
    """If this fails, in a running gateway an answer, a message to another group, a background task, a subagent or
    a job made in a Signal group ends up in the wrong chat."""
    here, there = IDS[0], IDS[1]
    gw = Gateway(tmp_path_factory.mktemp("routing"))
    scripts = gw.home / "scripts"
    scripts.mkdir()
    (scripts / "tide.sh").write_text("echo tide-table-end\n", encoding="utf-8")

    def tools(body):
        asked = text_of(body["messages"][-1].get("content"))
        if "route-send?" in asked:
            return {"tool": "send_message", "args": {"action": "send", "target": f"signal:group:{there}", "message": "sent-across-end"}}
        if "route-job?" in asked:
            return {"tool": cron[0], "args": {"action": "create", "schedule": "every 4h", "name": "tide", "script": "tide.sh",
                                                "no_agent": True, "deliver": f"origin,signal:group:{there}"}}
        if "route-process?" in asked:
            return {"tool": "terminal", "args": {"command": "echo harbour-is-open", "background": True, "notify_on_complete": True}}
        if "harbour-is-open" in asked and body["messages"][-1].get("role") == "user":
            return "the-process-ended-end"
        return None

    gw.model.rules.append(tools)
    try:
        gw.start()
        body = gw.ask("route-plain?", group=here)
        available = {t["function"]["name"] for t in body.get("tools") or []}
        cron = [name for name in available if name.startswith("cron")]
        assert _group_in(gw.signal, body["duty_reply"]) == [(here, None)]
        gw.ask("route-other?", group=there, sender=BOB, name="Bob")
        waiting = []
        for question, tool, text, groups in (("route-send?", "send_message", "sent-across-end", [there]),
                                             ("route-process?", "terminal", "the-process-ended-end", [here])):
            if tool in available:
                gw.signal.say(question, group=here, mention=True)
                assert until(lambda: gw.signal.heard(text), 30), f"{question}: nothing came\n" + gw.tail()
                waiting.append((text, groups))
        gw.signal.say("/bg route-behind?", group=here, mention=True)
        behind = until(lambda: next((b for b in gw.model.requests if "route-behind?" in json.dumps(b["messages"][-1:]) and b.get("tools")
                                     and gw.signal.heard(str(b.get("duty_reply")))), None), 30)
        assert behind, "the background task did not report\n" + gw.tail()
        waiting.append((behind["duty_reply"], [here]))
        if cron:
            gw.signal.say("route-job?", group=here, mention=True)
            assert until(lambda: (gw.home / "cron" / "jobs.json").exists(), 30), "the job was not made\n" + gw.tail()
            _code, out = hermes("cron", "run", "tide", home=gw.home)
            _code, out = hermes("cron", "tick", home=gw.home)
            assert until(lambda: len(_group_in(gw.signal, "tide-table-end")) >= 2, 20), out
            waiting.append(("tide-table-end", [here, there]))
        for text, groups in waiting:
            assert sorted(set(_group_in(gw.signal, text))) == sorted((g, None) for g in groups), \
                f"{text!r} went to {_group_in(gw.signal, text)}"
        _assert_only_real_groups(gw.signal, people=[ALICE])
    finally:
        gw.stop()
