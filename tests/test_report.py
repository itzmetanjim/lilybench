import pytest

from lilybench.report import compare, render, summarize, wilson


def trial(task, n, status="pass", **kw):
    return {"task": task, "trial": n, "status": status, "category": "c", "score": float(status == "pass"), "checks": [],
            "violations": [], "notes": [], "timed_out": False, "replied": True, "first_s": 1.0, "done_s": 2.0, "usage": {},
            "judge": [], "sent_as": {"bot_id": True, "app_id": True, "client_msg_id": "missing"}, "link": "", "error": "", **kw}


def meta(**kw):
    return {"suite": {"name": "s", "version": "1", "digest": "d"}, "seed": "x", "config": {}, "label": "", "id": "ab12",
            "setup": {"agent": {"id": "U1", "name": "bot"}, "sender": {"kind": "user"}, "seeds_by": "bot"}, **kw}


def test_every_task_weighs_the_same_and_errors_stay_out():
    s = summarize([trial("a", 0), trial("a", 1), trial("a", 2), trial("b", 0, "fail"), trial("b", 1, "error")])
    assert s["pass_rate"] == 0.5 and s["errors"] == 1 and s["trials"] == 4 and s["always"] == 0.5


def test_wilson():
    lo, hi = wilson(8, 10)
    assert (round(lo, 3), round(hi, 3)) == (0.490, 0.943)


def test_a_perfect_run_still_has_doubt():
    lo, hi = summarize([trial(str(i), 0) for i in range(10)])["interval"]
    assert lo == pytest.approx(0.722, abs=0.001) and hi == 1


def test_render_says_how_the_prompts_looked():
    text = "\n".join(render(meta(), [trial("a", 0), trial("b", 0, "fail", violations=["reply contains {{x}}"], link="https://x")]))
    assert "use an xoxc/xoxd session" in text and "missing on 2 trials" in text
    assert "• b #1: unwanted: reply contains {{x}} <https://x|see it>" in text
    assert "Nothing could be run" in render(meta(), [])[0]


def one(a, b):
    return compare(a, b)[0]


def test_compare():
    a = [trial(t, n, "fail") for t in "abcdefgh" for n in range(3)]
    b = [trial(t, n) for t in "abcdefgh" for n in range(3)]
    assert "B is better" in one((meta(), a), (meta(), b))
    assert "don't show which" in one((meta(), a[:6]), (meta(), a[:6]))
    assert "differ in seed, set of tasks" in one((meta(), a), (meta(seed="y"), b[:6]))
    assert "no task in common" in one((meta(), a[:3]), (meta(), b[-3:]))
