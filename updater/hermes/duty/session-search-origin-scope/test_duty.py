"""fix/session-search-origin-scope: in a chat, recall stays in that chat unless the model asks for more."""

import json

from duty_kit import last_user_text, text_of

HERE, ELSEWHERE = "RHV0eVNjb3BlSGVyZQ==", "RHV0eVNjb3BlRWxzZXdoZXJl"


def _recall(gateway, question, **args):
    """Ask in HERE; the model answers by calling session_search. Returns what the tool gave it."""
    def rule(body):
        if question in last_user_text(body) and body["messages"][-1].get("role") != "tool":
            return {"tool": "session_search", "args": {"query": "gooseberry", **args}}
        return None

    since = len(gateway.model.requests)
    gateway.model.rules.append(rule)
    try:
        gateway.ask(question, group=HERE)
    finally:
        gateway.model.rules.remove(rule)
    results = [text_of(m.get("content")) for b in gateway.model.requests[since:] if question in last_user_text(b)
               for m in b["messages"] if m.get("role") == "tool"]
    assert results, "session_search never ran\n" + gateway.tail()
    return results[-1]


def test_recall_in_a_group_does_not_leak_another_chat(gateway):
    """If this fails, a question in one Signal group can be answered with what was said in another chat, and
    a private conversation ends up in front of the wrong people."""
    gateway.ask("the gooseberry password is moonlit-ferry", group=ELSEWHERE)
    gateway.ask("our gooseberry jam recipe needs lemon", group=HERE)
    gateway.command("/new", group=HERE)

    here = _recall(gateway, "what about gooseberry, first try?")
    assert "needs lemon" in here, "this chat's own history was not found: " + here[:1500]
    assert "moonlit-ferry" not in here, "another chat's words were handed to this chat"

    wide = _recall(gateway, "what about gooseberry everywhere?", scope="all")
    assert "moonlit-ferry" in wide, "asking for every conversation no longer finds the other chat"
    foreign = [r for r in json.loads(wide)["results"] if "moonlit-ferry" in json.dumps(r)]
    assert foreign[0].get("same_origin") is False, "the other chat's result is not marked as foreign"
