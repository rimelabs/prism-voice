"""What Claude Code receives for a voice request: the user's words since the last hand-off."""

from prism_voice.prism_socket import Conversation


def test_only_the_users_words_go_as_they_were_said():
    conversation = Conversation()
    conversation.add("user", "add a test for the parser")
    conversation.add("user", "for empty input")
    assert conversation.take_request() == "add a test for the parser\nfor empty input"


def test_with_prisms_questions_in_between_the_exchange_goes_as_a_short_transcript():
    conversation = Conversation()
    conversation.add("user", "fix it")
    conversation.add("agent", "Do you mean the failing parser test?")
    conversation.add("user", "yes, that one")
    assert conversation.take_request() == (
        "From our voice conversation:\n"
        "Me: fix it\n"
        "Voice assistant: Do you mean the failing parser test?\n"
        "Me: yes, that one"
    )


def test_each_request_takes_only_what_came_after_the_last_one():
    conversation = Conversation()
    conversation.add("user", "run the tests")
    conversation.take_request()
    conversation.add("agent", "Claude Code is on it.")
    conversation.add("user", "and then commit")
    assert conversation.take_request() == "and then commit"


def test_prisms_own_lines_after_the_last_user_line_are_left_out():
    conversation = Conversation()
    conversation.add("user", "update the README")
    conversation.add("agent", "Claude Code is on it.")
    assert conversation.take_request() == "update the README"


def test_a_long_chat_keeps_only_its_last_eight_lines():
    conversation = Conversation()
    for index in range(12):
        conversation.add("user", f"line {index}")
        conversation.add("agent", f"reply {index}")
    conversation.add("user", "now do it")
    lines = conversation.take_request().split("\n")
    # The heading, then the last eight lines less Prism's line that opened them.
    assert lines[0] == "From our voice conversation:"
    assert lines[1:] == ["Me: line 9", "Voice assistant: reply 9", "Me: line 10",
                         "Voice assistant: reply 10", "Me: line 11", "Voice assistant: reply 11",
                         "Me: now do it"]
