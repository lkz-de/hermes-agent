"""pr/auth-store-corruption-hardening as an invariant: whatever is wrong with auth.json and whatever is run meanwhile,
its bytes stay as they are, a copy of every damage exists, and no copy ever changes or goes away.

The commands are read from the program's own help and the saving functions from its modules, so a new way of adding,
removing or renewing a login is run against a damaged file as well."""

import base64
import json
import re
import subprocess
import sys

from duty_kit import ROOT, clean_env, hermes, write_config

LOGIN = '{"version": 1, "providers": {"nous": {"access_token": "%s"'
WHOLE = json.dumps({"version": 1, "providers": {"nous": {"access_token": "whole"}}, "credential_pool": {}})
DAMAGES = {  # none of these can be read as JSON
    "cut off": (LOGIN % "cut-off").encode(),
    "cut off by one byte": WHOLE[:-1].encode(),
    "zeros": b"\0" * 300,
    "zeros after half of it": WHOLE[:60].encode() + b"\0" * 60,
    "not text": b"\xff\xfe\x80" + WHOLE.encode(),
    "another encoding": WHOLE.replace("whole", "gr\u00fc\u00dfe").encode("utf-16"),
    "written twice": WHOLE.encode() * 2,
    "a shorter one over a longer one": WHOLE.encode() + b'le"}}}',
    "merge conflict": f"<<<<<<< ours\n{WHOLE}\n=======\n{WHOLE}\n>>>>>>> theirs\n".encode(),
    "edited by hand": WHOLE.replace("}}", "},}").encode(),
    "one stray letter": b"x" + WHOLE.encode(),
    "blanks": b"  \n\n",
}
EARLIER = {  # what earlier accidents, older versions and the owner left behind
    "auth.json.corrupt": b"an older accident", "auth.json.corrupt.1": b"one before that",
    "auth.json.corrupt.20200101T000000.000000Z.1.aaaaaaaa": b"the oldest of all", "auth.json.bak": b"my own copy",
}

# Runs in one process of the checkout: imports it once, then does every step in a fork of its own and says after
# each one what is on disk. A step is the arguments of a `hermes` command, the name of a function, or {"damage": bytes}
# for auth.json. A command that says which arguments it lacks gets them.
RUNNER = r'''
import base64, importlib, inspect, json, os, re, signal, sys
from pathlib import Path

home, steps = Path(os.environ["HERMES_HOME"]), json.loads(sys.stdin.read())
log, loaded = home.parent / "step.log", home.parent / "modules"
os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
import hermes_cli.main

def value(p):
    kind, name = str(p.annotation).lower(), p.name
    if "bool" in kind: return True
    if "dict" in kind or name.endswith(("state", "payload", "entry", "tokens")):
        return {"access_token": "duty", "refresh_token": "duty", "id": "duty", "auth_type": "api_key", "label": "duty"}
    if "list" in kind or name == "entries": return [{"id": "duty", "auth_type": "api_key", "access_token": "duty"}]
    if "int" in kind or "float" in kind: return 1
    if "provider" in name: return "openrouter"
    return "duty"

def do(step):
    if isinstance(step, list):
        sys.argv = ["hermes", *step]
        return hermes_cli.main.main()
    module, _, name = step.partition(":")
    function = getattr(importlib.import_module(module), name)
    needed = [p for p in inspect.signature(function).parameters.values()
              if p.default is p.empty and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    function(*[value(p) for p in needed if p.kind is not p.KEYWORD_ONLY],
             **{p.name: value(p) for p in needed if p.kind is p.KEYWORD_ONLY})

def run(step):
    child = os.fork()
    if not child:
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        os.dup2(fd, 1), os.dup2(fd, 2)
        signal.alarm(8)
        code = 0
        try:
            do(step)
        except BaseException as exc:
            print(f"{type(exc).__name__}: {exc}", flush=True)
            code = 1
        sys.stdout.flush()
        loaded.write_text(json.dumps([m for m in sys.modules if m.startswith(("hermes_cli.", "agent.", "tools."))]))
        os._exit(code)
    os.waitpid(child, 0)
    return log.read_text(errors="replace")

for step in steps:
    if isinstance(step, dict):
        (home / "auth.json").write_bytes(base64.b64decode(step["damage"]))
        continue
    said = run(step)
    if isinstance(step, list) and (lacks := re.search(r"arguments are required: (.+)", said)):
        step += ["openrouter", "1", "0"][: len(lacks[1].split(","))]
        said = run(step)
    if loaded.exists():  # what a command needs is loaded once for all that follow
        for module in json.loads(loaded.read_text()):
            try:
                importlib.import_module(module)
            except Exception:
                pass
        loaded.unlink()
    files = {str(p.relative_to(home)): base64.b64encode(p.read_bytes()).decode()
             for p in home.rglob("auth.json*") if p.is_file()}
    print(json.dumps({"step": step, "files": files, "said": said[-1500:]}), flush=True)
'''


