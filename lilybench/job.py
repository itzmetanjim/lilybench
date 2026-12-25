"""One benchmark run from start to finish."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from . import __version__
from .runner import Bench, Stopped, Trial, clean_up
from .script import Suite, Task
from .slack import Credential
from .store import Run


def hidden(creds: dict[str, Credential]) -> list[str]:
    return [s for c in creds.values() for s in c.secrets]


def chooser(only: list[str]) -> Callable[[Task], bool]:
    """Tasks by name or category; everything when the list is empty."""
    return lambda t: not only or t.id in only or t.category in only


def tasks_to_run(bench: Bench, suite: Suite, only: list[str], cannot: list[str]) -> list[Task]:
    return [t for t in suite.tasks if chooser(only)(t) and not bench.skip_reason(t, set(cannot))]


def start(bench: Bench, suite: Suite, root: Path, *, trials: int = 1, seed: str = "", label: str = "", source: str = "",
          only: list[str] | None = None, cannot: list[str] | None = None) -> Run:
    """``bench`` must be connected already."""
    return Run.create(root, {
        "lilybench": __version__, "label": label, "source": source,
        "suite": {"name": suite.name, "version": suite.version, "digest": suite.digest},
        "setup": bench.describe(), "config": asdict(bench.config), "trials": trials, "seed": seed or secrets.token_hex(3),
        "only": only or [], "cannot": cannot or [], "status": "running",
    }, hidden(bench.creds))


def execute(run: Run, bench: Bench, suite: Suite, report: Callable[[Trial], None] = lambda t: None) -> Run:
    """Run what's left of a run and save it as it goes. Archives the channels it made even when it's stopped."""
    bench.journal = run.note_created
    bench.judge_thread = run.meta.get("judge_thread", "")  # a resumed run goes on in the same one
    bench.judge_owes = run.meta.get("judge_owes", False)
    done = {(t["task"], t["trial"]) for t in run.trials if t["status"] != "error"}
    status = "failed"

    def save(t: Trial) -> None:
        run.add(t.to_dict())
        report(t)

    try:
        m = run.meta
        m["skipped"] = bench.run(suite, m["trials"], m["seed"], chooser(m["only"]), set(m["cannot"]), done, save)
        status = "finished"
    except Stopped:
        status = "stopped"
    finally:
        _, failed = clean_up(run.created, bench.control, bench.bot, messages=False)
        bench.warnings += [f"couldn't clean up {f}" for f in failed]
        run.save(status=status, judge_thread=bench.judge_thread, judge_owes=bench.judge_owes, setup=bench.describe(), warnings=bench.warnings)
    return run
