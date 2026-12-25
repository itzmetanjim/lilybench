"""The lilybench script format, versions 1 and 2.

A script is a list of ``[[name]]`` blocks. Lines starting with ``--``, ``//``,
``#`` or ````` ``` ````` are dropped, so a script can live in a canvas or a markdown file
with headings and fences. Start a line with ``\\`` to keep such a line.

Version 1 is a sequence: send, echo, print, check. Version 2 describes tasks
with a starting state, turns and checks; docs/format.md has the details.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import operator
import random
import re
from dataclasses import dataclass, field

from .checks import Check, CheckError

BLOCK_RE = re.compile(r"^\[\[(.+?)\]\]$")
MENTION_RE = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")
VAR_RE = re.compile(r"\{\{\s*([a-z_][a-z0-9_]*)\s*\}\}")
SPEAKER_RE = re.compile(r"^([A-Z][\w .'-]{0,30}?)(?:\s*\[([a-z][a-z0-9_-]*)\])?:\s+(.*)$")
# Any way to mention someone: a real mention, <@agent>, or @lilybench typed out.
PING_RE = re.compile(r"<@(?:[A-Z0-9]+(?:\|[^>]*)?|agent)>|(?<![\w<@])@lilybench\b", re.I)
# Scripts written before <@agent> existed name lilybench's own bot instead.
LEGACY_AGENT = "<@U0BTKCV7KTL>"

NEEDS = ("reactions", "pins", "posting", "dm", "files", "topic")
ACTIONS = ("reply", "edit", "react", "pin", "post", "dm", "topic", "file", "nothing")


class ScriptError(ValueError):
    pass


def parse_blocks(text: str) -> list[tuple[str, str]]:
    kept_lines = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(("--", "//", "#", "```")):
            continue
        if stripped.startswith("\\"):
            raw_line = stripped[1:]
        kept_lines.append(raw_line)

    blocks: list[tuple[str, str]] = []
    current_name = None
    current_lines: list[str] = []

    def flush():
        if current_name is not None:
            blocks.append((re.sub(r"^ai[ -]judge$", "ai_judge", current_name.strip().lower()), "\n".join(current_lines).strip("\n")))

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


def version_of(blocks: list[tuple[str, str]]) -> int:
    for name, _ in blocks:
        if m := re.fullmatch(r"lilybench v(\d+)", name):
            if m.group(1) not in ("1", "2"):
                raise ScriptError(f"this lilybench reads v1 and v2 scripts, not v{m.group(1)}")
            return int(m.group(1))
    raise ScriptError("missing [[lilybench v1]] or [[lilybench v2]]")


@dataclass
class Seed:
    speaker: str
    text: str
    label: str = ""


@dataclass
class Action:
    """What a scripted agent does. Only the tests use these."""

    kind: str
    arg: str = ""


@dataclass
class Turn:
    prompt: str
    checks: list[Check] = field(default_factory=list)
    judges: list[str] = field(default_factory=list)  # [[ai_judge]]
    code: str = ""
    say: list[tuple[str, str]] = field(default_factory=list)  # [[print]] and [[echo]]
    solution: list[Action] = field(default_factory=list)
    wrong: dict[str, list[Action]] = field(default_factory=dict)

    @property
    def wants_silence(self) -> bool:
        return any(c.is_silence for c in self.checks)


@dataclass
class Task:
    id: str
    title: str = ""
    category: str = "general"
    difficulty: str = "medium"
    needs: list[str] = field(default_factory=list)
    space: str = "thread"  # thread | channel
    timeout: float | None = None
    allow: list[str] = field(default_factory=list)  # broadcast, posts
    vars: list[tuple[str, str]] = field(default_factory=list)
    thread: list[Seed] = field(default_factory=list)
    channel: list[Seed] = field(default_factory=list)
    turns: list[Turn] = field(default_factory=list)
    forbid: list[Check] = field(default_factory=list)
    values: dict[str, object] = field(default_factory=dict)

    @property
    def labels(self) -> set[str]:
        return {s.label for s in self.thread + self.channel if s.label}

    def subjects(self) -> set[str]:
        return {c.subject for t in self.turns for c in t.checks} | {c.subject for c in self.forbid}

    def bind(self, seed: object, trial: int) -> Task:
        """The concrete task for one trial: same seed and trial, same text for every agent."""
        rng = random.Random(f"{seed}:{self.id}:{trial}")
        values = make_values(self.vars, rng)
        task = copy.deepcopy(self)
        task.values = values

        def sub(text: str) -> str:
            return VAR_RE.sub(lambda m: str(values[m.group(1)]), text)

        for s in task.thread + task.channel:
            s.text, s.speaker = sub(s.text), sub(s.speaker)
        for t in task.turns:
            t.prompt, t.code, t.judges = sub(t.prompt), sub(t.code), [sub(j) for j in t.judges]
            t.say = [(kind, sub(text)) for kind, text in t.say]
            t.checks = [c.bind(sub) for c in t.checks]
            for a in t.solution + [a for w in t.wrong.values() for a in w]:
                a.arg = sub(a.arg)
        task.forbid = [c.bind(sub) for c in task.forbid]
        return task


@dataclass
class Suite:
    name: str
    version: str
    tasks: list[Task]
    digest: str


# -- variables ---------------------------------------------------------------------

_NAMES = ("Ada Bram Chidi Dalia Emeka Farah Goran Hana Imani Jonas Kavya Luca Mina Nadia Omar Priya Quinn Rosa Sami "
          "Tomas Uma Viktor Wren Yusuf Zara").split()
_CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # none that look alike
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod}


def _arith(expr: str, values: dict[str, object]) -> int:
    def ev(n: ast.AST) -> int:
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and type(n.value) is int:
            return n.value
        if isinstance(n, ast.Name) and type(values.get(n.id)) is int:
            return values[n.id]  # type: ignore[return-value]
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        raise ScriptError(f"can't work out {expr!r}")

    try:
        return ev(ast.parse(expr, mode="eval"))
    except (SyntaxError, ZeroDivisionError):
        raise ScriptError(f"can't work out {expr!r}") from None


def make_values(specs: list[tuple[str, str]], rng: random.Random) -> dict[str, object]:
    """Random values never repeat within a task, so an answer can't match by accident."""
    values: dict[str, object] = {}

    def fresh(make):
        for _ in range(500):
            v = make()
            if v not in values.values():
                return v
        raise ScriptError("not enough different values to choose from")

    for name, spec in specs:
        kind, _, rest = spec.partition(" ")
        rest = rest.strip()
        if kind == "int" and (m := re.fullmatch(r"(-?\d+)\s+(-?\d+)", rest)):
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo > hi:
                raise ScriptError(f"{name}: {lo} is more than {hi}")
            values[name] = fresh(lambda lo=lo, hi=hi: rng.randint(lo, hi))
        elif kind == "pick" and rest:
            options = [o.strip() for o in rest.split("|")]
            values[name] = fresh(lambda options=options: rng.choice(options))
        elif spec == "name":
            values[name] = fresh(lambda: rng.choice(_NAMES))
        elif spec == "word":
            values[name] = fresh(lambda: "".join(rng.choice("bdfgklmnprstvz") + rng.choice("aeiou") for _ in range(3)))
        elif spec == "code":
            values[name] = fresh(lambda: "-".join("".join(rng.choice(_CODE_CHARS) for _ in range(4)) for _ in range(2)))
        else:
            values[name] = _arith(spec, values)
    return values


