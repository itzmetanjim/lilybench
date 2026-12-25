"""What the bot does when it's mentioned. HELP below is the whole list."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from html import unescape
from pathlib import Path

from slack_sdk import WebClient

from . import job
from .canvas import builtin_suites, fetch_script
from .place import check_place, read_channel
from .report import compare, many, name_of, pct, render, summarize, transcript
from .runner import Bench, Config, Trial, clean_up, run_v1
from .script import MENTION_RE, NEEDS, ScriptError, Suite, parse_blocks, parse_suite, read_blocks, v1_problems, version_of
from .slack import SlackClient, SlackError, load_credentials, redact
from .store import Run
from .validate import validate

log = logging.getLogger("lilybench")
MAX_TRIALS = 20
INVALID = "this script isn't valid, so it can't run:\n"
MAX_PARALLEL = 10
WORD_RE = re.compile(r'(?:<[^>]*>|"[^"]*"|[^\s"<])+')
TIMES = ("timeout", "settle", "patience", "silence", "poll", "judge-timeout")
HELP = """*Benchmark an agent in this channel*
`@lilybench @agent core`  run the built-in tasks once
`@lilybench @agent core x3`  three times each
`@lilybench @agent core safety pin-decision`  only these categories or tasks
`@lilybench @agent <canvas, file or link>`  run your own script

*Afterwards*
`runs`  the runs in this channel
`results`, `results RUN`  a run's results again (RUN is its ID or label)
`transcript TASK`, `transcript RUN TASK 2`  what was said in a trial
`compare RUN RUN`  the second against the first
`resume RUN`  finish a stopped run
`cleanup RUN`  delete the messages it posted

*Also*
`validate <canvas, file or link>`  find mistakes in a script and try out its solutions, without asking any agent
`stop`  stop what's running in this channel
`tasks`, `tasks <canvas, file or link>`  list the tasks in a script
`doctor`  test which of your tokens agents will take for a person