def _run(home, steps):
    """Do *steps* one after the other; yields (step, files named auth.json* by path, what was printed)."""
    env = {**clean_env(home.parent), "PATH": str(home.parent / "no-programs")}  # git and npm only cost time here
    done = subprocess.run([sys.executable, "-c", RUNNER], cwd=ROOT, env=env, input=json.dumps(steps),
                          capture_output=True, text=True, timeout=200)
    lines = [json.loads(line) for line in done.stdout.splitlines() if line.startswith('{"step"')]
    assert len(lines) == len([s for s in steps if not isinstance(s, dict)]), done.stdout[-1000:] + done.stderr[-2000:]
    for line in lines:
        yield line["step"], {k: base64.b64decode(v) for k, v in line["files"].items()}, line["said"]


def _assert_kept(step, files, said, damaged, before, where="auth.json"):
    what = f"{step!r}\n{said[-700:]}"
    assert files.get(where) == damaged, f"the damaged {where} was changed by {what}"
    for name, data in before.items():
        assert files.get(name) == data, f"the copy {name} was {'changed' if name in files else 'removed'} by {what}"


def _subcommands(home, *command):
    """The subcommands that ``hermes <command> --help`` names, with the help of each."""
    code, out = hermes(*command, "--help", home=home)
    names = re.search(r"\{([\w,-]+)\}", out)
    assert code == 0 and names, out[-800:]
    return names[1].split(",")


def _auth_commands(home):
    """Every ``hermes auth`` subcommand, and what else is about logins or repairs."""
    steps = [["auth", "add", p, "--type", "api-key", "--api-key", "duty-placeholder"] for p in ("openrouter", "anthropic")]
    steps += [["auth", sub] for sub in _subcommands(home, "auth")]
    return steps + [["auth", "logout", "nous"], ["logout"], ["logout", "--provider", "nous"], ["status"], ["doctor", "--fix"]]


def test_no_login_command_touches_a_damaged_file_or_a_copy(hermes_home, fake_model):
    """If this fails, some command about logins (adding, listing, removing, resetting, logging out, repairing) wipes
    a damaged auth.json or tidies away a copy from which the logins could be recovered."""
    write_config(hermes_home, fake_model.url)
    damaged = DAMAGES["cut off"]
    (hermes_home / "auth.json").write_bytes(damaged)
    for name, data in EARLIER.items():
        (hermes_home / name).write_bytes(data)
    copied = 0
    for step, files, said in _run(hermes_home, _auth_commands(hermes_home)):
        _assert_kept(step, files, said, damaged, EARLIER)
        copied += damaged in [d for n, d in files.items() if n.startswith("auth.json.")]
    assert copied, "no command left a copy of the damaged file"


