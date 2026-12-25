"""channel=…: asking the agent in another channel than the one lilybench was mentioned in."""

import time

import fake_slack as fake
import pytest
from conftest import FAST
from slack_sdk import WebClient
from test_bot import SCRIPT, always_42, env, said  # noqa: F401

from lilybench import bot
from lilybench.place import allows, read_channel

HERE, THERE = fake.CHANNEL, fake.OTHER_CHANNEL
ONE, ALL = f"[!LILYBENCH_ALLOW_FROM_CHANNEL {HERE}]", "[!LILYBENCH_ALLOW_FROM_ALL_CHANNELS]"


@pytest.fixture
def home(slack, env):  # noqa: F811
    always_42(slack)
    slack.members[THERE] = [fake.USER, fake.BOT_USER, fake.AGENT, fake.JUDGE]
    slack.purposes[THERE] = f"benchmarks {ONE}"
    return bot.Benchmarks(WebClient(fake.XOXB, base_url=slack.api_url), env / "runs", FAST)


@pytest.fixture
def ask(slack, home):
    def go(text, channel=HERE, wait=True):
        m = slack.add(channel, {"user": "U0STARTER1", "text": f"<@{fake.BOT_USER}> {text}"})
        t = home.handle({**m, "type": "app_mention", "channel": channel})
        if wait:
            t.join(20)
            assert not t.is_alive()
            return [x["text"] for x in slack.messages[channel] if x.get("thread_ts") == m["ts"] and x["user"] == fake.BOT_USER]
        return t

    return go


def upload(slack, text=SCRIPT):
    return slack.upload("bench", text.encode())["id"]


@pytest.mark.parametrize(("text", "ok"), [
    (ONE, True), (ALL, True), (f"a b\n{ONE} c", True),
    (f"[!LILYBENCH_ALLOW_FROM_CHANNEL C0SOMEWHERE] {ONE}", True),
    (f"[!LILYBENCH_ALLOW_FROM_CHANNEL <#{HERE}>]", True), (f"[!LILYBENCH_ALLOW_FROM_CHANNEL <#{HERE}|lilytest>]", True),
    (f"[!LILYBENCH_ALLOW_FROM_CHANNEL &lt;#{HERE}|&gt;]", True),
    ("", False), (HERE, False), ("[!LILYBENCH_ALLOW_FROM_CHANNEL C0SOMEWHERE]", False),
    (f"[!LILYBENCH_ALLOW_FROM_CHANNEL {HERE}X]", False), (f"[!LILYBENCH_ALLOW_FROM_CHANNEL {HERE[:-1]}]", False),
    (f"[!LILYBENCH_ALLOW_FROM_CHANNEL {HERE.lower()}]", False), ("[!LILYBENCH_ALLOW_FROM_CHANNEL #lilytest]", False),
    (f"[!LILYBENCH_ALLOW_FROM_CHANNEL <#C0SOMEWHERE|{HERE}>]", False), (f"LILYBENCH_ALLOW_FROM_CHANNEL {HERE}", False),
    (f"[!LILYBENCH_ALLOW_FROM_CHANNEL {HERE}", False), ("[!LILYBENCH_ALLOW_FROM_ALL_CHANNELS", False),
    ("[LILYBENCH_ALLOW_FROM_ALL_CHANNELS]", False), ("[!LILYBENCH_ALLOW_FROM_CHANNEL ]", False),
])
def test_what_a_description_allows(text, ok):
    assert allows(text, HERE) is ok


def test_the_channel_option():
    for text in ("C0123ABCD", "<#C0123ABCD>", "<#C0123ABCD|my channel>", "<#C0123ABCD|>"):
        assert read_channel(["x3", f"channel={text}", "seed=7"]) == ("C0123ABCD", ["x3", "seed=7"])
    assert read_channel(["x3"]) == ("", ["x3"])
    for bad in (["channel="], ["channel=#general"], ["channel=<@U0123ABCD>"], ["channel=D0123ABCD"], ["channel=C0123ABCD", "channel=C0123ABCE"]):
        with pytest.raises(ValueError, match="I need one channel"):
            read_channel(bad)


@pytest.mark.parametrize("script", [SCRIPT, "[[lilybench v1]]\n[[send]]\n<@agent> hi [RESPONSE]"], ids=["v2", "v1"])
def test_refusals_post_nothing_there(slack, ask, script):
    command = f"<@{fake.AGENT}> {upload(slack, script)} channel=<#{THERE}|general>"

    def refused():
        (only,) = ask(command)
        assert slack.messages[THERE] == []
        return only

    slack.purposes[THERE] = "[!LILYBENCH_ALLOW_FROM_CHANNEL C0SOMEWHERE]"
    assert refused() == (
        f"the description of <#{THERE}> doesn't allow benchmarks from this channel, so I didn't run anything there. "
        f"Add this to that channel's description (not its topic):\n```\n{ONE}\n```\nor, to allow every channel I'm in:\n```\n{ALL}\n```")
    slack.topics[THERE] = ONE
    assert "description, not its topic, where it is now:" in refused()
    slack.purposes[THERE] = ALL

    everyone = slack.members[THERE]
    outside = (f"I'm not in <#{THERE}>, or there's no such channel, so I won't run anything there. "
               "Invite me in that channel first: `/invite @lilybench`")
    slack.members[THERE] = [m for m in everyone if m != fake.BOT_USER]
    assert refused() == outside  # a public channel, which the bot can read all the same
    slack.public.clear()
    assert refused() == outside
    slack.members[THERE] = [m for m in everyone if m != fake.AGENT]
    assert refused() == f"the agent isn't in <#{THERE}>; invite it there first"
    slack.members[THERE] = [m for m in everyone if m != fake.USER]
    assert refused() == f"the account that sends the messages isn't in <#{THERE}>; join it first"
    slack.members[THERE] = everyone
    slack.archived.add(THERE)
    assert refused() == f"<#{THERE}> is archived"
    slack.archived.clear()
    slack.fail["conversations.info"] = ["missing_scope"]
    assert refused() == f"couldn't look at <#{THERE}> (missing_scope), so I won't run anything there"
    methods = {m for _, m, _ in slack.calls}
    assert not methods & {"conversations.join", "conversations.invite"}


