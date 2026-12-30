"""The rest of what pr/models-dev-cache-invalidation promises. Lookups are the ones the model picker and the
context-window check make; models.dev is a fake on 127.0.0.1, reached through ``models_dev.url``."""

import contextlib
import json
import os
import threading
import time

import pytest
from duty_kit import _Quiet, _Server, until


def _registry(tag):
    model = {"name": "M", "tool_call": True, "limit": {"context": 123_000, "output": 4096}}
    return {"openai": {"id": "openai", "name": "OpenAI", "models": {f"only-in-{tag}": {"id": f"only-in-{tag}", **model}}}}


class _ModelsDev(_Server):
    """``/<tag>`` answers that tag's catalogue (or 304), and only once ``release`` is set."""

    def __init__(self):
        self.hits, self.release, self.not_modified = [], threading.Event(), False
        fake = self

        class Handler(_Quiet):
            protocol_version = "HTTP/1.0"  # no kept-alive connection threads

            def do_GET(self):
                tag = self.path.strip("/")
                fake.hits.append(tag)
                fake.release.wait(8)
                if fake.not_modified:
                    self.send_response(304)
                    return self.end_headers()
                self._send(_registry(f"new-{tag}"))

        super().__init__(Handler)


@pytest.fixture
def models_dev():
    server = _ModelsDev()
    yield server
    server.release.set()
    server.close()


def _home(tmp_path, tag, url="http://127.0.0.1:9", *, cache=True, stale=False):
    home = tmp_path / tag
    home.mkdir()
    (home / "config.yaml").write_text(json.dumps({"models_dev": {"url": f"{url}/{tag}"}}))
    if cache:
        _write_cache(home, tag)
    if stale:
        old = time.time() - 2 * 86400
        os.utime(home / "models_dev_cache.json", (old, old))
    return home


def _write_cache(home, tag):
    (home / "models_dev_cache.json").write_text(json.dumps(_registry(tag)))


def _on_disk(home):
    return set(json.loads((home / "models_dev_cache.json").read_text())["openai"]["models"])


@contextlib.contextmanager
def _as(home):
    """A turn for *home*, as a multiplexed gateway scopes it."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(home)
    try:
        yield
    finally:
        reset_hermes_home_override(token)


def _models(home):
    from agent.models_dev import list_provider_models

    with _as(home):
        return set(list_provider_models("openai"))


def _in_thread(home):
    """Start a lookup for *home* in its own thread; returns (thread, list that receives the answer)."""
    answer = []
    thread = threading.Thread(target=lambda: answer.append(_models(home)), daemon=True)
    thread.start()
    return thread, answer


def _joined(thread):
    try:
        thread.join(5)
    except RuntimeError:  # it is listed a moment before it has started
        return False
    return True


def _finish(before):
    for thread in set(threading.enumerate()) - before:
        until(lambda: _joined(thread), 5)


def test_switching_back_does_not_reread_the_cache_file(tmp_path):
    """If this fails, every switch between profiles parses a multi-MB catalogue again and the user waits for it."""
    first, second, third = (_home(tmp_path, t) for t in ("first", "second", "third"))
    for home in (first, second, third):
        _models(home)
    for home in (first, second, third):
        _write_cache(home, "rewritten")  # visible only to someone who reads the file again
    for home, tag in ((first, "first"), (second, "second"), (third, "third"), (first, "first")):
        assert _models(home) == {f"only-in-{tag}"}


def test_only_the_recently_used_homes_stay_in_memory(tmp_path):
    """If this fails, a long-running gateway either holds every profile's catalogue forever or drops the ones
    in active use while keeping idle ones."""
    homes = [_home(tmp_path, f"h{i}") for i in range(6)]
    for i in (0, 1, 2, 3, 0, 4, 5):  # h0 is used again, so h1 is now the least recently used
        _models(homes[i])
    for home in homes:
        _write_cache(home, "rewritten")
    assert _models(homes[0]) == {"only-in-h0"}
    assert _models(homes[1]) == {"only-in-rewritten"}


def test_a_fetch_finishing_after_a_switch_stays_with_its_home(tmp_path, models_dev):
    """If this fails, a slow first download for one profile becomes the model list of another."""
    slow = _home(tmp_path, "slow", models_dev.url, cache=False)
    other = _home(tmp_path, "other", models_dev.url)
    thread, answer = _in_thread(slow)
    assert until(lambda: models_dev.hits, 5)
    assert _models(other) == {"only-in-other"}
    models_dev.release.set()
    thread.join(8)
    assert answer == [{"only-in-new-slow"}]
    assert _models(other) == {"only-in-other"}
    assert _models(slow) == {"only-in-new-slow"}
    assert _on_disk(other) == {"only-in-other"}


def test_a_background_refresh_finishing_after_a_switch_stays_with_its_home(tmp_path, models_dev):
    """If this fails, a refresh started for one profile replaces the model list of the profile used next."""
    stale = _home(tmp_path, "stale", models_dev.url, stale=True)
    other = _home(tmp_path, "other", models_dev.url)
    before = set(threading.enumerate())
    assert _models(stale) == {"only-in-stale"}
    assert until(lambda: models_dev.hits, 5)
    assert _models(other) == {"only-in-other"}
    models_dev.release.set()
    _finish(before)
    assert _models(other) == {"only-in-other"}
    assert _models(stale) == {"only-in-new-stale"}
    assert _on_disk(other) == {"only-in-other"}


def test_the_background_refresh_works_for_the_profile_that_asked(tmp_path, monkeypatch, models_dev):
    """If this fails, a gateway's refresh for one profile asks the default profile's mirror and overwrites the
    default profile's catalogue, while the asking profile stays out of date."""
    default = _home(tmp_path, "default", models_dev.url)
    asking = _home(tmp_path, "asking", models_dev.url, stale=True)
    monkeypatch.setenv("HERMES_HOME", str(default))
    models_dev.release.set()
    before = set(threading.enumerate())
    assert _models(asking) == {"only-in-asking"}
    _finish(before)
    assert models_dev.hits == ["asking"]
    assert _on_disk(asking) == {"only-in-new-asking"}
    assert _on_disk(default) == {"only-in-default"}


