"""salvage/signal-recent-history: a mentioned bot knows what the group just said."""

from duty_kit import BOB, last_user_text, until

GROUP = "RHV0eVJlY2VudEhpc3RvcnlHcm91cEFhYWFhYWFhYWE="


def test_mentioned_bot_sees_what_the_group_said_before(gateway):
    """If this fails, '@bot what did we decide?' in a Signal group is answered blind: the bot never saw
    the messages that did not mention it."""
    gateway.signal.say("lunch at the harbour, 12 sharp", group=GROUP)
    gateway.signal.say("I bring the blue folder", group=GROUP, sender=BOB, name="Bob")
    gateway.signal.say("what did we agree marker-one?", group=GROUP, mention=True)
    asked = until(lambda: gateway.model.find("marker-one"))
    assert asked, "the mentioned message never reached the model\n" + gateway.tail()
    seen = last_user_text(asked)
    assert "lunch at the harbour, 12 sharp" in seen and "I bring the blue folder" in seen
    assert "Alice" in seen and "Bob" in seen
    assert seen.index("harbour") < seen.index("blue folder") < seen.index("marker-one")