def test_lilybench_has_to_be_where_it_is_asked_too(slack, home):
    slack.members[HERE].remove(fake.BOT_USER)
    from lilybench.place import check_place
    from lilybench.slack import SlackClient
    with pytest.raises(ValueError, match="I'm not in this channel, so I won't run anything in another one"):
        check_place(SlackClient(home.creds["bot"]).login(), HERE, THERE)


def test_a_judge_has_to_be_there(slack, ask):
    judge = f"[[ai_judge]]\n<@{fake.JUDGE}> $THREAD_LINK ok?"
    slack.members[THERE].remove(fake.JUDGE)
    for script in (SCRIPT + judge, f"[[lilybench v1]]\n[[send]]\n<@agent> hi [RESPONSE]\n{judge}"):
        assert ask(f"<@{fake.AGENT}> {upload(slack, script)} channel={THERE}")[-1] == \
            f"judgebot should judge but isn't in <#{THERE}>. invite it first"
    assert slack.messages[THERE] == []


def test_a_run_there_and_its_results_here(slack, home, ask):
    fake.Judge(slack, lambda answers, _: "[RESPONSE] [PASS] fine")
    text = SCRIPT.replace("[[task late]]", f"[[print]]\nprinted\n[[ai_judge]]\n<@{fake.JUDGE}> $THREAD_LINK ok?\n[[task late]]")
    out = ask(f"<@{fake.AGENT}> {upload(slack, text)} channel=<#{THERE}> label=far")
    assert f"Running tiny on *far* in <#{THERE}>: 2 tasks" in out[0]
    assert "sum #1: printed" in out and any("50%" in o for o in out)
    asked = [m["text"] for m in slack.messages[THERE] if m["user"] == fake.USER]
    assert len(asked) == 3 and f"/archives/{THERE}/p" in "".join(asked)
    assert not [m for m in slack.messages[THERE] if m["user"] == fake.BOT_USER]
    assert not [m for m in slack.messages[HERE] if m["user"] in (fake.USER, fake.AGENT, fake.JUDGE)]

    assert ONE in "".join(ask("help"))
    assert f"in <#{THERE}>" in ask("runs")[0] and "42" in ask("transcript far sum")[0]
    assert ask("runs", THERE) == ["no runs in this channel yet"]
    assert ask("results far", THERE) == ["no run called far in this channel"]
    assert "cleaned up 3 things" in ask("cleanup far")[0]
    assert not [m for m in slack.messages[THERE] if m["user"] == fake.USER]


def test_v1_there(slack, ask):
    agent = fake.ScriptedAgent(slack)
    agent.respond = lambda a, c, m: a.say(c, "[RESPONSE] hey", m.get("thread_ts", m["ts"])) if "hi" in m["text"] else None
    script = upload(slack, "[[lilybench v1]]\n[[send]]\n<@agent> hi [RESPONSE]\n[[echo]]")
    out = ask(f"<@{fake.AGENT}> {script} channel={THERE}")
    assert out == [f"Starting example benchmark in <#{THERE}>...", "[RESPONSE] hey"]
    assert [m["user"] for m in slack.messages[THERE]] == [fake.USER, fake.AGENT]


@pytest.mark.parametrize("where", [HERE, THERE])
def test_stop_from_either_side_and_resume(slack, home, ask, where):
    slack.listeners.clear()  # an agent that never answers
    t = ask(f"<@{fake.AGENT}> {upload(slack)} x20 label=far keep-going channel={THERE}", wait=False)
    end = time.monotonic() + 10
    while not slack.messages[THERE] and time.monotonic() < end:
        time.sleep(0.01)
    slack.members["C0ELSEWHERE"] = slack.members[HERE]
    slack.messages["C0ELSEWHERE"] = []
    slack.purposes[THERE] = ALL
    assert ask("stop", "C0ELSEWHERE") == ["nothing is running here"]
    assert ask(f"<@{fake.AGENT}> {upload(slack)} channel={THERE}", "C0ELSEWHERE") == \
        [f"a benchmark is already running in <#{THERE}>. `stop` there stops it"]
    assert "already running" in ask(f"<@{fake.AGENT}> {upload(slack)}", THERE)[0]
    assert ask("stop", where) == ["stopping…"]
    t.join(10)
    assert not t.is_alive() and not home.scoring and not home.active

    before = len(slack.messages[THERE])
    slack.purposes[THERE] = ""  # taken back since
    assert "doesn't allow benchmarks from this channel" in ask("resume far")[0]
    assert len(slack.messages[THERE]) == before


def test_the_same_channel_needs_no_permission(slack, ask):
    assert "tiny" in ask(f"<@{fake.AGENT}> {upload(slack)} channel={HERE}")[0]
    assert slack.messages[THERE] == []


def test_the_list_of_users_still_counts(slack, home, ask):
    home.allowed = {"U0SOMEONE1"}
    assert ask(f"<@{fake.AGENT}> core channel={THERE}") == ["you're not on the list of people who can use me here"]
