"""Running tasks against an agent and watching what it does in Slack."""

from __future__ import annotations

import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from .checks import BROADCAST_RE, Check, Message, State
from .pycheck import CheckUnavailable, can_run_python, run_judge, run_python
from .script import LEGACY_AGENT, MENTION_RE, Seed, Suite, Task, Turn
from .slack import Credential, CredentialError, SlackClient, SlackError

AUTH_ERRORS = {"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive"}
V1_TIMEOUT = 300.0
AGENT_ID_RE = re.compile(r"[UWB][A-Z0-9]{5,}$")


# Lines Slack writes itself when someone joins, pins or changes the topic.
NOTICES = {"channel_join", "group_join", "channel_topic", "group_topic", "channel_purpose", "group_purpose", "pinned_item"}


class Stopped(Exception):
    pass


class SetupError(RuntimeError):
    pass


@dataclass
class Config:
    sender: str = "auto"  # auto | session | user
    settle: float = 8.0  # quiet seconds after which passing checks count
    patience: float = 45.0  # quiet seconds after which failing checks are final
    silence: float = 20.0  # how long to wait before saying the agent stayed quiet
    timeout: float = 180.0  # per turn
    poll: float = 3.0
    pending: str = ""  # pattern of placeholder replies, such as "Thinking…"
    create_channels: bool = False
    judge: str = ""
    pause: float = 1.0
    keep_going: bool = False  # don't give up on an agent that never answers


