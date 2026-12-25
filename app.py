import os
import queue
import re
import threading
from html.parser import HTMLParser

import requests
from dotenv import load_dotenv
from e2b_code_interpreter import Sandbox
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

load_dotenv(override=True)

app = App(token=os.environ["SLACK_BOT_TOKEN"])
user_client = WebClient(token=os.environ["SLACK_USER_TOKEN"])

MENTION_RE = re.compile(r"<@([A-Z0-9]+)>")
SLACK_LINK_RE = re.compile(r"^<([^|>]+)(?:\|[^>]*)?>$")
FILE_ID_RE = re.compile(r"F[A-Z0-9]{8,}")
BLOCK_RE = re.compile(r"^\[\[(.+?)\]\]$")

SEND_WAIT_TIMEOUT = 300  # seconds

# agent_thread_ts -> {"target_user_id": str, "queue": queue.Queue}
pending_pings = {}


# ---------------------------------------------------------------------------
# script fetching


def unwrap_slack_link(token):
    m = SLACK_LINK_RE.match(token)
    return m.group(1) if m else token


# Slack canvases download as Quip-backed HTML (divs/paragraphs, mention
# "chips" wrapped in <control><a>@ID</a></control>, not real markdown). This
# reconstructs plain text good enough for our block parser: headings become
# "#"-prefixed lines, <br> and block tags start new lines, mention chips
# become normal <@ID> tokens, and any other tag (e.g. stray <i> from the
# canvas editor's autoformatting) is stripped while keeping its text.
class _CanvasHTMLToText(HTMLParser):
    BLOCK_TAGS = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__()
        self.lines = []
        self._buf = []
        self._control_depth = 0
        self._control_buf = []

    def _flush_line(self):
        self.lines.append("".join(self._buf))
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK_TAGS:
            if self._buf:
                self._flush_line()
            if len(tag) == 2 and tag[0] == "h" and tag[1].isdigit():
                self._buf.append("#" * int(tag[1]) + " ")
        elif tag == "br":
            self._flush_line()
        elif tag == "control":
            self._control_depth += 1
            self._control_buf = []

    def handle_endtag(self, tag):
        if tag in self.BLOCK_TAGS:
            self._flush_line()
        elif tag == "control":
            self._control_depth = max(0, self._control_depth - 1)
            if self._control_depth == 0:
                text = "".join(self._control_buf).strip()
                text = text[1:] if text.startswith("@") else text
                self._buf.append(f"<@{text}>")
                self._control_buf = []

    def handle_data(self, data):
        if self._control_depth > 0:
            self._control_buf.append(data)
        else:
            self._buf.append(data)

    def get_text(self):
        if self._buf:
            self._flush_line()
        return "\n".join(self.lines)


def canvas_html_to_text(html):
    parser = _CanvasHTMLToText()
    parser.feed(html)
    return parser.get_text()


def fetch_script(raw_token):
    token = unwrap_slack_link(raw_token)

    file_match = FILE_ID_RE.search(token)
    if file_match:
        file_id = file_match.group(0)
        info = app.client.files_info(file=file_id)
        f = info["file"]
        download_url = f.get("url_private_download") or f["url_private"]
        resp = requests.get(
            download_url,
            headers={"Authorization": f"Bearer {os.environ['SLACK_BOT_TOKEN']}"},
        )
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "")
        if "html" in content_type or resp.text.lstrip().startswith("<"):
            return canvas_html_to_text(resp.text)
        return resp.text

    resp = requests.get(token)
    resp.raise_for_status()
    return resp.text


# ---------------------------------------------------------------------------
# script parsing


def parse_blocks(text):
    kept_lines = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("--") or stripped.startswith("//"):
            continue
        if stripped.startswith("#"):
            continue
        if stripped.startswith("```"):
            # fences are pure formatting — wrapping the whole script (or any
            # block) in ``` changes nothing. a fence like "```-- note" also
            # falls under this and is dropped just like a normal comment.
            continue
        kept_lines.append(raw_line)

    blocks = []
    current_name = None
    current_lines = []

    def flush():
        if current_name is not None:
            body = "\n".join(current_lines).strip("\n")
            blocks.append((current_name.strip().lower(), body))

    for line in kept_lines:
        m = BLOCK_RE.match(line.strip())
        if m:
            flush()
            current_name = m.group(1)
            current_lines = []
        elif current_name is not None:
            current_lines.append(line)

    flush()
    return blocks


# ---------------------------------------------------------------------------
# check block (e2b)


