import dataclasses
import json
import re

import pytest
from conftest import FAST
from slack_bolt import BoltRequest
from slack_sdk import WebClient

from lilybench import bot, fake
from lilybench.cli import main

SCRIPT = "[[lilybench v2]]\nsuite: tiny\n[[task sum]]\n[[send]]\n<@agent> 20 + 22?\n[[expect]]\nreply equals 42\n"


@pytest.fixture
def env(slack, monkeypatch, tmp_path):
    for k, v in {"SLACK_BOT_TOKEN": fake.XOXB, "SLACK_USER_TOKEN": fake.XOXP, "SLACK_XOXC": fake.XOXC, "SLACK_XOXD": fake.XOXD,
                 "LILYBENCH_SLACK_API_URL": slack.api_url}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def make(slack, env, **config):
    b = bot.Benchmarks(WebClient(fake.XOXB, base_url=slack.api_url), dataclasses.replace(FAST, **config), env / "runs")
    agent = fake.ScriptedAgent(slack)
    agent.respond = lambda a, c, m: a.say(c, "42", m.get("thread_ts", m["ts"])) if f"<@{fake.AGENT}> 20" in m["text"] else None
    return b


def event(slack, text, user="U0STARTER1", **kw):
    m = slack.add(fake.CHANNEL, {"user": user, "text": f"<@{fake.BOT_USER}> {text}"})
    return {**m, "type": "app_mention", "channel": fake.CHANNEL, **kw}


def said(slack, ev):
    return [m["text"] for m in slack.messages[fake.CHANNEL] if m.get("thread_ts") == ev["ts"] and m["user"] == fake.BOT_USER]


def test_a_run_started_from_slack(slack, env):
    f = slack.upload("bench", SCRIPT.encode())
    b, ev = make(slack, env), event(slack, f"<@{fake.AGENT}> <https://fake.slack.com/docs/T0/{f['id']}> x2")
    b.handle(ev).join(20)
    texts = said(slack, ev)
    assert "running tiny on agent, 2 trials per task, messages sent with the session token" in texts[0]
    assert "Pass rate 100%" in texts[1] and "finished" in texts[1]
    prompts = [m for m in slack.messages[fake.CHANNEL] if "20 + 22" in m["text"]]
    assert len(prompts) == 2 and all(re.fullmatch(r"automated-.{36}-U0STARTER1", m["client_msg_id"]) for m in prompts)
    saved = next((env / "runs").iterdir())
    assert "Pass rate 100%" in (saved / "report.md").read_text()
    assert json.loads((saved / "run.json").read_text())["setup"]["started_by"] == "U0STARTER1"
    assert b.running == {}


def test_what_it_answers_without_running(slack, env, monkeypatch):
    b = make(slack, env)
    assert b.handle(event(slack, "", bot_id="B1")) is None
    for text, answer in (("", "mention me"), (f"<@{fake.AGENT}>", "mention me"), ("stop", "nothing is running")):
        ev = event(slack, text)
        assert b.handle(ev) is None
        assert answer in said(slack, ev)[0]
    ev = event(slack, f"<@{fake.AGENT}> nosuchsuite")
    b.handle(ev).join(5)
    assert "no such script" in said(slack, ev)[0]
    monkeypatch.setenv("LILYBENCH_ALLOWED_USERS", "U0BOSS0001")
    ev = event(slack, f"<@{fake.AGENT}> core")
    assert make(slack, env).handle(ev) is None and "not on the list" in said(slack, ev)[0]


def test_one_run_per_channel_and_stop(slack, env):
    f = slack.upload("bench", SCRIPT.replace("20 +", "21 +").encode())
    b = make(slack, env, timeout=30)
    t = b.handle(event(slack, f"<@{fake.AGENT}> {f['id']}"))
    ev = event(slack, f"<@{fake.AGENT}> core")
    assert b.handle(ev) is None and "already running" in said(slack, ev)[0]
    while not b.running.get(fake.CHANNEL):
        pass
    b.handle(event(slack, "stop"))
    t.join(10)
    assert not t.is_alive() and b.running == {}


def test_bolt_wiring(slack, env, monkeypatch):
    monkeypatch.setattr(bot, "App", lambda token: __import__("slack_bolt").App(
        client=WebClient(token, base_url=slack.api_url), request_verification_enabled=False, process_before_response=True))
    app, _ = bot.build(FAST, env / "runs")
    ev = event(slack, "")
    for e in (ev, {"type": "message", "channel": fake.CHANNEL, "user": "U1", "text": "x", "ts": "1.0"}):
        body = {"type": "event_callback", "team_id": "T0FAKE", "event": e, "authorizations": [{"team_id": "T0FAKE", "user_id": fake.BOT_USER, "is_bot": True}]}
        assert app.dispatch(BoltRequest(body=body, mode="socket_mode")).status == 200
    assert "mention me" in said(slack, ev)[0]


def test_command_line(slack, env, capsys):
    (env / "tiny.md").write_text(SCRIPT)
    make(slack, env)
    args = ["run", "tiny.md", "--agent", fake.AGENT, "--channel", fake.CHANNEL, "--settle", "0.05", "--poll", "0.02", "--trials", "2"]
    assert main(args) == 1  # nobody there to say yes
    assert "--yes" in capsys.readouterr().err and slack.messages[fake.CHANNEL] == []
    assert main([*args, "--yes", "--seed", "s", "--label", "one"]) == 0
    out = capsys.readouterr().out
    assert "Channel    #lilytest (C0LILYTEST)" in out and "Posting as person (U0PERSON01) with the session token" in out
    assert "Pass rate 100%" in out
    run = next((env / "runs").iterdir())
    assert main(["report", str(run), "--md"]) == 0 and "| sum |" in capsys.readouterr().out
    assert main(["compare", str(run), str(run)]) == 0
    before = len(slack.messages[fake.CHANNEL])
    assert main(["cleanup", str(run)]) == 0 and len(slack.messages[fake.CHANNEL]) == before - 2


def test_doctor(slack, env, capsys):
    assert main(["doctor", "--channel", fake.CHANNEL, "--yes"]) == 0
    out = capsys.readouterr().out
    session, user = out.split("user token:")
    assert "app's message: no" in session and "kept as sent" in session
    assert "app's message: yes (bot_id, app_id, bot_profile)" in user and "dropped by Slack" in user
    assert slack.messages[fake.CHANNEL] == []
