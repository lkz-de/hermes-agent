"""pr/models-dev-cache-invalidation as an invariant: what Hermes knows about models while it serves one home never
comes from another home's catalogue, whichever function is asked, in whichever order, and nothing of it gets into the
other home's files.

The functions are read from the program: every public one that looks something up, in every module that uses the
catalogue, called with whatever of provider and model it takes. A new lookup is therefore asked as well."""

import contextlib
import importlib
import inspect
import json
import re
import sys
import threading

import pytest

from duty_kit import ROOT, _Quiet, _Server

PROVIDERS = ("openai", "anthropic", "openrouter")
SHARED = "duty-model"  # in both catalogues, with other figures
# Names of functions that only look something up; anything else might do something.
LOOKS_UP = re.compile(r"^(get|list|lookup|fetch|find|search|resolve|is|has|supports|describe|known|cached|estimate|read|"
                      r"model|models|provider|providers|capabilit|context|pricing)(_|$|ies)")
SKIP = re.compile(r"key|token|credential|secret|login|oauth|auth|install|setup|save|write|clear|prompt|account|ollama|lmstudio|nous|copilot|codex|usage")


class Home:
    """A home whose catalogue carries its own marks in every field: names, texts, dates, sizes and prices."""

    def __init__(self, base, tag, number):
        self.tag, self.number, self.path = f"zz{tag}zz", str(number), base / tag
        self.path.mkdir()
        self.path.joinpath("config.yaml").write_text(json.dumps({
            "models_dev": {"url": "http://127.0.0.1:9/none"}, "model": {"provider": "openai", "default": SHARED}}))
        self.path.joinpath("models_dev_cache.json").write_text(json.dumps(self.catalogue()))

    def catalogue(self):
        def model(name):
            return {"id": name, "name": f"{self.tag} title", "family": f"{self.tag}-family", "tool_call": True,
                    "description": f"{self.tag} text", "release_date": f"{self.tag}-date", "last_updated": f"{self.tag}-date",
                    "knowledge": f"{self.tag}-knowledge", "status": f"{self.tag}-status", "reasoning": True, "attachment": True,
                    "modalities": {"input": ["text", "image", f"{self.tag}-in"], "output": ["text"]},
                    "limit": {"context": int(self.number), "output": int(self.number), "input": int(self.number)},
                    "cost": {"input": float(f"1.{self.number}"), "output": float(f"2.{self.number}")}}

        return {p: {"id": p, "name": f"{self.tag} {p}", "env": [f"{self.tag}_ENV"], "doc": f"https://{self.tag}.invalid/doc",
                    "api": f"https://{self.tag}.invalid/v1", "npm": f"@{self.tag}/sdk",
                    "models": {n: model(n) for n in (SHARED, f"{self.tag}-only")}} for p in PROVIDERS}

    def marks(self, text):
        return self.tag in text.lower() or self.number in text.replace("_", "").replace(",", "")


@pytest.fixture
def homes(tmp_path):
    return Home(tmp_path, "crane", 311987), Home(tmp_path, "otter", 422987)


