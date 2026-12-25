"""Saved runs: ``run.json`` (what was run), ``trials.jsonl`` (one line per trial) and
``created.jsonl`` (what the run made in Slack, for cleaning up)."""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Iterable
from pathlib import Path

from .slack import redact


class Run:
    def __init__(self, path: Path, meta: dict, hide: Iterable[str] = ()) -> None:
        self.path, self.meta, self._hide = path, meta, tuple(hide)

    @classmethod
    def create(cls, root: Path, label: str, meta: dict, hide: Iterable[str] = ()) -> Run:
        slug = "".join(c if c.isalnum() else "-" for c in label.lower()).strip("-")[:30] or "run"
        path = root / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}-{secrets.token_hex(2)}"
        path.mkdir(parents=True)
        run = cls(path, {"id": path.name, "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **meta}, hide)
        run.save()
        return run

    @classmethod
    def open(cls, path: str | Path, hide: Iterable[str] = ()) -> Run:
        path = Path(path)
        if not (path / "run.json").is_file():
            raise ValueError(f"{path} isn't a lilybench run")
        return cls(path, json.loads((path / "run.json").read_text("utf-8")), hide)

    def _clean(self, data: dict, indent: int | None = None) -> str:
        return redact(json.dumps(data, ensure_ascii=False, indent=indent), self._hide)

    def save(self, **changes: object) -> None:
        self.meta.update(changes)
        (self.path / "run.json").write_text(self._clean(self.meta, 2) + "\n", "utf-8")

    def _append(self, name: str, data: dict) -> None:
        with (self.path / name).open("a", encoding="utf-8") as f:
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