# -- version 2 ---------------------------------------------------------------------


def _pairs(body: str, sep: str, where: str) -> list[tuple[str, str]]:
    out = []
    for line in filter(None, map(str.strip, body.splitlines())):
        key, found, value = line.partition(sep)
        if not found:
            raise ScriptError(f"{where}: expected 'name{sep} value', got {line!r}")
        out.append((key.strip().lower(), value.strip()))
    return out


def _seeds(body: str, where: str) -> list[Seed]:
    seeds: list[Seed] = []
    for line in filter(None, map(str.strip, body.splitlines())):
        if line.startswith("|") and seeds:
            seeds[-1].text += "\n" + line[1:].strip()
        elif m := SPEAKER_RE.match(line):
            seeds.append(Seed(m.group(1), m.group(3), m.group(2) or ""))
        elif m := re.match(r"^(\{\{\s*\w+\s*\}\})(?:\s*\[([a-z][a-z0-9_-]*)\])?:\s+(.*)$", line):
            seeds.append(Seed(m.group(1), m.group(3), m.group(2) or ""))
        else:
            raise ScriptError(f"{where}: expected 'Name: message' or '| more of the message', got {line!r}")
    return seeds


def _actions(body: str, where: str) -> list[Action]:
    out: list[Action] = []
    for line in filter(None, map(str.strip, body.splitlines())):
        kind, _, arg = line.partition(":")
        if line.startswith("|") and out:
            out[-1].arg += "\n" + line[1:].strip()
        elif kind.strip() in ACTIONS:
            out.append(Action(kind.strip(), arg.strip()))
        else:
            raise ScriptError(f"{where}: unknown action {line!r}")
    return out


def _checks(body: str, kind: str, where: str) -> list[Check]:
    out = []
    for line in filter(None, map(str.strip, body.splitlines())):
        try:
            out.append(Check.parse(line, kind))
        except CheckError as e:
            raise ScriptError(f"{where}: {e}") from None
    return out