*After the script you can add*
`label=new-prompt`  a name for the run
`channel=#other`  ask the agent in another channel. I have to be in both, and that channel's description has to have `[!LILYBENCH_ALLOW_FROM_CHANNEL THIS_CHANNEL]` or `[!LILYBENCH_ALLOW_FROM_ALL_CHANNELS]` in it
`parallel=4`  up to four tasks at a time. Ones that check channel posts or DMs still run alone
`seed=7`  the same tasks as another run with that seed
`skip=pins,files`  leave out what the agent has no tools for (""" + ", ".join(NEEDS) + """)
`own-channels`  also run tasks that need a new private channel; it's archived afterwards
`sender=user` or `sender=session`  which token asks
`pending=^thinking`  a placeholder reply that isn't an answer yet
`timeout=180` `patience=45` `settle=8` `silence=20` `poll=3` `judge-timeout=300`  waiting times in seconds
`keep-going`  score an agent even if it never answers"""


class Benchmarks:
    def __init__(self, client: WebClient, runs: Path, base_config: Config | None = None) -> None:
        self.client, self.runs = client, runs
        self.creds = load_credentials()
        self.hide = job.hidden(self.creds)
        self.allowed = set(re.findall(r"[UW][A-Z0-9]+", os.environ.get("LILYBENCH_ALLOWED_USERS", "")))
        self.config = base_config or Config()
        self.active: list[Bench] = []
        self.scoring: set[str] = set()  # channels whose agent is in a v2 run; two would see each other's messages
        self.lock = threading.Lock()

    # -- events ---------------------------------------------------------------------
    def notice(self, event: dict) -> None:
        for bench in list(self.active):
            bench.notice(event)

    def handle(self, event: dict) -> threading.Thread | None:
        # canvases are file objects, not channels: their ids start with "F". A mention inside
        # a canvas comment doesn't fit our thread-based model, so stay silent there.
        if event.get("bot_id") or event["channel"].startswith("F"):
            return None
        ask = Ask(self, event)
        t = threading.Thread(target=ask.answer, daemon=True)
        t.start()
        return t


class Ask:
    """One mention of the bot."""

    def __init__(self, home: Benchmarks, event: dict) -> None:
        self.home = home
        self.channel, self.user = event["channel"], event.get("user", "")
        self.thread = event.get("thread_ts", event["ts"])
        text = MENTION_RE.sub("", event["text"].translate(str.maketrans("“”\u00a0", '"" ')), count=1)
        self.words = [w if w.startswith("<") else unescape(w).replace('"', "") for w in WORD_RE.findall(text)]

    # -- talking --------------------------------------------------------------------
    def _clean(self, text: str, mentions: bool = False) -> str:
        text = redact(text, self.home.hide).replace("<!", "&lt;!")
        # Naming the agent with a real mention would wake it up.
        return text if mentions else text.replace("<@", "&lt;@")

    def say(self, text: str, mentions: bool = False) -> str:
        """Post in the thread the bot was asked in, in pieces if it's long."""
        ts = ""
        for piece in split(self._clean(text, mentions)):
            ts = self.home.client.chat_postMessage(channel=self.channel, thread_ts=self.thread, text=piece, unfurl_links=False)["ts"]
        return ts

    def answer(self) -> None:
        try:
            self._answer()
        except Exception as e:  # whoever asked should hear about anything that went wrong
            log.warning("%s", redact(f"{type(e).__name__}: {e}", self.home.hide))
            expected = isinstance(e, (ValueError, RuntimeError, SlackError))
            self.say(str(e) if expected else f"something went wrong: {type(e).__name__}: {e}")

    def _answer(self) -> None:
        if self.home.allowed and self.user not in self.home.allowed:
            self.say("you're not on the list of people who can use me here")
            return
        if not self.words:
            self.say("mention me with a target bot's user id and a canvas/file id/URL containing the benchmark script, "
                     "or `core` for the built-in one. `help` shows everything I can do")
            return
        first, *rest = self.words
        command = getattr(self, f"do_{first.lower()}", None)
        if command:
            command(rest)
            return
        match = MENTION_RE.match(first)
        if not match and not re.fullmatch(r"[UW][A-Z0-9]{5,}", first):
            raise ValueError(f"I don't know `{first}`. `help` shows everything I can do")
        if not rest:
            raise ValueError("give me a second argument: `core`, a canvas file id/link or a URL with the benchmark script")
        self.benchmark(match.group(1) if match else first, rest[0], rest[1:])

    # -- running --------------------------------------------------------------------
    def _script(self, source: str) -> str:
        try:
            return fetch_script(source, SlackClient(self.home.creds["bot"]))
        except Exception as e:
            raise ValueError(f"couldn't read the script: {e}") from None

    @staticmethod
    def _suite(text: str, source: str = "") -> Suite:
        try:
            return parse_suite(text, source if source in builtin_suites() else "script")
        except ScriptError as e:
            raise ValueError(f"{INVALID}{e}") from None

    def do_validate(self, words: list[str]) -> None:
        if len(words) != 1:
            raise ValueError("which script? `validate <canvas, file or link>`")
        self.say(validate(self._script(words[0]), words[0] if words[0] in builtin_suites() else "script").text())

    def benchmark(self, agent: str, source: str, options: list[str]) -> None:
        channel, options = read_channel(options)
        channel = channel or self.channel
        text = self._script(source)
        blocks = parse_blocks(text)
        try:
            version = version_of(blocks)
        except ScriptError as e:
            raise ValueError(f"that doesn't look like a lilybench script ({e}). here's exactly what I tried to run:\n"
                             f"```\n{text}\n```") from None
        if version == 1:
            if problems := v1_problems(read_blocks(text)):
                raise ValueError(f"{INVALID}{ScriptError.of(problems)}")
            self._may_run_in(channel)
            with self._working(agent, channel, self.home.config) as bench:
                self._check_judges(bench, [body for name, body in blocks if name.startswith("ai_judge")])
                self.say(f"Starting example benchmark{f' in {bench.here}' if bench.elsewhere else ''}...")
                if any(o.startswith("parallel") for o in options):
                    self.say("a v1 script is one conversation, so `parallel` does nothing here")
                run_v1(bench, blocks, lambda said: self.say(said, mentions=True))
            return
        suite = self._suite(text, source)
        config, extra = read_options(options, self.home.config, suite)
        self._may_run_in(channel)
        with self._scoring(channel), self._working(agent, channel, config) as bench:
            if not (tasks := job.tasks_to_run(bench, suite, extra["only"], extra["cannot"])):
                raise ValueError("none of those tasks can run here. `tasks` shows what each one needs")
            self._check_judges(bench, [j for t in tasks for n in t.turns for j in n.judges])
            run = job.start(bench, suite, self.home.runs, source=source, **extra)
            self._go(run, bench, suite)

    def _may_run_in(self, channel: str) -> None:
        if channel != self.channel:
            check_place(SlackClient(self.home.creds["bot"]).login(), self.channel, channel)

    @staticmethod
    def _check_judges(bench: Bench, judges: list[str]) -> None:
        if away := bench.missing_judges(judges):
            raise ValueError(f"{', '.join(away)} should judge but isn't in {bench.here}. invite it first")

    def do_resume(self, words: list[str]) -> None:
        run = self._find(words)
        if run.meta["status"] == "finished" and not any(t["status"] == "error" for t in run.trials):
            raise ValueError(f"run `{run.meta['id']}` is already finished")
        suite = self._suite(self._script(run.meta["source"]))
        if suite.digest != run.meta["suite"]["digest"]:
            raise ValueError("the script has changed since that run, so start a new one")
        m = run.meta
        channel = m["setup"]["channel"]["id"]
        self._may_run_in(channel)
        with self._scoring(channel), self._working(m["setup"]["agent"]["id"], channel, Config.load(m["config"])) as bench:
            tasks = job.tasks_to_run(bench, suite, m["only"], m["cannot"])
            self._check_judges(bench, [j for t in tasks for n in t.turns for j in n.judges])
            self._go(run, bench, suite)

    @contextmanager
    def _scoring(self, channel: str) -> Iterator[None]:
        with self.home.lock:
            if channel in self.home.scoring:
                raise ValueError("a benchmark is already running in this channel. `stop` stops it" if channel == self.channel
                                 else f"a benchmark is already running in <#{channel}>. `stop` there stops it")
            self.home.scoring.add(channel)
        try:
            yield
        finally:
            self.home.scoring.discard(channel)

    @contextmanager
    def _working(self, agent: str, channel: str, config: Config) -> Iterator[Bench]:
        bench = Bench(self.home.creds, agent, channel, config, started_by=self.user, asked_in=self.channel).connect()
        self.home.active.append(bench)
        try:
            yield bench
        finally:
            self.home.active.remove(bench)

    def _go(self, run: Run, bench: Bench, suite: Suite) -> None:
        m = run.meta
        tasks = job.tasks_to_run(bench, suite, m["only"], m["cannot"])
        left = len(tasks) * m["trials"] - sum(t["status"] != "error" for t in run.trials)
        each = m["trials"] * sum(len(t.thread) + len(t.channel) + sum(1 + len(n.judges) for n in t.turns) for t in tasks)
        pace = ""
        if bench.config.parallel > 1:
            alone = sum(not bench.can_share(t) for t in tasks)
            pace = f"{bench.config.parallel} at a time" + (f" ({alone} of the tasks alone)" if alone else "") + ", "
        self.say("\n".join([
            f"Running {suite.name} on *{name_of(m)}*{f' in {bench.here}' if bench.elsewhere else ''}: {many(len(tasks), 'task')} x{m['trials']}, up to {many(each, 'message')}, {pace}asked with the "
            f"{bench.sender.kind} token. Run `{m['id']}`; `@lilybench stop` stops it.",
            *(f"Heads up: {w}" for w in bench.warnings)]))
        progress = Progress(self, left)

        def report(t: Trial) -> None:
            progress.add(t)
            for text in t.said:
                self.say(f"{t.task} #{t.trial + 1}: {text}")

        try:
            job.execute(run, bench, suite, report)
        finally:
            progress.finish(run.meta["status"])
        self._results(run)

    # -- the other commands ------------------------------------------------------------
    def _find(self, words: list[str]) -> Run:
        return Run.find(self.home.runs, self.channel, words[0] if words else "", self.home.hide)

    def _results(self, run: Run) -> None:
        for part in render(run.meta, run.trials):
            self.say(part)
        if run.meta["status"] != "finished":
            self.say(f"This run is {run.meta['status']}. `@lilybench resume {run.meta['id']}` finishes it")

    def do_help(self, words: list[str]) -> None:
        self.say(HELP.replace("THIS_CHANNEL", self.channel))

    def do_stop(self, words: list[str]) -> None:
        benches = [b for b in self.home.active if self.channel in (b.channel, b.asked_in)]
        for b in benches:
            b.halt()
        self.say("stopping…" if benches else "nothing is running here")

    def do_tasks(self, words: list[str]) -> None:
        source = words[0] if words else "core"
        suite = self._suite(self._script(source), source)
        lines = [f"*{suite.name} v{suite.version}*, {len(suite.tasks)} tasks"]
        for t in suite.tasks:
            needs = t.needs + (["own-channels"] if t.space == "channel" else [])
            ai = ", AI-judged" if any(n.judges for n in t.turns) else ""
            lines.append(f"• `{t.id}` ({t.category}, {t.difficulty}{ai}): {t.title}" + (f" [{', '.join(needs)}]" if needs else ""))
        self.say("\n".join(lines))

    def do_runs(self, words: list[str]) -> None:
        runs = Run.all(self.home.runs, self.channel)[:20]
        if not runs:
            raise ValueError("no runs in this channel yet")
        lines = []
        for r in runs:
            s = summarize(r.trials)
            rate = f"{pct(s['pass_rate'])} of {many(len(s['tasks']), 'task')} x{r.meta['trials']}" if s["trials"] else "no results"
            place = r.meta["setup"]["channel"]["id"]
            where = "" if place == self.channel else f" in <#{place}>"
            lines.append(f"• `{r.meta['id']}` {name_of(r.meta)} on {r.meta['suite']['name']}{where}, {r.meta['started']}: {rate}, "
                         f"seed {r.meta['seed']}" + ("" if r.meta["status"] == "finished" else f", {r.meta['status']}"))
        self.say("\n".join(lines))

    def do_results(self, words: list[str]) -> None:
        self._results(self._find(words))

    def do_transcript(self, words: list[str]) -> None:
        number = int(words.pop()) if len(words) > 1 and re.fullmatch(r"\d{1,2}", words[-1]) else None
        if not 1 <= len(words) <= 2:
            raise ValueError("which one? `transcript TASK`, or `transcript RUN TASK 2` for the second trial")
        run = self._find(words[:-1])
        trials = [t for t in run.trials if t["task"] == words[-1]]
        if number:
            trials = [t for t in trials if t["trial"] == number - 1]
        if not trials:
            raise ValueError(f"run `{run.meta['id']}` has no such trial of {words[-1]}")
        # Without a number, one that went wrong is the one worth reading.
        self.say(transcript(next((t for t in trials if t["status"] != "pass"), trials[0])))

    def do_compare(self, words: list[str]) -> None:
        if len(words) != 2:
            raise ValueError("which two? `compare RUN RUN`; `runs` lists them")
        a, b = self._find(words[:1]), self._find(words[1:])
        for part in compare((a.meta, a.trials), (b.meta, b.trials)):
            self.say(part)

    def do_cleanup(self, words: list[str]) -> None:
        if len(words) != 1:
            raise ValueError("which one? `cleanup RUN`; `runs` lists them")
        run = self._find(words)
        if run.meta["status"] == "running" and run.meta["setup"]["channel"]["id"] in self.home.scoring:
            raise ValueError("that run may still be going. `stop` it first")
        who = run.meta["setup"]["sender"]["user"]
        account = next((c for k in ("user", "session") if k in self.home.creds
                        and (c := SlackClient(self.home.creds[k]).login()).user_id == who), None)
        if account is None:
            raise ValueError("I no longer have a token for the account that posted those messages")
        done, failed = clean_up(run.created, account, SlackClient(self.home.creds["bot"]), messages=True)
        run.save(judge_thread="", judge_owes=False)
        self.say("\n".join([f"cleaned up {many(done, 'thing')} from run `{run.meta['id']}`", *(f"• left: {f}" for f in failed)]))

    def do_doctor(self, words: list[str]) -> None:
        kinds = [k for k in ("session", "user") if k in self.home.creds]
        if not kinds:
            raise ValueError("set SLACK_XOXC and SLACK_XOXD, or SLACK_USER_TOKEN")
        for kind in kinds:
            try:
                self.say(self._examine(SlackClient(self.home.creds[kind]).login()))
            except SlackError as e:
                self.say(f"*{kind} token*: {e}")

    def _examine(self, c: SlackClient) -> str:
        """Post a message, look at what an agent would see of it, and delete it."""
        c.writable.add(self.channel)
        ts = c.call("chat.postMessage", channel=self.channel, text="lilybench test message")["ts"]
        try:
            m = c.call("conversations.replies", channel=self.channel, ts=ts, limit=1)["messages"][0]
        finally:
            c.call("chat.delete", channel=self.channel, ts=ts)
        marks = [k for k in ("bot_id", "app_id", "bot_profile", "subtype") if m.get(k)]
        looks = (f"marked as an app's message ({', '.join(marks)}), so agents that skip those won't answer" if marks
                 else "looks like a person's message")
        return f"*{c.kind} token* ({c.team['user']}): {looks}"


