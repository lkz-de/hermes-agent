"""lkz/goal-continuation-queue-notice: an automatic /goal turn says it is automatic."""

import json

import pytest

from duty_kit import last_user_text, until


@pytest.mark.parametrize("gate", [False, True], ids=["not-done-yet", "quality-gate-failed"])
def test_goal_continuation_is_labelled_as_not_from_the_user(gateway, gate):
    """If this fails, the turns Hermes sends itself to continue a /goal read like messages the owner wrote,
    to the model and to anyone reading the chat."""
    group = "RHV0eUdvYWxHYXRl" if gate else "RHV0eUdvYWxQbGFpbg=="
    goal = f"paint the {'north' if gate else 'south'} shed"
    since = len(gateway.model.requests)

    def is_judge(body):  # the goal judge is asked for a JSON verdict
        return "verdict" in json.dumps(body.get("messages")) and not body.get("tools")

    gateway.model.rules.append(lambda b: '{"verdict": "continue", "reason": "only one wall is painted"}' if is_judge(b) else None)
    if gate:  # the first turn lasts until the gate is in place
        gateway.model.rules.append(lambda b: until(lambda: gateway.signal.heard("exit 3"), 5) and None)
    try:
        gateway.signal.say(f"/goal {goal}", group=group, mention=True)
        if gate:
            until(lambda: len(gateway.model.requests) > since)
            gateway.signal.say("/goal gate add exit 3", group=group, mention=True)

        def automatic():
            texts = [last_user_text(b) for b in gateway.model.requests[since:] if not is_judge(b)]
            return next((t for t in texts if goal in t and t.strip() != goal and ("exit 3" in t) == gate), None)

        turn = until(automatic)
        assert turn, "the goal was not continued\n" + gateway.tail()
    finally:
        gateway.command("/goal clear", group=group)
        gateway.model.rules.clear()
    label = turn[:turn.index(goal)].lower()
    assert "automated" in label or "automatic" in label, f"nothing says this turn is automatic: {label!r}"
    assert "not written by the user" in label or "not from the user" in label, label
