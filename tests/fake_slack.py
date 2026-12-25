"""A small fake Slack on localhost: Web API and Socket Mode.

It copies the difference that matters here: posts made with an app's user token (xoxp)
carry bot_id, app_id and bot_profile, posts from a browser session (xoxc + d cookie) don't.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import StreamRequestHandler
from urllib.parse import parse_qs, unquote, urlsplit

from lilybench.script import Action, Task

USER, BOT_USER, AGENT, JUDGE = "U0PERSON01", "U0BENCHBOT", "U0AGENT001", "U0JUDGE001"
BOT_BOT, AGENT_BOT, APP_BOT = "B0BENCHBOT", "B0AGENT001", "B0BENCHAPP"
CHANNEL, OTHER_CHANNEL, DM = "C0LILYTEST", "C0GENERAL0", "D0AGENTDM1"
XOXC, XOXD, XOXP, XOXB, XAPP = "xoxc-fake-session-token", "xoxd-fake/cookie+value=", "xoxp-fake-user-token", "xoxb-fake-bot-token", "xapp-fake-app-token"


class FakeSlack:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.messages: dict[str, list[dict]] = {CHANNEL: [], OTHER_CHANNEL: [], DM: []}
        self.members = {CHANNEL: [USER, BOT_USER, AGENT, JUDGE], OTHER_CHANNEL: [USER], DM: [USER, AGENT]}
        self.topics: dict[str, str] = {}
        self.archived: set[str] = set()
        self.pins: dict[str, list[str]] = {}
        self.files: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []  # (kind of token, method, params without the token)
        self.fail: dict[str, list[str]] = {}  # method -> errors to answer with, one per call
        self.client_msg_id = "keep"  # keep | drop | rewrite | refuse
        self.listeners: dict[str, Callable[[str, dict], None]] = {}
        self._last_ts = 0.0
        self.socket: StreamRequestHandler | None = None  # the app's Socket Mode connection
        self.connected = threading.Event()
        self.acked: set[str] = set()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _send(self, status: int, body: bytes, kind: str = "application/json", **headers: str) -> None:
                self.send_response(status)
                for k, v in {"Content-Type": kind, "Content-Length": str(len(body)), **headers}.items():
                    self.send_header(k.replace("_", "-"), v)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                if "json" in (self.headers.get("Content-Type") or ""):
                    form = {k: v if isinstance(v, str) else json.dumps(v) for k, v in json.loads(raw).items()}
                else:
                    form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
                method = urlsplit(self.path).path.removeprefix("/api/")
                errors = fake.fail.get(method)
                if errors:
                    e = errors.pop(0)
                    if e == "429":
                        return self._send(429, b"", Retry_After="0")
                    return self._send(200, json.dumps({"ok": False, "error": e}).encode())
                who = fake.auth(form.pop("token", ""), self.headers)
                if not who:
                    return self._send(200, b'{"ok": false, "error": "invalid_auth"}')
                with fake.lock:
                    fake.calls.append((who, method, form))
                    handler = getattr(fake, "m_" + method.replace(".", "_"), None)
                    body = handler(who, form) if handler else {"error": "unknown_method"}
                self._send(200, json.dumps({"ok": "error" not in body, **body}).encode())

            def do_GET(self) -> None:
                if self.path.startswith("/link"):
                    return fake.serve_socket(self)
                f = fake.files.get(self.path.rsplit("/", 1)[-1])
                if not f or not fake.auth("", self.headers):
                    return self._send(302, b"", Location="https://example.com/login")
                self._send(200, f["data"], f["mimetype"])

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.api_url = self.url + "/api/"

    def __enter__(self) -> FakeSlack:
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()

    @staticmethod
    def auth(token: str, headers) -> str:
        token = token or (headers.get("Authorization") or "").removeprefix("Bearer ")
        if token == XOXC:
            return "session" if unquote((headers.get("Cookie") or "").removeprefix("d=")) == XOXD else ""
        return {XOXP: "user", XOXB: "bot", XAPP: "app"}.get(token, "")

    # -- the workspace ---------------------------------------------------------------
    def ts(self) -> str:
        self._last_ts = max(time.time(), self._last_ts + 0.0001)
        return f"{self._last_ts:.6f}"

    def add(self, channel: str, message: dict) -> dict:
        with self.lock:
            m = {"type": "message", "ts": self.ts(), **message}
            self.messages[channel].append(m)
        self.push(channel, m)
        for listener in list(self.listeners.values()):
            listener(channel, m)
        return m

    def edit(self, channel: str, m: dict, text: str) -> None:
        with self.lock:
            m |= {"text": text, "edited": {"user": m.get("user"), "ts": self.ts()}}
        self.push(channel, {"subtype": "message_changed", "hidden": True, "message": dict(m), "ts": self.ts()})

    # -- Socket Mode -------------------------------------------------------------------
    def push(self, channel: str, m: dict) -> None:
        """What Slack sends the app about a message, if the bot is in the channel."""
        if BOT_USER not in self.members[channel]:
            return
        events = [{"type": "message", "channel_type": "channel", **m, "channel": channel}]
        if f"<@{BOT_USER}>" in m.get("text", ""):
            events.append({**m, "type": "app_mention", "channel": channel})
        for e in events:
            self.send_event(e)

    def send_event(self, event: dict) -> None:
        if self.socket is None:
            return
        body = {"type": "event_callback", "team_id": "T0FAKE", "api_app_id": "A0BENCH", "event": event, "event_id": self.ts(),
                "authorizations": [{"team_id": "T0FAKE", "user_id": BOT_USER, "is_bot": True, "enterprise_id": None}]}
        self._frame(1, json.dumps({"envelope_id": f"env-{self.ts()}", "type": "events_api", "payload": body,
                                   "accepts_response_payload": False}).encode())

    def _frame(self, opcode: int, data: bytes) -> None:
        size = len(data)
        head = bytes([size]) if size < 126 else b"\x7e" + size.to_bytes(2, "big") if size < 65536 else b"\x7f" + size.to_bytes(8, "big")
        with self.lock:
            self.socket.wfile.write(bytes([0x80 | opcode]) + head + data)
            self.socket.wfile.flush()

    def serve_socket(self, h: BaseHTTPRequestHandler) -> None:
        key = h.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        h.wfile.write((
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()}\r\n\r\n").encode())
        self.socket = h
        self._frame(1, b'{"type": "hello", "num_connections": 1}')
        self.connected.set()
        while head := h.rfile.read(2):
            size = head[1] & 0x7F
            if size > 125:
                size = int.from_bytes(h.rfile.read(2 if size == 126 else 8), "big")
            mask = h.rfile.read(4)
            data = bytes(c ^ mask[i % 4] for i, c in enumerate(h.rfile.read(size)))
            opcode = head[0] & 0x0F
            if opcode == 9:
                self._frame(10, data)
            elif opcode == 8:
                break
            elif opcode == 1 and "envelope_id" in (msg := json.loads(data)):
                self.acked.add(msg["envelope_id"])
        self.socket = None
        h.close_connection = True

    def find(self, channel: str, ts: str) -> dict | None:
        return next((m for m in self.messages.get(channel, []) if m["ts"] == ts), None)

    def m_apps_connections_open(self, who: str, p: dict) -> dict:
        return {"url": self.url.replace("http", "ws") + "/link?ticket=1"} if who == "app" else {"error": "not_allowed_token_type"}

    # -- methods -----------------------------------------------------------------------
    def m_auth_test(self, who: str, p: dict) -> dict:
        uid, name = (BOT_USER, "lilybench") if who == "bot" else (USER, "person")
        return {"user_id": uid, "user": name, "team_id": "T0FAKE", "team": "Fake Slack", "url": "https://fake.slack.com/"}

    def m_users_info(self, who: str, p: dict) -> dict:
        people = {USER: ("person", ""), BOT_USER: ("lilybench", BOT_BOT), AGENT: ("agent", AGENT_BOT), JUDGE: ("judgebot", "B0JUDGE001")}
        if p.get("user") not in people:
            return {"error": "user_not_found"}
        name, bot = people[p["user"]]
        return {"user": {"id": p["user"], "name": name, "is_bot": bool(bot),
                         "profile": {"display_name": name, **({"bot_id": bot} if bot else {})}}}

    def _channel(self, who: str, p: dict) -> str:
        c = p.get("channel", "")
        me = BOT_USER if who == "bot" else USER
        return c if c in self.messages and me in self.members[c] else ""

    def m_conversations_info(self, who: str, p: dict) -> dict:
        c = self._channel(who, p)
        return {"channel": {"id": c, "name": {CHANNEL: "lilytest"}.get(c, c.lower()), "is_archived": c in self.archived,
                            "topic": {"value": self.topics.get(c, "")}}} if c else {"error": "channel_not_found"}

    def m_conversations_members(self, who: str, p: dict) -> dict:
        return {"members": self.members[p["channel"]]} if self._channel(who, p) else {"error": "channel_not_found"}

    def _page(self, found: list[dict], p: dict) -> dict:
        start, limit = int(p.get("cursor") or 0), int(p.get("limit") or 100)
        more = start + limit < len(found)
        return {"messages": [dict(m) for m in found[start:start + limit]],
                "response_metadata": {"next_cursor": str(start + limit) if more else ""}}

    def m_conversations_replies(self, who: str, p: dict) -> dict:
        c = self._channel(who, p)
        if not c or not self.find(c, p.get("ts", "")):
            return {"error": "thread_not_found" if c else "channel_not_found"}
        return self._page([m for m in self.messages[c] if p["ts"] in (m["ts"], m.get("thread_ts"))], p)

    def m_conversations_history(self, who: str, p: dict) -> dict:
        c = self._channel(who, p)
        if not c:
            return {"error": "channel_not_found"}
        oldest = float(p.get("oldest") or 0)
        top = [m for m in self.messages[c] if m.get("thread_ts", m["ts"]) == m["ts"]
               and (float(m["ts"]) > oldest or (p.get("inclusive") == "true" and float(m["ts"]) == oldest))]
        return self._page(top[::-1], p)

    def m_conversations_open(self, who: str, p: dict) -> dict:
        return {"channel": {"id": DM}}

    def m_conversations_create(self, who: str, p: dict) -> dict:
        c = f"C0NEW{len(self.messages):05d}"
        self.messages[c], self.members[c] = [], [USER]
        return {"channel": {"id": c, "name": p["name"]}}

    def m_conversations_invite(self, who: str, p: dict) -> dict:
        self.members[p["channel"]] += p["users"].split(",")
        return {"channel": {"id": p["channel"]}}

    def m_conversations_archive(self, who: str, p: dict) -> dict:
        self.archived.add(p["channel"])
        return {}

    def m_chat_postMessage(self, who: str, p: dict) -> dict:
        c = self._channel(who, p)
        if not c:
            return {"error": "not_in_channel" if who == "bot" else "channel_not_found"}
        cmid = p.get("client_msg_id")
        if cmid and self.client_msg_id == "refuse":
            return {"error": "invalid_arguments"}
        m: dict = {"user": BOT_USER if who == "bot" else USER, "text": p["text"]}
        if who != "session":
            m |= {"bot_id": BOT_BOT if who == "bot" else APP_BOT, "app_id": "A0BENCH", "bot_profile": {"app_id": "A0BENCH"}}
        elif cmid and self.client_msg_id != "drop":
            m["client_msg_id"] = cmid if self.client_msg_id == "keep" else "11111111-2222-4333-8444-555555555555"
        if p.get("username"):
            m["username"] = p["username"]
        if p.get("thread_ts"):
            m["thread_ts"] = p["thread_ts"]
        m = self.add(c, m)
        return {"channel": c, "ts": m["ts"], "message": m}

    def m_chat_update(self, who: str, p: dict) -> dict:
        m = self.find(p["channel"], p["ts"])
        if not m or m["user"] != (BOT_USER if who == "bot" else USER):
            return {"error": "cant_update_message"}
        self.edit(p["channel"], m, p["text"])
        return {"channel": p["channel"], "ts": p["ts"], "text": p["text"]}

    def m_chat_delete(self, who: str, p: dict) -> dict:
        m = self.find(p["channel"], p["ts"])
        if not m:
            return {"error": "message_not_found"}
        if m["user"] != (BOT_USER if who == "bot" else USER):
            return {"error": "cant_delete_message"}
        self.messages[p["channel"]].remove(m)
        return {"ts": p["ts"]}

    def m_pins_list(self, who: str, p: dict) -> dict:
        return {"items": [{"type": "message", "message": {"ts": ts}} for ts in self.pins.get(p["channel"], [])]}

    def m_files_info(self, who: str, p: dict) -> dict:
        f = self.files.get(p["file"])
        return {"file": {k: v for k, v in f.items() if k != "data"}} if f else {"error": "file_not_found"}

    def upload(self, name: str, data: bytes, mimetype: str = "text/plain") -> dict:
        fid = f"F0FAKE{len(self.files):04d}"
        self.files[fid] = {"id": fid, "name": name, "mimetype": mimetype, "url_private": f"{self.url}/files/{fid}", "data": data}
        return {k: v for k, v in self.files[fid].items() if k != "data"}


class ScriptedAgent:
    """Plays a task's [[solution]] or one of its [[wrong …]] answers, or a function of the message."""

    def __init__(self, slack: FakeSlack, ignores_apps: bool = False, delay: float = 0.0) -> None:
        self.slack, self.ignores_apps, self.delay = slack, ignores_apps, delay
        self.edit_after = 0.15
        self.plan: list[Action] = []
        self.task = Task("-")
        self.choose: Callable[[Task, int], list[Action]] | None = None
        self.respond: Callable[[ScriptedAgent, str, dict], None] | None = None
        slack.listeners["agent"] = self._message

    def on_turn(self, task: Task, turn: int) -> None:
        self.task = task
        self.plan = self.choose(task, turn) if self.choose else []

    def _message(self, channel: str, m: dict) -> None:
        if m.get("user") != USER or (m.get("bot_id") and self.ignores_apps):
            return
        if self.respond is None and not self.plan:
            return
        if any(m["text"].startswith(f"{s.speaker}: ") for s in self.task.thread + self.task.channel):
            return  # a starting message, not the prompt
        plan, self.plan = self.plan, []
        threading.Thread(target=self._act, args=(channel, m, plan), daemon=True).start()

    def _act(self, channel: str, m: dict, plan: list[Action]) -> None:
        time.sleep(self.delay)
        if self.respond:
            self.respond(self, channel, m)
        for a in plan:
            if a.kind == "edit":
                time.sleep(self.edit_after)
            with self.slack.lock:
                self.do(a, channel, m)

    def say(self, channel: str, text: str, thread: str | None = None, **extra: object) -> dict:
        m = {"user": AGENT, "bot_id": AGENT_BOT, "text": text, **extra}
        self.last = self.slack.add(channel, m | ({"thread_ts": thread} if thread else {}))
        return self.last

    def _find(self, channel: str, label: str, prompt: dict) -> dict:
        if label == "prompt":
            return prompt
        s = next(s for s in self.task.thread + self.task.channel if s.label == label)
        return next(m for m in reversed(self.slack.messages[channel]) if m["text"] == f"{s.speaker}: {s.text}")

    def do(self, a: Action, channel: str, prompt: dict) -> None:
        thread = prompt.get("thread_ts", prompt["ts"])
        text = a.arg.replace("<@agent>", f"<@{AGENT}>").replace("<@me>", f"<@{USER}>")
        if a.kind == "reply":
            self.say(channel, text, thread)
        elif a.kind == "edit":
            self.slack.edit(channel, self.last, text)
        elif a.kind == "post":
            self.say(channel, text)
        elif a.kind == "dm":
            self.say(DM, text)
        elif a.kind == "topic":
            self.slack.topics[channel] = text
        elif a.kind == "react":
            name, _, label = text.partition(" on ")
            m = self._find(channel, label.strip() or "prompt", prompt)
            m.setdefault("reactions", []).append({"name": name.strip(), "users": [AGENT], "count": 1})
        elif a.kind == "pin":
            self.slack.pins.setdefault(channel, []).append(self._find(channel, text, prompt)["ts"])
        elif a.kind == "file":
            name, _, data = text.partition("\n")
            self.say(channel, "", thread, files=[self.slack.upload(name.strip(), data.encode())])


