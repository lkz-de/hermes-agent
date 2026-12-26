"""pr/auth-store-corruption-hardening: a damaged auth.json is never replaced, and every copy of it is kept."""

from duty_kit import hermes

DAMAGED = '{"version": 1, "providers": {"nous": {"access_token": "still-readable-by-a-human"'
OLDER = '{"providers": {"nous": {"access_token": "saved-from-an-earlier-accident"'


def test_adding_a_login_never_wipes_a_damaged_auth_file(hermes_home):
    """If this fails, one half-written auth.json plus one ordinary `hermes auth add` deletes the owner's
    logins from the file, and the rescue copy of an earlier accident is overwritten too."""
    auth, rescue = hermes_home / "auth.json", hermes_home / "auth.json.corrupt"
    auth.write_text(DAMAGED, encoding="utf-8")
    rescue.write_text(OLDER, encoding="utf-8")

    def add_login():
        return hermes("auth", "add", "openrouter", "--type", "api-key", "--api-key", "duty-placeholder", home=hermes_home)

    _code, out = add_login()

    assert auth.read_text(encoding="utf-8") == DAMAGED, "the damaged file was written over\n" + out[-1500:]
    kept = [p.read_text(encoding="utf-8") for p in hermes_home.glob("auth.json.corrupt*")]
    assert OLDER in kept, "the earlier rescue copy is gone"
    assert DAMAGED in kept, "no rescue copy of the damaged file was made"

    auth.unlink()  # repaired by hand: logins must be possible again
    code, out = add_login()
    assert code == 0 and "duty-placeholder" in auth.read_text(encoding="utf-8"), out[-1500:]