@contextlib.contextmanager
def _override(home, _monkeypatch):
    """A turn for *home* in a process that serves several."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(home.path)
    try:
        yield
    finally:
        reset_hermes_home_override(token)


@contextlib.contextmanager
def _environment(home, monkeypatch):
    """The whole process moved to *home*."""
    monkeypatch.setenv("HERMES_HOME", str(home.path))
    yield


def _users_of_the_catalogue():
    """Every module whose source mentions the catalogue."""
    found = ["agent.models_dev"]
    for folder in ("agent", "hermes_cli", "providers"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            if "models_dev" in path.read_text(encoding="utf-8", errors="replace"):
                found.append(".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__"))
    return list(dict.fromkeys(found))


def _value_for(name):
    """What to pass for a parameter of that name, or None if we cannot know."""
    if "provider" in name and not name.endswith("s") or name in ("mdev_id",):
        return "openai"
    if name in ("model", "model_id", "model_name", "query", "name", "slug"):
        return SHARED
    return None


def lookups():
    """(label, call) for every lookup function we know how to call, reading only."""
    found = []
    for module_name in _users_of_the_catalogue():
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue  # an optional module; its own tests say whether it must import
        for name, function in sorted(vars(module).items()):
            if (name.startswith("_") or not inspect.isfunction(function) or inspect.iscoroutinefunction(function)
                    or function.__module__ != module_name or not LOOKS_UP.match(name) or SKIP.search(name)):
                continue
            kwargs, known = {}, True
            for p in inspect.signature(function).parameters.values():
                if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
                    continue
                value = False if p.name in ("allow_network", "force_refresh", "refresh") else _value_for(p.name)
                if value is None:
                    known = known and p.default is not p.empty
                else:
                    kwargs[p.name] = value
            if known:
                found.append((f"{module_name}.{name}", function, kwargs))
    return found


def _show(value, depth=0):
    """Everything an answer says, objects included."""
    if inspect.isgenerator(value):
        value = list(value)
    if depth < 4 and hasattr(value, "__dict__") and not inspect.isclass(value) and not callable(value):
        return f"{value!r} {_show(vars(value), depth + 1)}"
    return repr(value)


def _ask(calls):
    said = {}
    for label, function, kwargs in calls:
        try:
            said[label] = _show(function(**kwargs))
        except (Exception, SystemExit) as exc:
            said[label] = f"refused: {type(exc).__name__}"  # not what is being judged here
    return said


@pytest.mark.parametrize("switch", [_override, _environment], ids=["one-process-many-homes", "the-process-moves"])
def test_no_lookup_answers_from_another_homes_catalogue(homes, monkeypatch, switch):
    """If this fails, some list, size, price or description of models that one profile sees is another's."""
    calls, first, second = lookups(), *homes
    own = set()
    for mine, theirs in ((first, second), (second, first), (first, second)):
        with switch(mine, monkeypatch):
            for label, text in _ask(calls).items():
                assert not theirs.marks(text), f"{label} answered with another home's catalogue: {text[:600]}"
                if mine.marks(text):
                    own.add(label)
    assert len(own) >= 3, f"only {sorted(own)} of {len(calls)} lookups show the catalogue, so nothing can be concluded"
    for mine, theirs in ((first, second), (second, first)):
        for path in mine.path.rglob("*"):
            if path.is_file():
                assert not theirs.marks(path.read_text(errors="replace")), f"{path.name} holds another home's catalogue"


def test_one_lookup_in_another_home_right_before_changes_nothing(homes, monkeypatch):
    """If this fails, what one profile is told depends on which profile asked the same thing just before."""
    first, second = homes
    calls = lookups()
    with _override(first, None):
        shows = {l for l, t in _ask(calls).items() if first.marks(t)}
    for call in (c for c in calls if c[0] in shows):
        for mine, theirs in ((second, first), (first, second)):
            with _override(mine, None):
                text = _ask([call])[call[0]]
            assert not theirs.marks(text), f"{call[0]} answered with another home's catalogue: {text[:600]}"
            assert mine.marks(text), f"{call[0]} shows nothing of its own home's catalogue any more: {text[:300]}"


def test_lookups_at_the_same_moment_do_not_mix(homes):
    """If this fails, two profiles that are served at once can get each other's models."""
    calls = [c for c in lookups() if c[0].startswith("agent.models_dev.")]
    wrong, answered, start = [], [], threading.Barrier(6)
    before = sys.getswitchinterval()

    def serve(mine, theirs):
        with _override(mine, None):
            start.wait(10)
            for _ in range(15):
                said = _ask(calls)
                wrong.extend(f"{label}: {text[:200]}" for label, text in said.items() if theirs.marks(text))
            answered.append(any(mine.marks(t) for t in said.values()))

    threads = [threading.Thread(target=serve, args=pair, daemon=True) for pair in [homes, homes[::-1]] * 3]
    sys.setswitchinterval(1e-5)
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
    finally:
        sys.setswitchinterval(before)
    assert not wrong, wrong[0]
    assert answered == [True] * 6


def test_a_refresh_of_one_home_reaches_no_other(homes, tmp_path):
    """If this fails, refreshing the model list of one profile changes what another one sees or has on disk."""
    first, second = homes
    fresh = Home(tmp_path, "heron", 533987)

    class Handler(_Quiet):
        protocol_version = "HTTP/1.0"

        def do_GET(self):
            self._send(fresh.catalogue())

    server = _Server(Handler)
    try:
        config = json.loads((first.path / "config.yaml").read_text())
        (first.path / "config.yaml").write_text(json.dumps({**config, "models_dev": {"url": f"{server.url}/api.json"}}))
        (first.path / "models_dev_cache.json").unlink()  # so the next lookup downloads
        from agent.models_dev import list_provider_models

        calls = lookups()
        with _override(second, None):
            assert any(second.marks(t) for t in _ask(calls).values())
        with _override(first, None):
            assert fresh.marks(_show(list_provider_models("openai"))), "the refresh did not happen"
        with _override(second, None):
            for label, text in _ask(calls).items():
                assert not fresh.marks(text) and not first.marks(text), f"{label}: {text[:400]}"
        assert not fresh.marks((second.path / "models_dev_cache.json").read_text())
        assert fresh.marks((first.path / "models_dev_cache.json").read_text())
    finally:
        server.close()
