"""lkz/goal-continuation-queue-notice as an invariant: whatever a goal makes Hermes say to itself, only the words
the user typed may stand there without a label, and /goal pause and /goal clear drop all of the rest.

Many chats run a goal at once. Each has a goal text, criteria and judge of its own; the answers a judge can give are
read from the instructions Hermes sends it, so a new kind of verdict is given too."""

import base64
import json
import re
import sqlite3
import threading
import time

import pytest

from duty_kit import Gateway, last_user_text, system_text, text_of, until

# Goal texts; "%s" is where the marker of the chat goes.
TEXTS = {
    "plain": "varnish the %s bench",
    "two lines": "varnish the %s bench\nand then the table",
    "braces and quotes": 'varnish the %s bench {goal} "twice" {0} %%s',
    "looks like a label": "[Note] varnish the %s bench",
    "long": "varnish the %s bench " + "and every plank of it, one after the other, " * 14,
}
CRITERIA = {
    "contract": ["/goal {goal}\nverify: the grain %s shows"],
    "criterion": ["/goal {goal}", "/subgoal the grain %s shows"],
    "contract and criterion": ["/goal {goal}\nverify: the grain %s shows", "/subgoal no drips %s"],
    "gate": ["/goal {goal}", "/goal gate add echo drips-%s; exit 3"],
    "gate and criteria": ["/goal {goal}\nverify: the grain %s shows", "/subgoal no drips %s", "/goal gate add echo drips-%s; exit 3"],
    "passing gate": ["/goal {goal}", "/goal gate add true"],
}


def _is_judge(body):
    return not body.get("tools") and "verdict" in json.dumps(body.get("messages"))


def _labelled(text):
    """The label stands before the goal's words; other notes may stand before the label."""
    head = re.split(r"zq\d\dqz", text)[0].lower()
    return ("automated" in head or "automatic" in head) and ("not written by" in head or "not from the user" in head)


class Chat:
    def __init__(self, world, name, text="plain", steps=("/goal {goal}",), judge=()):
        self.world, self.name = world, name
        self.mark = f"zq{len(world.chats):02d}qz"
        self.group = base64.b64encode(f"duty-goal-invariant-{self.mark}".encode()).decode()
        self.goal = TEXTS[text].replace("%s", self.mark).strip()
        self.typed = [s.replace("{goal}", self.goal).replace("%s", self.mark) for s in steps]
        self.judge, self.ready, self.question = list(judge), threading.Event(), None
        world.chats[self.mark] = self

    def answer(self, body):
        if _is_judge(body):
            for shape in re.findall(r'^\{"verdict".*\}$', system_text(body), re.M):
                self.world.shapes.setdefault(shape)
            reply = self.judge.pop(0) if self.judge else '{"verdict": "done", "reason": "dry"}'
            return reply.replace("%s", self.mark)
        if body.get("tools") and not self.ready.is_set():
            self.ready.wait(20)  # the first turn lasts until everything is said about the goal
        return None

    def say(self, text):
        self.world.gw.signal.say(text, group=self.group, mention=True)

    def heard(self):
        """How many messages the bot has sent to this chat."""
        return len([m for m in self.world.gw.signal.sent if m.get("groupId") == self.group])

    def turns(self):
        """The newest user message of every agent turn in this chat, tool rounds counted once."""
        return [last_user_text(b) for b in self.world.gw.model.requests if b.get("tools") and self.mark in json.dumps(b["messages"])]

    def automatic(self):
        return [t for t in self.turns() if self.mark in t and _labelled(t)]

    def assert_labelled(self, typed=1):
        """In every request of this chat, the words of the goal stand at most as often without a label as they were
        typed, and a turn that speaks of the goal's state has one."""
        for body in self.world.gw.model.requests:
            if not body.get("tools"):
                continue
            users = [text_of(m.get("content")) for m in body["messages"] if m.get("role") == "user"]
            self.check(users, typed, f"{self.name}: sent to the model")

    def check(self, users, typed, where):
        bare = [" ".join(t.split()) for t in users if self.mark in t and not _labelled(t)]
        goals = [t for t in bare if " ".join(self.goal.split()) in t]
        strange = [t for t in bare if t not in goals and not (self.question and self.question in t)]
        assert len(goals) <= typed and not strange, f"{where} without a label: {(strange or goals)[-1]!r}"


class World:
    def __init__(self, base):
        self.gw, self.chats, self.shapes = Gateway(base, goals={"max_turns": 4}), {}, {}
        self.gw.model.rules.append(self._reply)
        self.gw.start()

    def _reply(self, body):
        # the newest message that names a chat; side jobs quote it too
        for message in reversed(body.get("messages") or []):
            for mark in reversed(re.findall(r"zq\d\dqz", text_of(message.get("content")))):
                if mark in self.chats:
                    return self.chats[mark].answer(body)
        return None

    def settle(self, quiet=0.8, limit=20):
        """Wait until the gateway has had nothing to say to the model for a moment."""
        end = time.monotonic() + limit
        seen, since = -1, time.monotonic()
        while time.monotonic() < end and time.monotonic() - since < quiet:
            if seen != len(self.gw.model.requests):
                seen, since = len(self.gw.model.requests), time.monotonic()
            time.sleep(0.03)

    def saved(self, chat):
        """The user messages of *chat*'s sessions as they are on disk."""
        with sqlite3.connect(self.gw.home / "state.db") as db:
            return [r[0] for r in db.execute(
                "SELECT content FROM messages WHERE role='user' AND instr(content, ?) ORDER BY rowid", (chat.mark,))]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    made = World(tmp_path_factory.mktemp("goals"))
    yield made
    made.gw.stop()


