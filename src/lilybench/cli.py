"""The ``lilybench`` command."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

from . import __version__, job
from .canvas import builtin_suites, fetch_script
from .report import compare, render
from .runner import Bench, Config, SetupError, Stopped, Trial, clean_up, run_v1
from .script import NEEDS, Suite, Task, parse_blocks, parse_suite, version_of
from .slack import SlackClient, SlackError, load_credentials, redact
from .store import Run


def _config(a: argparse.Namespace) -> Config:
    return Config(sender=a.sender, settle=a.settle, patience=a.patience, silence=a.silence, timeout=a.timeout, poll=a.poll,
                  pending=a.pending, create_channels=a.create_channels, keep_going=a.keep_going, local_checks=a.local_checks, judge=a.judge)


def _options(p: argparse.ArgumentParser) -> None:
    d = Config()
    g = p.add_argument_group("sending")
    g.add_argument("--sender", choices=("auto", "session", "user"), default=d.sender,
                   help="session = SLACK_XOXC + SLACK_XOXD, user = SLACK_USER_TOKEN; auto takes the session if it's set")
    g.add_argument("--create-channels", action="store_true",
                   help="also run tasks that need a channel of their own: private channels are made and archived afterwards")
    g.add_argument("--keep-going", action="store_true",
                   help="go on even if the agent doesn't react to any of the first three tasks")
    g = p.add_argument_group("deciding when the agent is done")
    g.add_argument("--timeout", type=float, default=d.timeout, metavar="S", help="longest wait per turn (%(default)g s)")
    g.add_argument("--settle", type=float, default=d.settle, metavar="S",
                   help="how long a right answer must stay unchanged (%(default)g s)")
    g.add_argument("--patience", type=float, default=d.patience, metavar="S",
                   help="how long a wrong answer must stay unchanged; raise it for agents that go quiet while working (%(default)g s)")
    g.add_argument("--silence", type=float, default=d.silence, metavar="S",
                   help="how long to wait before believing the agent stays quiet (%(default)g s)")
    g.add_argument("--poll", type=float, default=d.poll, metavar="S", help="time between looks (%(default)g s)")
    g.add_argument("--pending", default=d.pending, metavar="REGEX", help="placeholder replies that aren't an answer yet, e.g. '^(thinking|working)'")
    g = p.add_argument_group("scoring")
    g.add_argument("--local-checks", action="store_true", help="run [[check]] Python on this machine when E2B_API_KEY isn't set")
    g.add_argument("--judge", default="", metavar="CMD", help="a program that gives an opinion on [[judge]] rubrics; never part of the pass rate")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lilybench", description="Benchmark agents that live in Slack.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="run a suite against an agent")
    r.add_argument("script", help=f"built-in suite ({', '.join(builtin_suites())}), file, canvas link/ID or https URL")
    r.add_argument("--agent", required=True, help="the agent's Slack user ID (U…)")
    r.add_argument("--channel", required=True, help="the channel ID to work in (C…)")
    r.add_argument("--trials", type=int, default=3, help="times to run each task (%(default)s)")
    r.add_argument("--seed", default="", help="reuse a seed to give another agent the same tasks")
    r.add_argument("--only", action="append", default=[], metavar="NAME", help="only this task or category (repeatable)")
    r.add_argument("--cannot", default="", metavar="LIST", help=f"skip what the agent has no tools for: {','.join(NEEDS)}")
    r.add_argument("--label", default="", help="a name for this run, e.g. the model and version")
    r.add_argument("--cleanup", choices=("none", "channels", "all"), default="channels",
                   help="afterwards: archive channels it made (default), also delete its own messages (all), or nothing")
    r.add_argument("--out", type=Path, default=Path("runs"), help="where runs are saved (%(default)s)")
    r.add_argument("--resume", type=Path, metavar="RUN", help="finish a stopped run")
    r.add_argument("--yes", "-y", action="store_true", help="don't ask before posting")
    _options(r)

    d = sub.add_parser("doctor", help="post and delete a test message with each token, and show what an agent sees of it")
    d.add_argument("--channel", required=True)
    d.add_argument("--yes", "-y", action="store_true", help="don't ask before posting")

    v = sub.add_parser("validate", help="test a suite's checks with scripted agents on a fake Slack")
    v.add_argument("script")
    v.add_argument("--trials", type=int, default=3)

    t = sub.add_parser("tasks", help="list a suite's tasks")
    t.add_argument("script", nargs="?", default="core")

    o = sub.add_parser("report", help="show a saved run")
    o.add_argument("run", type=Path)
    o.add_argument("--md", action="store_true", help="as Markdown")

    c = sub.add_parser("compare", help="compare two saved runs")
    c.add_argument("a", type=Path)
    c.add_argument("b", type=Path)
    c.add_argument("--md", action="store_true", help="as Markdown")

    x = sub.add_parser("cleanup", help="delete the messages a run posted and archive the channels it made")
    x.add_argument("run", type=Path)

    m = sub.add_parser("demo", help="a simulated run on a fake Slack, to see what the output looks like")
    m.add_argument("--out", type=Path, default=Path("runs"))

    b = sub.add_parser("bot", help="run the Slack bot (needs SLACK_BOT_TOKEN and SLACK_APP_TOKEN)")
    b.add_argument("--out", type=Path, default=Path("runs"))
    _options(b)
    return p


def _confirm(question: str, yes: bool) -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        raise SetupError("this posts to Slack; pass --yes to go ahead without being asked")
    if input(f"{question} [y/N] ").strip().lower() not in ("y", "yes"):
        raise SetupError("nothing was posted")


def _progress(total: int) -> Callable[[Trial], None]:
    count = 0

    def show(t: Trial) -> None:
        nonlocal count
        count += 1
        why = t.error or "; ".join([f"missed: {c['check']}" for c in t.checks if not c["ok"]] + [f"unwanted: {v}" for v in t.violations])
        print(f"[{count}/{total}] {t.status:5}  {t.task} #{t.trial + 1}" + (f"  {why}" if why else ""), flush=True)

    return show


def _run(a: argparse.Namespace) -> int:
    creds = load_credentials()
    old = Run.open(a.resume, job.hidden(creds)) if a.resume else None
    text = fetch_script(a.script, SlackClient(next(iter(creds.values()))) if creds else None, allow_files=True)
    blocks = parse_blocks(text)
    suite = parse_suite(text, Path(a.script).stem) if version_of(blocks) == 2 else None
    bench = Bench(creds, a.agent, a.channel, _config(a)).connect()
    setup = bench.describe()
    cannot = {w for w in a.cannot.replace(" ", "").split(",") if w}
    if unknown := cannot - set(NEEDS):
        raise SetupError(f"--cannot doesn't know {', '.join(sorted(unknown))}")
    if suite and (unknown := set(a.only) - {t.id for t in suite.tasks} - {t.category for t in suite.tasks}):
        raise SetupError(f"no task or category called {', '.join(sorted(unknown))}")
    if a.trials < 1:
        raise SetupError("--trials must be at least 1")

    def only(t: Task) -> bool:
        return not a.only or t.id in a.only or t.category in a.only

    ch = setup["channel"]
    print(f"Workspace  {setup['workspace']['name']} ({setup['workspace']['url']})")
    print(f"Channel    #{ch['name'] or '?'} ({ch['id']})")
    print(f"Agent      {setup['agent']['name'] or '?'} ({setup['agent']['id']})")
    print(f"Posting as {setup['sender']['name']} ({setup['sender']['user']}) with the {setup['sender']['kind']} token; "
          f"starting messages by the {'bot' if setup['seeds_by'] == 'bot' else 'same account'}")
    for w in bench.warnings:
        print(f"Warning: {w}")
    if suite is None:
        sends = sum(name == "send" for name, _ in blocks)
        _confirm(f"Send up to {sends} messages to #{ch['name'] or ch['id']}?", a.yes)
        run_v1(bench, blocks, print)
        return 0

    trials = old.meta["trials"] if old else a.trials
    chosen = [t for t in suite.tasks if only(t)]
    skipped = {t.id: why for t in chosen if (why := bench.skip_reason(t, cannot))}
    ready = [t for t in chosen if t.id not in skipped]
    for name, why in skipped.items():
        print(f"Skipping {name}: {why}")
    if not ready:
        raise SetupError("no task left to run")
    messages = trials * sum(len(t.thread) + len(t.channel) + len(t.turns) for t in ready)
    own = trials * sum(t.space == "channel" for t in ready)
    _confirm(f"Run {len(ready)} tasks x {trials}: up to {messages} messages" + (f" and {own} new private channels" if own else "") + "?", a.yes)
    if old:
        if old.meta["suite"]["digest"] != suite.digest or old.meta["setup"]["agent"]["id"] != bench.agent:
            raise SetupError("that run used another suite or agent")
        if old.meta["config"] != vars(bench.config):
            raise SetupError("that run used other settings; pass the same options to resume it")
        run = old
    else:
        run = job.start(bench, suite, a.out, trials=trials, seed=a.seed or job.new_seed(), label=a.label, source=a.script)
    left = trials * len(ready) - len([t for t in run.trials if t["status"] != "error"])
    try:
        job.execute(run, bench, suite, only=only, cannot=cannot, cleanup=a.cleanup, report=_progress(left))
    finally:
        print(f"\nSaved in {run.path}")
    return _finish(run)


def _finish(run: Run) -> int:
    print("\n" + render(run.meta, run.trials))
    if run.meta["status"] != "finished":
        print(f"\nThis run was {run.meta['status']}. Finish it with the same command plus --resume {run.path}")
        return 1
    return 0


def _doctor(a: argparse.Namespace) -> int:
    creds = load_credentials()
    senders = [k for k in ("session", "user") if k in creds]
    if not senders:
        raise SetupError("set SLACK_XOXC and SLACK_XOXD, or SLACK_USER_TOKEN")
    _confirm(f"Post and delete {len(senders)} test message(s) in {a.channel}?", a.yes)
    bad = 0
    for kind in senders:
        c = SlackClient(creds[kind]).login()
        c.writable.add(a.channel)
        print(f"\n{kind} token: {c.team['user']} ({c.user_id}) on {c.team['name']}")
        msg_id = f"automated-{uuid.uuid4()}-{c.user_id}"
        ts = c.call("chat.postMessage", channel=a.channel, text="lilybench test message", client_msg_id=msg_id)["ts"]
        try:
            found = c.call("conversations.replies", channel=a.channel, ts=ts, limit=1)["messages"][0]
            marks = [k for k in ("bot_id", "app_id", "bot_profile", "subtype") if found.get(k)]
            got = found.get("client_msg_id")
            print(f"  marked as an app's message: {'yes (' + ', '.join(marks) + ')' if marks else 'no'}")
            print("  client_msg_id: " + ("kept as sent" if got == msg_id else f"changed by Slack to {got}" if got else "dropped by Slack"))
            if marks:
                print("  agents that skip bot or app messages will ignore this sender")
            bad += kind == "session" and bool(marks)
        finally:
            c.call("chat.delete", channel=a.channel, ts=ts)
            print("  test message deleted")
    return 1 if bad else 0


def _tasks(suite: Suite) -> None:
    print(f"{suite.name} v{suite.version} ({suite.digest}), {len(suite.tasks)} tasks")
    for t in suite.tasks:
        needs = t.needs + (["own channel"] if t.space == "channel" else [])
        print(f"  {t.category:13} {t.difficulty:7} {t.id:24} {t.title}" + (f"  [{', '.join(needs)}]" if needs else ""))


def _demo(out: Path) -> int:
    from .validate import FAST, fake_bench

    suite = parse_suite(fetch_script("core"))
    print("Simulated: scripted agents on a fake Slack. These numbers say nothing about any real agent.\n")
    runs = []
    order = [t.id for t in suite.tasks]
    for label, wrong_every in (("careful-script", 0), ("sloppy-script", 3)):
        with fake_bench(config=FAST) as (bench, agent):
            def choose(t: Task, i: int, k: int = wrong_every) -> list:
                bad = next(iter(t.turns[i].wrong.values()), None)
                return bad if k and bad and order.index(t.id) % k == 0 else t.turns[i].solution

            agent.choose = choose
            run = job.start(bench, suite, out, trials=2, seed="demo", label=label, source="core", simulated=True)
            job.execute(run, bench, suite)
            runs.append(run)
    print(render(runs[1].meta, runs[1].trials))
    print("\n" + "-" * 60 + "\n")
    print(compare(*((r.meta, r.trials) for r in runs)))
    return 0


def _dispatch(a: argparse.Namespace) -> int:
    if a.command == "run":
        return _run(a)
    if a.command == "doctor":
        return _doctor(a)
    if a.command == "validate":
        from .validate import validate

        problems = validate(parse_suite(fetch_script(a.script, allow_files=True)), a.trials)
        print(f"\n{len(problems)} problem(s)" if problems else "\nEvery check accepts the right answer and refuses the wrong ones.")
        return 1 if problems else 0
    if a.command == "tasks":
        _tasks(parse_suite(fetch_script(a.script, allow_files=True), a.script))
        return 0
    if a.command == "report":
        run = Run.open(a.run)
        print(render(run.meta, run.trials, a.md))
        return 0
    if a.command == "compare":
        print(compare(*((r.meta, r.trials) for r in (Run.open(a.a), Run.open(a.b))), md=a.md))
        return 0
    if a.command == "cleanup":
        return _cleanup(a.run)
    if a.command == "demo":
        return _demo(a.out)
    from .bot import serve

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    serve(_config(a), a.out)
    return 0


def _cleanup(path: Path) -> int:
    creds = load_credentials()
    run = Run.open(path)
    want = run.meta["setup"]["sender"]["user"]
    account = next((c for k in ("user", "session") if k in creds and (c := SlackClient(creds[k]).login()).user_id == want
                    and c.same_place(run.meta["setup"]["workspace"])), None)
    if account is None:
        raise SetupError(f"cleaning up needs a token for {want}, who posted the messages")
    bot = SlackClient(creds["bot"]) if "bot" in creds else None
    done, failed = clean_up(run.created, account, bot, messages=True)
    print(f"Cleaned up {done} item(s)")
    for f in failed:
        print(f"  left: {f}")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv(find_dotenv(usecwd=True), override=True)
    a = _parser().parse_args(argv)
    try:
        return _dispatch(a)
    except (KeyboardInterrupt, Stopped):
        print("\nStopped", file=sys.stderr)
        return 130
    except (SlackError, SetupError, ValueError, RuntimeError, OSError) as e:
        hide = [v for k, v in os.environ.items() if k.startswith(("SLACK_", "E2B_")) and k != "SLACK_API_URL"]
        print(f"lilybench: {redact(str(e), hide)}", file=sys.stderr)
        return 1