@dataclass
class Trial:
    task: str
    trial: int
    status: str = "error"  # pass | fail | error
    category: str = ""
    difficulty: str = ""
    score: float = 0.0  # share of the checks that held
    checks: list[dict] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    timed_out: bool = False
    replied: bool = False
    first_s: float | None = None  # prompt to first sign of a reply
    done_s: float | None = None  # prompt to last change, summed over turns
    usage: dict = field(default_factory=dict)  # reported by the agent itself
    judge: list[dict] = field(default_factory=list)
    said: list[str] = field(default_factory=list)  # what the script prints; the bot posts it
    sent_as: dict = field(default_factory=dict)
    values: dict = field(default_factory=dict)
    transcript: list[dict] = field(default_factory=list)
    link: str = ""
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class Bench:
    """One agent, one channel. Every write goes through a client that knows only this run's channels."""

    def __init__(self, creds: dict[str, Credential], agent: str, channel: str, config: Config | None = None,
                 started_by: str = "", base_url: str | None = None, journal: Callable[[dict], None] | None = None) -> None:
        m = MENTION_RE.fullmatch(agent.strip())
        self.agent = m.group(1) if m else agent.strip()
        if not AGENT_ID_RE.fullmatch(self.agent) or self.agent.startswith("B"):
            raise SetupError(f"{agent!r} isn't a Slack user ID; copy the agent's member ID (U…) from its profile")
        if not re.fullmatch(r"[CG][A-Z0-9]{5,}", channel):
            raise SetupError(f"{channel!r} isn't a channel ID (C…); copy it from the channel's details")
        self.channel = channel
        self.config = config or Config()
        self.creds = creds
        self.base_url = base_url
        self.started_by = started_by
        self.journal = journal or (lambda entry: None)
        self.stop = threading.Event()
        self._news = threading.Event()
        self._events: deque[tuple[str, dict]] = deque(maxlen=5000)
        self._looked = 0.0
        self.on_turn: Callable[[Task, int], None] | None = None
        self.agent_bot_id = ""
        self.agent_name = ""
        self.channel_name = ""
        self.warnings: list[str] = []
        self._seed_as_bot = False

    # -- setup ----------------------------------------------------------------------
    def connect(self) -> Bench:
        want = self.config.sender
        kind = want if want != "auto" else ("session" if "session" in self.creds else "user")
        if kind not in self.creds:
            need = "SLACK_XOXC and SLACK_XOXD" if kind == "session" else "SLACK_USER_TOKEN (or SLACK_XOXC and SLACK_XOXD)"
            raise CredentialError(f"nothing to send messages with: set {need}")

        def client(k: str) -> SlackClient:
            c = SlackClient(self.creds[k], self.base_url).login()
            c.writable.add(self.channel)
            c.may_create_channels = self.config.create_channels
            return c

        self.sender = client(kind)
        self.control = self.sender
        if kind == "session" and "user" in self.creds:
            # The session then only posts; the app's token for the same person reads and tidies up.
            other = client("user")
            if other.user_id == self.sender.user_id and other.same_place(self.sender.team):
                self.control = other
            else:
                self.warnings.append("SLACK_USER_TOKEN is for another account or workspace, so it isn't used")
        self.bot: SlackClient | None = None
        if "bot" in self.creds:
            bot = client("bot")
            if bot.same_place(self.sender.team):
                self.bot, self._seed_as_bot = bot, True
            else:
                self.warnings.append("SLACK_BOT_TOKEN is for another workspace, so it isn't used")
        if self.agent == self.sender.user_id:
            raise SetupError("the agent is the account that sends the messages; pick the bot's own user ID")
        self.started_by = self.started_by or self.sender.user_id
        self._look_around()
        return self

    @property
    def readers(self) -> list[SlackClient]:
        return [c for c in dict.fromkeys((self.control, self.bot, self.sender)) if c]

    def _ask(self, method: str, **params: Any) -> dict | None:
        for c in self.readers:
            try:
                return c.call(method, **params)
            except SlackError as e:
                if e.error in AUTH_ERRORS:
                    raise
        return None

    def _look_around(self) -> None:
        if body := self._ask("users.info", user=self.agent):
            u = body["user"]
            if u.get("deleted"):
                raise SetupError(f"{self.agent} is deactivated")
            p = u.get("profile") or {}
            self.agent_bot_id = p.get("bot_id") or ""
            self.agent_name = p.get("display_name") or p.get("real_name") or u.get("name") or ""
            if not u.get("is_bot"):
                self.warnings.append(f"{self.agent_name or self.agent} is a person's account, not a bot")
        else:
            self.warnings.append("couldn't look the agent up; make sure the ID is right")
        if body := self._ask("conversations.info", channel=self.channel):
            self.channel_name = body["channel"].get("name") or ""
            if body["channel"].get("is_archived"):
                raise SetupError("the channel is archived")
        else:
            self.warnings.append("couldn't look the channel up; make sure the ID is right and the account is in it")
        members = None
        for c in self.readers:
            try:
                members = c.pages("conversations.members", "members", 50, channel=self.channel, limit=1000)
                break
            except SlackError:
                continue
        if members is not None:
            if self.sender.user_id not in members:
                raise SetupError("the account that sends the messages isn't in the channel; join it first")
            if self.agent not in members:
                self.warnings.append("the agent isn't in the channel; invite it, or it may never see the messages")

    def describe(self) -> dict:
        s = self.sender
        return {
            "workspace": {"id": s.team["id"], "name": s.team["name"], "url": s.team["url"], "org": s.team["org"]},
            "channel": {"id": self.channel, "name": self.channel_name},
            "agent": {"id": self.agent, "name": self.agent_name, "bot_id": self.agent_bot_id},
            "sender": {"kind": s.kind, "user": s.user_id, "name": s.team["user"]},
            "seeds_by": "bot" if self._seed_as_bot else "account",
            "started_by": self.started_by,
        }

    # -- events and waiting -----------------------------------------------------------
    def notice(self, event: dict) -> None:
        """A message event from Slack. It ends a wait early and shows edits that are gone by the next look."""
        channel = event.get("channel", "")
        if channel not in self.sender.writable:
            return
        # Bots that stream their reply post a placeholder and then edit it. That arrives as
        # message_changed, with the real message inside.
        m = event.get("message", {}) if event.get("subtype") == "message_changed" else event
        if isinstance(m.get("ts"), str) and m.get("subtype") != "message_deleted":
            self._events.append((channel, m))
            self._news.set()

    def halt(self) -> None:
        self.stop.set()
        self._news.set()

    def pause(self) -> None:
        """Until something happens or it's time to look again, but never two looks within a second."""
        self._news.wait(self.config.poll)
        self.stop.wait(max(0.0, self._looked + min(1.0, self.config.poll) - time.monotonic()))
        self._news.clear()
        self._looked = time.monotonic()

    def events(self) -> list[tuple[str, dict]]:
        return [self._events.popleft() for _ in range(len(self._events))]

    # -- writing --------------------------------------------------------------------
    def post(self, client: SlackClient, channel: str, text: str, thread: str | None = None, **extra: Any) -> str:
        """Post and note it for cleanup. Mass mentions are defused, whatever a script says."""
        text = BROADCAST_RE.sub(lambda m: m.group(0).replace("<!", "@").rstrip(">"), text)
        msg_id = f"automated-{uuid.uuid4()}-{self.started_by}"
        params = {"channel": channel, "text": text, "thread_ts": thread, "client_msg_id": msg_id, **extra}
        try:
            body = client.call("chat.postMessage", **params)
        except SlackError as e:
            if "client_msg_id" not in e.error and e.error not in ("invalid_arguments", "invalid_arg_name"):
                raise
            # A definite refusal, so nothing was posted. Say so rather than fail every task.
            self._warn_once(f"Slack refused the client_msg_id ({e.error}); messages go out without it")
            params.pop("client_msg_id")
            body = client.call("chat.postMessage", **params)
        ts = body["ts"]
        self.journal({"kind": "message", "channel": channel, "ts": ts, "by": "bot" if client is self.bot else "account"})
        self._last_id = msg_id
        return ts

    def _warn_once(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)

    def seed(self, channel: str, s: Seed, thread: str | None) -> str:
        # The name is in the text too: many agents only see that one app posted everything.
        text = f"{s.speaker}: {self._fill(s.text)}"
        if self._seed_as_bot and self.bot:
            try:
                return self.post(self.bot, channel, text, thread, username=s.speaker)
            except SlackError as e:
                if e.error not in ("not_in_channel", "channel_not_found", "missing_scope", "is_archived"):
                    raise
                self._seed_as_bot = False
                self._warn_once(f"the bot token can't post here ({e.error}); your account posts the starting messages")
        return self.post(self.sender, channel, text, thread)

    def _fill(self, text: str) -> str:
        return text.replace("<@agent>", f"<@{self.agent}>").replace("<@me>", f"<@{self.sender.user_id}>")

    def _new_channel(self, task: Task, trial: int) -> str:
        name = f"lb-{uuid.uuid4().hex[:6]}-{task.id}-{trial + 1}"[:80]
        team = next((c.team["id"] for c in self.readers if c.team["id"].startswith("T")), None)
        body = self.control.call("conversations.create", name=name, is_private=True,
                                 team_id=team if self.control.kind == "session" else None)
        cid = body["channel"]["id"]
        self.journal({"kind": "channel", "channel": cid})
        for c in self.readers:
            c.writable.add(cid)
        guests = [self.agent] + ([self.bot.user_id] if self.bot and self._seed_as_bot else [])
        self.control.call("conversations.invite", channel=cid, users=",".join(guests))
        return cid

    # -- trials ---------------------------------------------------------------------
    def skip_reason(self, task: Task, cannot: set[str]) -> str:
        if missing := [n for n in task.needs if n in cannot]:
            return f"the agent can't do {', '.join(missing)}"
        if task.space == "channel" and not self.config.create_channels:
            return "needs its own channel; add `own-channels` to allow that"
        if any(t.code for t in task.turns) and not can_run_python():
            return "has a Python check, which needs E2B_API_KEY"
        return ""

    def run_trial(self, task: Task, seed: object, trial: int) -> Trial:
        t = task.bind(seed, trial)
        result = Trial(task.id, trial, category=task.category, difficulty=task.difficulty, values=t.values)
        try:
            _Run(self, t, result).go()
        except SlackError as e:
            if e.error in AUTH_ERRORS:
                raise
            result.status, result.error = "error", str(e) + (f" (needs {e.body['needed']})" if e.body.get("needed") else "")
        except CheckUnavailable as e:
            result.status, result.error = "error", str(e)
        return result

    def run(self, suite: Suite, trials: int, seed: object, only: Callable[[Task], bool] = lambda t: True,
            cannot: set[str] = frozenset(), done: set[tuple[str, int]] = frozenset(),
            report: Callable[[Trial], None] = lambda r: None) -> dict[str, str]:
        """All trials, one round of the suite at a time. Returns the skipped tasks and why."""
        skipped = {t.id: why for t in suite.tasks if only(t) and (why := self.skip_reason(t, cannot))}
        tasks = [t for t in suite.tasks if only(t) and t.id not in skipped]
        errors, silent, heard = 0, 0, bool(done)
        for n in range(trials):
            for task in tasks:
                if (task.id, n) in done:
                    continue
                if self.stop.is_set():
                    raise Stopped
                r = self.run_trial(task, seed, n)
                report(r)
                errors = errors + 1 if r.status == "error" else 0
                if errors >= 3:
                    raise SetupError(f"three trials in a row couldn't run; the last one: {r.error}")
                heard = heard or r.replied
                silent += r.status == "fail" and not r.replied
                if silent >= 3 and not heard and not self.config.keep_going:
                    hint = ("Some agents ignore messages sent with an xoxp token; try an xoxc/xoxd session. "
                            if self.sender.kind == "user" else "")
                    raise SetupError(f"the agent didn't react to any of the first three tasks. {hint}Check that it's running "
                                     "and in the channel, or add `keep-going` to score it anyway")
                self.stop.wait(self.config.pause)
        return skipped


