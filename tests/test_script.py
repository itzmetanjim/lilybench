import pytest

from lilybench.canvas import canvas_html_to_text, fetch_url
from lilybench.script import ScriptError, parse_blocks, parse_suite

HEAD = "[[lilybench v2]]\n"
SEND = "[[send]]\n<@agent> hi\n"


def test_blocks_drop_comments_headings_and_fences():
    text = "# title\n```\n[[Send]]\n-- note\nhello\n// note\n\\# kept\n```\n[[end]]"
    assert parse_blocks(text) == [("send", "hello\n# kept"), ("end", "")]


def test_canvas_html():
    html = "<h1>My bench</h1><p>[[lilybench v1]]</p><p>[[send]]<br><control><a>@U0AGENT001</a></control> say&nbsp;<i>hi</i> to &lt;@agent&gt;</p>"
    assert parse_blocks(canvas_html_to_text(html)) == [("lilybench v1", ""), ("send", "<@U0AGENT001> say hi to <@agent>")]


def test_canvas_ai_judge():
    html = ("<p>[[AI judge]]<br><control><a>@U0JUDGE001</a></control> check $THREAD_LINK</p><p>(3) <control><a>#lounge</a></control></p>"
            "<p>(4) <control><a>#C0LOUNGE1</a></control></p>")
    assert parse_blocks(canvas_html_to_text(html)) == [("ai_judge", "<@U0JUDGE001> check $THREAD_LINK\n(3) #lounge\n(4) <#C0LOUNGE1>")]


def test_a_trial_is_the_same_for_everyone_and_differs_between_trials():
    task = parse_suite(HEAD + "[[task a]]\n[[vars]]\nx = int 1 1000000\ny = x + 1\n[[send]]\n<@agent> {{x}}\n[[expect]]\nreply equals {{y}}").tasks[0]
    one, again, two = task.bind("s", 0), task.bind("s", 0), task.bind("s", 1)
    assert one.turns[0].prompt == again.turns[0].prompt != two.turns[0].prompt
    assert one.values["y"] == one.values["x"] + 1
    assert one.turns[0].checks[0].arg == str(one.values["y"])
    assert task.turns[0].prompt == "<@agent> {{x}}"


@pytest.mark.parametrize(("body", "why"), [
    ("[[task a]]\n[[expect]]\nreply contains x", "before the task's first"),
    ("[[task a]]\n[[send]]\nhi\n[[expect]]\nreply contains x", "doesn't mention"),
    ("[[task a]]\n" + SEND, "checks nothing"),
    ("[[task a]]\n" + SEND + "[[ai_judge]]\nis $THREAD_LINK right?", "has to mention"),
    ("[[task a]]\n" + SEND + "[[ai_judge]]\n@lilybench is it {{x}}?", "unknown variable"),
    ("[[task a]]\n" + SEND + "[[ai_judge]]\n@lilybench ok? $ANSWERS", "line 5, `a`: this \\[\\[ai_judge\\]\\] has no \\$THREAD_LINK"),
    ("[[task a]]\n" + SEND + "[[ai_judge please]]\n@lilybench ok? $THREAD_LINK", "only 'force' can follow"),
    ("[[task a]]\n" + SEND + "[[expect]]\nreply matches /{{x}(/", "bad pattern"),
    ("[[task a]]\n" + SEND + "[[expect]]\nreply equals 1\n[[solution]]\nreact: eyes on m1", "isn't there"),
    ("[[task a]]\n" + SEND + "[[expect]]\nreply contains {{x}}", "unknown variable"),
    ("[[task a]]\n" + SEND + "[[expect]]\nreaction eyes on prompt", "needs: reactions"),
    ("[[task a]]\nneeds: reactions\n" + SEND + "[[expect]]\nreaction eyes on m1", "isn't there"),
    ("[[task a]]\nneeds: topic\n" + SEND + "[[expect]]\ntopic equals x", "space: channel"),
    ("[[task a]]\n[[vars]]\nx = __import__('os')\n" + SEND + "[[expect]]\nreply contains x", "can't work out"),
    ("[[task a]]\ncolor: red", "bad setting"),
    ("[[task a]]\n[[task a]]", "two tasks"),
    ("[[task a]]\n[[banana]]", "unknown block"),
    ("[[task a]]\n[[thread]]\nno speaker here", "expected 'Name: message'"),
])
def test_mistakes_are_named(body, why):
    with pytest.raises(ScriptError, match=why.replace("(", r"\(")):
        parse_suite(HEAD + body)


def test_versions():
    with pytest.raises(ScriptError, match="missing"):
        parse_suite("[[send]]\nhi")
    with pytest.raises(ScriptError, match="v1 and v2"):
        parse_suite("[[lilybench v3]]")


@pytest.mark.parametrize("url", ["http://example.com/x", "https://127.0.0.1/x", "https://localhost/x", "https://169.254.169.254/latest", "file:///etc/passwd"])
def test_only_public_https_scripts(url):
    with pytest.raises(ValueError, match="public https"):
        fetch_url(url)
