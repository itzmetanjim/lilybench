import os
import re

from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

load_dotenv(override=True)

app = App(token=os.environ["SLACK_BOT_TOKEN"])
user_client = WebClient(token=os.environ["SLACK_USER_TOKEN"])

PROMPT = (
    "sha256 sum the 40th fibonacci number in decimal, output the sum in hex. "
    "make sure you prepend [RESPONSE] to your message"
)

MENTION_RE = re.compile(r"<@([A-Z0-9]+)>")

# ping_thread_ts (the ts of our ping message) -> (original_thread_ts, target_user_id)
pending_pings = {}


@app.event("app_mention")
def handle_app_mention(event, say, ack):
    ack()

    if event.get("bot_id"):
        return

    remaining = MENTION_RE.sub("", event["text"], count=1).strip()
    match = MENTION_RE.search(remaining)
    target_user_id = match.group(1) if match else (remaining.split()[0] if remaining else None)

    original_thread_ts = event.get("thread_ts", event["ts"])

    if not target_user_id:
        say(text="mention a bot's user id so I know who to ping", thread_ts=original_thread_ts)
        return

    say(text="Starting example benchmark...", thread_ts=original_thread_ts)

    try:
        ping = user_client.chat_postMessage(
            channel=event["channel"],
            text=f"<@{target_user_id}> {PROMPT}",
        )
    except SlackApiError as e:
        if e.response.get("error") == "not_in_channel":
            say(
                text="I can't send the ping — add your user account to this channel first.",
                thread_ts=original_thread_ts,
            )
            return
        raise

    pending_pings[ping["ts"]] = (original_thread_ts, target_user_id)


@app.event("message")
def handle_message(event, say, ack):
    ack()
    msg = event.get("message", event) if event.get("subtype") == "message_changed" else event

    thread_ts = msg.get("thread_ts")
    text = msg.get("text", "")

    if not thread_ts or thread_ts not in pending_pings:
        return

    original_thread_ts, target_user_id = pending_pings[thread_ts]

    print(
        "DEBUG pending message in tracked thread:",
        {
            "subtype": event.get("subtype"),
            "thread_ts": thread_ts,
            "expected_user": target_user_id,
            "got_user": msg.get("user"),
            "got_bot_id": msg.get("bot_id"),
            "text": text,
        },
        flush=True,
    )

    if msg.get("user") != target_user_id:
        return
    if "[RESPONSE]" not in text:
        return

    pending_pings.pop(thread_ts)
    say(text=text, thread_ts=original_thread_ts)


if __name__ == "__main__":
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()
