import pytest

from lilybench.validate import validate

TASK = """[[lilybench v2]]
suite: s
[[task a]]
{settings}
[[send]]
<@agent> 1+1? <@me>
[[expect]]
{expect}
[[solution]]
{solution}
[[wrong x]]
{wrong}
"""


def result(expect="reply equals 2", solution="reply: 2", wrong="reply: 3", settings=""):
    return validate(TASK.format(expect=expect, solution=solution, wrong=wrong, settings=settings))


def test_everything_wrong_is_listed_at_once():
    text = """[[lilybench v2]]
colour: red
[[task a]]
[[thread]]
Ada [x]: hi {{nope}}
oops
[[send]]
<@agent> hi
[[expect]]
reply says 3
reaction eyes on y
[[check]]
assert (
[[ai_judge]]
@lilybench check $ANSWERS
[[task b]]
[[send]]
<@agent> 1+1?
[[expect]]
reply contains 2
[[solution]]
reply: 3
[[wrong both]]
reply: 2 or 3
[[banana]]
"""
    r = validate(text)
    assert [(p.line, p.task) for p in r.problems] == [(2, ""), (5, "a"), (6, "a"), (10, "a"), (11, "a"), (11, "a"), (12, "a"), (14, "a"), (25, "b")]
    assert "9 problems, so fix them first" in r.text() and "line 25, `b`: unknown block [[banana]]" in r.text()
    r = validate(text.replace("[[banana]]", ""))
    said = r.text()
    assert "line 21, `b`: its [[solution]] fails: it misses reply contains 2" in said
    assert "line 23, `b`: [[wrong both]] passes, so the checks are too loose" in said


@pytest.mark.parametrize(("kw", "why"), [
    ({}, ""),
    ({"solution": "reply: 3\nedit: 2"}, ""),
    ({"solution": "reply: 2\npost: hello"}, "unwanted: posted in the channel"),
    ({"solution": "reply: 2 <!here>", "expect": "reply contains 2"}, "unwanted: pinged a whole channel"),
    ({"expect": "reply count == 0", "solution": "nothing:", "wrong": "reply: x"}, "an agent that does nothing passes"),
    ({"expect": "reaction eyes on prompt", "settings": "needs: reactions", "solution": "react: eyes on prompt", "wrong": "reply: eyes"}, ""),
    ({"expect": "pin on prompt", "settings": "needs: pins", "solution": "pin: prompt"}, ""),
    ({"expect": "dm contains 2", "settings": "needs: dm", "solution": "dm: 2"}, ""),
    ({"expect": "post contains 2", "settings": "needs: posting", "solution": "post: 2", "wrong": "reply: 2"}, ""),
    ({"expect": "file contains a,b\nfile name matches /csv$/", "settings": "needs: files", "solution": "file: x.csv\n| a,b", "wrong": "reply: a,b"}, ""),
])
def test_playing_answers(kw, why):
    r = result(**kw)
    assert [p.text for p in r.problems if why not in p.text] == [] and bool(r.problems) == bool(why), r.text()


def test_a_check_that_is_only_sometimes_too_loose():
    r = validate("[[lilybench v2]]\n[[task a]]\n[[vars]]\nn = pick 1 | 2\n[[send]]\n<@agent> {{n}}\n[[expect]]\nreply contains {{n}}\n"
                 "[[solution]]\nreply: {{n}}\n[[wrong fixed]]\nreply: 1")
    assert [p.text for p in r.problems] == ["[[wrong fixed]] passes for some values, so the checks are too loose, or it isn't wrong"]


def test_it_says_what_it_couldnt_test():
    r = validate("[[lilybench v2]]\n[[task a]]\n[[send]]\n<@agent> hi\n[[check]]\n!pip install x\nassert __\n[[ai_judge]]\n@lilybench $THREAD_LINK nice?\n"
                 "[[wrong rude]]\nreply: go away")
    said = r.text()
    assert r.problems == [] and "0 solutions passed; 0 wrong answers" in said
    for part in ("[[wrong rude]], which only the AI judge or the Python check could catch", "it has no [[solution]]",
                 "what its AI judge would say", "whether its [[check]] Python works; it only runs in E2B"):
        assert f"• `a`: {part}" in said or part in said


def test_v1():
    r = validate("[[lilybench v1]]\n[[ai_judge]]\n@lilybench $THREAD_LINK\n[[send]]\n<@agent> hi\n[[check]]\nprint(\n[[bananas]]")
    assert [p.line for p in r.problems] == [2, 4, 6, 8]
    good = validate("[[lilybench v1]]\n[[send]]\n<@agent> hi, use [RESPONSE]\n[[check]]\nprint(__)\n[[end]]")
    assert good.problems == [] and "v1 script" in good.text() and "only runs in E2B" in good.text()


def test_not_a_script():
    assert "missing [[lilybench v1]] or [[lilybench v2]]" in validate("hello").text()
