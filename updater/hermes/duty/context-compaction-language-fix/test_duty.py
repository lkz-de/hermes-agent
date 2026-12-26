"""lkz/context-compaction-language-fix: replies follow the language the owner writes in now."""

import re

from duty_kit import system_text, text_of

GROUP = "RHV0eUxhbmd1YWdlR3JvdXA="
SUMMARY = "Zusammenfassung: Wir haben den Hafenplan besprochen."


def _pins_reply_language(text):
    """One sentence ties the reply's language to the newest message of the user."""
    return any("language" in s and re.search(r"\b(reply|replies|respond|answer)", s) and re.search(r"\b(latest|last|newest|most recent)\b", s)
               and "user" in s for s in re.split(r"(?<=[.:])\s+", text.lower()))


def test_model_is_told_to_answer_in_the_language_of_the_latest_message(gateway):
    """If this fails, nothing tells the model which language to answer in, and a long German history or a
    quoted mail makes it answer an English question in German."""
    assert _pins_reply_language(system_text(gateway.ask("harbour-language one?", group=GROUP)))


def test_a_compacted_conversation_keeps_that_rule_next_to_its_summary(gateway):
    """If this fails, the summary that replaces a long conversation pulls replies back into the language the
    summary happens to be written in."""
    def summarize(body):
        text = "\n".join(text_of(m.get("content")) for m in body["messages"])
        return SUMMARY if "summar" in text.lower() and not body.get("tools") else None

    gateway.model.rules.append(summarize)
    try:
        for i in range(5):  # the early part is long, so compacting is worth it
            gateway.ask(f"Hafenplan Teil {i}: " + "Bitte merken. " * (1200 if i < 2 else 1) + "Ende.", group=GROUP)
        gateway.command("/compress", group=GROUP)
        body = gateway.ask("harbour-language two?", group=GROUP)
    finally:
        gateway.model.rules.clear()
    carrier = [text_of(m.get("content")) for m in body["messages"] if SUMMARY in text_of(m.get("content"))]
    assert carrier, "the compacted conversation does not carry its summary\n" + gateway.tail()
    assert _pins_reply_language(carrier[0].split(SUMMARY)[0]), carrier[0][:1500]
