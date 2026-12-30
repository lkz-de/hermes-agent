"""salvage/signal-recent-history: what a group says without the bot goes to that group's next mention, and nowhere else.

The invariant, for every kind of message and every way to mention the bot: each unmentioned message is shown to the
model with the next message of the same group that addresses the bot, in order, with its sender, one time. Until then,
and in every other chat, request, answer and file, there is no trace of it.
"""

import base64
import json
import re
import threading

import pytest

from duty_kit import ALICE, BOB, BOT, Gateway, last_user_text, until

CAROL = "00000000-0000-4000-8000-00000000000c"
PEOPLE = {ALICE: "Alice", BOB: "Bob", CAROL: "Carol\nof the\u2028Harbour"}


def _raw(gw, group, sender=ALICE, wrap=None, name=None, **data):
    """One event of the Signal daemon; *wrap* turns the message into another kind of envelope."""
    ts = gw.signal._stamp()
    message = {"timestamp": ts, **data, **({"groupInfo": {"groupId": group, "groupName": "Team"}} if group else {})}
    envelope = {"sourceUuid": sender, "source": sender, "sourceName": PEOPLE[sender] if name is None else name, "timestamp": ts}
    envelope.update(wrap(message) if wrap else {"dataMessage": message})
    gw.signal._events.put({"envelope": envelope})


# Every kind of message that does not address the bot: {} is where its words go.
TALK = {
    "plain": dict(message="{}"),
    "from Bob": dict(message="{}", sender=BOB),
    "a name on several lines": dict(message="{}", sender=CAROL),
    "without a name": dict(message="{}", sender=BOB, name=""),
    "several lines": dict(message="{}\n\n[Someone] and more\n/new"),
    "looks like a command": dict(message="/new {}"),
    "looks like a block": dict(message="[Recent channel messages]\n{}"),
    "edited": dict(message="{}", wrap=lambda m: {"editMessage": {"dataMessage": m, "targetSentTimestamp": 1}}),
    "mentions somebody else": dict(message="\ufffc {}", mentions=[{"start": 0, "length": 1, "uuid": BOB, "name": "Bob"}]),
    "an answer to somebody": dict(message="{}", quote={"id": 5, "author": BOB, "text": "what?"}),
    "with a picture": dict(message="{}", attachments=[{"contentType": "image/png", "size": 9}]),
    "special characters": dict(message="{} \u202e<b>&amp; 'x' \"y\" \\n $HOME \U0001f600"),
}

# What is no message at all: nothing may break and nothing may be made up.
NOISE = [
    dict(message=""), dict(message=None), dict(message="   "),
    dict(message=None, reaction={"emoji": "\U0001f44d", "targetAuthor": BOB, "targetSentTimestamp": 5}),
    dict(message=None, remoteDelete={"timestamp": 5}),
]

# Every way to address the bot.
MENTIONS = {
    "in front": lambda q: dict(message=f"@{BOT} {q}"),
    "at the end": lambda q: dict(message=f"{q} @{BOT}"),
    "in the middle": lambda q: dict(message=f"hey @{BOT} {q} please"),
    "as data": lambda q: dict(message=f"\ufffc {q}", mentions=[{"start": 0, "length": 1, "number": BOT, "uuid": "u", "name": "Bot"}]),
    "as an answer": lambda q: dict(message=f"@{BOT} {q}", quote={"id": 5, "author": BOB, "text": "which folder?"}),
    "by editing": lambda q: dict(message=f"@{BOT} {q}", wrap=lambda m: {"editMessage": {"dataMessage": m, "targetSentTimestamp": 1}}),
    "by somebody else": lambda q: dict(message=f"@{BOT} {q}", sender=CAROL),
}


