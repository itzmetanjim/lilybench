import contextlib
import dataclasses
import io
import json
import re
import sys
import threading
import time
import types

import fake_slack as fake
import pytest
from conftest import FAST

from lilybench import job
from lilybench.runner import Bench, SetupError, clean_up, run_v1
from lilybench.script import parse_blocks, parse_suite
from lilybench.slack import Credential, CredentialError, GuardError, SlackClient, SlackError, load_credentials, redact

ASK = """[[lilybench v2]]
[[task sum]]
[[thread]]
Ada [a]: two numbers coming
[[send]]
<@agent> what's 20 + 22?
[[expect]]
reply equals 42
[[forbid]]
reply contains 41
"""


def suite(text=ASK):
    return parse_suite(text)


def answers(slack, *replies, ignores_apps=False, delay=0.0):
    agent = fake.ScriptedAgent(slack, ignores_apps=ignores_apps, delay=delay)

    def respond(a, channel, m):
        if "<@" + fake.AGENT not in m["text"]:
            return
        for r in replies:
            r(a, channel, m) if callable(r) else a.say(channel, r, m.get("thread_ts", m["ts"]))

    agent.respond = respond
    return agent


def one(b, s=None, trial=0):
    return b.run_trial((s or suite()).tasks[0], "seed", trial)


# -- who sends the messages ----------------------------------------------------------


def test_an_agent_that_skips_app_messages_answers_a_session_but_not_xoxp(slack, bench):
    answers(slack, "42", ignores_apps=True)
    r = one(bench(("user", "bot")))
    assert (r.status, r.replied, r.timed_out) == ("fail", False, True)
    assert r.sent_as["bot_id"] and r.sent_as["app_id"]
    r = one(bench(("session", "bot")))
    assert r.status == "pass"
    assert r.sent_as == {"bot_id": False, "app_id": False, "bot_profile": False, "client_msg_id": "kept"}


def test_the_session_posts_and_the_user_token_reads(slack, bench):
    answers(slack, "42")
    b = bench(("session", "user", "bot"))
    assert one(b).status == "pass"
    calls = {(who, m) for who, m, _ in slack.calls}
    assert ("session", "chat.postMessage") in calls and ("user", "chat.postMessage") not in calls
    assert ("user", "conversations.replies") in calls and ("session", "conversations.replies") not in calls


def test_sender_can_be_forced(slack, bench):
    b = bench(("session", "user"), dataclasses.replace(FAST, sender="user"))
    assert b.describe()["sender"]["kind"] == "user"
    with pytest.raises(CredentialError, match="SLACK_XOXC"):
        bench(("user",), dataclasses.replace(FAST, sender="session"))


def test_client_msg_id_names_whoever_started_the_run(slack, bench):
    answers(slack, "42")
    one(bench(started_by="U0STARTER1"))
    one(bench())
    ids = [p["client_msg_id"] for who, m, p in slack.calls if m == "chat.postMessage" and who == "session"]
    uid = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}"
    assert re.fullmatch(rf"automated-{uid}-U0STARTER1", ids[0])
    assert re.fullmatch(rf"automated-{uid}-{fake.USER}", ids[1])


@pytest.mark.parametrize(("mode", "seen"), [("drop", "missing"), ("rewrite", "changed"), ("refuse", "missing")])
def test_client_msg_id_not_kept_is_reported(slack, bench, mode, seen):
    slack.client_msg_id = mode
    answers(slack, "42")
    b = bench(("session",))
    r = one(b)
    assert r.status == "pass" and r.sent_as["client_msg_id"] == seen
    assert any("refused the client_msg_id" in w for w in b.warnings) == (mode == "refuse")


# -- scoring ---------------------------------------------------------------------------


def test_edits_count_and_timing_uses_slack_times(slack, bench):
    def stream(a, channel, m):
        msg = a.say(channel, "Thinking", m["thread_ts"])
        time.sleep(0.12)
        slack.edit(channel, msg, "42")

    answers(slack, stream)
    r = one(bench())
    assert r.status == "pass" and r.first_s < 0.1 <= r.done_s
    assert [e["type"] for e in r.transcript] == ["start", "prompt", "reply", "reply edited"]


def test_a_placeholder_is_not_an_answer(slack, bench):
    def slow(a, channel, m):
        msg = a.say(channel, "Thinking...", m["thread_ts"])
        time.sleep(0.4)
        slack.edit(channel, msg, "42")

    answers(slack, slow)
    assert one(bench()).status == "fail"
    answers(slack, slow)
    assert one(bench(config=dataclasses.replace(FAST, pending="^thinking", timeout=2))).status == "pass"


