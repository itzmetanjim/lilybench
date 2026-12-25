import pytest

from lilybench.checks import Check, CheckError, Message, State, contains, message_text


def state(*replies, **kw):
    return State(replies=[Message(f"{i}.0", t) for i, t in enumerate(replies)], **kw)


@pytest.mark.parametrize(("check", "reply", "ok"), [
    ("reply contains 42", "it's 42.", True),
    ("reply contains 42", "1425", False),
    ("reply contains 42", "4.42", False),
    ("reply contains 1200", "about 1,200 people", True),
    ("reply contains 09:15", "at *09:15*", True),
    ("reply contains red | blue", "it is Blue", True),
    ("reply lacks blue", "it is Blue", False),
    ("reply equals 42", "<@U0PERSON01> `42`.", True),
    ("reply equals 42", "42 people", False),
    ("reply equals not mentioned", "“Not mentioned.”", True),
    ("reply matches /^a.*z$/i", "A to Z", True),
    ("reply words <= 3", "one two three", True),
    ("reply words <= 3", "one two three four", False),
    ("reply lines == 2", "a\n\nb", True),
    ("reply json", '```json\n{"a": 1}\n```', True),
    ("reply json", 'Sure: {"a": 1}', False),
    ("reply json a.0.b = 2", '{"a": [{"b": 2}]}', True),
    ("reply json a = 2", '{"a": "2"}', False),
    ("reply json a = true", '{"a": 1}', False),
    ("reply json a = Ada", '{"a": "ada"}', True),
])
def test_text_checks(check, reply, ok):
    assert Check.parse(check).holds(state(reply)) is ok


@pytest.mark.parametrize("check", ["reply contains x", "reply equals x", "reply matches /x/", "reply words <= 9",
                                   "reply json", "reaction eyes on prompt", "pin on a", "file count >= 1", "topic equals x"])
def test_nothing_never_satisfies_a_positive_check(check):
    assert not Check.parse(check).holds(State())


def test_state_checks():
    s = State(reactions={"prompt": ["eyes"], "a": ["tada"]}, pins=["a"])
    assert Check.parse("reaction :eyes: on prompt").holds(s)
    assert not Check.parse("reaction eyes on a").holds(s)
    assert Check.parse("reaction tada on any").holds(s)
    assert Check.parse("no reaction eyes on a").holds(s)
    assert Check.parse("no pin on b").holds(s) and Check.parse("pin on a").holds(s)


@pytest.mark.parametrize("line", ["reply", "reply contains", "reply says hi", "reaction eyes", "pin a", "reply count 3",
                                  "reply matches abc", "reply matches /(/", "file is good", "topic count == 1"])
def test_bad_checks_are_refused(line):
    with pytest.raises(CheckError):
        Check.parse(line)


def test_values_in_patterns_are_plain_text():
    c = Check.parse("reply matches /^{{v}}$/").bind(lambda s: s.replace("{{v}}", "a.c"))
    assert c.holds(state("a.c")) and not c.holds(state("abc"))
    assert c.raw == "reply matches /^a.c$/"


def test_message_text_is_what_people_see():
    assert message_text({"text": "fallback", "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "a &amp; b"}}]}) == "a & b"
    assert message_text({"text": "", "blocks": [{"type": "rich_text", "elements": [
        {"type": "rich_text_section", "elements": [{"type": "user", "user_id": "U1"}, {"type": "text", "text": " hi "},
                                                   {"type": "emoji", "name": "eyes"}, {"type": "broadcast", "range": "here"}]},
        {"type": "rich_text_list", "style": "bullet", "elements": [{"elements": [{"type": "text", "text": "x"}]}]}]}]}) == "<@U1> hi :eyes:<!here>\n• x"
    assert message_text({"text": "t", "blocks": [{"type": "unknown"}]}) == "t"
    assert message_text({"text": "t", "attachments": [{"text": "more"}, {"from_url": "https://x", "text": "preview"}]}) == "t\nmore"


def test_contains_ignores_formatting():
    assert contains("the _host_ is `web-1`", "web-1")
    assert not contains("web-12", "web-1")
