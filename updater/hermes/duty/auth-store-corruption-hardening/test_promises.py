"""The rest of what pr/auth-store-corruption-hardening promises, seen from ``hermes`` commands and the disk."""

import base64
import json
import os
import stat
import time

from duty_kit import _Quiet, _Server, hermes, write_config

DAMAGED = b'{"version": 1, "providers": {"nous": {"access_token": "first-accident"'
DAMAGED_AGAIN = b'{"version": 1, "providers": {"nous": {"access_token": "second-accident"'


def _copies(home):
    return sorted(home.glob("auth.json.corrupt*"))


def _add_login(home):
    return hermes("auth", "add", "openrouter", "--type", "api-key", "--api-key", "duty-placeholder", home=home)


def _list_logins(home):
    code, out = hermes("auth", "list", home=home)
    assert code == 0, out[-1500:]
    return out


def test_chat_still_answers_with_a_damaged_auth_file(hermes_home, fake_model):
    """If this fails, one half-written auth.json stops the owner from using Hermes at all, even with a model
    whose key is in config.yaml."""
    write_config(hermes_home, fake_model.url)
    (hermes_home / "auth.json").write_bytes(DAMAGED)
    fake_model.rules.append(lambda body: "answer-despite-damage")

    code, out = hermes("-z", "are you there", home=hermes_home)

    assert code == 0 and "answer-despite-damage" in out, out[-1500:]
    assert (hermes_home / "auth.json").read_bytes() == DAMAGED


def test_the_same_damage_is_copied_only_once(hermes_home):
    """If this fails, every command run while auth.json is damaged leaves one more file full of credentials."""
    (hermes_home / "auth.json").write_bytes(DAMAGED)

    for _ in range(3):
        _list_logins(hermes_home)

    assert [c.read_bytes() for c in _copies(hermes_home)] == [DAMAGED]


def test_a_later_damage_does_not_replace_the_copy_of_an_earlier_one(hermes_home):
    """If this fails, a second accident destroys the only rescue copy of the logins lost in the first."""
    for damage in (DAMAGED, DAMAGED_AGAIN):
        (hermes_home / "auth.json").write_bytes(damage)
        _list_logins(hermes_home)

    assert sorted(c.read_bytes() for c in _copies(hermes_home)) == sorted([DAMAGED, DAMAGED_AGAIN])


def test_the_copy_is_private_even_when_the_damaged_file_was_not(hermes_home):
    """If this fails, the rescue copy lets other accounts on the machine read the owner's credentials."""
    auth = hermes_home / "auth.json"
    auth.write_bytes(DAMAGED)
    auth.chmod(0o644)

    _list_logins(hermes_home)

    copies = _copies(hermes_home)
    assert copies and all(stat.S_IMODE(c.stat().st_mode) == 0o600 for c in copies), \
        [(c.name, oct(c.stat().st_mode)) for c in copies]


def test_a_file_that_is_not_text_is_kept_byte_for_byte(hermes_home):
    """If this fails, an auth.json with mangled bytes is altered or lost, and nothing can be recovered from it."""
    damaged = b'\xff\xfe\x00{"providers": {"nous": {"access_token": "kept"\r\n\x80\x81'
    (hermes_home / "auth.json").write_bytes(damaged)

    _add_login(hermes_home)

    assert (hermes_home / "auth.json").read_bytes() == damaged, "the damaged file was written over"
    assert [c.read_bytes() for c in _copies(hermes_home)] == [damaged]


def test_the_refused_login_tells_the_owner_where_the_copy_is(hermes_home):
    """If this fails, a login is refused and the owner is not told where the rescue copy of the old ones is."""
    (hermes_home / "auth.json").write_bytes(DAMAGED)

    _code, out = _add_login(hermes_home)

    copies = _copies(hermes_home)
    assert len(copies) == 1
    assert copies[0].name in "".join(out.split()), out[-2000:]  # a long path may be wrapped


def test_one_damaged_file_is_warned_about_once_per_run(hermes_home):
    """If this fails, the owner is either never warned that auth.json is damaged, or the same warning floods
    the log on every credential lookup."""
    auth = hermes_home / "auth.json"
    auth.write_bytes(DAMAGED)

    _list_logins(hermes_home)  # one process that looks up credentials for many providers

    log = (hermes_home / "logs" / "errors.log").read_text(encoding="utf-8", errors="replace")
    warnings = [line for line in log.splitlines() if " WARNING " in line and str(auth) in line]
    assert len(warnings) == 1, f"{len(warnings)} warnings\n" + "\n".join(warnings[:5])


def test_a_healthy_auth_file_is_saved_as_before(hermes_home):
    """If this fails, an intact auth.json is treated as damaged: new logins are refused or old ones dropped."""
    auth = hermes_home / "auth.json"
    auth.write_text(json.dumps({"version": 1, "providers": {"nous": {"access_token": "existing-login"}}}),
                    encoding="utf-8")

    code, out = _add_login(hermes_home)

    assert code == 0, out[-1500:]
    saved = auth.read_text(encoding="utf-8")
    assert "existing-login" in saved and "duty-placeholder" in saved
    assert not _copies(hermes_home)


def _jwt(lifetime):
    claims = {"sub": "duty", "scope": "inference:invoke", "exp": int(time.time()) + lifetime}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{body}.sig"


def test_a_profile_never_writes_over_a_damaged_root_auth_file(hermes_home, fake_model):
    """If this fails, a named profile renewing a login it shares with the root install replaces a damaged root
    auth.json, and every other login in it is gone."""
    root_auth = hermes_home / "auth.json"
    refreshes = []

    class Portal(_Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.endswith("/api/oauth/token"):
                refreshes.append(self.path)
                root_auth.write_bytes(DAMAGED)  # damaged while the renewal is under way
            self._send({"access_token": _jwt(3600), "refresh_token": "rotated", "expires_in": 3600,
                        "token_type": "Bearer", "scope": "inference:invoke"})

        def do_GET(self):
            self._send({})

    portal = _Server(Portal)
    try:
        root_auth.write_text(json.dumps({"version": 1, "providers": {"nous": {
            "access_token": _jwt(-60), "refresh_token": "old", "scope": "inference:invoke"}}}), encoding="utf-8")
        profile = hermes_home / "profiles" / "work"
        profile.mkdir(parents=True)
        write_config(profile, fake_model.url)
        (profile / "config.yaml").write_text(json.dumps(
            {"model": {"provider": "nous", "default": "fake-model"}}), encoding="utf-8")
        (profile / ".env").write_text(
            f"HERMES_PORTAL_BASE_URL={portal.url}\nNOUS_INFERENCE_BASE_URL={fake_model.url}/v1\n", encoding="utf-8")

        _code, out = hermes("-p", "work", "-z", "hello", home=hermes_home)
    finally:
        portal.close()

    assert refreshes, "the shared login was never renewed\n" + out[-2000:]
    assert root_auth.read_bytes() == DAMAGED, "the damaged root file was written over\n" + out[-1500:]
    assert DAMAGED in [c.read_bytes() for c in _copies(hermes_home)], "no rescue copy of the root file"
