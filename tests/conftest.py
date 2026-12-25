import fake_slack as fake
import pytest

from lilybench.runner import Bench, Config
from lilybench.slack import Credential

SESSION = Credential.session(fake.XOXC, fake.XOXD)
USER = Credential("user", fake.XOXP)
BOT = Credential("bot", fake.XOXB)
FAST = Config(settle=0.08, patience=0.2, silence=0.25, timeout=0.6, poll=0.02, pause=0, judge_timeout=0.5)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("SLACK_XOXC", "SLACK_XOXD", "SLACK_USERBOT_TOKEN", "SLACK_USERBOT_COOKIE", "SLACK_USER_TOKEN",
                 "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "E2B_API_KEY", "LILYBENCH_ALLOWED_USERS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def slack():
    with fake.FakeSlack() as s:
        yield s


@pytest.fixture
def bench(slack):
    def make(creds=("session", "bot"), config=FAST, **kw):
        have = {"session": SESSION, "user": USER, "bot": BOT}
        return Bench({k: have[k] for k in creds}, fake.AGENT, fake.CHANNEL, config, base_url=slack.api_url, **kw).connect()

    return make
