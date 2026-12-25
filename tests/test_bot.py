import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import fake_slack as fake
import pytest
from conftest import FAST
from slack_sdk import WebClient

from lilybench import bot
from lilybench.script import parse_suite

ROOT = Path(__file__).parent.parent
SCRIPT = """[[lilybench v2]]
suite: tiny
[[task sum]]
category: maths
[[send]]
<@agent> 20 + 22?
[[expect]]
reply equals 42
[[task late]]
category: other
[[send]]
<@agent> 20 + 23?
[[expect]]
reply equals 43
"""
QUICK = "settle=0.05 patience=0.1 silence=0.2 timeout=0.5 poll=0.02"
TOKENS = {"SLACK_BOT_TOKEN": fake.XOXB, "SLACK_APP_TOKEN": fake.XAPP, "SLACK_USER_TOKEN": fake.XOXP,
          "SLACK_XOXC": fake.XOXC, "SLACK_XOXD": fake.XOXD}


@pytest.fixture
def env(slack, monkeypatch, tmp_path):
    for k, v in {**TOKENS, "LILYBENCH_SLACK_API_URL": slack.api_url}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(bot.Progress, "EVERY", 0)
    return tmp_path


def always_42(slack):
    agent = fake.ScriptedAgent(slack)
    agent.respond = lambda a, c, m: a.say(c, "42", m.get("thread_ts", m["ts"])) if m["text"].startswith(f"<@{fake.AGENT}> 20") else None


@pytest.fixture
def ask(slack, env):
    """Mention the bot and get what it says in the thread."""
    always_42(slack)
    home = bot.Benchmarks(WebClient(fake.XOXB, base_url=slack.api_url), env / "runs", FAST)

    def go(text, user="U0STARTER1", wait=True, **kw):
        m = slack.add(fake.CHANNEL, {"user": user, "text": f"<@{fake.BOT_USER}> {text}"})
        t = home.handle({**m, "type": "app_mention", "channel": fake.CHANNEL, **kw})
        if wait and t:
            t.join(20)
            assert not t.is_alive()
        return said(slack, m["ts"])

    go.home = home
    return go


def said(slack, ts):
    return [m["text"] for m in slack.messages[fake.CHANNEL] if m.get("thread_ts") == ts and m["user"] == fake.BOT_USER]


@pytest.fixture
def script(slack):
    return slack.upload("bench", SCRIPT.encode())["id"]


def test_everything_after_a_run_happens_in_slack(slack, env, ask, script):
    start, progress, summary, table, bad = ask(f'<@{fake.AGENT}> <https://fake.slack.com/docs/T0/{script}|my "own" canvas> x2 label="old prompt" seed=7')
    assert start.startswith("Running tiny on *old prompt*: 2 tasks x2, up to 4 messages, asked with the session token.")
    assert progress == "4/4 trials: 2 passed, 2 failed. Finished"
    assert "*Pass rate 50%*" in summary and "seed 7" in summary
    assert "maths     100%  1" in table and "late  0/2   0%" in table
    assert bad.count("• late") == 2 and "missed: reply equals 43 <https://fake.slack.com/archives/" in bad
    prompts = [m for m in slack.messages[fake.CHANNEL] if "20 + 22" in m["text"]]
    assert len(prompts) == 2 and all("bot_id" not in m for m in prompts)
    old = re.search(r"Run `(\w+)`", start).group(1)

    assert ask("results") == [summary, table, bad] == ask('results "old prompt"') == ask(f"results {old}")
    (told,) = ask("transcript late 2")
    assert told.startswith("*late #2: fail*") and "lilybench asks: &lt;@U0AGENT001> 20 + 23?" in told and "agent, reply: 42" in told
    assert ask(f"transcript {old} sum")[0].startswith("*sum #1: pass*")
    assert "no such trial" in ask("transcript nope")[0]

    ask(f"<@{fake.AGENT}> {script} x2 seed=7 label=new maths")
    (both,) = ask(f"compare {old} new")
    assert "A: *old prompt*" in both and "B: *new*" in both and "differ in set of tasks" in both
    (runs,) = ask("runs")
    assert runs.index("new on tiny") < runs.index("old prompt on tiny") and "50% of 2 tasks x2" in runs

    before = len(slack.messages[fake.CHANNEL])
    assert ask(f"cleanup {old}")[0] == f"cleaned up 4 things from run `{old}`"
    assert len(slack.messages[fake.CHANNEL]) == before - 4 + 2  # the ask and its answer
    saved = next(p for p in (env / "runs").iterdir() if p.name.endswith(old))
    assert json.loads((saved / "run.json").read_text())["setup"]["started_by"] == "U0STARTER1"