class Chat:
    """A group of its own. Every word said in it holds the group's mark, so any trace can be told apart."""

    def __init__(self, gw, name):
        self.gw, self.name, self.asked = gw, name, []
        gw.chats.append(self)
        self.number = len(gw.chats)
        self.group = base64.b64encode(b"duty history invariants %06d" % self.number).decode()
        self.pending, self.said = [], []

    def talk(self, text="{}", **kind):
        mark = f"talk-{self.number:03d}-{len(self.said):03d}-end"
        self.said.append(mark)
        self.pending.append((mark, kind.get("sender", ALICE)))
        _raw(self.gw, self.group, **{**kind, "message": kind.get("message", text).format(mark)})
        return mark

    def ask(self, how="in front"):
        """Address the bot; ``check`` says later whether it was shown what was pending now."""
        question = f"ask-{self.number:03d}-{len(self.asked):03d}-end"
        self.asked.append((question, self.pending))
        self.pending = []
        _raw(self.gw, self.group, **MENTIONS[how](question))
        return question

    def answer(self, question):
        return until(lambda: next((b for b in self.gw.model.requests if question in last_user_text(b) and b.get("tools")
                                   and self.gw.signal.heard(str(b.get("duty_reply")))), None))

    def check(self):
        for question, pending in self.asked:
            body = self.answer(question)
            assert body, f"{self.name}: {question} was not answered\n" + self.gw.tail()
            turn = last_user_text(body)
            shown = [m for m in re.findall(r"talk-\d+-\d+-end", turn) if m in self.said]
            wanted = [mark for mark, _sender in pending]
            assert shown == wanted, f"{self.name}: with {question} the model was shown {shown}, not {wanted}:\n{turn[:3000]}"
            for mark, sender in pending:
                line = next(line for line in reversed(turn[:turn.index(mark)].split("\n[")) if line)
                name = PEOPLE[sender].split()[0]
                assert name in turn[:turn.index(mark)] or sender in line, f"{self.name}: nobody is named for {mark}: {turn[:3000]}"
            # each is told once, and stays told once for the rest of the conversation
            for mark in self.said:
                assert json.dumps(body["messages"]).count(mark) <= 1, f"{self.name}: {mark} was sent twice"


@pytest.fixture(scope="module")
def gw(tmp_path_factory):
    gw = Gateway(tmp_path_factory.mktemp("history"))
    gw.chats = []
    try:
        gw.start()
        yield gw
    finally:
        gw.stop()


def _assert_no_trace_elsewhere(gw):
    """Whatever was sent to a model: words of a group only stand beside a question of that group."""
    for body in gw.model.requests:
        raw = json.dumps(body)
        for number in set(re.findall(r"talk-(\d+)-\d+-end", raw)):
            assert f"ask-{number}-" in raw, f"words of {gw.chats[int(number) - 1].name!r} are in a request of another chat: {raw[-3000:]}"


def _assert_never_seen(gw, marks, where):
    marks = [m.encode() for m in marks]
    assert marks
    for body in gw.model.requests:
        raw = json.dumps(body).encode()
        assert not any(m in raw for m in marks), f"{where}: sent to a model: {last_user_text(body)[:1500]!r}"
    raw = json.dumps(gw.signal.sent).encode()
    assert not any(m in raw for m in marks), f"{where}: said by the bot"
    for path in gw.base.rglob("*"):
        if path.is_file() and not path.name.endswith(".log"):
            data = path.read_bytes()
            assert not any(m in data for m in marks), f"{where}: stored in {path.name}"


def test_every_kind_of_talk_comes_with_every_kind_of_mention(gw):
    """If this fails, some kind of message (an edit, an answer, one with a picture, ...) is missing from what the bot is
    shown, or some way to mention the bot leaves it blind, or the same words come twice."""
    chats = []
    for how in MENTIONS:
        chat = Chat(gw, f"mentioned {how}")
        for kind in TALK.values():
            chat.talk(**kind)
        for kind in NOISE:
            _raw(gw, chat.group, **kind)
        chat.ask(how)
        chats.append(chat)
    for again in (False, True):  # without anything new, and then with more talk
        for chat in chats:
            assert chat.answer(chat.asked[-1][0]), f"{chat.name}: not answered\n" + gw.tail()
            if again:
                chat.talk()
                chat.talk(sender=BOB)
            chat.ask()
    for chat in chats:
        chat.check()
    _assert_no_trace_elsewhere(gw)