def run_check(code, responses):
    with Sandbox.create(api_key=os.environ["E2B_API_KEY"]) as sbx:
        setup = f"__ = {responses!r}\n"
        execution = sbx.run_code(setup + code)
        parts = list(execution.logs.stdout)
        if execution.error:
            parts.append(f"{execution.error.name}: {execution.error.value}")
        return "\n".join(parts)


# ---------------------------------------------------------------------------
# script execution


def run_script(blocks, target_user_id, channel, original_thread_ts):
    responses = []
    agent_thread_ts = None
    resp_queue = queue.Queue()

    def bot_say(text):
        app.client.chat_postMessage(channel=channel, thread_ts=original_thread_ts, text=text)

    try:
        for name, body in blocks:
            if name in ("lilybench v1", "end"):
                continue

            elif name == "send":
                text = body.replace("<@U0BTKCV7KTL>", f"<@{target_user_id}>").replace(
                    "<@agent>", f"<@{target_user_id}>"
                )
                try:
                    if agent_thread_ts is None:
                        resp = user_client.chat_postMessage(channel=channel, text=text)
                        agent_thread_ts = resp["ts"]
                        pending_pings[agent_thread_ts] = {
                            "target_user_id": target_user_id,
                            "queue": resp_queue,
                        }
                    else:
                        user_client.chat_postMessage(
                            channel=channel, thread_ts=agent_thread_ts, text=text
                        )
                except SlackApiError as e:
                    if e.response.get("error") == "not_in_channel":
                        bot_say("I can't send the ping — add your user account to this channel first.")
                        return
                    raise

                try:
                    reply_text = resp_queue.get(timeout=SEND_WAIT_TIMEOUT)
                except queue.Empty:
                    bot_say(f"timed out waiting for [RESPONSE] from <@{target_user_id}>")
                    return
                responses.append(reply_text)

            elif name == "echo":
                if responses:
                    bot_say(responses[-1])

            elif name == "print":
                bot_say(body)

            elif name == "check":
                output = run_check(body, responses)
                if output.strip():
                    bot_say(output)
    finally:
        if agent_thread_ts is not None:
            pending_pings.pop(agent_thread_ts, None)


# ---------------------------------------------------------------------------
# event handlers


@app.event("app_mention")
def handle_app_mention(event, say, ack):
    ack()

    if event.get("bot_id"):
        return

    channel = event["channel"]

    # canvases are file objects, not channels — their ids start with "F".
    # a mention inside a canvas comment doesn't fit our thread-based
    # request/response model, so stay silent there.
    if channel.startswith("F"):
        return

    original_thread_ts = event.get("thread_ts", event["ts"])

    remaining = MENTION_RE.sub("", event["text"], count=1).strip()
    if not remaining:
        say(
            text="mention me with a target bot's user id and a canvas/file id/URL containing the benchmark script",
            thread_ts=original_thread_ts,
        )
        return

    first_token, _, rest = remaining.partition(" ")
    rest = rest.strip()

    match = MENTION_RE.match(first_token)
    target_user_id = match.group(1) if match else first_token

    if not rest:
        say(
            text="give me a second argument: a canvas file id/link or a URL with the benchmark script",
            thread_ts=original_thread_ts,
        )
        return

    second_token = rest.split(None, 1)[0]

    say(text="Starting example benchmark...", thread_ts=original_thread_ts)

    try:
        script_text = fetch_script(second_token)
    except Exception as e:
        say(text=f"couldn't read the script: {e}", thread_ts=original_thread_ts)
        return

    blocks = parse_blocks(script_text)
    if not any(name == "lilybench v1" for name, _ in blocks):
        say(
            text=(
                "that doesn't look like a lilybench script (missing [[lilybench v1]]). "
                f"here's exactly what I tried to run:\n```\n{script_text}\n```"
            ),
            thread_ts=original_thread_ts,
        )
        return

    threading.Thread(
        target=run_script,
        args=(blocks, target_user_id, channel, original_thread_ts),
        daemon=True,
    ).start()


@app.event("message")
def handle_message(event, ack):
    ack()

    # bots that stream their reply post a placeholder then edit it via
    # chat.update, which arrives as a message_changed subtype wrapping the
    # real message under event["message"] instead of the top level.
    msg = event.get("message", event) if event.get("subtype") == "message_changed" else event

    thread_ts = msg.get("thread_ts")
    text = msg.get("text", "")

    if not thread_ts or thread_ts not in pending_pings:
        return

    pending = pending_pings[thread_ts]
    if msg.get("user") != pending["target_user_id"]:
        return
    if "[RESPONSE]" not in text:
        return

    pending["queue"].put(text)


if __name__ == "__main__":
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()