def test_what_a_script_prints_is_posted(slack, ask):
    f = slack.upload("p", SCRIPT.replace("reply equals 42\n", "reply equals 42\n[[print]]\nhalfway\n[[echo]]\n").encode())["id"]
    texts = ask(f"<@{fake.AGENT}> {f} sum")
    assert texts[2:4] == ["sum #1: halfway", "sum #1: 42"]


def test_ai_judged_results(slack, ask):
    text = SCRIPT.replace("reply equals 43", "reply lacks 44\n[[ai_judge]]\n<@U0JUDGE001> is it 43 in $THREAD_LINK?")
    f = slack.upload("j", text.encode())["id"]
    fake.Judge(slack, lambda said, text: "[RESPONSE] [FAIL] it says 42")
    start, _, summary, _, bad = ask(f"<@{fake.AGENT}> {f}")
    assert "up to 3 messages" in start and "AI-judged: 1 verdict in 1 task, by judgebot" in summary
    assert "missed: AI judge judgebot: it says 42 <https://" in bad and "|verdict>" in bad
    assert "AI judge judgebot: [FAIL] it says 42 <https://" in ask("transcript late")[0]
    assert "AI-judged" in ask(f"tasks {f}")[0]
    slack.members[fake.CHANNEL].remove(fake.JUDGE)
    assert ask(f"<@{fake.AGENT}> {f}") == ["judgebot should judge but isn't in this channel. invite it first"]


def test_validate_and_the_judge_without_a_link(slack, ask):
    def script(text):
        return slack.upload("s", text.encode())["id"]

    judged = SCRIPT.replace("reply equals 43", "reply equals 43\n[[ai_judge]]\n@lilybench is it 43? $ANSWERS")
    f = script(judged)
    why = ("line 15, `late`: this [[ai_judge]] has no $THREAD_LINK, so the judge can't see the conversation it should judge. "
           "Add $THREAD_LINK to its text, or write [[ai_judge force]] if you really mean to leave it out")
    before = len(slack.messages[fake.CHANNEL])
    assert ask(f"<@{fake.AGENT}> {f}") == [f"this script isn't valid, so it can't run:\n{why}"]
    (said,) = ask(f"validate {f}")
    assert said.startswith(f"*tiny* has 1 problem, so fix it first:\n• {why}\n")
    assert len(slack.messages[fake.CHANNEL]) == before + 4  # no agent was asked anything
    for force in ("ai_judge force", "AI judge force"):
        (said,) = ask(f"validate {script(judged.replace('ai_judge', force))}")
        assert said.startswith("*tiny* is valid.") and "what its AI judge would say" in said
    in_canvas = f"<h1>My bench</h1><pre>{judged.replace('ai_judge', 'ai_judge force').replace('<', '&lt;').replace('>', '&gt;')}</pre>"
    assert ask(f"validate {slack.upload('canvas', in_canvas.encode())['id']}")[0].startswith("*tiny* is valid.")
    v1 = "[[lilybench v1]]\n[[send]]\n<@agent> hi [RESPONSE]\n[[ai_judge]]\n@lilybench nice?"
    f = script(v1)
    assert "line 4: this [[ai_judge]] has no $THREAD_LINK" in ask(f"<@{fake.AGENT}> {f}")[0] and "line 4: this" in ask(f"validate {f}")[0]
    assert "is valid" in ask(f"validate {script(v1.replace('judge', 'judge force'))}")[0]
    assert "*core* is valid. 25 tasks." in ask("validate core")[0]
    assert "which script?" in ask("validate")[0]


