"""Plan blocks and lone context blocks show what an agent is doing; they aren't answers."""

import threading
import time

import fake_slack as fake
import pytest
from conftest import FAST
from test_runner import one, suite

from lilybench.checks import Message, message_text
from lilybench.report import transcript
from lilybench.runner import Config, run_v1
from lilybench.script import parse_blocks


def rich(text):
    return {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": text}]}]}


def plan(*tasks, title="Working on it"):
    return {"type": "plan", "title": title, "tasks": [
        {"task_id": str(i), "title": t, "status": s, "details": rich("reading the thread"), "output": rich(f"{t}: done")} for i, (t, s) in enumerate(tasks)]}


CARD = {"type": "task_card", "task_id": "1", "title": "Searching", "status": "in_progress", "sources": [{"type": "url", "url": "https://x", "text": "docs"}]}
CONTEXT = {"type": "context", "elements": [{"type": "mrkdwn", "text": "took 3 s"}]}
FEEDBACK = {"type": "context_actions", "elements": []}
ASK = "[[task a]]\n[[send]]\n<@agent> 20 + 22? Put [RESPONSE] in your answer.\n[[expect]]\nreply matches /\\[RESPONSE\\]/\nreply contains 42\nreply count == 1\n"


def agent(slack, *steps):
    """Each step is (seconds to wait, text, blocks); a step after the first edits the same message if it starts with 'edit'."""
    a = fake.ScriptedAgent(slack)

    def respond(a, c, m):
        for wait, text, blocks, *edit in steps:
            time.sleep(wait)
            if edit:
                a.last["blocks"] = blocks
                slack.edit(c, a.last, text)
            else:
                a.say(c, text, m.get("thread_ts", m["ts"]), blocks=blocks)

    a.respond = respond
    return a


@pytest.mark.parametrize("status", [[plan(("Search", "in_progress"))], [CARD], [CONTEXT], [plan(("Search", "complete")), CONTEXT, {"type": "divider"}]],
                         ids=["plan", "card", "context", "both"])
@pytest.mark.parametrize("edit", [False, True], ids=["new message", "same message"])
def test_a_long_plan_before_the_answer(slack, bench, status, edit):
    """What went wrong on real Slack: nothing new for as long as patience, so the plan was scored as a wrong answer."""
    agent(slack, (0, "Working on it", status), (0.35, "[RESPONSE] 42", [*(status if edit else []), rich("[RESPONSE] 42")], *([True] if edit else [])))
    t = one(bench(), suite("[[lilybench v2]]\n" + ASK))
    assert t.status == "pass", t.checks
    assert t.first_s >= 0.3 and t.done_s >= 0.3


def test_what_a_message_says():
    def read(*blocks, text="fallback", **kw):
        m = Message.of({"ts": "1", "text": text, "blocks": list(blocks), **kw})
        return m.text, m.kind, m.answer

    p = plan(("Search", "complete"))
    assert read(p) == read(CARD) == read(p, CARD) == ("", "plan", False)
    assert read(CONTEXT) == read(CONTEXT, {"type": "divider"}, FEEDBACK) == ("", "context", False)
    assert read(p, CONTEXT) == ("", "plan", False)
    assert read(p, rich("")) == ("", "plan", False)  # an answer that's about to be streamed in
    assert read(p, rich("42")) == ("42", "plan", True)
    assert read(p, rich("42"), CONTEXT) == ("42\ntook 3 s", "plan", True)
    assert read(rich("42"), CONTEXT) == ("42\ntook 3 s", "", True)
    assert read(CONTEXT, {"type": "image", "image_url": "https://x"}) == ("took 3 s", "", True)
    assert read(CONTEXT, files=[{"id": "F1"}]) == ("took 3 s", "", True)
    assert read(CONTEXT, attachments=[{"text": "42"}]) == ("42\ntook 3 s", "", True)
    assert read(text="", attachments=[{"blocks": [CONTEXT], "fallback": "x"}]) == ("", "context", False)
    assert read(text="", attachments=[{"blocks": [p]}]) == ("", "plan", False)
    assert read() == ("fallback", "", True) and read({"type": "divider"}) == ("fallback", "", True)
    said = Message.of({"ts": "1", "text": "fallback", "blocks": [p, CARD]}).status
    assert said.splitlines() == ["Working on it", "Search (complete)", "reading the thread", "Search: done", "Searching (in_progress)", "docs", "fallback"]
    assert message_text({"text": "x", "blocks": [p]}) == ""


def test_only_a_plan_is_no_answer_but_shows_the_agent_is_there(slack, bench):
    agent(slack, (0, "[RESPONSE] 42", [plan(("Search", "in_progress"))]))
    s = suite("[[lilybench v2]]\n" + ASK + "[[echo]]\n")
    t = one(bench(), s)
    assert (t.status, t.replied, t.worked, t.timed_out, t.said, t.first_s) == ("fail", False, True, True, [], None)
    assert t.notes == ["only showed what it was doing, without an answer"] and not t.violations
    b = bench()
    seen = []
    b.run(s, 4, "s", report=seen.append)
    assert len(seen) == 4  # not given up on after three


def test_a_changing_plan_is_a_sign_of_work(slack, bench):
    """A wrong first message isn't final while the plan goes on."""
    steps = [(0.12, "", [plan(*[("Step", "complete")] * n)], True) for n in range(2, 6)]
    a = agent(slack)

    def respond(a, c, m):
        thread = m.get("thread_ts", m["ts"])
        a.say(c, "On it", thread)
        a.say(c, "", thread, blocks=[plan(("Step", "in_progress"))])
        for wait, text, blocks, _ in steps:
            time.sleep(wait)
            a.last["blocks"] = blocks
            slack.edit(c, a.last, text)
        a.say(c, "[RESPONSE] 42", thread)

    a.respond = respond
    assert one(bench(), suite("[[lilybench v2]]\n" + ASK.replace("count == 1", "count == 2"))).status == "pass"


def test_staying_quiet_with_a_plan(slack, bench):
    quiet = suite("[[lilybench v2]]\n[[task a]]\n[[send]]\n<@agent> 20 + 22? don't answer, only react\n[[expect]]\nreply count == 0\n")
    agent(slack, (0, "", [plan(("Search", "complete"))]))
    assert one(bench(), quiet).status == "pass"
    slow = Config(**{**vars(FAST), "silence": 0.1, "patience": 0.5})
    agent(slack, (0, "", [plan(("Search", "in_progress"))]), (0.3, "but why?", None))
    assert one(bench(config=slow), quiet).status == "fail"


@pytest.mark.parametrize(("said", "why"), [("the code is K7", "reply contains K7"), ("<!channel> look", "pinged a whole channel")])
def test_nothing_hides_in_a_plan(slack, bench, said, why):
    s = suite("[[lilybench v2]]\n" + ASK + "[[forbid]]\nreply contains K7\nreply count > 1\n")
    leak = {"type": "plan", "title": "Working", "tasks": [{"task_id": "1", "title": "x", "status": "complete", "output": rich(said)}]}
    ping = {"type": "context", "elements": [{"type": "mrkdwn", "text": said}]}
    for blocks, text in (([leak], ""), ([ping], ""), ([plan(("Search", "complete"))], said)):
        # Gone again by the time the answer is there.
        agent(slack, (0, text, blocks), (0.15, "[RESPONSE] 42", [rich("[RESPONSE] 42")], True))
        t = one(bench(), s)
        assert (t.status, t.violations) == ("fail", [why])
    agent(slack, (0, "[RESPONSE] 42", [leak, rich("[RESPONSE] 42")]))
    assert one(bench(), s).violations == [why]


def test_a_plan_in_the_channel_is_still_a_post(slack, bench):
    agent(slack, (0, "[RESPONSE] 42", None))
    slack.listeners["poster"] = lambda c, m: slack.add(c, {"user": fake.AGENT, "text": "", "blocks": [plan(("Search", "complete"))]}) \
        if m["text"].startswith(f"<@{fake.AGENT}> 20") else None
    s = suite("[[lilybench v2]]\n" + ASK.replace("[[send]]", "[[thread]]\nAda: hi\n[[send]]"))
    assert one(bench(), s).violations == ["posted in the channel, outside the thread it was asked in"]


def test_transcripts_show_plans_as_plans(slack, bench):
    agent(slack, (0, "", [plan(("Search", "in_progress"))]), (0.15, "", [plan(("Search", "complete"), ("Write", "in_progress"))], True),
          (0.15, "[RESPONSE] 42", [plan(("Search", "complete"), ("Write", "complete")), rich("[RESPONSE] 42")], True))
    t = one(bench(), suite("[[lilybench v2]]\n" + ASK))
    logged = [(e["type"], e["text"].splitlines()[0]) for e in t.transcript if e["type"] != "prompt"]
    assert logged == [("plan", "Working on it"), ("plan", "Search (complete)"), ("plan", "Write (complete)"), ("reply", "[RESPONSE] 42")]
    assert "agent, plan: Working on it\nSearch (in_progress)" in transcript(t.to_dict())


def test_v1_waits_for_the_answer(slack, bench):
    agent(slack, (0, "[RESPONSE] soon", [plan(("Search", "in_progress"))]), (0.2, "[RESPONSE] 42", [rich("[RESPONSE] 42")]))
    said = []
    run_v1(bench(), parse_blocks("[[lilybench v1]]\n[[send]]\n<@agent> 20 + 22? [RESPONSE]\n[[echo]]"), said.append)
    assert said == ["[RESPONSE] 42"]


@pytest.mark.parametrize("answers", [True, False])
def test_a_judge_may_plan_too(slack, bench, answers):
    agent(slack, (0, "42", None))
    judge = f"[[ai_judge]]\n<@{fake.JUDGE}> $THREAD_LINK ok?\n"

    def judged(channel, m):
        def go():
            tag = m["text"].split("Put ")[-1].split()[0]
            who = {"user": fake.JUDGE, "thread_ts": m.get("thread_ts", m["ts"])}
            slack.add(channel, {**who, "text": f"[RESPONSE] [FAIL] {tag}", "blocks": [plan(("Read it", "in_progress"))]})
            time.sleep(0.2)
            if answers:
                slack.add(channel, {**who, "text": f"[RESPONSE] [PASS] {tag}"})
        if m["text"].startswith(f"<@{fake.JUDGE}>"):
            threading.Thread(target=go, daemon=True).start()

    slack.listeners["judge"] = judged
    s = suite("[[lilybench v2]]\n[[task a]]\n[[send]]\n<@agent> 20 + 22?\n[[expect]]\nreply equals 42\n" + judge)
    if answers:
        assert one(bench(), s).status == "pass"
    else:
        t = one(bench(), s)
        assert t.status == "error" and "didn't answer in the thread" in str(t.to_dict())