class Progress:
    """One message, edited as the run goes on."""

    EVERY = 5.0

    def __init__(self, ask: Ask, total: int) -> None:
        self.ask, self.total, self.counts, self.last = ask, total, {"pass": 0, "fail": 0, "error": 0}, 0.0
        self.ts = ask.say(self._text())

    def _text(self) -> str:
        c = self.counts
        return f"{sum(c.values())}/{self.total} trials: {c['pass']} passed, {c['fail']} failed" + (
            f", {c['error']} couldn't run" if c["error"] else "")

    def add(self, t: Trial) -> None:
        self.counts[t.status] += 1
        if time.monotonic() - self.last >= self.EVERY:
            self.last = time.monotonic()
            self._show(f"{self._text()}. Last: {t.task} #{t.trial + 1}, {t.status}")

    def finish(self, status: str) -> None:
        self._show(f"{self._text()}. {status.capitalize()}")

    def _show(self, text: str) -> None:
        try:
            self.ask.home.client.chat_update(channel=self.ask.channel, ts=self.ts, text=self.ask._clean(text))
        except Exception as e:  # not worth losing a run over
            log.info("couldn't update the progress message: %s", type(e).__name__)


def split(text: str, limit: int = 3500) -> list[str]:
    """Pieces Slack shows in full, cut at line ends, with code blocks closed and opened again."""
    pieces, piece, fenced = [], "", False
    for line in text.split("\n"):
        while len(line) > limit:
            pieces.append(piece + line[:limit - len(piece)])
            line, piece = line[limit - len(piece):], ""
        if piece and len(piece) + len(line) + 5 > limit:
            pieces.append(piece + ("```" if fenced else ""))
            piece = "```\n" if fenced else ""
        piece += line + "\n"
        fenced ^= line.count("```") % 2 == 1
    return [p.strip("\n") for p in [*pieces, piece] if p.strip()]