def parse_suite(text: str, name: str = "script") -> Suite:
    blocks = parse_blocks(text)
    if version_of(blocks) != 2:
        raise ScriptError("this is a v1 script")
    suite = Suite(name, "0", [], hashlib.sha256(repr(blocks).encode()).hexdigest()[:12])
    task: Task | None = None
    for block, body in blocks:
        head, _, arg = block.partition(" ")
        if block == "lilybench v2":
            for k, v in _pairs(body, ":", "header"):
                if k == "suite":
                    suite.name = v
                elif k == "version":
                    suite.version = v
                else:
                    raise ScriptError(f"header: unknown setting {k!r}")
            continue
        if block == "end":
            break
        if head == "task":
            task = Task(arg.strip())
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", task.id):
                raise ScriptError(f"bad task name {arg!r}: use letters, digits, - and _")
            if any(t.id == task.id for t in suite.tasks):
                raise ScriptError(f"two tasks are called {task.id}")
            _settings(task, body)
            suite.tasks.append(task)
            continue
        if task is None:
            raise ScriptError(f"[[{block}]] comes before the first [[task …]]")
        where = f"{task.id} [[{block}]]"
        if block == "vars":
            task.vars += _pairs(body, "=", where)
        elif block == "thread":
            task.thread += _seeds(body, where)
        elif block == "channel":
            task.channel += _seeds(body, where)
        elif block == "forbid":
            task.forbid += _checks(body, "forbid", where)
        elif block == "send":
            if not body.strip():
                raise ScriptError(f"{where}: nothing to send")
            task.turns.append(Turn(body.strip().replace(LEGACY_AGENT, "<@agent>")))
        elif head in ("expect", "ai_judge", "check", "print", "echo", "solution", "wrong"):
            if not task.turns:
                raise ScriptError(f"{where} comes before the task's first [[send]]")
            turn = task.turns[-1]
            if block == "expect":
                turn.checks += _checks(body, "expect", where)
            elif block == "ai_judge":
                turn.judges.append(body.strip())
            elif block == "check":
                turn.code = body
            elif block in ("print", "echo"):
                turn.say.append((block, body))
            elif block == "solution":
                turn.solution = _actions(body, where)
            elif head == "wrong" and arg.strip():
                turn.wrong[arg.strip()] = _actions(body, where)
            else:
                raise ScriptError(f"unknown block [[{block}]]")
        else:
            raise ScriptError(f"unknown block [[{block}]]")
    if not suite.tasks:
        raise ScriptError("no tasks")
    for t in suite.tasks:
        _lint(t)
    return suite


def _settings(task: Task, body: str) -> None:
    for k, v in _pairs(body, ":", task.id):
        words = [w for w in re.split(r"[,\s]+", v) if w]
        if k in ("title", "category", "difficulty"):
            setattr(task, k, v)
        elif k == "needs" and set(words) <= set(NEEDS):
            task.needs = words
        elif k == "allow" and set(words) <= {"broadcast", "posts"}:
            task.allow = words
        elif k == "space" and v in ("thread", "channel"):
            task.space = v
        elif k == "timeout" and re.fullmatch(r"\d+", v):
            task.timeout = float(v)
        else:
            raise ScriptError(f"{task.id}: bad setting {k}: {v}")


def _lint(task: Task) -> None:
    def bad(why: str) -> ScriptError:
        return ScriptError(f"{task.id}: {why}")

    if not task.turns:
        raise bad("has no [[send]]")
    if not PING_RE.search(task.turns[0].prompt):
        raise bad("the first [[send]] doesn't mention <@agent>, so the agent wouldn't see it")
    if not any(c for t in task.turns for c in t.checks) and not any(t.code or t.judges for t in task.turns):
        raise bad("checks nothing")
    if any(not PING_RE.search(j) for t in task.turns for j in t.judges):
        raise bad("an [[ai_judge]] has to mention the agent that judges, or @lilybench for the benchmarked one")
    if task.space == "thread" and task.channel:
        raise bad("[[channel]] messages need 'space: channel'")
    if task.space == "channel" and task.thread:
        raise bad("[[thread]] messages don't go with 'space: channel'")
    names = [s.label for s in task.thread + task.channel if s.label]
    if len(names) != len(set(names)) or "prompt" in names:
        raise bad("message labels must be different, and not 'prompt'")
    known = {n for n, _ in task.vars}
    texts = [s.text + s.speaker for s in task.thread + task.channel]
    for t in task.turns:
        texts += [t.prompt, t.code, *t.judges, *(text for _, text in t.say), *(c.arg for c in t.checks), *(a.arg for a in t.solution),
                  *(a.arg for w in t.wrong.values() for a in w)]
    texts += [c.arg for c in task.forbid]
    for text in texts:
        for v in VAR_RE.findall(text):
            if v not in known:
                raise bad(f"unknown variable {{{{{v}}}}}")
    for c in [c for t in task.turns for c in t.checks] + task.forbid:
        if c.target and c.target not in {"prompt", "any", *names}:
            raise bad(f"{c.raw!r} names a message that isn't there")
    need = {"reaction": "reactions", "pin": "pins", "post": "posting", "dm": "dm", "file": "files", "topic": "topic"}
    for c in (c for t in task.turns for c in t.checks):
        n = need.get(c.subject)
        if n and n not in task.needs and not c.negated:
            raise bad(f"{c.raw!r} needs 'needs: {n}'")
    if "topic" in task.needs and task.space != "channel":
        raise bad("changing the topic needs 'space: channel', so it happens in a channel made for it")
    try:
        make_values(task.vars, random.Random(0))
    except ScriptError as e:
        raise bad(str(e)) from None


__all__ = ["ScriptError", "Suite", "Task", "Turn", "parse_blocks", "parse_suite", "version_of"]