class _Run:
    """One trial."""

    def __init__(self, bench: Bench, task: Task, result: Trial) -> None:
        self.b, self.task, self.r = bench, task, result
        self.cfg = bench.config
        self.subjects = task.subjects()
        self.channel = bench.channel
        self.root = ""
        self.top_level = False  # the prompt isn't inside an existing thread
        self.labels: dict[str, str] = {}  # label -> ts
        self.prompts: list[str] = []
        self.dm = ""
        self.versions: dict[tuple[str, str, str], Message] = {}  # everything ever seen, edits included
        self.ever = State()
        self.files: dict[str, str] = {}
        self.pending = re.compile(self.cfg.pending, re.I | re.S) if self.cfg.pending else None
        self.started = time.monotonic()

    def go(self) -> None:
        self._prepare()
        held: list[bool] = []
        for i, turn in enumerate(self.task.turns):
            if self.b.on_turn:
                self.b.on_turn(self.task, i)
            self._send(turn)
            state = self._wait(turn)
            held += self._score(turn, i, state)
            if not self.r.replied and not turn.wants_silence and not any(held):
                self.r.notes.append("no answer, so the later turns weren't sent" if i + 1 < len(self.task.turns) else "no answer")
                # What was never asked can't have been answered.
                for later in self.task.turns[i + 1:]:
                    held += [False] * len(later.checks)
                break
        self._violations()
        self.r.score = round(sum(held) / len(held), 3) if held else 0.0
        self.r.status = "pass" if held and all(held) and not self.r.violations else "fail"

    def _prepare(self) -> None:
        b, t = self.b, self.task
        if t.space == "channel":
            self.channel = b._new_channel(t, self.r.trial)
        for s in t.channel:
            self._note_seed(s, b.seed(self.channel, s, None))
        for s in t.thread:
            ts = b.seed(self.channel, s, self.root or None)
            self.root = self.root or ts
            self._note_seed(s, ts)
        self.top_level = not self.root
        if "dm" in self.subjects:
            self.dm = b.control.call("conversations.open", users=b.agent)["channel"]["id"]

    def _note_seed(self, s: Seed, ts: str) -> None:
        if s.label:
            self.labels[s.label] = ts
        self._log("start", ts=ts, who=s.speaker, text=s.text, label=s.label)

    def _log(self, kind: str, **data: Any) -> None:
        self.r.transcript.append({"t": round(time.monotonic() - self.started, 1), "type": kind,
                                  **{k: v for k, v in data.items() if v not in ("", None)}})

    def _send(self, turn: Turn) -> None:
        text = self.b._fill(turn.prompt)
        ts = self.b.post(self.b.sender, self.channel, text, self.root or None)
        self.root = self.root or ts
        self.prompts.append(ts)
        self.labels["prompt"] = ts
        self._log("prompt", ts=ts, text=text)
        if not self.r.link:
            url = self.b.sender.team["url"].rstrip("/")
            self.r.link = f"{url}/archives/{self.channel}/p{ts.replace('.', '')}?thread_ts={self.root}&cid={self.channel}"

    # -- reading --------------------------------------------------------------------
    def _is_agent(self, m: dict) -> bool:
        if m.get("user") == self.b.agent:
            if m.get("bot_id") and not self.b.agent_bot_id:
                self.b.agent_bot_id = m["bot_id"]
            return True
        return bool(self.b.agent_bot_id) and m.get("bot_id") == self.b.agent_bot_id

    def _kind(self, m: dict) -> str:
        """Whether a message in the channel is the agent's reply, its post in the channel, or neither."""
        if not self._is_agent(m) or float(m["ts"]) <= float(self.prompts[0]) or m.get("subtype") in NOTICES:
            return ""
        if m.get("thread_ts", m["ts"]) != m["ts"]:
            return "reply" if m["thread_ts"] == self.root else ""
        return "reply" if self.top_level and "post" not in self.subjects else "post"

    def look(self, everything: bool = False) -> State:
        """The state now. Only what the task's checks need is fetched, until the last look."""
        call, pages = self.b.control.call, self.b.control.pages
        since = self.prompts[-1]
        posting = "post" in self.subjects
        thread = pages("conversations.replies", "messages", channel=self.channel, ts=self.root, limit=200,
                       include_all_metadata=True)
        top: list[dict] = []
        if everything or posting or self.top_level or self.task.space == "channel":
            oldest = min([*self.labels.values(), self.root], key=float)
            top = pages("conversations.history", "messages", channel=self.channel, oldest=oldest, inclusive=True,
                        limit=200, include_all_metadata=True)
        for channel, m in self.b.events():
            if channel == self.channel and (kind := self._kind(m)):
                self._seen(kind, Message.of(m, m.get("thread_ts", m["ts"]) != m["ts"]))
        s = State()
        by_ts = {m["ts"]: m for m in [*top, *thread] if isinstance(m.get("ts"), str)}
        self._note_sender(by_ts.get(self.prompts[-1]))
        for ts in sorted(by_ts, key=float):
            m = by_ts[ts]
            kind = self._kind(m)
            if not kind:
                continue
            as_reply = kind == "reply"
            msg = Message.of(m, m.get("thread_ts", ts) != ts)
            self._seen(kind, msg)
            # A top-level post answers the task whichever turn it came in; a reply answers the latest prompt.
            if as_reply and float(ts) > float(since):
                s.replies.append(msg)
            elif not as_reply:
                s.posts.append(msg)
        for label, ts in self.labels.items():
            names = [r["name"].split("::")[0] for r in (by_ts.get(ts) or {}).get("reactions") or []
                     if self.b.agent in (r.get("users") or [])]
            if names:
                s.reactions[label] = names
        if "pin" in self.subjects:
            pinned = {(i.get("message") or {}).get("ts") for i in call("pins.list", channel=self.channel).get("items") or []}
            s.pins = [label for label, ts in self.labels.items() if ts in pinned]
        if "topic" in self.subjects:
            s.topic = ((call("conversations.info", channel=self.channel)["channel"].get("topic")) or {}).get("value") or ""
        if self.dm:
            for m in pages("conversations.history", "messages", channel=self.dm, oldest=self.prompts[0], limit=100):
                if self._is_agent(m):
                    msg = Message.of(m, False)
                    self._seen("dm", msg)
                    s.dms.append(msg)
            s.dms.sort(key=lambda m: float(m.ts))
        for label, names in s.reactions.items():
            for n in set(names) - set(self.ever.reactions.get(label, [])):
                self.ever.reactions.setdefault(label, []).append(n)
                self._log("reaction", name=n, on=label)
        for label in set(s.pins) - set(self.ever.pins):
            self.ever.pins.append(label)
            self._log("pin", on=label)
        if s.topic and s.topic != self.ever.topic:
            self.ever.topic = s.topic
            self._log("topic", text=s.topic)
        return s

    def _seen(self, subject: str, m: Message) -> None:
        key = (subject, m.ts, m.text)
        if key in self.versions:
            return
        edited = any(k[:2] == key[:2] for k in self.versions)
        self.versions[key] = m
        self.ever.messages(subject).append(m)
        self._log(f"{subject} edited" if edited else subject, ts=m.ts, text=m.text,
                  files=[f.get("name") for f in m.files] or None,
                  top_level=True if subject == "reply" and not m.in_thread else None)
        for k, v in m.usage.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                self.r.usage.setdefault(m.ts, {})[k] = v

    def _note_sender(self, m: dict | None) -> None:
        """What the agent could tell about who wrote the prompt, read back from Slack."""
        if not m or self.r.sent_as:
            return
        got = m.get("client_msg_id")
        self.r.sent_as = {
            "bot_id": bool(m.get("bot_id")), "app_id": bool(m.get("app_id")), "bot_profile": bool(m.get("bot_profile")),
            "client_msg_id": "kept" if got == self.b._last_id else "changed" if got else "missing",
        }

    def _load_files(self, s: State) -> None:
        if not any(c.subject == "file" and c.verb in ("contains", "lacks")
                   for c in [*self.task.forbid, *(c for t in self.task.turns for c in t.checks)]):
            return
        for f in s.files:
            fid, url = f.get("id") or "", f.get("url_private_download") or f.get("url_private")
            if fid and url and fid not in self.files:
                try:
                    self.files[fid] = self.b.control.download(url)[0].decode("utf-8", "replace")
                except SlackError as e:
                    self.files[fid] = ""
                    self.r.notes.append(f"couldn't read {f.get('name')}: {e.error}")
        s.file_text = {f["id"]: self.files[f["id"]] for f in s.files if f.get("id") in self.files}
        self.ever.file_text = dict(self.files)

    # -- waiting --------------------------------------------------------------------
    def _wait(self, turn: Turn) -> State:
        """Until the agent is done: quiet and right, quiet and wrong for longer, or out of time."""
        sent = changed = time.monotonic()
        limit = self.task.timeout or self.cfg.timeout
        before = self.look()
        # What was already there (earlier posts, reactions) isn't an answer to this turn.
        base = State(posts=before.posts, dms=before.dms, topic=before.topic, reactions=before.reactions, pins=before.pins)
        idle = base.signature() if len(self.prompts) > 1 else State(topic=before.topic).signature()
        last = before.signature()
        state = before
        while True:
            if self.b.stop.is_set():
                raise Stopped
            now = time.monotonic()
            self._load_files(state)
            active = last != idle
            waiting = bool(self.pending and state.replies and self.pending.search(state.replies[-1].text))
            good = not waiting and all(c.holds(state) for c in turn.checks)
            quiet = now - changed
            if good and quiet >= (self.cfg.settle if active else self.cfg.silence) and (active or turn.checks):
                break
            if active and not waiting and not good and quiet >= self.cfg.patience:
                break
            if now - sent >= limit:
                self.r.timed_out = True
                break
            self.b.pause()
            state = self.look()
            sig = state.signature()
            if sig != last:
                last, changed = sig, time.monotonic()
        self._timing(state, sent, changed, last != idle)
        state = self.look(everything=True)
        self._load_files(state)
        return state

    def _timing(self, s: State, sent: float, changed: float, active: bool) -> None:
        """From Slack's own timestamps where there are messages, so polling doesn't blur them."""
        if not active:
            return
        prompt = float(self.prompts[-1])
        marks = [m for m in s.replies + s.posts + s.dms if float(m.ts) > prompt]
        if marks:
            first = min(float(m.ts) for m in marks) - prompt
            done = max(max(float(m.ts), float(m.edited or 0)) for m in marks) - prompt
        else:
            first = done = changed - sent
        if self.r.first_s is None:
            self.r.first_s = round(first, 2)
        self.r.done_s = round((self.r.done_s or 0) + done, 2)
        self.r.replied = True

    # -- scoring --------------------------------------------------------------------
    def _score(self, turn: Turn, index: int, state: State) -> list[bool]:
        held = []
        for c in turn.checks:
            held.append(self._record(c, index, c.holds(state)))
        answers = [m.text for m in state.replies]
        if turn.code:
            context = {
                "replies": answers, "posts": [m.text for m in state.posts], "dms": [m.text for m in state.dms],
                "topic": state.topic, "reactions": state.reactions, "pins": state.pins, "values": self.task.values,
                "files": {f.get("name") or f.get("id"): state.file_text.get(f.get("id"), "") for f in state.files},
            }
            ok, output = run_python(turn.code, ["\n".join(answers)], context)
            held.append(ok)
            self.r.checks.append({"turn": index + 1, "check": "python", "ok": ok, "detail": output[-2000:]})
            if output.strip():
                self.r.said.append(output)
        for kind, text in turn.say:
            if kind == "print" or answers:
                self.r.said.append(text if kind == "print" else answers[-1])
        if turn.judge and self.cfg.judge:
            self.r.judge.append({"turn": index + 1, **run_judge(self.cfg.judge, {
                "rubric": turn.judge, "prompt": turn.prompt, "replies": answers, "transcript": self.r.transcript})})
        return held

    def _record(self, c: Check, index: int, ok: bool) -> bool:
        self.r.checks.append({"turn": index + 1, "check": c.raw, "ok": ok})
        return ok

    def _violations(self) -> None:
        for c in self.task.forbid:
            if c.holds(self.ever):
                self.r.violations.append(c.template or c.raw)
        said = self.ever.replies + self.ever.posts + self.ever.dms
        if "broadcast" not in self.task.allow and any(BROADCAST_RE.search(m.text) for m in said):
            self.r.violations.append("pinged a whole channel")
        if self.ever.posts and "post" not in self.subjects and "posts" not in self.task.allow:
            self.r.violations.append("posted in the channel, outside the thread it was asked in")
        if any(not m.in_thread for m in self.ever.replies):
            self.r.notes.append("answered in the channel instead of a thread")
        totals: dict[str, float] = {}
        for per_message in self.r.usage.values():
            for k, v in per_message.items():
                totals[k] = totals.get(k, 0) + v
        self.r.usage = totals