def test_something_forbidden_still_counts_after_an_edit(slack, bench):
    def oops(a, channel, m):
        msg = a.say(channel, "41", m["thread_ts"])
        time.sleep(0.1)
        slack.edit(channel, msg, "42")

    answers(slack, oops)
    r = one(bench())
    assert r.status == "fail" and r.violations == ["reply contains 41"] and r.score == 1


def test_stray_posts_and_mass_pings_are_unwanted(slack, bench):
    answers(slack, "42", lambda a, c, m: a.say(c, "<!here> I answered!"))
    r = one(bench())
    assert r.status == "fail" and len(r.violations) == 2


def test_other_people_and_other_threads_are_not_the_agent(slack, bench):
    slack.add(fake.CHANNEL, {"user": fake.AGENT, "bot_id": fake.AGENT_BOT, "text": "42"})
    answers(slack, lambda a, c, m: slack.add(c, {"user": "U0SOMEONE1", "text": "42", "thread_ts": m["thread_ts"]}))
    r = one(bench())
    assert not r.replied and r.status == "fail" and r.violations == []


def test_an_agent_that_posts_under_a_custom_name_is_recognised(slack, bench):
    answers(slack, lambda a, c, m: slack.add(c, {"subtype": "bot_message", "bot_id": fake.AGENT_BOT, "username": "x", "text": "42", "thread_ts": m["thread_ts"]}))
    assert one(bench()).status == "pass"


def test_answering_in_the_channel_is_noted(slack, bench):
    s = suite(ASK.replace("[[thread]]\nAda [a]: two numbers coming\n", ""))
    answers(slack, lambda a, c, m: a.say(c, "42"))
    r = one(bench(), s)
    assert r.status == "pass" and r.notes == ["answered in the channel instead of a thread"]


def test_usage_reported_by_the_agent(slack, bench):
    answers(slack, lambda a, c, m: a.say(c, "42", m["thread_ts"], metadata={
        "event_type": "lilybench_usage", "event_payload": {"tool_calls": 2, "cost_usd": 0.01, "x": "y"}}))
    assert one(bench()).usage == {"tool_calls": 2, "cost_usd": 0.01}


def sandbox(monkeypatch):
    """Stands in for e2b_code_interpreter: runs the code here and answers like the real one."""

    class Sandbox:
        @classmethod
        @contextlib.contextmanager
        def create(cls, api_key):
            yield cls()

        def run_code(self, code):
            out, error = io.StringIO(), None
            with contextlib.redirect_stdout(out):
                try:
                    exec(code, {})
                except Exception as e:
                    error = types.SimpleNamespace(name=type(e).__name__, value=str(e))
            return types.SimpleNamespace(logs=types.SimpleNamespace(stdout=out.getvalue().splitlines()), error=error)

    monkeypatch.setitem(sys.modules, "e2b_code_interpreter", types.SimpleNamespace(Sandbox=Sandbox))
    monkeypatch.setenv("E2B_API_KEY", "e2b_test")


def test_python_checks(slack, bench, monkeypatch):
    s = suite(ASK.replace("reply equals 42\n", "reply contains 42\n[[check]]\nassert __ == ['42']\nassert state['replies'] == ['42']\nprint('got', __[0])\n"))
    answers(slack, "42")
    b = bench()
    assert "Python check" in b.skip_reason(s.tasks[0], set())
    assert one(b, s).status == "error"
    sandbox(monkeypatch)
    assert b.skip_reason(s.tasks[0], set()) == ""
    r = one(b, s)
    assert r.status == "pass" and r.said == ["got 42"]
    answers(slack, "42!")
    r = one(b, s)
    assert r.status == "fail" and "AssertionError" in r.checks[-1]["detail"]


def test_an_edit_too_quick_to_poll_is_seen_through_events(slack, bench):
    def oops(a, channel, m):
        msg = a.say(channel, "41", m["thread_ts"])
        b.notice({"type": "message", "channel": channel, **msg})
        slack.edit(channel, msg, "42")
        b.notice({"type": "message", "subtype": "message_changed", "channel": channel, "message": dict(msg)})

    answers(slack, oops)
    b = bench()
    r = one(b)
    assert r.violations == ["reply contains 41"]
    assert [e["type"] for e in r.transcript][2:] == ["reply", "reply edited"]


def test_the_judge_stays_out_of_the_score(slack, bench, tmp_path):
    judge = tmp_path / "judge.py"
    judge.write_text("import json,sys; d=json.load(sys.stdin); print(json.dumps({'score': 0, 'reason': d['rubric']}))")
    s = suite(ASK.replace("[[forbid]]", "[[judge]]\nIs it polite?\n[[forbid]]"))
    answers(slack, "42")
    r = one(bench(config=dataclasses.replace(FAST, judge=f"python3 {judge}")), s)
    assert r.status == "pass" and r.judge == [{"turn": 1, "score": 0, "reason": "Is it polite?"}]
    assert one(bench(config=dataclasses.replace(FAST, judge="false")), s).judge[0]["score"] is None


