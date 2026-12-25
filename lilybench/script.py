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

from .checks import Check, CheckError, State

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


@dataclass
class Problem:
    line: int
    task: str
    text: str

    def __str__(self) -> str:
        return f"line {self.line}" + (f", `{self.task}`" if self.task else "") + f": {self.text}"


class ScriptError(ValueError):
    @classmethod
    def of(cls, problems: list[Problem]) -> ScriptError:
        if len(problems) == 1:
            return cls(str(problems[0]))
        return cls("\n".join([f"{len(problems)} problems:", *(f"• {p}" for p in problems)]))


@dataclass
class Block:
    name: str
    line: int
    lines: list[tuple[int, str]] = field(default_factory=list)

    @property
    def body(self) -> str:
        return "\n".join(text for _, text in self.lines).strip("\n")


def read_blocks(text: str) -> list[Block]:
    """The blocks with their line numbers, comments and formatting dropped."""
    blocks: list[Block] = []
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        # Fences are pure formatting: wrapping the script or any block in them changes nothing.
        if stripped.startswith(("--", "//", "#", "```")):
            continue
        if stripped.startswith("\\"):
            line = stripped[1:]
        if m := BLOCK_RE.match(line.strip()):
            name = re.sub(r"^ai[ _-]judge\b\s*", "ai_judge ", m.group(1).strip().lower()).strip()
            blocks.append(Block(name, number))
        elif blocks:
            blocks[-1].lines.append((number, line))
    return blocks


def parse_blocks(text: str) -> list[tuple[str, str]]:
    return [(b.name, b.body) for b in read_blocks(text)]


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


# -- problems ----------------------------------------------------------------------

NO_LINK = ("this [[ai_judge]] has no $THREAD_LINK, so the judge can't see the conversation it should judge. "
           "Add $THREAD_LINK to its text, or write [[ai_judge force]] if you really mean to leave it out")
NO_JUDGE = "an [[ai_judge]] has to mention the agent that judges, or @lilybench for the benchmarked one"


def judge_problem(block: Block) -> str:
    """What's wrong with an [[ai_judge]] block, in v1 and v2 scripts alike."""
    if block.name not in ("ai_judge", "ai_judge force"):
        return f"[[{block.name}]]: only 'force' can follow ai_judge"
    if not PING_RE.search(block.body):
        return NO_JUDGE
    if "$THREAD_LINK" not in block.body and block.name != "ai_judge force":
        return NO_LINK
    return ""


def v1_problems(blocks: list[Block]) -> list[Problem]:
    """What stops a v1 script from being run."""
    return [Problem(b.line, "", why) for b in blocks if b.name.startswith("ai_judge") and (why := judge_problem(b))]


# -- version 2 ---------------------------------------------------------------------

VAR_SPEAKER_RE = re.compile(r"^(\{\{\s*\w+\s*\}\})(?:\s*\[([a-z][a-z0-9_-]*)\])?:\s+(.*)$")
SUBJECT_NEEDS = {"reaction": "reactions", "pin": "pins", "post": "posting", "dm": "dm", "file": "files", "topic": "topic"}


def parse_suite(text: str, name: str = "script") -> Suite:
    """A v2 script. Raises one ScriptError that lists everything wrong with it."""
    suite, problems = read_suite(text, name)
    if problems:
        raise ScriptError.of(problems)
    return suite


def read_suite(text: str, name: str = "script") -> tuple[Suite, list[Problem]]:
    """The script as far as it can be read, and everything wrong with it."""
    p = _Parser(text, name)
    return p.suite, sorted(p.problems, key=lambda x: x.line)


