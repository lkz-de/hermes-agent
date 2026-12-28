"""routing_policy on named endpoints, delegation and /model: real config, real resolvers, no network."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hermes_cli.routing_policy import RoutingPolicyError

SPARE = "http://spare.example:9/v1"


@pytest.fixture
def config(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    def write(deny=None, **extra):
        cfg = {"model": {"provider": "spare", "default": "ok-model"}, **extra}
        cfg.setdefault("custom_providers", [entry("spare")])
        if deny is not None:
            cfg["routing_policy"] = {"enabled": True, "deny": deny}
        (home / "config.yaml").write_text(json.dumps(cfg), encoding="utf-8")
    return write


def entry(name, url=SPARE, **extra):
    return {"name": name, "base_url": url, "api_key": "placeholder", **extra}


def resolve(**kwargs):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    return resolve_runtime_provider(**kwargs)


@pytest.mark.parametrize("name, denied, used", [
    ("spare", "spare", "spare"), ("spare", "spare", "custom:spare"), ("spare", "custom:spare", "spare"),
    ("spare", "custom", "spare"), ("My Server", "My Server", "my-server"), ("My Server", "my-server", "My Server"),
    ("My Server", "custom:my-server", "My Server")])
def test_a_named_endpoint_is_denied_under_every_spelling(config, name, denied, used):
    from agent.auxiliary_client import resolve_provider_client

    config({"providers": [denied]}, custom_providers=[entry(name)])
    with pytest.raises(RoutingPolicyError, match="denies provider"):
        resolve(requested=used)
    with pytest.raises(RoutingPolicyError, match="denies provider"):
        resolve_provider_client(used, model="ok-model")


def test_a_keyed_provider_is_denied_by_its_key_and_by_its_display_name(config):
    keyed = {"spare-key": {"name": "Spare Box", "base_url": SPARE, "api_key": "placeholder"}}
    for denied in ("spare-key", "Spare Box", "custom:spare-key"):
        config({"providers": [denied]}, custom_providers=[], providers=keyed)
        with pytest.raises(RoutingPolicyError, match="denies provider"):
            resolve(requested="spare-key")


def test_a_name_does_not_deny_its_neighbours(config):
    """Another name, also on the same URL, and a built-in that shares no name stay usable."""
    config({"providers": ["spare", "custom:openrouter"]}, custom_providers=[entry("spare"), entry("spare2")])
    assert resolve(requested="spare2")["base_url"] == SPARE
    assert resolve(requested="openrouter", explicit_api_key="placeholder")["provider"] == "openrouter"


def test_an_anonymous_route_to_a_denied_named_endpoint_is_denied(config):
    config({"providers": ["spare"]})
    with pytest.raises(RoutingPolicyError, match="denies provider"):
        resolve(requested="custom", explicit_base_url=SPARE + "/", explicit_api_key="placeholder")
    assert resolve(requested="custom", explicit_base_url="http://other.example:9/v1", explicit_api_key="placeholder")


def test_the_model_a_named_endpoint_brings_along_is_checked(config):
    own = [entry("spare", model="vendor-q/denied")]
    config({"models": ["vendor-q/*"]}, model={"provider": "spare"}, custom_providers=own)
    with pytest.raises(RoutingPolicyError, match="denies the selected model"):
        resolve()
    assert resolve(target_model="ok-model")["model"] == "ok-model"      # it is not used: nothing to deny
    config({"models": ["vendor-q/*"]}, custom_providers=own)            # the gateway prefers it to model.default
    with pytest.raises(RoutingPolicyError, match="denies the selected model"):
        resolve()


def launch_route(provider="spare", model="ok-model"):
    from gateway.session_worker_construct import route_runtime
    from hermes_cli.config import load_config
    return route_runtime(SimpleNamespace(request_json="{}"), load_config(), model, None)


@pytest.mark.parametrize("deny", [{"providers": ["spare"]}, {"providers": ["custom"]}, {"models": ["ok-*"]},
                                  {"base_url_hosts": ["spare.example"]}, {"hosts": []}], ids=str)
def test_a_session_on_a_named_endpoint_is_policed_before_its_key_is_read(config, deny):
    config()
    assert launch_route()[0]["base_url"] == SPARE
    config(deny)
    with patch("hermes_cli.runtime_provider_custom._entry_credential") as key, pytest.raises(RoutingPolicyError):
        launch_route()
    assert not key.called or "base_url_hosts" in deny       # its host is only known once it is resolved


# -- delegation ---------------------------------------------------------------

PARENT = SimpleNamespace(provider="custom", requested_provider="custom:spare", base_url=SPARE, model="ok-model",
                         request_overrides=None)
OTHER = "http://other.example:9/v1"


def child(**delegation):
    from tools.delegate_tool_config import _resolve_delegation_credentials
    return _resolve_delegation_credentials(delegation, PARENT)


@pytest.mark.parametrize("delegation, deny", [
    ({"base_url": OTHER}, {"base_url_hosts": ["other.example"]}),
    ({"base_url": OTHER, "model": "vendor-q/m"}, {"models": ["vendor-q/*"]}),
    ({"base_url": OTHER}, {"models": ["ok-model"]}),                      # the parent's model goes there
    ({"base_url": SPARE}, {"providers": ["spare"]}),
    ({"base_url": OTHER, "provider": "spare"}, {"providers": ["spare"]}),
    ({"model": "vendor-q/m"}, {"models": ["vendor-q/*"]}),
    ({"model": "other-model"}, {"providers": ["spare"]}),
    ({"provider": "spare"}, {"models": ["ok-model"]}),
    ({"base_url": OTHER}, {"unknown": []}),
], ids=str)
def test_a_child_never_gets_a_denied_route(config, delegation, deny):
    config()
    child(**delegation)
    config(deny)
    with pytest.raises(ValueError, match="routing policy"):
        child(**delegation)


def test_a_child_on_an_allowed_route_is_untouched(config):
    config({"providers": ["spare2"], "models": ["vendor-q/*"], "base_url_hosts": ["blocked.example"]},
           custom_providers=[entry("spare"), entry("spare2")])
    assert child(base_url=OTHER, model="m")["base_url"] == OTHER
    assert child(model="m")["model"] == "m"             # the parent's own name decides, not its URL neighbour
    assert child(provider="spare")["base_url"] == SPARE
    assert child()["provider"] is None


# -- /model -------------------------------------------------------------------

@pytest.mark.parametrize("deny", [None, {"base_url_hosts": ["other.example"]}, {"models": ["vendor-q/*"]}], ids=str)
def test_switching_by_alias_does_not_get_around_the_policy(config, deny):
    from hermes_cli import model_switch

    config(deny, model_aliases={"side": {"model": "vendor-q/m", "provider": "custom", "base_url": OTHER}})
    accepted = {"accepted": True, "persist": True, "recognized": True, "message": None}
    with patch.object(model_switch, "DIRECT_ALIASES", {}), \
         patch("hermes_cli.models_validate.validate_requested_model", return_value=accepted) as probe, \
         patch("hermes_cli.model_switch.get_model_info", return_value=None), \
         patch("hermes_cli.model_switch.get_model_capabilities", return_value=None):
        result = model_switch.switch_model("side", "custom:spare", "ok-model", current_base_url=SPARE,
                                           current_api_key="placeholder", custom_providers=[entry("spare")])
    if deny is None:
        assert result.success and result.base_url == OTHER, result.error_message
    else:
        assert not result.success and "routing policy" in result.error_message
        assert not probe.called, "the denied endpoint was asked for its models"
