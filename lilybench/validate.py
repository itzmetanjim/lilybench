"""Trying out a script without Slack: does it read, and do its checks tell right from wrong?

Each task's [[solution]], an agent that does nothing and each [[wrong …]] are played in memory
and scored with the checks a real run uses. AI judges and [[check]] code can't be tried this way.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass, field

from .checks import Message, State
from .runner import unwanted
from .script import Action, Block, Problem, ScriptError, Suite, Task, Turn, read_blocks, read_suite, v1_problems, version_of

TRIALS = 20  # values are random, so one round could pass by luck
V1_BLOCKS = {"lilybench v1", "send", "echo", "print", "check", "ai_judge", "ai_judge force", "end"}


@dataclass
class Outcome:
    verdict: str  # pass | fail | open, when only an AI judge or Python could tell
    missed: list[str] = field(default_factory=list)


@dataclass
class Result:
    title: str
    problems: list[Problem]
    untested: list[str] = field(default_factory=list)
    tried: str = ""

    def text(self) -> str:
        if self.problems:
            n = len(self.problems)
            head = f"*{self.title}* has {n} problem{'' if n == 1 else 's'}, so fix {'it' if n == 1 else 'them'} first:"
            lines = [head, *(f"• {p}" for p in self.problems)]
        else:
            lines = [f"*{self.title}* is valid. {self.tried}".strip()]
        if self.untested:
            lines += ["Not tested:", *(f"• {u}" for u in self.untested)]
        return "\n".join(lines)


def play(task: Task, turns: list[list[Action]]) -> Outcome:
    """Score an agent that does these things on each turn, the way runner._Run does."""
    ever, state, clock = State(), State(), 0
    held: list[bool] = []
    missed: list[str] = []
    acted = False
    for turn, actions in zip(task.turns, turns, strict=True):
        state = State(posts=state.posts, dms=state.dms, topic=state.topic, reactions=state.reactions, pins=state.pins)
        last: tuple[list[Message], list[Message]] | None = None
        for a in actions:
            clock += 1
            text = a.arg.replace("<@agent>", "<@U0AGENT>").replace("<@me>", "<@U0YOU>")
            if a.kind in ("reply", "post", "dm", "file"):
                subject = "reply" if a.kind == "file" else a.kind
                name, _, content = text.partition("\n")
                files = [{"id": str(clock), "name": name.strip()}] if a.kind == "file" else []
                if files:
                    state.file_text[str(clock)] = ever.file_text[str(clock)] = content
                m = Message(str(clock), "" if files else text, files=files)
                last = (state.messages(subject), ever.messages(subject))
                for where in last:
                    where.append(m)
            elif a.kind == "edit" and last:
                m = Message(last[0][-1].ts, text, str(clock))
                last[0][-1] = m
                last[1].append(m)
            elif a.kind == "react":
                emoji, _, label = text.partition(" on ")
                for s in (state, ever):
                    s.reactions.setdefault(label.strip() or "prompt", []).append(emoji.strip().strip(":"))
            elif a.kind == "pin":
                for s in (state, ever):
                    s.pins.append(text)
            elif a.kind == "topic":
                state.topic = ever.topic = text
            acted = acted or a.kind != "nothing"
        now = [c.holds(state) for c in turn.checks]
        held += now
        missed += [c.raw for c, ok in zip(turn.checks, now, strict=True) if not ok]
        state.reactions.pop("prompt", None)  # the next turn has a prompt of its own
        if not acted and not turn.wants_silence and not any(held):
            return Outcome("fail", missed or ["no answer"])
    missed += [f"unwanted: {v}" for v in unwanted(task, ever)]
    if missed or not (held or acted):
        return Outcome("fail", missed or ["no answer"])
    return Outcome("open" if any(t.judges or t.code for t in task.turns) else "pass")


def validate(text: str, name: str = "script") -> Result:
    blocks = read_blocks(text)
    try:
        version = version_of([(b.name, b.body) for b in blocks])
    except ScriptError as e:
        return Result(name, [Problem(1, "", str(e))])
    return _validate_v1(text, name) if version == 1 else _validate_v2(text, name)


def _validate_v1(text: str, name: str) -> Result:
    blocks = read_blocks(text)
    problems = v1_problems(blocks)
    sent = False
    for b in blocks:
        if b.name not in V1_BLOCKS:
            problems.append(Problem(b.line, "", f"unknown block [[{b.name}]]; a run would skip it"))
        elif b.name == "send":
            sent = True
        elif b.name.startswith("ai_judge") and not sent:
            problems.append(Problem(b.line, "", f"[[{b.name}]] comes before the first [[send]]"))
        elif b.name == "check" and (why := _python(b.body)):
            problems.append(Problem(b.line, "", why))
    if not sent:
        problems.append(Problem(blocks[0].line, "", "there's no [[send]]"))
    elif not any("[RESPONSE]" in b.body for b in blocks if b.name == "send"):
        line = next(b.line for b in blocks if b.name == "send")
        problems.append(Problem(line, "", "no [[send]] asks for [RESPONSE], and a v1 run waits for a reply that has it"))
    untested = []
    if any(b.name.startswith("ai_judge") for b in blocks):
        untested.append("what the AI judge would say")
    if any(b.name == "check" for b in blocks):
        untested.append("whether the [[check]] Python works; it only runs in E2B")
    return Result(name, sorted(problems, key=lambda p: p.line), untested,
                  "It's a v1 script, so there are no solutions or scores to try out.")


def _validate_v2(text: str, name: str) -> Result:
    suite, problems = read_suite(text, name)
    lines: dict[tuple[str, str], int] = {}
    checks: dict[str, list[Block]] = {}
    current = ""
    for b in read_blocks(text):
        if b.name.startswith("task "):
            current = b.name.partition(" ")[2].strip()
        lines.setdefault((current, b.name), b.line)
        if b.name == "check":
            checks.setdefault(current, []).append(b)
    broken = {p.task for p in problems}
    untested: list[str] = []
    solved = wrongs = 0
    for task in suite.tasks:
        problems += [Problem(b.line, task.id, why) for b in checks.get(task.id, []) if (why := _python(b.body))]
        if task.id in broken:
            untested.append(f"`{task.id}`: its solution and wrong answers, until the problems above are fixed")
            continue
        bad, notes, counts = _try(task)
        problems += [Problem(lines.get((task.id, block), lines.get((task.id, f"task {task.id}"), 1)), task.id, why) for block, why in bad]
        untested += [f"`{task.id}`: {n}" for n in notes]
        solved += counts[0]
        wrongs += counts[1]
    return Result(suite.name, sorted(problems, key=lambda p: p.line), untested, _summary(suite, solved, wrongs))


def _summary(suite: Suite, solved: int, wrongs: int) -> str:
    def many(n: int, what: str) -> str:
        return f"{n} {what}" + ("" if n == 1 else "s")

    return (f"{many(len(suite.tasks), 'task')}. {many(solved, 'solution')} passed; "
            f"{many(wrongs, 'wrong answer')} and an agent that does nothing failed, as they should.")


def _try(task: Task) -> tuple[list[tuple[str, str]], list[str], tuple[int, int]]:
    """Problems with the block each is about, what couldn't be tested, and how many solutions and wrong answers did as they should."""
    bad: list[tuple[str, str]] = []
    notes: list[str] = []
    solved = wrongs = 0
    names = list(dict.fromkeys(n for t in task.turns for n in t.wrong))
    has_solution = any(t.solution for t in task.turns)

    def rounds_of(pick: Callable[[Turn], list[Action]]) -> list[Outcome]:
        rounds = []
        for n in range(TRIALS):
            bound = task.bind("validate", n)
            rounds.append(play(bound, [pick(t) for t in bound.turns]))
        return rounds

    try:
        if has_solution:
            rounds = rounds_of(lambda t: t.solution)
            if failed := next((o for o in rounds if o.verdict == "fail"), None):
                bad.append(("solution", f"its [[solution]] fails: it misses {'; '.join(failed.missed)}"))
            else:
                solved = 1
        for wrong in names:
            verdicts = [o.verdict for o in rounds_of(lambda t, wrong=wrong: t.wrong.get(wrong, t.solution))]
            if "pass" in verdicts:
                some = " for some values" if "fail" in verdicts else ""
                bad.append((f"wrong {wrong}", f"[[wrong {wrong}]] passes{some}, so the checks are too loose, or it isn't wrong"))
            elif "open" in verdicts:
                notes.append(f"[[wrong {wrong}]], which only the {_decider(task)} could catch")
            else:
                wrongs += 1
        if any(o.verdict != "fail" for o in rounds_of(lambda t: [])):
            bad.append(("", "an agent that does nothing passes"))
    except ScriptError as e:
        bad.append(("", str(e)))
    if not has_solution:
        notes.append("whether it can be passed, since it has no [[solution]]")
    if not names:
        notes.append("whether it catches mistakes, since it has no [[wrong …]]")
    if any(t.judges for t in task.turns):
        notes.append("what its AI judge would say")
    if any(t.code for t in task.turns):
        notes.append("whether its [[check]] Python works; it only runs in E2B")
    return bad, notes, (solved, wrongs)


def _decider(task: Task) -> str:
    judges, code = any(t.judges for t in task.turns), any(t.code for t in task.turns)
    return "AI judge or the Python check" if judges and code else "AI judge" if judges else "Python check"


def _python(code: str) -> str:
    # The sandbox is a notebook, so it also takes lines like !pip install and await outside a function.
    plain = "\n".join("pass" if ln.lstrip().startswith(("!", "%")) else ln for ln in code.splitlines())
    try:
        compile(plain, "check", "exec", ast.PyCF_ALLOW_TOP_LEVEL_AWAIT | ast.PyCF_ONLY_AST)
    except (SyntaxError, ValueError) as e:
        return f"its [[check]] isn't Python: {e.msg if isinstance(e, SyntaxError) else e}"
    return ""