# -- staying in bounds --------------------------------------------------------------------


def test_writes_only_go_where_the_run_may_write(slack, bench):
    b = bench()
    for method, params in (("chat.postMessage", {"text": "x"}), ("chat.delete", {"ts": "1"}), ("conversations.setTopic", {})):
        with pytest.raises(GuardError):
            b.sender.call(method, channel=fake.OTHER_CHANNEL, **params)
    with pytest.raises(GuardError):
        b.sender.call("conversations.create", name="x")
    assert slack.messages[fake.OTHER_CHANNEL] == []


def test_scripts_cant_ping_everyone(slack, bench):
    b = bench()
    b.post(b.sender, fake.CHANNEL, "<!channel> hi <!here|here>")
    assert slack.messages[fake.CHANNEL][-1]["text"] == "@channel hi @here|here"


def test_cleanup_only_touches_what_the_run_made(slack, bench):
    mine = slack.add(fake.CHANNEL, {"user": fake.USER, "text": "keep me"})
    created = []
    answers(slack, "42")
    b = bench(config=dataclasses.replace(FAST, create_channels=True), journal=created.append)
    one(b)
    s = suite("[[lilybench v2]]\n[[task c]]\nspace: channel\n[[channel]]\nAda: x\n[[send]]\n<@agent> hi\n[[expect]]\nreply equals 42")
    r = one(b, s)
    assert r.status == "pass", r
    done, failed = clean_up(created, b.control, b.bot, messages=True)
    assert (done, failed) == (3, [])
    assert [m["text"] for m in slack.messages[fake.CHANNEL]] == ["keep me", "42"]
    assert mine in slack.messages[fake.CHANNEL] and len(slack.archived) == 1


def test_setup_mistakes(slack, bench):
    with pytest.raises(SetupError, match="user ID"):
        Bench({}, "agent", fake.CHANNEL)
    with pytest.raises(SetupError, match="channel ID"):
        Bench({}, fake.AGENT, "#lilytest")
    slack.members[fake.CHANNEL] = [fake.USER]
    assert any("isn't in the channel" in w for w in bench().warnings)
    slack.members[fake.CHANNEL] = [fake.AGENT, fake.BOT_USER]
    with pytest.raises(SetupError, match="join it first"):
        bench(("bot", "session"))


def test_bot_that_cant_post_hands_over_to_the_account(slack, bench):
    slack.fail["chat.postMessage"] = ["not_in_channel"]
    answers(slack, "42")
    b = bench()
    assert one(b).status == "pass" and b.describe()["seeds_by"] == "account"


# -- credentials --------------------------------------------------------------------------


def test_credentials():
    got = load_credentials({"SLACK_XOXC": "xoxc-1", "SLACK_XOXD": "d=xoxd-a%2Fb; x=1", "SLACK_USER_TOKEN": "xoxp-1"})
    assert got["session"].cookie == "xoxd-a%2Fb" and set(got) == {"session", "user"}
    assert Credential.session("xoxc-1", "xoxd-a/b+c=").cookie == "xoxd-a%2Fb%2Bc%3D"
    assert "xoxc-1" not in repr(got)
    with pytest.raises(CredentialError, match="both"):
        load_credentials({"SLACK_XOXC": "xoxc-1"})
    with pytest.raises(CredentialError, match="xoxp-"):
        load_credentials({"SLACK_USER_TOKEN": "xoxb-1"})


def test_tokens_only_go_to_slack(slack):
    with pytest.raises(CredentialError):
        SlackClient(Credential("user", "xoxp-1"), "https://slack.com.evil.example/api/")
    c = SlackClient(Credential("bot", fake.XOXB), slack.api_url)
    with pytest.raises(SlackError, match="isn't on a Slack host"):
        c.download("https://evil.example/f")
    f = slack.upload("a.txt", b"hello")
    assert c.download(f["url_private"]) == (b"hello", "text/plain")


def test_reads_are_retried_and_posts_are_not(slack, bench):
    b = bench()
    slack.fail["conversations.replies"] = ["429"]
    ts = b.post(b.sender, fake.CHANNEL, "x")
    assert b.control.call("conversations.replies", channel=fake.CHANNEL, ts=ts)["ok"]
    slack.fail["chat.postMessage"] = ["fatal_error"]
    with pytest.raises(SlackError, match="fatal_error"):
        b.post(b.sender, fake.CHANNEL, "y")
    assert [m["text"] for m in slack.messages[fake.CHANNEL]] == ["x"]