def read_options(words: list[str], base: Config, suite: Suite) -> tuple[Config, dict]:
    config, extra = Config(**vars(base)), {"only": [], "cannot": []}
    names = {t.id for t in suite.tasks} | {t.category for t in suite.tasks}
    for word in words:
        key, sep, value = word.partition("=")
        if m := re.fullmatch(r"x(\d{1,3})", word):
            if not 1 <= int(m.group(1)) <= MAX_TRIALS:
                raise ValueError(f"between x1 and x{MAX_TRIALS}, please")
            extra["trials"] = int(m.group(1))
        elif word in names:
            extra["only"].append(word)
        elif word in ("own-channels", "keep-going"):
            setattr(config, {"own-channels": "create_channels", "keep-going": "keep_going"}[word], True)
        elif key in ("label", "seed") and value:
            extra[key] = value
        elif key == "skip" and value:
            extra["cannot"] = value.split(",")
            if wrong := set(extra["cannot"]) - set(NEEDS):
                raise ValueError(f"I can't skip {', '.join(sorted(wrong))}, only {', '.join(NEEDS)}")
        elif key == "sender" and value in ("auto", "session", "user"):
            config.sender = value
        elif key in TIMES and re.fullmatch(r"\d+(\.\d+)?", value):
            setattr(config, key.replace("-", "_"), float(value))
        elif key == "parallel" and value.isdecimal():
            if not 1 <= int(value) <= MAX_PARALLEL:
                raise ValueError(f"between parallel=1 and parallel={MAX_PARALLEL}, please")
            config.parallel = int(value)
        elif key == "pending" and value:
            try:
                re.compile(value)
            except re.error:
                raise ValueError(f"{value} isn't a pattern I can read") from None
            config.pending = value
        else:
            raise ValueError(f"I don't know `{word}`" + ("" if sep else ", and there's no task or category called that")
                             + ". `help` shows what you can add")
    return config, extra