def test_an_unchanged_answer_after_a_switch_renews_the_home_that_asked(tmp_path, monkeypatch, models_dev):
    """If this fails, a profile whose catalogue models.dev reported as unchanged is treated as out of date and
    keeps asking the server again."""
    stale = _home(tmp_path, "stale", models_dev.url, stale=True)
    (stale / "models_dev_cache.etag").write_text('"v1"')
    other = _home(tmp_path, "other", models_dev.url)
    models_dev.not_modified = True
    before = set(threading.enumerate())
    assert _models(stale) == {"only-in-stale"}
    assert until(lambda: models_dev.hits, 5)
    assert _models(other) == {"only-in-other"}
    models_dev.release.set()
    _finish(before)

    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + 600)  # past any short retry pause
    before = set(threading.enumerate())
    assert _models(stale) == {"only-in-stale"}
    _finish(before)
    assert models_dev.hits == ["stale"]
    assert _models(other) == {"only-in-other"}


def test_a_switch_in_the_middle_of_a_lookup_does_not_change_its_answer(tmp_path, monkeypatch):
    """If this fails, two profiles served at the same moment can get each other's models."""
    mine, theirs = _home(tmp_path, "mine"), _home(tmp_path, "theirs")
    _models(theirs)
    real_load, meanwhile = json.load, []

    def load(fp, *args, **kwargs):
        data = real_load(fp, *args, **kwargs)
        if str(getattr(fp, "name", "")) == str(mine / "models_dev_cache.json") and not meanwhile:
            thread, answer = _in_thread(theirs)  # another profile's lookup lands right here
            meanwhile.append(answer)
            thread.join(5)
        return data

    monkeypatch.setattr(json, "load", load)
    assert _models(mine) == {"only-in-mine"}
    assert meanwhile == [[{"only-in-theirs"}]]
    assert _models(theirs) == {"only-in-theirs"}


def test_a_slow_download_does_not_stall_other_profiles(tmp_path, models_dev):
    """If this fails, one profile waiting for models.dev freezes model lookups for every other profile."""
    waiting = _home(tmp_path, "waiting", models_dev.url, cache=False)
    ready = _home(tmp_path, "ready", models_dev.url)
    slow, _ = _in_thread(waiting)
    assert until(lambda: models_dev.hits, 5)
    fast, answer = _in_thread(ready)
    fast.join(3)
    still_waiting = slow.is_alive()
    models_dev.release.set()
    slow.join(8)
    assert still_waiting and answer == [{"only-in-ready"}]
