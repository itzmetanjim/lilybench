"""Saved runs, one folder each under runs/: ``run.json`` (what was run), ``trials.jsonl`` (one
line per trial) and ``created.jsonl`` (what the run made in Slack, for cleaning up)."""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from .slack import redact


class Run:
    def __init__(self, path: Path, meta: dict, hide: Iterable[str] = ()) -> None:
        self.path, self.meta, self._hide = path, meta, tuple(hide)
        self._lock = threading.Lock()

    @classmethod
    def create(cls, root: Path, meta: dict, hide: Iterable[str] = ()) -> Run:
        name = secrets.token_hex(2)  # short, since people type it
        while any(root.glob(f"*-{name}")):
            name = secrets.token_hex(2)
        now = time.time()
        path = root / f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-{int(now % 1 * 1000):03d}-{name}"
        path.mkdir(parents=True)
        run = cls(path, {"id": name, "started": time.strftime("%Y-%m-%d %H:%M"), **meta}, hide)
        run.save()
        return run

    @classmethod
    def all(cls, root: Path, channel: str, hide: Iterable[str] = ()) -> list[Run]:
        """The runs started in a channel, newest first. Other channels' runs may hold messages people here can't see."""
        runs = [cls(f.parent, json.loads(f.read_text("utf-8")), hide) for f in sorted(root.glob("*/run.json"), reverse=True)]
        return [r for r in runs if (r.meta["setup"].get("asked_in") or r.meta["setup"]["channel"]["id"]) == channel]

    @classmethod
    def find(cls, root: Path, channel: str, word: str = "", hide: Iterable[str] = ()) -> Run:
        """By ID or label, the newest first; the last run if there's no word."""
        for r in cls.all(root, channel, hide):
            if not word or word.lower() in (r.meta["id"], r.meta["label"].lower()):
                return r
        raise ValueError(f"no run called {word} in this channel" if word else "no runs in this channel yet")

    def _clean(self, data: dict, indent: int | None = None) -> str:
        return redact(json.dumps(data, ensure_ascii=False, indent=indent), self._hide)

    def save(self, **changes: object) -> None:
        self.meta.update(changes)
        (self.path / "run.json").write_text(self._clean(self.meta, 2) + "\n", "utf-8")

    def _append(self, name: str, data: dict) -> None:
        with self._lock, (self.path / name).open("a", encoding="utf-8") as f:
            f.write(self._clean(data) + "\n")

    def _lines(self, name: str) -> list[dict]:
        f = self.path / name
        out = []
        for line in f.read_text("utf-8").splitlines() if f.is_file() else []:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue  # a line cut short by a crash
        return out

    def add(self, trial: dict) -> None:
        self._append("trials.jsonl", trial)

    def note_created(self, entry: dict) -> None:
        self._append("created.jsonl", entry)

    @property
    def created(self) -> list[dict]:
        return self._lines("created.jsonl")

    @property
    def trials(self) -> list[dict]:
        """The last result of each trial; an errored one that was run again is replaced."""
        return list({(t["task"], t["trial"]): t for t in self._lines("trials.jsonl")}.values())
