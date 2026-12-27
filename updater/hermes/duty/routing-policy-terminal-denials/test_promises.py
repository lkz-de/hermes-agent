"""fix/routing-policy-terminal-denials: the promises test_duty.py does not cover from start to end."""

import json
import subprocess
import sys

import pytest

from duty_kit import ROOT, FakeModel, _Quiet, _Server, clean_env, last_user_text, write_config

PROMPT = "promise-prompt: water the plants?"


@pytest.fixture
def other():
    """A second model endpoint, under another host name so that a policy can tell the two apart."""
    model = FakeModel()
    model.url = model.url.replace("127.0.0.1", "localhost")
    yield model
    model.close()


def cli(home, *args, **env):
    done = subprocess.run([sys.executable, str(ROOT / "hermes"), *args], cwd=ROOT, env={**clean_env(home.parent), **env},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    return done.stdout + done.stderr


def route(model, name="fake-model"):
    return {"provider": "custom", "default": name, "base_url": f"{model.url}/v1", "api_key": "duty-placeholder"}


def spare(model):
    return [{"name": "spare", "base_url": f"{model.url}/v1", "api_key": "duty-placeholder", "model": "fake-model"}]


def got(model, needle=PROMPT):
    """The requests that carried *needle*, in any message."""
    return [b for b in model.requests if needle in json.dumps(b.get("messages"))]


def assert_refused(out, *models):
    for model in models:
        assert not got(model), "a forbidden route was sent the conversation\n" + out[-2000:]
    assert "policy" in out.lower(), "nothing was sent, but the user is not told it was the policy\n" + out[-2000:]


def assert_answered(out, model):
    assert got(model), "an allowed route got no request\n" + out[-2000:]


def specify(home, url, **config):
    """``hermes kanban specify``: a command whose only model call is a side job."""
    write_config(home, url)
    created = cli(home, "kanban", "create", PROMPT, "--triage", "--json")
    task = json.loads(created[created.index("{"):created.rindex("}") + 1])["id"]
    write_config(home, url, **config)
    return cli(home, "kanban", "specify", task)


def specifier(endpoint, **extra):
    """An explicitly configured endpoint for that side job."""
    return {"triage_specifier": {"provider": "custom", "base_url": f"{endpoint.url}/v1", "api_key": "duty-placeholder",
                                 **extra}}


def test_a_policy_that_is_switched_off_changes_nothing(hermes_home, fake_model):
    """If this fails, a user who turned the policy off is still refused their model."""
    write_config(hermes_home, fake_model.url, routing_policy={
        "enabled": False, "require_explicit": True,
        "deny": {"providers": ["custom"], "models": ["*"], "base_url_hosts": ["127.0.0.1"]}})
    assert_answered(cli(hermes_home, "-z", PROMPT), fake_model)


def test_a_denied_provider_gets_no_main_request(hermes_home, fake_model):
    """If this fails, the main chat goes to a provider the owner has denied."""
    write_config(hermes_home, fake_model.url, routing_policy={"enabled": True, "deny": {"providers": ["custom"]}})
    assert_refused(cli(hermes_home, "-z", PROMPT), fake_model)


def test_a_model_glob_bans_matching_main_models_only(hermes_home, fake_model):
    """If this fails, the main chat uses a model the owner's pattern forbids, or loses one it does not match."""
    policy = {"enabled": True, "deny": {"models": ["vendor-q/*-preview-*"]}}
    write_config(hermes_home, fake_model.url, model=route(fake_model, "vendor-q/big-preview-4"), routing_policy=policy)
    assert_refused(cli(hermes_home, "-z", PROMPT), fake_model)
    write_config(hermes_home, fake_model.url, model=route(fake_model, "vendor-q/big-4"), routing_policy=policy)
    assert_answered(cli(hermes_home, "-z", PROMPT), fake_model)


def test_a_denied_host_covers_its_subdomains(hermes_home, fake_model):
    """If this fails, a subdomain of a denied host still receives chats."""
    write_config(hermes_home, fake_model.url,
                 model={**route(fake_model), "base_url": "http://eu.api.blocked.example/v1"},
                 routing_policy={"enabled": True, "deny": {"base_url_hosts": ["api.blocked.example"]}})
    # the fake model stands in as the HTTP proxy, so a request to the made-up host would arrive there
    out = cli(hermes_home, "-z", PROMPT, HTTP_PROXY=fake_model.url, http_proxy=fake_model.url, ALL_PROXY="",
              all_proxy="")
    assert_refused(out, fake_model)


def test_a_host_that_only_ends_in_the_same_letters_is_allowed(hermes_home, fake_model, other):
    """If this fails, a ban on one host also takes away unrelated hosts whose names end the same way."""
    write_config(hermes_home, fake_model.url, model=route(other),
                 routing_policy={"enabled": True, "deny": {"base_url_hosts": ["ocalhost"]}})
    assert_answered(cli(hermes_home, "-z", PROMPT), other)


def test_a_host_written_as_a_url_is_denied(hermes_home, fake_model):
    """If this fails, a ban written as a URL is accepted but forbids nothing."""
    write_config(hermes_home, fake_model.url, routing_policy={
        "enabled": True, "deny": {"base_url_hosts": ["https://127.0.0.1:4/some/path"]}})
    assert_refused(cli(hermes_home, "-z", PROMPT), fake_model)


def test_require_explicit_forbids_provider_discovery(hermes_home, fake_model):
    """If this fails, Hermes picks a provider by itself although the owner demanded an explicit one."""
    model = {k: v for k, v in route(fake_model).items() if k != "provider"}
    write_config(hermes_home, fake_model.url, model=model, routing_policy={"enabled": True, "require_explicit": True})
    assert_refused(cli(hermes_home, "-z", PROMPT), fake_model)
    write_config(hermes_home, fake_model.url, routing_policy={"enabled": True, "require_explicit": True})
    assert_answered(cli(hermes_home, "-z", PROMPT), fake_model)


def test_require_explicit_forbids_a_silent_default_model(hermes_home, fake_model):
    """If this fails, a side job configured without a model gets one picked for it although the owner demanded
    an explicit one."""
    out = specify(hermes_home, fake_model.url, auxiliary=specifier(fake_model),
                  routing_policy={"enabled": True, "require_explicit": True})
    assert_refused(out, fake_model)
    out = specify(hermes_home, fake_model.url, auxiliary=specifier(fake_model))
    assert_answered(out, fake_model)


def test_a_denied_provider_is_refused_before_credentials_are_looked_up(hermes_home, fake_model):
    """If this fails, Hermes goes looking for the credentials of a forbidden provider, and the user is asked
    for a key instead of being told the provider is banned."""
    write_config(hermes_home, fake_model.url,
                 routing_policy={"enabled": True, "deny": {"providers": ["openrouter"]}})
    out = cli(hermes_home, "-z", PROMPT, "--provider", "openrouter", "-m", "vendor-q/big-4")
    assert_refused(out, fake_model)


def test_the_endpoint_actually_resolved_is_checked_too(hermes_home, fake_model, other):
    """If this fails, a provider whose name is allowed but whose endpoint turns out to be a denied host
    receives the chat."""
    write_config(hermes_home, fake_model.url,
                 routing_policy={"enabled": True, "deny": {"base_url_hosts": ["localhost"]}})
    out = cli(hermes_home, "-z", PROMPT, "--provider", "lmstudio", "-m", "fake-model",
              LM_BASE_URL=f"{other.url}/v1", LM_API_KEY="duty-placeholder")
    assert_refused(out, other)


def test_another_providers_denied_host_does_not_block_an_allowed_choice(hermes_home, fake_model, other):
    """If this fails, a ban on the configured default's host also takes away the allowed providers the user picks."""
    write_config(hermes_home, fake_model.url, model=route(other), custom_providers=spare(fake_model),
                 routing_policy={"enabled": True, "deny": {"base_url_hosts": ["localhost"]}})
    out = cli(hermes_home, "-z", PROMPT, "--provider", "spare", "-m", "fake-model")
    assert_answered(out, fake_model)
    assert not got(other)


def test_a_denied_primary_is_not_replaced_by_the_fallback(hermes_home, fake_model, other):
    """If this fails, asking for a forbidden route quietly runs the chat somewhere else."""
    write_config(hermes_home, fake_model.url, model=route(other),
                 fallback_providers=[{"provider": "spare", "model": "fake-model"}], custom_providers=spare(fake_model),
                 routing_policy={"enabled": True, "deny": {"base_url_hosts": ["localhost"]}})
    assert_refused(cli(hermes_home, "-z", PROMPT), fake_model, other)


def test_a_denied_fallback_gets_nothing_when_the_primary_fails(hermes_home, fake_model, other):
    """If this fails, an outage of the main provider sends the conversation to a forbidden fallback."""
    class Broken(_Quiet):
        def do_GET(self):
            self.send_error(401)

        do_POST = do_GET

    broken = _Server(Broken)
    try:
        write_config(hermes_home, fake_model.url, model=route(broken), fallback_providers=[
            {"provider": "custom", "model": "vendor-q/denied-4", "base_url": f"{other.url}/v1",
             "api_key": "duty-placeholder"}],
            routing_policy={"enabled": True, "deny": {"models": ["vendor-q/*"]}})
        out = cli(hermes_home, "-z", PROMPT)
    finally:
        broken.close()
    assert not got(other), "the forbidden fallback was sent the conversation\n" + out[-2000:]


def test_scheduled_jobs_obey_the_ban(hermes_home, fake_model):
    """If this fails, scheduled jobs keep sending their prompts to a denied provider."""
    write_config(hermes_home, fake_model.url)
    cli(hermes_home, "cron", "create", "every 4h", PROMPT, "--deliver", "local")
    job = json.loads((hermes_home / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"][0]["id"]

    def fire():
        return cli(hermes_home, "cron", "run", job) + cli(hermes_home, "cron", "tick")

    write_config(hermes_home, fake_model.url, routing_policy={"enabled": True, "deny": {"providers": ["custom"]}})
    out = fire()
    assert not got(fake_model), "the scheduled job reached the denied provider\n" + out[-2000:]
    write_config(hermes_home, fake_model.url)
    out = fire()
    assert_answered(out, fake_model)


def test_delegated_work_obeys_the_ban(hermes_home, fake_model, other):
    """If this fails, subagents send the task to a host the owner has denied."""
    goal = "promise-goal: count the pots"
    fake_model.rules.append(lambda body: {"tool": "delegate_task", "args": {"goal": goal}}
                            if PROMPT in last_user_text(body) and body.get("tools")
                            and body["messages"][-1]["role"] == "user" else None)

    def run(**policy):
        write_config(hermes_home, fake_model.url, custom_providers=spare(other),
                     delegation={"provider": "spare", "model": "fake-model"},
                     tools={"tool_search": {"enabled": "off"}}, **policy)
        return cli(hermes_home, "-z", PROMPT)

    out = run(routing_policy={"enabled": True, "deny": {"base_url_hosts": ["localhost"]}})
    assert got(fake_model), "the main chat never started\n" + out[-2000:]
    assert not other.requests, "the subagent reached the denied host\n" + out[-2000:]
    out = run()
    assert got(other, goal), "delegation does not happen at all here, so nothing can be concluded\n" + out[-2000:]


def test_a_side_job_of_a_real_command_obeys_the_ban(hermes_home, fake_model, other):
    """If this fails, side jobs with their own endpoint still send the content to a denied host."""
    out = specify(hermes_home, fake_model.url, auxiliary=specifier(other, model="fake-model"),
                  routing_policy={"enabled": True, "deny": {"base_url_hosts": ["localhost"]}})
    assert_refused(out, other)
    out = specify(hermes_home, fake_model.url, auxiliary=specifier(other, model="fake-model"))
    assert_answered(out, other)


def test_an_automatically_chosen_side_job_provider_is_checked(hermes_home, fake_model):
    """If this fails, side jobs left on automatic choice land on a denied provider."""
    out = specify(hermes_home, fake_model.url, routing_policy={"enabled": True, "deny": {"providers": ["custom"]}})
    assert_refused(out, fake_model)
    assert_answered(specify(hermes_home, fake_model.url), fake_model)


@pytest.mark.parametrize("block", [{"enabled": "yes"}, None], ids=["malformed", "empty"])
def test_a_broken_or_empty_policy_stops_runs_until_it_is_removed(hermes_home, fake_model, block):
    """If this fails, a half-written policy is silently ignored and models are used unrestricted, or removing
    it does not bring Hermes back."""
    write_config(hermes_home, fake_model.url, routing_policy=block)
    assert_refused(cli(hermes_home, "-z", PROMPT), fake_model)
    write_config(hermes_home, fake_model.url)
    assert_answered(cli(hermes_home, "-z", PROMPT), fake_model)