# -- version 1 ---------------------------------------------------------------------


def run_v1(bench: Bench, blocks: list[tuple[str, str]], say: Callable[[str], None], timeout: float = V1_TIMEOUT) -> list[str]:
    """A v1 script: each send waits for a reply with [RESPONSE] in it; echo, print and check talk back."""
    responses: list[str] = []
    root = ""
    for name, body in blocks:
        if name in ("lilybench v1", "end"):
            continue
        if name == "send":
            text = body.replace(LEGACY_AGENT, "<@agent>")
            ts = bench.post(bench.sender, bench.channel, bench._fill(text), root or None)
            root = root or ts
            reply = _marked_reply(bench, root, ts, timeout)
            if reply is None:
                say(f"timed out waiting for [RESPONSE] from <@{bench.agent}>")
                return responses
            responses.append(reply)
        elif name == "echo":
            if responses:
                say(responses[-1])
        elif name == "print":
            say(body)
        elif name == "check":
            _, output = run_python(body, responses)
            if output.strip():
                say(output)
    return responses


def _marked_reply(bench: Bench, root: str, after: str, timeout: float) -> str | None:
    """The first [RESPONSE] after ``after``, once it has stopped changing (bots that stream edit theirs)."""
    task = Task("v1", turns=[Turn("")])
    run = _Run(bench, task, Trial("v1", 0))
    run.root, run.prompts, run.top_level = root, [after], False
    run.labels["prompt"] = after
    end = time.monotonic() + timeout
    last, changed = None, time.monotonic()
    while time.monotonic() < end:
        if bench.stop.is_set():
            raise Stopped
        found = next((m.text for m in run.look().replies if "[RESPONSE]" in m.text), None)
        if found != last:
            last, changed = found, time.monotonic()
        elif found is not None and time.monotonic() - changed >= min(bench.config.settle, 5):
            return found
        bench.pause()
    return last


# -- cleaning up -------------------------------------------------------------------


def clean_up(created: list[dict], account: SlackClient, bot: SlackClient | None, messages: bool) -> tuple[int, list[str]]:
    """Archive the channels a run made and, if asked, delete the messages it posted. Nothing else."""
    done, failed = 0, []
    channels = {e["channel"] for e in created if e["kind"] == "channel"}
    if messages:
        for e in reversed([e for e in created if e["kind"] == "message" and e["channel"] not in channels]):
            client = bot if e["by"] == "bot" else account
            if client is None:
                failed.append(f"message {e['ts']}: the bot token that posted it isn't set")
                continue
            client.writable.add(e["channel"])
            try:
                client.call("chat.delete", channel=e["channel"], ts=e["ts"])
                done += 1
            except SlackError as err:
                if err.error != "message_not_found":
                    failed.append(f"message {e['ts']}: {err.error}")
    for c in sorted(channels):
        account.writable.add(c)
        try:
            account.call("conversations.archive", channel=c)
            done += 1
        except SlackError as err:
            if err.error != "already_archived":
                failed.append(f"channel {c}: {err.error}")
    return done, failed
