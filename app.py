import os
from pathlib import Path

from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient

from lilybench.bot import Benchmarks
from lilybench.slack import API_URL

load_dotenv(override=True)

# Only the tests set LILYBENCH_SLACK_API_URL, to use a fake Slack.
app = App(client=WebClient(token=os.environ["SLACK_BOT_TOKEN"], base_url=os.environ.get("LILYBENCH_SLACK_API_URL", API_URL)))
benchmarks = Benchmarks(app.client, Path(__file__).parent / "runs")


@app.event("app_mention")
def handle_app_mention(event, ack):
    ack()
    benchmarks.handle(event)


@app.event("message")
def handle_message(event, ack):
    ack()
    benchmarks.notice(event)


if __name__ == "__main__":
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()