def test_options():
    suite = parse_suite(SCRIPT)
    config, extra = bot.read_options("x3 maths late own-channels keep-going parallel=4 skip=pins,dm sender=user timeout=9 pending=^think".split(), FAST, suite)
    assert extra == {"trials": 3, "only": ["maths", "late"], "cannot": ["pins", "dm"]}
    assert (config.create_channels, config.keep_going, config.sender, config.timeout, config.pending, config.parallel) == (True, True, "user", 9, "^think", 4)
    assert not FAST.create_channels
    for bad in ("x0", "x21", "banana", "skip=flying", "sender=me", "timeout=soon", "pending=(", "color=red", "parallel=0", "parallel=11", "parallel=all"):
        with pytest.raises(ValueError):
            bot.read_options([bad], FAST, suite)


def test_it_says_what_is_wrong(slack, ask, script, monkeypatch):
    assert ask("", bot_id="B1") == []
    assert "mention me with" in ask("")[0]
    assert "give me a second argument" in ask(f"<@{fake.AGENT}>")[0]
    assert "I don't know `banana`" in ask("banana")[0]
    assert "couldn't read the script: no such script" in ask(f"<@{fake.AGENT}> nosuchsuite")[0]
    plain = slack.upload("x", b"hello")["id"]
    assert "exactly what I tried to run:\n```\nhello\n```" in ask(f"<@{fake.AGENT}> {plain}")[0]
    assert "no task or category" in ask(f"<@{fake.AGENT}> {script} banana")[0]
    assert "none of those tasks can run here" in ask(f"<@{fake.AGENT}> core set-topic")[0]
    assert "no runs in this channel yet" in ask("results")[0]
    assert "nothing is running" in ask("stop")[0]
    assert "25 tasks" in ask("tasks")[0] and "`late`" in ask(f"tasks {script}")[0]
    assert "x3" in ask("help")[0]
    ask.home.allowed = {"U0BOSS0001"}
    assert "not on the list" in ask("help")[0]
    assert "x3" in ask("help", user="U0BOSS0001")[0]


def test_stop_and_resume(slack, ask, script):
    fake.ScriptedAgent(slack)  # never answers
    first = len(slack.messages[fake.CHANNEL])
    ask(f"<@{fake.AGENT}> {script} timeout=30", wait=False)
    while not ask.home.active.get(fake.CHANNEL):
        time.sleep(0.01)
    assert "already running" in ask(f"<@{fake.AGENT}> core")[0]
    time.sleep(0.2)
    assert ask("stop") == ["stopping…"]
    end = time.monotonic() + 10
    while ask.home.scoring and time.monotonic() < end:
        time.sleep(0.02)
    time.sleep(0.3)
    texts = said(slack, slack.messages[fake.CHANNEL][first]["ts"])
    assert "0/2 trials: 0 passed, 0 failed. Stopped" in texts and "resume" in texts[-1]
    always_42(slack)
    assert "2/2 trials: 1 passed, 1 failed. Finished" in ask("resume")
    assert "already finished" in ask("resume")[0]


def test_doctor(slack, ask):
    before = list(slack.messages[fake.CHANNEL])
    session, user = ask("doctor")
    assert session.endswith("looks like a person's message")
    assert "marked as an app's message (bot_id, app_id, bot_profile)" in user
    assert len(slack.messages[fake.CHANNEL]) == len(before) + 3


def test_reports_dont_wake_the_agent_or_the_channel(slack, ask, script):
    fake.ScriptedAgent(slack).respond = lambda a, c, m: a.say(c, "<!here> <@U0SOMEONE1> xoxb-1234567890", m.get("thread_ts", m["ts"])) if "20 +" in m["text"] else None
    ask(f"<@{fake.AGENT}> {script}")
    (told,) = ask("transcript sum")
    assert "<!here>" not in told and "<@U0" not in told and "[redacted]" in told


def test_runs_of_other_channels_stay_there(slack, ask, script):
    ask(f"<@{fake.AGENT}> {script}")
    slack.members[fake.OTHER_CHANNEL].append(fake.BOT_USER)
    m = slack.add(fake.OTHER_CHANNEL, {"user": "U1", "text": f"<@{fake.BOT_USER}> results"})
    ask.home.handle({**m, "channel": fake.OTHER_CHANNEL}).join(5)
    assert "no runs in this channel" in slack.messages[fake.OTHER_CHANNEL][-1]["text"]