def _saving_functions():
    """Every public function that by its name changes stored logins, in the modules that keep them."""
    verbs = r"(save|persist|write|store|set|mark|reset|clear|remove|delete|suppress|unsuppress|update|record|forget|drop|prune|migrate|deactivate|activate|add)_"
    found = []
    for folder in ("hermes_cli", "agent"):
        for path in sorted((ROOT / folder).glob("*.py")):
            source = path.read_text(encoding="utf-8", errors="replace")
            if not path.stem.startswith(("auth", "credential")) and "_save_auth_store" not in source:
                continue
            found += [f"{folder}.{path.stem}:{m[1]}" for m in re.finditer(rf"^def ({verbs}\w+)\(", source, re.M)]
    return found


def test_no_function_that_saves_a_login_writes_over_a_damaged_file(hermes_home, fake_model):
    """If this fails, something that stores, renews or forgets a login behind the scenes replaces a damaged
    auth.json with a nearly empty one."""
    write_config(hermes_home, fake_model.url)
    steps, auth = _saving_functions(), hermes_home / "auth.json"

    auth.write_text(json.dumps({"version": 1, "providers": {"openrouter": {"access_token": "existing"}}}))
    whole, works = auth.read_bytes(), set()
    for step, files, _said in _run(hermes_home, steps):
        works |= {step} if files.get("auth.json") != whole else set()
        whole = files.get("auth.json")
    assert works, f"none of {steps} saves anything, so nothing can be concluded"

    auth.write_bytes(DAMAGES["cut off"])
    for name, data in EARLIER.items():
        (hermes_home / name).write_bytes(data)
    for step, files, said in _run(hermes_home, steps):
        _assert_kept(step, files, said, DAMAGES["cut off"], EARLIER)


def test_every_kind_of_damage_is_kept_with_all_copies_before_it(hermes_home, fake_model):
    """If this fails, some kinds of damage are taken for an empty file and written over, or after a number of
    accidents the copies of the first ones are thrown away."""
    write_config(hermes_home, fake_model.url)
    before = dict(EARLIER)
    for name, data in EARLIER.items():
        (hermes_home / name).write_bytes(data)
    login = [["auth", "add", "openrouter", "--type", "api-key", "--api-key", "duty-placeholder"], ["auth", "list"]]
    steps = [step for damaged in DAMAGES.values() for step in ({"damage": base64.b64encode(damaged).decode()}, *login)]
    done = _run(hermes_home, steps)
    for what, damaged in DAMAGES.items():
        for _ in login:
            step, files, said = next(done)
            _assert_kept(step, files, f"{what}: {said}", damaged, before)
        copies = {n: d for n, d in files.items() if n != "auth.json"}
        assert damaged in copies.values(), f"{what}: no copy was made"
        before = copies


def test_a_profile_and_its_root_keep_their_damaged_files(hermes_home, fake_model):
    """If this fails, working in a named profile (or creating one) replaces a damaged auth.json, its own or the
    one it shares with the root."""
    write_config(hermes_home, fake_model.url)
    profile = hermes_home / "profiles" / "work"
    profile.mkdir(parents=True)
    write_config(profile, fake_model.url)
    root_damage, damage = DAMAGES["cut off"], DAMAGES["not text"]
    before = {}
    for folder, prefix, damaged in ((hermes_home, "", root_damage), (profile, "profiles/work/", damage)):
        (folder / "auth.json").write_bytes(damaged)
        for name, data in EARLIER.items():
            (folder / name).write_bytes(data)
            before[prefix + name] = data
    for args in (["-p", "work", "auth", "add", "openrouter", "--type", "api-key", "--api-key", "duty-placeholder"],
                 ["profile", "create", "other", "--clone"]):
        _code, said = hermes(*args, home=hermes_home)
        files = {p.relative_to(hermes_home).as_posix(): p.read_bytes() for p in hermes_home.rglob("auth.json*") if p.is_file()}
        _assert_kept(args, files, said, root_damage, before)
        _assert_kept(args, files, said, damage, before, where="profiles/work/auth.json")
