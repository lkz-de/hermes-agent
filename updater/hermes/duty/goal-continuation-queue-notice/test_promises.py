"""The rest of what lkz/goal-continuation-queue-notice promises: every kind of automatic /goal turn is labelled,
the label stays on disk and in the forensics, and /goal pause and /goal clear drop the automatic turn only."""

import base64
import json
import re
import sqlite3
import subprocess
import sys
import threading

import pytest

from duty_kit import ROOT, clean_env, last_user_text, until

LEGACY = "[Continuing toward your standing goal]"  # how older builds opened the turn


def _is_judge(body):
    return "verdict" in json.dumps(body.get("messages")) and not body.get("tools")


class _Chat:
    """One group chat with a goal. Turns named in ``hold`` last until released, so messages pile up behind them."""

    def __init__(self, gateway, name):
        self.gw, self.group = gateway, base64.b64encode(f"duty-{name}".encode()).decode()
        self.goal = f"varnish the {name} bench"
        self.since, self.hold, self.judged = len(gateway.model.requests), {}, 0
        gateway.model.rules[:] = [self._reply]

    def _reply(self, body):
        if _is_judge(body):
            # one continuation of this goal, then done; a late verdict request of another test does not count
            own = self.goal in json.dumps(body.get("messages"))
            self.judged += own
            verdict = "continue" if own and self.judged == 1 else "done"
            return json.dumps({"verdict": verdict, "reason": "one leg is left"})
        if body.get("tools"):
            text = last_user_text(body)
            for needle, gate in list(self.hold.items()):
                if needle in text:
                    del self.hold[needle]
                    until(gate.is_set, 40)
        return None

    def block(self, needle):
        self.hold[needle] = gate = threading.Event()
        return gate

    def say(self, text):
        self.gw.signal.say(text, group=self.group, mention=True)

    def command(self, text):
        return self.gw.command(text, group=self.group)

    def turns(self):
        """The newest user message of every agent turn so far."""
        return [last_user_text(b) for b in self.gw.model.requests[self.since:] if b.get("tools")]

    def turn(self, needle):
        found = until(lambda: next((t for t in self.turns() if needle in t), None), 20)
        assert found, f"no turn with {needle!r}\n" + self.gw.tail()
        return found

    def continuations(self):
        return [t for t in self.turns() if self.goal in t and t.strip() != self.goal]  # not the opening turn

    def continuation(self):
        found = until(self.continuations, 20)
        assert found, "the goal was not continued\n" + self.gw.tail()
        return found[0]

    def queued(self):
        """How many follow-ups /status says are waiting (None if it names none)."""
        sent = len(self.gw.signal.sent)
        self.say("/status")
        line = re.compile(r"(?im)^.*queue[^\d\n]*(\d+)")
        found = until(lambda: next((m for x in self.gw.signal.sent[sent:]
                                    if (m := line.search(str(x.get("message") or "")))), None), 3)
        return int(found[1]) if found else None

    def close(self):
        for gate in self.hold.values():
            gate.set()
        try:
            self.command("/goal clear")
        finally:
            self.gw.model.rules.clear()


@pytest.fixture
def chat(gateway, request):
    made = []

    def make():
        made.append(_Chat(gateway, re.sub(r"\W+", "-", request.node.name).strip("-")))
        return made[-1]

    yield make
    for c in made:
        c.close()


def _continued(c, *, goal=None, gate=False, during=()):
    """Set a goal, send *during* while its first turn runs, and return the automatic turn that follows."""
    first = c.block(c.goal)
    c.say(f"/goal {goal or c.goal}")
    c.turn(c.goal)
    if gate:
        c.command("/goal gate add exit 3")
    for text in during:
        c.command(text)
    first.set()
    return c.continuation()


def _assert_labelled(text):
    label = text.partition("\n")[0].lower()
    assert "automated" in label or "automatic" in label, f"the turn does not open by saying it is automatic: {text!r}"
    assert "not written by the user" in label or "not from the user" in label, label


@pytest.mark.parametrize("kind", ["contract", "subgoal"])
def test_contract_and_subgoal_continuations_are_labelled(chat, kind):
    """If this fails, a goal with a completion contract or added subgoals sends turns that look like the owner's."""
    c = chat()
    extra = "the grain still shows"
    if kind == "contract":
        turn = _continued(c, goal=f"{c.goal}\nverify: {extra}")
    else:
        turn = _continued(c, during=[f"/subgoal {extra}"])
    assert extra in turn, f"the {kind} did not reach the continuation: {turn!r}"
    _assert_labelled(turn)