GO_ON = '{"verdict": "continue", "reason": "one leg of %s is left"}'


def _begin(*chats, at_once=4):
    """Set the goal of every chat; while its first turn lasts, say the rest about it. A few chats at a time: each holds
    its turn open, and on a busy machine the last of a dozen would not get one."""
    if len(chats) > at_once:
        for i in range(0, len(chats), at_once):
            _begin(*chats[i:i + at_once])
        return
    for c in chats:
        c.say(c.typed[0])
    for c in chats:
        assert until(c.turns, 60), f"{c.name}: the goal was not started\n" + c.world.gw.tail()
    for i in range(1, max(len(c.typed) for c in chats)):
        steps = [(c, c.typed[i], c.heard()) for c in chats if i < len(c.typed)]
        for c, step, _heard in steps:
            c.say(step)
        for c, step, heard in steps:
            assert until(lambda: c.heard() > heard, 60), f"{c.name}: no answer to {step!r}\n" + c.world.gw.tail()
    for c in chats:
        c.ready.set()


def test_no_automatic_turn_passes_for_the_users(world):
    """If this fails, some way of continuing a goal (a kind of goal, criterion, gate or verdict, a resume, the last
    turns of the budget) sends words that the model takes for the user's."""
    first = [Chat(world, f"goal text: {t}", text=t, judge=[GO_ON] * 2) for t in TEXTS]
    first += [Chat(world, k, steps=s, judge=[GO_ON] * 2) for k, s in CRITERIA.items()]
    first.append(Chat(world, "no turn left", judge=[GO_ON] * 9))
    _begin(*first)
    plain = first[0]
    assert until(lambda: len(plain.automatic()) >= 2, 60), "the goal was not continued twice\n" + world.gw.tail()

    # every verdict the judge is told about, and the ones it should not give
    fill = {"<int>": "1", '"<id>"': '"proc_%s"', "<id>": "proc_%s", "<one sentence>": "one leg of %s is left"}
    shapes = list(world.shapes)
    for old, new in fill.items():
        shapes = [s.replace(old, new) for s in shapes]
    shapes = [s.replace('"wait_on_pid": 1', '"wait_on_pid": 999999999') for s in shapes]  # there is no such process
    assert any("continue" in s for s in shapes), f"the judge is told of no verdicts: {shapes}"
    shapes += ['{"done": false, "reason": "one leg of %s is left"}', "it is not finished, %s", "", '{"verdict": "%s?"}', '["%s"]']
    second = [Chat(world, f"judge says {s!r}", judge=[s, GO_ON]) for s in shapes]
    _begin(*second)
    world.settle()

    # taken up again by hand, whatever state the goal is in now
    for c in first + second:
        c.judge.clear()
        c.say("/goal resume")
    for c in first:
        until(c.automatic, 60)
    world.settle()
    for c in first + second:
        c.assert_labelled()
        c.check(world.saved(c), 1, f"{c.name}: in the transcript")
    for c in first:
        assert c.automatic(), f"{c.name}: this goal was never continued, so nothing was looked at"


@pytest.mark.parametrize("verb", ["pause", "clear"])
def test_stopping_a_goal_drops_the_waiting_turn_of_every_kind_of_goal(world, verb):
    """If this fails, a goal the user has stopped still gets one more turn, or stopping it eats the user's words."""
    # Only the turn that /goal resume leaves waiting: one that the judge queues behind a message of the user's
    # is not dropped by the November base today.
    kinds = {k: CRITERIA[k] for k in ("contract and criterion", "criterion", "gate")} | {"plain": ["/goal {goal}"]}
    chats = {k: Chat(world, f"{k}, {verb}", steps=s) for k, s in kinds.items()}
    for c in chats.values():
        c.question = f"is the glue dry on {c.mark}"
        c.typed += ["/goal resume", f"/queue {c.question}", f"/goal {verb}"]
    _begin(*chats.values())
    for k, c in chats.items():
        assert until(lambda: any(c.question in t for t in c.turns()), 60), f"{k}: the user's words are gone\n" + world.gw.tail()
    world.settle()
    for k, c in chats.items():
        assert not c.automatic(), f"{k}: a stopped goal went on with {c.automatic()[-1]!r}"
        c.assert_labelled()


def test_a_goal_taken_up_after_a_restart_keeps_the_label(world):
    """If this fails, a goal that is taken up again after a restart or an update goes on in the user's name."""
    c = Chat(world, "restart", judge=[GO_ON] * 9)
    _begin(c)
    assert until(c.automatic, 60), world.gw.tail()
    world.settle()  # its turns are used up, so it waits
    gw = world.gw
    gw.proc.kill()
    gw.proc.wait(10)
    gw.signal.stop_events()
    gw.signal.listening.clear()
    gw.start()
    since = len(c.automatic())
    c.say("/goal resume")
    assert until(lambda: len(c.automatic()) > since, 60), "the goal was not taken up again\n" + gw.tail()
    world.settle()
    c.assert_labelled()
    c.check(world.saved(c), 1, "after a restart, in the transcript")