class Judge:
    """Answers [[ai_judge]] messages as whichever agent they mention, after reading the linked thread."""

    def __init__(self, slack: FakeSlack, decide: Callable[[list[str], str], str]) -> None:
        self.slack, self.decide = slack, decide
        slack.listeners["judge"] = self._message

    def _message(self, channel: str, m: dict) -> None:
        link = re.search(r"/archives/(\w+)/p(\d+)(\d{6})", m["text"])
        who = re.search(r"<@(\w+)>", m["text"])
        if m.get("user") == USER and link and who:
            threading.Thread(target=self._answer, args=(channel, m, who.group(1), link), daemon=True).start()

    def _answer(self, channel: str, m: dict, who: str, link: re.Match[str]) -> None:
        time.sleep(0.02)
        root = f"{link.group(2)}.{link.group(3)}"
        with self.slack.lock:
            said = [x["text"] for x in self.slack.messages[link.group(1)] if x.get("thread_ts") == root and x["user"] == AGENT]
        bot = AGENT_BOT if who == AGENT else "B0JUDGE001"
        text = self.decide(said, m["text"])  # outside the lock, so it may take its time
        self.slack.add(channel, {"user": who, "bot_id": bot, "text": text,
                                 "thread_ts": m.get("thread_ts", m["ts"])})