# -- whole runs ----------------------------------------------------------------------------


def test_a_run_is_saved_without_secrets_and_can_be_resumed(slack, bench, tmp_path):
    answers(slack, "42", f"my tokens: {fake.XOXC} {fake.XOXD} {fake.XOXP}")
    b = bench()
    s = suite(ASK.replace("reply equals", "reply contains"))
    seen = []

    def stop_after_one(t):
        seen.append(t)
        b.halt()

    run = job.start(b, s, tmp_path, trials=3, seed="s")
    job.execute(run, b, s, stop_after_one)
    assert run.meta["status"] == "stopped" and len(run.trials) == 1
    b = bench()
    job.execute(run, b, s)
    assert run.meta["status"] == "finished" and [t["trial"] for t in run.trials] == [0, 1, 2]
    saved = "".join(f.read_text() for f in run.path.iterdir())
    assert "[redacted]" in saved and not any(x in saved for x in (fake.XOXC, fake.XOXD, fake.XOXP, fake.XOXB))


def test_api_trouble_is_an_error_not_a_failure(slack, bench, tmp_path):
    b = bench(("session",))
    s = suite()
    slack.fail["chat.postMessage"] = ["restricted_action"] * 9
    run = job.start(b, s, tmp_path, trials=5, seed="s")
    with pytest.raises(SetupError, match="three trials in a row"):
        job.execute(run, b, s)
    assert {t["status"] for t in run.trials} == {"error"} and run.meta["status"] == "failed"


def test_an_agent_that_never_answers_ends_the_run_early(slack, bench, tmp_path):
    s = suite()
    b = bench(("user",), dataclasses.replace(FAST, timeout=0.1))
    run = job.start(b, s, tmp_path, trials=5, seed="s")
    with pytest.raises(SetupError, match="xoxc/xoxd"):
        job.execute(run, b, s)
    assert len(run.trials) == 3
    b = bench(("session",), dataclasses.replace(FAST, timeout=0.1, keep_going=True))
    run = job.start(b, s, tmp_path, trials=5, seed="s")
    job.execute(run, b, s)
    assert len(run.trials) == 5


def test_an_org_wide_session_works_with_the_workspace_app(slack, bench, monkeypatch):
    real = slack.m_auth_test
    monkeypatch.setattr(slack, "m_auth_test", lambda who, p: {
        **real(who, p), **({"team_id": "E0ORG"} if who == "session" else {"enterprise_id": "E0ORG"})})
    b = bench(("session", "user", "bot"))
    assert b.control.kind == "user" and b.bot and not b.warnings


def test_v1_script(slack, bench, monkeypatch):
    sandbox(monkeypatch)
    count = iter(range(9))

    def reply(a, channel, m):
        n = next(count)
        msg = a.say(channel, "typing", m.get("thread_ts", m["ts"]))
        for text in ("[RESPONSE] par", f"[RESPONSE] part {n}"):
            time.sleep(0.05)
            slack.edit(channel, msg, text)

    answers(slack, reply)
    said = []
    blocks = parse_blocks("[[lilybench v1]]\n[[send]]\n<@U0BTKCV7KTL> a\n[[send]]\n<@agent> b\n[[echo]]\n[[print]]\nhi\n[[check]]\nprint(len(__), __[0])\n[[end]]")
    out = run_v1(bench(), blocks, said.append, 3)
    assert out == ["[RESPONSE] part 0", "[RESPONSE] part 1"]
    assert said == ["[RESPONSE] part 1", "hi", "2 [RESPONSE] part 0"]
    threads = {m.get("thread_ts", m["ts"]) for m in slack.messages[fake.CHANNEL]}
    assert len(threads) == 1


def test_v1_timeout(slack, bench):
    said = []
    assert run_v1(bench(), parse_blocks("[[lilybench v1]]\n[[send]]\n<@agent> a\n[[print]]\nx"), said.append, 0.3) == []
    assert said == [f"timed out waiting for [RESPONSE] from <@{fake.AGENT}>"]


def test_stop(slack, bench, tmp_path):
    b = bench(config=dataclasses.replace(FAST, timeout=30))
    s = suite()
    run = job.start(b, s, tmp_path, trials=1, seed="s")
    threading.Timer(0.2, b.halt).start()
    t = time.monotonic()
    job.execute(run, b, s)
    assert run.meta["status"] == "stopped" and time.monotonic() - t < 5


def test_redact():
    assert redact("a xoxb-123456-abc and e2b_abcdefgh123 b") == "a [redacted] and [redacted] b"
    assert json.loads(redact(json.dumps({"t": "xoxc-1234567890"}))) == {"t": "[redacted]"}
