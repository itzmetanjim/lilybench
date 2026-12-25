"""The Slack bot: mention it with an agent and a script, and it runs the benchmark there.

    @lilybench @agent core x3
    @lilybench @agent <canvas, file or https link>
    @lilybench stop
"""

from __future__ import annotations

import logging
import os
import re
import threading
from pathlib import Path

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from . import job
from .canvas import fetch_script
from .report import headline, render, sender_notes, summarize
from .runner import Bench, Config, run_v1
from .script import MENTION_RE, parse_blocks, parse_suite, version_of
from .slack import SlackClient, load_credentials, redact

log = logging.getLogger("lilybench")
USAGE = ("mention me with a target bot and a canvas/file id, a link or a built-in suite: `@lilybench @agent core x3`. "
         "`@lilybench stop` stops the run in this channel")
MAX_TRIALS = 20


class Benchmarks:
    """The runs in progress: one per channel, since two would see each other's messages."""

    def __init__(self, client, config: Config, out: Path, base_url: str | None = None) -> None:
        self.client, self.config, self.out, self.base_url = client, config, out, base_url
        self.creds = load_credentials()
        self.allowed = set(re.findall(r"[UW][A-Z0-9]+", os.environ.get("LILYBENCH_ALLOWED_USERS", "")))
        self.running: dict[str, Bench | None] = {}
        self.lock = threading.Lock()

    def handle(self, event: dict) -> threading.Thread | None:
        # A mention inside a canvas comment comes from a file ("F…"), which has no thread to work in.
        if event.get("bot_id") or event["channel"].startswith("F"):
            return None
        channel, thread, user = event["channel"], event.get("thread_ts", event["ts"]), event.get("user", "")

        def say(text: str) -> None:
            text = redact(text, job.hidden(self.creds)).replace("<!", "&lt;!")
            self.client.chat_postMessage(channel=channel, thread_ts=thread, text=text[:39000])

        if self.allowed and user not in self.allowed:
            say("you're not on the list of people who can start a benchmark here")
            return None
        words = MENTION_RE.sub("", event["text"], count=1).split()
        if words == ["stop"]:
            bench = self.running.get(channel)
            if bench:
                bench.stop.set()
            say("stopping…" if bench else "nothing is running here")
            return None
        if not words:
            say(USAGE)
            return None
        match = MENTION_RE.match(words[0])
        agent, rest = match.group(1) if match else words[0], words[1:]
        trials = 1
        if rest and (m := re.fullmatch(r"x(\d+)", rest[-1])):
            trials = max(1, min(int(m.group(1)), MAX_TRIALS))
            rest.pop()
        if len(rest) != 1:
            say(USAGE)
            return None
        with self.lock:
            if channel in self.running:
                say("a benchmark is already running in this channel; `@lilybench stop` stops it")
                return None
            self.running[channel] = None
        t = threading.Thread(target=self._run, args=(channel, user, agent, rest[0], trials, say), daemon=True)
        t.start()
        return t

    def _run(self, channel: str, user: str, agent: str, source: str, trials: int, say) -> None:
        try:
            reader = SlackClient(self.creds["bot"], self.base_url)
            blocks = parse_blocks(text := fetch_script(source, reader))
            version = version_of(blocks)
            suite = parse_suite(text) if version == 2 else None
            bench = Bench(self.creds, agent, channel, self.config, started_by=user, base_url=self.base_url).connect()
            self.running[channel] = bench
            for w in bench.warnings:
                say(f"heads up: {w}")
            if suite is None:
                run_v1(bench, blocks, say)
                return
            say(f"running {suite.name} on {bench.agent_name or bench.agent}, {trials} trial{'s' if trials > 1 else ''} per task, "
                f"messages sent with the {bench.sender.kind} token")
            run = job.start(bench, suite, self.out, trials=trials, seed=job.new_seed(), source=source)
            job.execute(run, bench, suite)
            results = run.trials
            s = summarize(results)
            say("\n".join([f"*{run.meta['status']}*", *headline(run.meta, s), *sender_notes(run.meta, s)]))
            bad = [t for t in results if t["status"] != "pass"]
            if bad:
                say("\n".join(f"• {t['task']}: {t['error'] or '; '.join(t['violations'] + [c['check'] for c in t['checks'] if not c['ok']])}"
                              + (f" <{t['link']}|see it>" if t["link"] else "") for t in bad[:40]))
            (run.path / "report.md").write_text(redact(render(run.meta, results, md=True), job.hidden(self.creds)) + "\n", "utf-8")
            log.info("saved %s", run.path)
        except Exception as e:  # the person asking should hear about anything that went wrong
            log.warning("run failed: %s", redact(f"{type(e).__name__}: {e}", job.hidden(self.creds)))
            say(f"couldn't finish: {e}")
        finally:
            self.running.pop(channel, None)


def build(config: Config, out: Path) -> tuple[App, Benchmarks]:
    app = App(token=os.environ["SLACK_BOT_TOKEN"])
    benchmarks = Benchmarks(app.client, config, out)

    @app.event("app_mention")
    def handle_app_mention(event, ack):
        ack()
        benchmarks.handle(event)

    @app.event("message")
    def ignore_message(ack):
        ack()  # replies are read with the Web API; this only keeps Bolt quiet about unhandled events

    return app, benchmarks


def serve(config: Config, out: Path) -> None:
    missing = [n for n in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN") if not os.environ.get(n)]
    if missing:
        raise ValueError(f"the bot needs {' and '.join(missing)}")
    app, _ = build(config, out)
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()
