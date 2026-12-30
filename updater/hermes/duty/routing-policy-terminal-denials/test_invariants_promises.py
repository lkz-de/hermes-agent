"""fix/routing-policy-terminal-denials as an invariant: a denied route gets no request, wherever it is written and
however the program came to choose it.

The places are read from the program: every section of its default settings that can name a model route, every side
job, every chat command that takes a text. The denied endpoint counts what reaches it; the same run without the
policy shows that it would have been used."""

import asyncio
import base64
import json
import re
import time

import pytest

from duty_kit import FakeModel, Gateway, _Quiet, _Server, last_user_text, until, write_config

SAY = [{"role": "user", "content": "invariant-prompt: water the plants?"}]
BAN_HOST = {"base_url_hosts": ["localhost"]}


class _Broken(_Server):
    """An endpoint that is out of order in the way *code* says."""

    def __init__(self):
        broken = self
        self.code = 402

        class Handler(_Quiet):
            def do_GET(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_error(broken.code)

            do_POST = do_GET

        super().__init__(Handler)


@pytest.fixture
def denied():
    """The endpoint that is forbidden; its host name tells it from the allowed one."""
    model = FakeModel()
    model.url = model.url.replace("127.0.0.1", "localhost")
    yield model
    model.close()


@pytest.fixture
def broken():
    server = _Broken()
    yield server
    server.close()


def route(server, model="fake-model", **more):
    return {"provider": "custom", "model": model, "base_url": f"{server.url}/v1", "api_key": "duty-placeholder", **more}


def main(server, model="fake-model"):
    made = route(server, model)
    return {**made, "default": made.pop("model")}


def named(server, name="forbidden"):
    return [{"name": name, "base_url": f"{server.url}/v1", "api_key": "duty-placeholder", "model": "fake-model"}]


def side_jobs():
    """Every side job the default settings know."""
    from hermes_cli.config import DEFAULT_CONFIG

    jobs = [name for name, spec in (DEFAULT_CONFIG.get("auxiliary") or {}).items() if isinstance(spec, dict) and "provider" in spec]
    assert "compression" in jobs, "the side jobs are configured in another place now"
    return jobs


def ask_side_job(task, how="sync", **kw):
    """Run a side job as the program does; a refusal is an answer too."""
    from agent.auxiliary_client import async_call_llm, call_llm

    try:
        if how == "sync":
            call_llm(task=task, messages=SAY, max_tokens=20, **kw)
        else:
            asyncio.run(async_call_llm(task=task, messages=SAY, max_tokens=20, **kw))
        return "answered"
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


def settings(home, allowed, deny, **sections):
    """Settings whose main route is *allowed*, with the bans of *deny* (None: no policy at all)."""
    policy = {} if deny is None else {"routing_policy": {"enabled": True, "deny": deny}}
    write_config(home, allowed.url, **{**policy, **sections})


# ── side jobs ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ban", ["host", "model", "provider"])
def test_no_side_job_reaches_a_denied_route(hermes_home, fake_model, denied, ban):
    """If this fails, some side job (a title, a summary, a judge, ...) sends the conversation to a denied route."""
    deny = {"host": BAN_HOST, "model": {"models": ["denied-*"]}, "provider": {"providers": ["forbidden"]}}[ban]
    spec = {"host": route(denied), "model": route(denied, "vendor/denied-4"),
            "provider": {"provider": "forbidden", "model": "fake-model"}}[ban]
    jobs, used = side_jobs(), []
    everywhere = {"custom_providers": named(denied), "auxiliary": dict.fromkeys(jobs, spec)}
    settings(hermes_home, fake_model, deny, **everywhere)
    for task in jobs:
        for how in ("sync", "async"):
            said = ask_side_job(task, how)
            assert not denied.requests, f"{task} ({how}) reached the denied route"
            assert said == "answered" or "policy" in said.lower(), f"{task} was refused, but not by the policy: {said}"

    settings(hermes_home, fake_model, None, **everywhere)
    for task in jobs:
        seen = len(denied.requests)
        ask_side_job(task)
        used += [task] * (len(denied.requests) > seen)
    assert len(used) >= len(jobs) // 2, f"without the policy only {used} use the route, so nothing can be concluded"


@pytest.mark.parametrize("code", [402, 429])
def test_no_outage_leads_a_side_job_to_a_denied_route(hermes_home, fake_model, denied, broken, code):
    """If this fails, a side job whose own provider is down is sent on to a denied one."""
    broken.code = code
    places = {
        "the main model": {"model": main(denied)},
        "its own fallback": {"auxiliary": {"fallback_chain": [route(denied)]}},
        "the general fallback": {"fallback_providers": [route(denied)]},
        "a named fallback": {"fallback_providers": [{"provider": "forbidden", "model": "fake-model"}]},
    }
    reachable = 0
    for deny in (BAN_HOST, None):
        for place, sections in places.items():
            own = {**route(broken), **(sections.get("auxiliary") or {})}
            settings(hermes_home, fake_model, deny, custom_providers=named(denied),
                     **{**sections, "auxiliary": dict.fromkeys(side_jobs(), own)})
            seen = len(denied.requests)
            for task in ("compression", "title_generation"):
                ask_side_job(task)
            if deny:
                assert not denied.requests, f"{place} is denied and was used after an outage"
            reachable += len(denied.requests) > seen
    assert reachable >= 2, "without the policy no fallback is used either, so nothing can be concluded"


def test_no_spelling_of_a_route_gets_past_the_ban(hermes_home, fake_model, denied):
    """If this fails, a denied host or model is reached by writing it a little differently."""
    url, port = denied.url, denied.url.rpartition(":")[2]
    hosts = [url, url.replace("localhost", "LocalHost"), url.replace("localhost", "localhost."), f"http://user:word@localhost:{port}"]
    models = ["denied-4", "vendor/denied-4", "Vendor/DENIED-4", "denied-4:free", "denied-4[1m]", " denied-4 "]
    settings(hermes_home, fake_model, {**BAN_HOST, "models": ["denied-*"]})
    for direct in [route(denied, base_url=f"{h}/v1") for h in hosts] + [route(fake_model, m) for m in models]:
        for sections in ({}, {"auxiliary": {"compression": direct}}):
            settings(hermes_home, fake_model, {**BAN_HOST, "models": ["denied-*"]}, **sections)
            said = ask_side_job("compression", **({} if sections else direct))
            wrong = [b.get("model") for b in fake_model.requests if "denied" in str(b.get("model")).lower()]
            assert not denied.requests and not wrong, f"{direct} was used: {said}"


# ── scheduled jobs ──────────────────────────────────────────────────────────

def test_no_scheduled_job_reaches_a_denied_route(hermes_home, fake_model, denied):
    """If this fails, a scheduled job with a model of its own, or the general one for jobs, uses a denied route."""
    from cron.jobs import get_job
    from cron.scheduler import run_one_job
    from tools.cronjob_tools import cronjob

    def job(**options):
        made = json.loads(cronjob(action="create", schedule="every 1h", prompt=SAY[0]["content"], deliver="local", **options))
        assert made.get("success"), made
        return made["job_id"]

    settings(hermes_home, fake_model, None, custom_providers=named(denied))
    own, plain = job(provider="forbidden", model="fake-model"), job()
    for deny in (BAN_HOST, None):
        settings(hermes_home, fake_model, deny, custom_providers=named(denied),
                 cron={"provider": "forbidden", "model": "fake-model"})
        for job_id in (own, plain):
            run_one_job(get_job(job_id))
        if deny:
            assert not denied.requests, "a scheduled job reached the denied route"
    assert denied.requests, "without the policy no job uses the route either, so nothing can be concluded"


# ── a running gateway ───────────────────────────────────────────────────────

def _routes_in_settings(server):
    """The default settings' sections that can name a route, all of them naming *server*."""
    from hermes_cli.config import DEFAULT_CONFIG

    def visit(node, key=""):
        if not isinstance(node, dict):
            return None
        if "provider" in node and ("base_url" in node or "model" in node):
            return route(server) if "base_url" in node else {"provider": "forbidden", "model": "fake-model"}
        found = {k: v for k in node if (v := visit(node[k], k))}
        return found or None

    found = visit({k: v for k, v in DEFAULT_CONFIG.items() if k not in ("model", "platforms", "tools")})
    assert "auxiliary" in found and "delegation" in found, sorted(found or {})
    # A bare address (or only a model) for subagents is not covered by the patch today; a named provider is.
    found["delegation"] = {"provider": "forbidden", "model": "fake-model"}
    return found


def _text_commands():
    """Every chat command that takes a text of the user's, for the model to work on."""
    from hermes_cli.commands import COMMAND_REGISTRY

    return [c.name for c in COMMAND_REGISTRY if not c.cli_only
            and re.search(r"prompt|question|instruction|task|message|text|ask|<what|notes", c.args_hint or "")]


def test_no_message_or_command_of_a_chat_reaches_a_denied_route(tmp_path_factory, denied, broken):
    """If this fails, some command, side job, subagent, fallback or model switch of a chat sends it to a denied
    route; or a chat that was already running keeps using a route after the owner has denied it."""
    commands = _text_commands()
    assert {"bg", "background", "btw"} & set(commands), commands
    gw = Gateway(tmp_path_factory.mktemp("policy-gateway"))
    count = iter(range(1000))

    def group():
        return base64.b64encode(f"duty-invariant-policy-{next(count):03d}".encode()).decode()

    def delegating(body):
        if "hand this over" in last_user_text(body) and body["messages"][-1].get("role") == "user":
            return {"tool": "delegate_task", "args": {"goal": "count the pots"}}
        return None

    def use(deny, **sections):
        policy = {} if deny is None else {"routing_policy": {"enabled": True, "deny": deny}}
        (gw.home / "config.yaml").write_text(json.dumps({**base, "custom_providers": named(denied), **policy, **sections}),
                                             encoding="utf-8")

    def sweep(texts):
        """Every text in a chat of its own, all at once; returns when each chat has heard something."""
        since = len(gw.signal.sent)
        chats = {group(): text for text in texts}
        for chat, text in chats.items():
            gw.signal.say(text, group=chat, mention=True)
        until(lambda: set(chats) <= {m.get("groupId") for m in gw.signal.sent[since:]}, 4)

    def assert_untouched(when):
        assert not denied.requests, f"{when}: the denied route got {last_user_text(denied.requests[0])[:200]!r}\n" + gw.tail()

    everything = [f"/{name} water the plants" for name in commands] + ["water the plants", "hand this over"]
    gw.model.rules.append(delegating)
    try:
        gw.start()
        base = json.loads((gw.home / "config.yaml").read_text(encoding="utf-8"))
        running = group()
        gw.ask("this chat is running already", group=running)

        use(BAN_HOST, **_routes_in_settings(denied))
        sweep(everything)
        gw.ask("still there?", group=running)
        assert_untouched("the main route is allowed, every other one is denied")

        use(BAN_HOST, model=main(broken), fallback_providers=[route(denied)])
        sweep(["water the plants", "/bg water the plants"])
        assert_untouched("the main provider is down and its fallback is denied")

        use(BAN_HOST)
        for how in ("", " --global"):
            chat = group()
            gw.command(f"/model fake-model --provider forbidden{how}", group=chat)
            sweep(["water the plants"])
            gw.signal.say("and in this chat?", group=chat, mention=True)
        gw.ask("and here?", group=running)
        assert_untouched("someone switched to the denied provider")

        use(None, model=main(denied))
        chats = [group(), group()]
        for chat in chats:  # both chats use the route while it is allowed
            gw.signal.say("a first question", group=chat, mention=True)
        assert until(lambda: len([b for b in denied.requests if "a first question" in last_user_text(b)]) >= 2), gw.tail()
        assert until(lambda: set(chats) <= {m.get("groupId") for m in gw.signal.sent}), gw.tail()
        use(BAN_HOST, model=main(denied))
        since = len(gw.signal.sent)
        for chat in chats:
            gw.signal.say("a later question", group=chat, mention=True)
        until(lambda: set(chats) <= {m.get("groupId") for m in gw.signal.sent[since:]}, 4)
        # words of its own: a command from above may still be retrying while the route was allowed for a moment
        sweep([text.replace("water the plants", "feed the cat") for text in everything if text != "hand this over"])
        for body in denied.requests:
            said = json.dumps(body.get("messages"))
            assert "a later question" not in said and "feed the cat" not in said, said[-600:]
        use(None)
        gw.ask("allowed again?", group=group())
    finally:
        gw.stop()
