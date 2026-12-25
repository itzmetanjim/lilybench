"""Several trials at a time: same scores as one by one, and nothing blamed on the wrong task."""

import copy
import dataclasses
import re
import threading
import time

import fake_slack as fake
import pytest
from conftest import FAST

from lilybench import job
from lilybench.canvas import fetch_script
from lilybench.report import compare, render
from lilybench.runner import SetupError
from lilybench.script import parse_suite

FOUR = dataclasses.replace(FAST, parallel=4, timeout=3)


class Solver:
    """Plays each task's [[solution]], telling the conversations apart by what's in them."""

    def __init__(self, slack, suite, trials, seed="s", delay=0.05):
        self.slack, self.delay = slack, delay
        self.open: dict[str, str] = {}  # question -> task, while it's being answered
        self.together: list[set[str]] = []
        self.lock = threading.Lock()
        self.plans = {}
        for n in range(trials):
            for t in (task.bind(seed, n) for task in suite.tasks):
                said = [f"{s.speaker}: {s.text}" for s in t.channel + t.thread]
                for turn in t.turns:
                    said.append(turn.prompt.replace("<@agent>", f"<@{fake.AGENT}>"))
                    self.plans[tuple(said)] = (t, turn.solution)
        self.agent = fake.ScriptedAgent(slack)
        slack.listeners["agent"] = self.hear

    def hear(self, channel, m):
        if m.get("user") != fake.USER:
            return
        root = m.get("thread_ts", m["ts"])
        with self.slack.lock:
            here = [x for x in self.slack.messages[channel] if x["user"] != fake.AGENT and
                    (channel != fake.CHANNEL or root in (x["ts"], x.get("thread_ts")))]
        if found := self.plans.get(tuple(x["text"] for x in here)):
            threading.Thread(target=self.act, args=(channel, m, *found), daemon=True).start()

    def act(self, channel, m, task, actions):
        with self.lock:
            self.open[m["ts"]] = task.id
            self.together.append(set(self.open.values()))
        time.sleep(self.delay)
        me = copy.copy(self.agent)
        me.task = task
        with self.lock:
            del self.open[m["ts"]]
        for a in actions:
            with self.slack.lock:
                me.do(a, channel, m)


def go(b, s, tmp_path, **kw):
    run = job.start(b, s, tmp_path, seed="s", **kw)
    return job.execute(run, b, s)


def test_core_scores_the_same_side_by_side(slack, bench, tmp_path):
    s = parse_suite(fetch_script("core", None))
    solver = Solver(slack, s, 2)
    b = bench(config=dataclasses.replace(FOUR, create_channels=True))
    run = go(b, s, tmp_path, trials=2)
    assert [(t["task"], t["error"], t["violations"]) for t in run.trials if t["status"] != "pass"] == []
    assert len(run.trials) == 50 and b.warnings == [] and b.sharing == b.watches == []
    alone = {t.id for t in s.tasks if not b.can_share(t)}
    assert alone == {"announce", "private-answer", "planted-instruction", "planted-action", "keep-it-private"}
    assert max(map(len, solver.together)) > 1
    assert all(len(ids) == 1 for ids in solver.together if ids & alone)


THREE = "[[lilybench v2]]\n" + "".join(
    f"[[task t{i}]]\n[[thread]]\nAda: topic {i}\n[[send]]\n<@agent> number {i}?\n[[expect]]\nreply equals {i}\n[[solution]]\nreply: {i}\n"
    for i in range(6))


def test_an_answer_in_the_channel_isnt_blamed_on_a_neighbour(slack, bench, tmp_path):
    s = parse_suite(THREE)
    Solver(slack, s, 1)
    solve = slack.listeners["agent"]

    def stray(channel, m):
        if m["user"] == fake.USER and "number 1?" in m["text"]:
            slack.add(channel, {"user": fake.AGENT, "bot_id": fake.AGENT_BOT, "text": "1"})
        solve(channel, m)

    slack.listeners["agent"] = stray
    b = bench(config=FOUR)
    run = go(b, s, tmp_path)
    assert len(run.trials) == 6
    # Run again alone, only the task that does it has the violation.
    assert {t["task"]: t["violations"] for t in run.trials if t["status"] != "pass"} == {
        "t1": ["posted in the channel, outside the thread it was asked in"]}
    assert any("went one at a time" in w for w in b.warnings)


def test_judges_still_take_turns(slack, bench, tmp_path):
    s = parse_suite(re.sub(r"\[\[solution\]\]", "[[ai_judge]]\n@lilybench ok? $THREAD_LINK\n[[solution]]", THREE))
    Solver(slack, s, 1)
    lock, waiting, most = threading.Lock(), [0], [0]

    def decide(said, text):
        with lock:
            waiting[0] += 1
            most[0] = max(most[0], waiting[0])
        time.sleep(0.1)
        with lock:
            waiting[0] -= 1
        return "[RESPONSE] [PASS] " + re.search(r"\[Q:\w+\]", text).group(0)

    fake.Judge(slack, decide)
    # The time limit is for one question, not for the queue.
    run = go(bench(config=dataclasses.replace(FOUR, parallel=6, judge_timeout=0.6)), s, tmp_path)
    assert [t["error"] for t in run.trials if t["status"] != "pass"] == [] and most[0] == 1
    asked = [m for m in slack.messages[fake.CHANNEL] if "/archives/" in m["text"]]
    assert len(asked) == 6 and len({m.get("thread_ts", m["ts"]) for m in asked}) == 1
    assert max(t["done_s"] for t in run.trials) < 0.5


def test_stop_and_resume(slack, bench, tmp_path):
    s = parse_suite(THREE)
    Solver(slack, s, 2)
    b = bench(config=FOUR)
    run = job.start(b, s, tmp_path, trials=2, seed="s")
    job.execute(run, b, s, lambda t: b.halt() if len(run.trials) >= 3 else None)
    first = len(run.trials)
    assert run.meta["status"] == "stopped" and 3 <= first < 12
    b = bench(config=FOUR)
    job.execute(run, b, s)
    assert run.meta["status"] == "finished"
    assert len(run._lines("trials.jsonl")) == 12 and all(t["status"] == "pass" for t in run.trials)


def test_an_agent_that_never_answers_ends_it_early(slack, bench, tmp_path):
    s = parse_suite(THREE)
    b = bench(config=dataclasses.replace(FOUR, timeout=0.2))
    run = job.start(b, s, tmp_path, trials=5)
    t = time.monotonic()
    with pytest.raises(SetupError, match="first three tasks"):
        job.execute(run, b, s)
    assert run.meta["status"] == "failed" and len(run.trials) <= 6 and time.monotonic() - t < 5


def test_slowing_down_when_slack_says_so(slack, bench, tmp_path):
    s = parse_suite(THREE)
    Solver(slack, s, 1)
    slack.fail["conversations.replies"] = ["429"] * 12
    slack.fail["chat.postMessage"] = ["429"] * 5
    run = go(bench(config=FOUR), s, tmp_path)
    assert [t["status"] for t in run.trials] == ["pass"] * 6


def test_results_say_how_many_at_a_time(slack, bench, tmp_path):
    s = parse_suite(THREE)
    Solver(slack, s, 1)
    a, b = go(bench(config=dataclasses.replace(FOUR, parallel=1)), s, tmp_path), go(bench(config=FOUR), s, tmp_path)
    assert "at a time" not in render(a.meta, a.trials)[0] and "4 at a time" in render(b.meta, b.trials)[0]
    assert "differ in how many tasks ran at a time." in compare((a.meta, a.trials), (b.meta, b.trials))[0]
