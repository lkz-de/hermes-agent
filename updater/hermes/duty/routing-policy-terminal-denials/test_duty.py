"""fix/routing-policy-terminal-denials: a model route the owner forbade never receives a request."""

import json

import pytest

from duty_kit import until, write_config

SAY = [{"role": "user", "content": "name this chat"}]


def test_a_forbidden_endpoint_gets_no_chat_request(gateway):
    """If this fails, a conversation goes to a model provider or host the owner has denied in config.yaml."""
    config = gateway.home / "config.yaml"
    allowed = config.read_text(encoding="utf-8")
    group, question, since = "RHV0eVBvbGljeQ==", "may this be sent anywhere?", len(gateway.signal.sent)
    config.write_text(json.dumps({**json.loads(allowed), "routing_policy": {
        "enabled": True, "deny": {"base_url_hosts": ["127.0.0.1"]}}}), encoding="utf-8")
    try:
        gateway.signal.say(question, group=group, mention=True)
        until(lambda: gateway.model.find(question) or any(m.get("groupId") == group for m in gateway.signal.sent[since:]))
    finally:
        config.write_text(allowed, encoding="utf-8")
    assert not gateway.model.find(question), "the forbidden endpoint was sent the conversation"
    assert "policy" in gateway.tail(20000).lower(), "nothing was sent, but not because of the policy\n" + gateway.tail()
    gateway.ask("and now that it is allowed?", group=group)


@pytest.mark.parametrize("deny", [{"providers": ["custom"]}, {"models": ["fake-*"]}, {"base_url_hosts": ["127.0.0.1"]}],
                         ids=["provider", "model", "host"])
def test_side_jobs_obey_the_same_ban(hermes_home, fake_model, deny):
    """If this fails, side jobs (chat titles, summaries, image reading) still send the conversation to a
    denied provider, model or host even though the main chat does not."""
    from agent.auxiliary_client import call_llm

    def ask():
        return call_llm(provider="custom", model="fake-model", base_url=f"{fake_model.url}/v1",
                        api_key="duty-placeholder", messages=SAY, max_tokens=20)

    write_config(hermes_home, fake_model.url, routing_policy={"enabled": True, "deny": deny})
    try:
        ask()
    except Exception as exc:
        assert "policy" in str(exc).lower(), f"refused, but not by the policy: {exc!r}"
    assert fake_model.requests == [], "the denied route received the side job"
    write_config(hermes_home, fake_model.url, routing_policy={"enabled": True, "deny": {"providers": ["someone-else"]}})
    ask()
    assert len(fake_model.requests) == 1, "an allowed side job no longer works, so nothing can be concluded"


def test_a_broken_policy_stops_everything(hermes_home, fake_model):
    """If this fails, a typo in the policy silently switches it off and forbidden providers are used again."""
    from hermes_cli.runtime_provider import resolve_runtime_provider

    write_config(hermes_home, fake_model.url, routing_policy={"enabled": True, "deny": {"hosts": ["127.0.0.1"]}})
    with pytest.raises(Exception, match="(?i)routing.policy"):
        resolve_runtime_provider()
