"""pr/models-dev-cache-invalidation: one process that serves several homes gives each its own model catalogue."""

import json



def _home(tmp_path, name, context):
    home = tmp_path / name
    home.mkdir()
    (home / "models_dev_cache.json").write_text(json.dumps({"openai": {"id": "openai", "name": "OpenAI", "models": {
        "duty-model": {"id": "duty-model", "name": "Duty", "tool_call": True,
                       "limit": {"context": context, "output": 4096}},
        f"only-in-{name}": {"id": f"only-in-{name}", "name": name, "tool_call": True,
                            "limit": {"context": context, "output": 4096}}}}}))
    return home


def _catalogue():
    """What the model picker and the context-window lookup tell this home."""
    from agent.models_dev import list_provider_models, lookup_models_dev_context

    names = set(list_provider_models("openai", allow_network=False))
    return lookup_models_dev_context("openai", "duty-model"), {n for n in names if n.startswith("only-in-")}


def test_switching_home_switches_the_model_catalogue(tmp_path, monkeypatch):
    """If this fails, after a profile switch Hermes keeps using the other profile's model list and context
    sizes, so it offers models this profile does not have and compacts at the wrong length."""
    first, second = _home(tmp_path, "first", 111_000), _home(tmp_path, "second", 222_000)
    for home, expected in ((first, (111_000, {"only-in-first"})), (second, (222_000, {"only-in-second"})),
                           (first, (111_000, {"only-in-first"}))):
        monkeypatch.setenv("HERMES_HOME", str(home))
        assert _catalogue() == expected


def test_a_gateway_serving_two_profiles_keeps_their_catalogues_apart(tmp_path):
    """If this fails, a gateway that serves several profiles answers one profile with another's models."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    seen = []
    for home in (_home(tmp_path, "one", 111_000), _home(tmp_path, "two", 222_000)):
        token = set_hermes_home_override(home)
        try:
            seen.append(_catalogue())
        finally:
            reset_hermes_home_override(token)
    assert seen == [(111_000, {"only-in-one"}), (222_000, {"only-in-two"})]