@pytest.mark.parametrize("gate", [False, True], ids=["not-done-yet", "quality-gate-failed"])
def test_label_does_not_address_its_reader(chat, gate):
    """If this fails, the label says "you" to a model and to a person at once, and one of them is misled."""
    label = _continued(chat(), gate=gate).partition("\n")[0]
    assert not set(re.findall(r"[a-z]+", label.lower())) & {"you", "your", "yours"}, label


def test_saved_transcript_keeps_the_label(chat, gateway):
    """If this fails, whoever reads the transcript later takes the automatic turn for something the owner wrote."""
    c = chat()
    _continued(c)

    def saved():
        with sqlite3.connect(gateway.home / "state.db") as db:
            rows = db.execute("SELECT content FROM messages WHERE role='user' AND instr(content, ?)", (c.goal,)).fetchall()
        return next((r[0] for r in rows if r[0].strip() != c.goal and "\n" in r[0]), None)

    stored = until(saved, 20)
    assert stored, "the automatic turn is not in the transcript"
    _assert_labelled(stored)


@pytest.mark.parametrize("verb", ["pause", "clear"])
def test_stopping_a_goal_unqueues_the_turn_from_resume(chat, gateway, verb):
    """If this fails, /goal pause or /goal clear leaves the turn that /goal resume queued waiting in the chat."""
    c = chat()
    first = c.block(c.goal)
    c.say(f"/goal {c.goal}")
    c.turn(c.goal)
    c.command("/goal resume")  # mid-run, so its continuation has to wait
    assert c.queued() == 1, "setup: no automatic turn is waiting"
    c.command(f"/goal {verb}")
    left = c.queued()
    first.set()
    gateway.ask(f"is the glue dry after {verb}", group=c.group)
    assert not left, f"{left} follow-ups still waiting after /goal {verb}"
    assert not c.continuations(), c.continuations()


@pytest.mark.parametrize("verb", ["pause", "clear"])
def test_stopping_a_goal_keeps_the_users_queued_messages(chat, verb):
    """If this fails, /goal pause or /goal clear throws away messages the user queued, even one quoting a label."""
    c = chat()
    mine = ["then oil the hinge", f"{LEGACY} is what I saw in the chat, what was it?"]
    first = c.block(c.goal)
    c.say(f"/goal {c.goal}")
    c.turn(c.goal)
    for text in mine:
        c.command(f"/queue {text}")
    c.command(f"/goal {verb}")
    first.set()
    for text in mine:
        c.turn(text)
    assert [sum(text in t for t in c.turns()) for text in mine] == [1, 1], c.turns()


def test_forensics_counts_old_and_new_continuations(chat, gateway, tmp_path):
    """If this fails, a postmortem of a /goal loop undercounts how often Hermes nudged itself."""
    c = chat()
    _continued(c)
    copy = tmp_path / "state-copy.db"

    def session():
        with sqlite3.connect(gateway.home / "state.db") as db:
            row = db.execute("SELECT session_id FROM messages WHERE role='user' AND instr(content, ?) "
                             "AND instr(content, char(10))", (c.goal,)).fetchone()
            if row:
                with sqlite3.connect(copy) as out:
                    db.backup(out)
        return row and row[0]

    sid = until(session, 20)
    assert sid, "the automatic turn is not in the transcript"
    with sqlite3.connect(copy) as db:  # three turns as an older build saved them
        for i in range(3):
            db.execute("INSERT INTO messages(session_id, role, content, timestamp) VALUES (?, 'user', ?, ?)",
                       (sid, f"{LEGACY}\nGoal: {c.goal}", 2_000_000_000 + i))
    out = tmp_path / "out"
    done = subprocess.run([sys.executable, "-m", "evals.postmortem.forensics.goal_loop", "--db", str(copy),
                           "--root", sid, "--out", str(out)], cwd=ROOT, env=clean_env(tmp_path),
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    report = json.loads((out / "goal_loop.json").read_text())
    assert report["observed"]["nudges"] == 4, report["observed"]