class _Parser:
    def __init__(self, text: str, name: str) -> None:
        blocks = parse_blocks(text)
        if version_of(blocks) != 2:
            raise ScriptError("this is a v1 script")
        self.suite = Suite(name, "0", [], hashlib.sha256(repr(blocks).encode()).hexdigest()[:12])
        self.problems: list[Problem] = []
        self.task: Task | None = None
        self.starts: dict[int, int] = {}  # id of a task -> its line
        self.where: list[tuple[int, Task, str]] = []  # text that may use variables
        self.targets: list[tuple[int, Task, str, str]] = []  # lines that name a message's label
        self.lost = False  # after a bad [[task]] line, its blocks aren't worth a complaint each
        for block in read_blocks(text):
            if block.name == "end":
                break
            self.block(block)
        if not self.suite.tasks and not self.problems:
            self.bad(1, "no tasks")
        for t in self.suite.tasks:
            self.lint(t)

    def bad(self, line: int, why: str, task: Task | None = None) -> None:
        task = task or self.task
        self.problems.append(Problem(line, task.id if task else "", why))

    @staticmethod
    def full(block: Block) -> list[tuple[int, str]]:
        return [(n, t.strip()) for n, t in block.lines if t.strip()]

    def pairs(self, block: Block, sep: str) -> list[tuple[int, str, str]]:
        out = []
        for n, line in self.full(block):
            key, found, value = line.partition(sep)
            if found:
                out.append((n, key.strip().lower(), value.strip()))
            else:
                self.bad(n, f"expected 'name{sep} value', got {line!r}")
        return out

    def seeds(self, block: Block) -> list[Seed]:
        seeds: list[Seed] = []
        for n, line in self.full(block):
            if line.startswith("|") and seeds:
                seeds[-1].text += "\n" + line[1:].strip()
            elif m := SPEAKER_RE.match(line) or VAR_SPEAKER_RE.match(line):
                seeds.append(Seed(m.group(1), m.group(3), m.group(2) or ""))
            else:
                self.bad(n, f"expected 'Name: message' or '| more of the message', got {line!r}")
            self.uses(n, line)
        return seeds

    def actions(self, block: Block) -> list[Action]:
        out: list[Action] = []
        for n, line in self.full(block):
            kind, _, arg = (x.strip() for x in line.partition(":"))
            if line.startswith("|") and out:
                out[-1].arg += "\n" + line[1:].strip()
            elif kind in ACTIONS:
                out.append(Action(kind, arg))
                if kind == "pin" or (kind == "react" and " on " in arg):
                    self.targets.append((n, self.task, arg.rpartition(" on ")[2].strip(), line))
            else:
                self.bad(n, f"unknown action {line!r}. Use {', '.join(ACTIONS)}")
            self.uses(n, line)
        return out

    def checks(self, block: Block, kind: str) -> list[Check]:
        out = []
        for n, line in self.full(block):
            self.uses(n, line)
            try:
                c = Check.parse(line, kind)
                c.bind(lambda text: VAR_RE.sub("x", text)).holds(State())  # so a bad pattern shows now
            except CheckError as e:
                self.bad(n, str(e))
                continue
            out.append(c)
            if c.target:
                self.targets.append((n, self.task, c.target, line))
            need = SUBJECT_NEEDS.get(c.subject)
            if kind == "expect" and need and need not in self.task.needs and not c.negated:
                self.bad(n, f"{line!r} needs 'needs: {need}' under [[task {self.task.id}]]")
        return out

    def uses(self, line: int, text: str) -> None:
        self.where.append((line, self.task, text))

    def block(self, block: Block) -> None:
        head, _, arg = block.name.partition(" ")
        arg = arg.strip()
        if block.name == "lilybench v2":
            for n, k, v in self.pairs(block, ":"):
                if k == "suite":
                    self.suite.name = v
                elif k == "version":
                    self.suite.version = v
                else:
                    self.bad(n, f"unknown setting {k!r}. Only suite and version go here")
        elif head == "task":
            self.start(block, arg)
        elif self.task is None:
            if not self.lost:
                self.bad(block.line, f"[[{block.name}]] comes before the first [[task …]]")
        elif block.name == "vars":
            self.vars(block)
        elif block.name in ("thread", "channel"):
            if (block.name == "channel") != (self.task.space == "channel"):
                self.bad(block.line, "[[channel]] messages need 'space: channel'" if block.name == "channel"
                         else "[[thread]] messages don't go with 'space: channel'")
            getattr(self.task, block.name).extend(self.seeds(block))
        elif block.name == "forbid":
            self.task.forbid += self.checks(block, "forbid")
        elif block.name == "send":
            if not block.body.strip():
                self.bad(block.line, "[[send]] has nothing to send")
            elif not self.task.turns and not PING_RE.search(block.body):
                self.bad(block.line, "the first [[send]] doesn't mention <@agent>, so the agent wouldn't see it")
            self.uses(block.line, block.body)
            self.task.turns.append(Turn(block.body.strip().replace(LEGACY_AGENT, "<@agent>")))
        elif head in ("expect", "ai_judge", "check", "print", "echo", "solution", "wrong"):
            if not self.task.turns:
                self.bad(block.line, f"[[{block.name}]] comes before the task's first [[send]]")
            else:
                self.after_send(block, head, arg, self.task.turns[-1])
        else:
            self.bad(block.line, f"unknown block [[{block.name}]]")

    def after_send(self, block: Block, head: str, arg: str, turn: Turn) -> None:
        if head in ("ai_judge", "check", "print", "echo"):
            self.uses(block.line, block.body)
        if head == "ai_judge":
            if why := judge_problem(block):
                self.bad(block.line, why)
            turn.judges.append(block.body.strip())
        elif head == "wrong":
            if not arg:
                self.bad(block.line, "[[wrong]] needs a name for the mistake, like [[wrong old value]]")
            turn.wrong[arg] = self.actions(block)
        elif arg:
            self.bad(block.line, f"unknown block [[{block.name}]]")
        elif head == "expect":
            turn.checks += self.checks(block, "expect")
        elif head == "check":
            turn.code = block.body
        elif head == "solution":
            turn.solution = self.actions(block)
        else:
            turn.say.append((head, block.body))

    def start(self, block: Block, name: str) -> None:
        task = Task(name)
        self.task, self.lost = task, False
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
            self.task, self.lost = None, True
            self.bad(block.line, f"bad task name {name!r}: use letters, digits, - and _")
            return
        if any(t.id == name for t in self.suite.tasks):
            self.bad(block.line, f"two tasks are called {name}")
        self.starts[id(task)] = block.line
        self.suite.tasks.append(task)
        for n, k, v in self.pairs(block, ":"):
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
                self.bad(n, f"bad setting {k}: {v}")
        if "topic" in task.needs and task.space != "channel":
            self.bad(block.line, "changing the topic needs 'space: channel', so it happens in a channel made for it")

    def vars(self, block: Block) -> None:
        for n, name, spec in self.pairs(block, "="):
            if not VAR_RE.fullmatch("{{" + name + "}}"):
                self.bad(n, f"bad name {name!r}: use letters, digits and _")
                continue
            self.task.vars.append((name, spec))
            try:
                make_values(self.task.vars, random.Random(0))
            except ScriptError as e:
                self.bad(n, str(e))
                self.task.vars[-1] = (name, "int 1 1000000")  # known, so its uses aren't problems too

    def lint(self, task: Task) -> None:
        start = self.starts[id(task)]
        if not task.turns:
            self.bad(start, "has no [[send]]", task)
        elif not any(t.checks or t.code or t.judges for t in task.turns) and not any(
                p.task == task.id for p in self.problems):
            self.bad(start, "checks nothing", task)
        names = [s.label for s in task.thread + task.channel if s.label]
        if len(names) != len(set(names)) or "prompt" in names:
            self.bad(start, "message labels must be different, and not 'prompt'", task)
        known = {n for n, _ in task.vars}
        for n, t, text in self.where:
            if t is task:
                for v in dict.fromkeys(VAR_RE.findall(text)):
                    if v not in known:
                        self.bad(n, f"unknown variable {{{{{v}}}}}", task)
        for n, t, target, line in self.targets:
            if t is task and target not in {"prompt", "any", *names}:
                self.bad(n, f"{line!r} names a message that isn't there", task)
