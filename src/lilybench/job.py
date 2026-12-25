"""One benchmark run from start to finish, shared by the command line and the Slack bot."""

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


def new_seed() -> str:
    return secrets.token_hex(4)


def start(bench: Bench, suite: Suite, out: Path, *, trials: int, seed: str, label: str = "", source: str = "",
          simulated: bool = False) -> Run:
    """``bench`` must be connected already."""
    setup = bench.describe()
    run = Run.create(out, label or setup["agent"]["name"] or setup["agent"]["id"], {
        "lilybench": __version__, "label": label, "simulated": simulated, "source": source,
        "suite": {"name": suite.name, "version": suite.version, "digest": suite.digest},
        "setup": setup, "config": asdict(bench.config), "trials": trials, "seed": seed, "status": "running",
    }, hidden(bench.creds))
    bench.journal = run.note_created
    return run


def execute(run: Run, bench: Bench, suite: Suite, *, only: Callable[[Task], bool] = lambda t: True,
            cannot: set[str] = frozenset(), cleanup: str = "channels",
            report: Callable[[Trial], None] = lambda t: None) -> Run:
    """Run what's left of a run and save it as it goes. Cleans up even when it's stopped."""
    bench.journal = run.note_created
    done = {(t["task"], t["trial"]) for t in run.trials if t["status"] != "error"}
    status = "failed"

    def save(t: Trial) -> None:
        run.add(t.to_dict())
        report(t)

    try:
        skipped = bench.run(suite, run.meta["trials"], run.meta["seed"], only, cannot, done, save)
        run.meta["skipped"] = skipped
        status = "finished"
    except (Stopped, KeyboardInterrupt):
        status = "stopped"
    finally:
        if cleanup != "none":
            _, failed = clean_up(run.created, bench.control, bench.bot, messages=cleanup == "all")
            bench.warnings += [f"couldn't clean up {f}" for f in failed]
        run.save(status=status, setup=bench.describe(), warnings=bench.warnings)
    return run