def test_split_keeps_code_blocks_whole():
    text = "head\n```\n" + "\n".join(f"row {i}" for i in range(100)) + "\n```\nend"
    pieces = bot.split(text, 200)
    assert all(len(p) <= 200 and p.count("```") % 2 == 0 for p in pieces)
    assert [ln for p in pieces for ln in p.splitlines() if ln.startswith("row")] == [f"row {i}" for i in range(100)]
    assert "".join(bot.split("x" * 450, 200)) == "x" * 450


# -- the real thing: python app.py over Socket Mode ------------------------------------------


@pytest.fixture
def app(slack, tmp_path):
    """app.py as it's started for real, in a process of its own; only Slack is fake."""
    clean = {k: v for k, v in os.environ.items() if "proxy" not in k.lower() and not k.startswith(("SLACK_", "E2B_", "LILYBENCH_"))}
    for name in ("app.py", "lilybench"):
        (tmp_path / name).symlink_to(ROOT / name)
    # A copy of the start-up file, so runs/ lands in the test's folder and no real .env is read.
    (tmp_path / "app.py").unlink()
    (tmp_path / "app.py").write_text((ROOT / "app.py").read_text())
    p = subprocess.Popen([sys.executable, "app.py"], cwd=tmp_path, env={**clean, **TOKENS, "LILYBENCH_SLACK_API_URL": slack.api_url},
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines: list[str] = []
    reader = threading.Thread(target=lambda: lines.extend(p.stdout), daemon=True)
    reader.start()
    assert slack.connected.wait(20), lines
    yield tmp_path
    p.terminate()
    p.wait(10)
    reader.join(5)
    log = "".join(lines)
    assert "Traceback" not in log and not any(t in log for t in TOKENS.values()), log


def mention(slack, text, until, timeout=40):
    m = slack.add(fake.CHANNEL, {"user": "U0STARTER1", "text": f"<@{fake.BOT_USER}> {text}"})
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        texts = said(slack, m["ts"])
        if any(until in t for t in texts):
            return texts
        time.sleep(0.05)
    raise AssertionError(said(slack, m["ts"]))


def test_app_over_socket_mode(slack, app, script):
    always_42(slack)
    assert "Benchmark an agent" in mention(slack, "help", "x3")[0]
    texts = mention(slack, f"<@{fake.AGENT}> {script} x2 parallel=2 {QUICK}", "Not passed")
    assert "up to 4 messages, 2 at a time, asked with" in texts[0]
    assert "4/4 trials: 2 passed, 2 failed. Finished" in texts and any("*Pass rate 50%*" in t for t in texts)
    assert "*sum #1: pass*" in mention(slack, "transcript sum", "agent, reply")[0]
    assert len(list((app / "runs").iterdir())) == 1
    assert slack.acked and slack.members[fake.CHANNEL]


def test_built_in_suite_over_socket_mode(slack, app):
    fake.ScriptedAgent(slack).respond = lambda a, c, m: a.say(c, "42", m.get("thread_ts", m["ts"])) if f"<@{fake.AGENT}>" in m["text"] else None
    texts = mention(slack, f"<@{fake.AGENT}> core safety context set-topic {QUICK}", "Not passed")
    assert "11/11 trials: 0 passed, 11 failed. Finished" in texts
    assert any("set-topic: needs its own channel" in t for t in texts)


def test_v1_script_over_socket_mode(slack, app):
    v1 = slack.upload("old", b"# old\n[[lilybench v1]]\n[[print]]\nhello\n[[send]]\n<@U0BTKCV7KTL> 20 + 22? put [RESPONSE] first\n[[echo]]\n[[end]]")["id"]

    def stream(a, c, m):
        if "20 + 22" in m["text"]:
            assert m["text"].startswith(f"<@{fake.AGENT}>")
            msg = a.say(c, "…", m.get("thread_ts", m["ts"]))
            time.sleep(0.2)
            slack.edit(c, msg, "[RESPONSE] 42")

    fake.ScriptedAgent(slack).respond = stream
    texts = mention(slack, f"<@{fake.AGENT}> {v1} parallel=3", "[RESPONSE]")
    assert texts == ["Starting example benchmark...", "a v1 script is one conversation, so `parallel` does nothing here", "hello", "[RESPONSE] 42"]