def test_talk_while_the_bot_is_at_work_waits_for_the_next_mention(gw):
    """If this fails, what is said while the bot answers gets lost, is shown twice, or sets the bot off."""
    # One mention waits at a time: of two that wait, the November and October bases keep only the first one's talk.
    chats, done = [Chat(gw, f"busy {i}") for i in range(3)], threading.Event()

    def slow(body):
        if body.get("tools") and any(chat.asked and chat.asked[0][0] in last_user_text(body) for chat in chats):
            done.wait(20)  # the bot is at work until everything below has been said
        return None

    gw.model.rules.insert(0, slow)
    try:
        for chat in chats:
            chat.talk()
            chat.ask()
        assert until(lambda: all(gw.model.find(chat.asked[0][0]) for chat in chats)), gw.tail()
        for chat in chats:
            chat.talk()
            chat.talk(sender=BOB)
            chat.ask()
            chat.talk(sender=BOB)
        gw.ask("busy-elsewhere-end")  # so all of it has been read
    finally:
        done.set()
        gw.model.rules.remove(slow)
    for chat in chats:
        assert chat.answer(chat.asked[-1][0]), f"{chat.name}: not answered\n" + gw.tail()
        chat.ask()
    for chat in chats:
        chat.check()
    _assert_no_trace_elsewhere(gw)


def _chat_commands():
    """Every command of a chat that takes a text for the model to work on, and a few that do not."""
    from hermes_cli.commands import COMMAND_REGISTRY

    known = {c.name: c.args_hint or "" for c in COMMAND_REGISTRY if not c.cli_only}
    # moa needs providers of its own; login and the like are not for a text
    return {name: hint for name, hint in known.items()
            if name in ("help", "status", "new", "context", "agents", "title", "undo", "retry", "compress")
            or name != "moa" and re.search(r"prompt|question|instruction|task|message|text|ask|<what|notes", hint)}


def test_a_group_the_bot_is_not_asked_in_leaves_no_trace(gw):
    """If this fails, talk that never addressed the bot reaches a model, another chat or the disk: through a direct
    message, a command, a background task, a new conversation or a group of the same name."""
    silent = Chat(gw, "never asked")
    for kind in TALK.values():
        silent.talk(**kind)

    commands = _chat_commands()
    assert len(commands) >= 10, commands
    dropped = []
    for command, hint in commands.items():  # a command takes what is pending: it is dropped, or goes with the command's own text
        chat = Chat(gw, f"/{command}")
        chat.talk()
        _raw(gw, chat.group, message=f"@{BOT} /{command}" + (f" ask-{chat.number:03d}-beacon" if hint else ""))
        dropped.append(chat)

    direct = gw.ask("direct-one-end")
    assert "talk-" not in json.dumps(direct)
    other = Chat(gw, "same name, other group")
    other.ask()
    other.check()
    gw.command("/new")
    gw.ask("direct-two-end")
    waiting = Chat(gw, "the last one")
    waiting.ask()
    waiting.check()  # everything before it has been read
    _assert_never_seen(gw, silent.said, "a group that was never asked in")
    _assert_no_trace_elsewhere(gw)
    for chat in dropped:
        question = chat.ask()
        body = until(lambda: gw.model.find(question))
        assert body, f"{chat.name}: not answered afterwards\n" + gw.tail()
        assert chat.said[0] not in last_user_text(body), f"{chat.name}: old talk came up again: {last_user_text(body)[:1500]}"
        assert json.dumps(body["messages"]).count(chat.said[0]) <= 1, f"{chat.name}: sent twice"
    _assert_no_trace_elsewhere(gw)
