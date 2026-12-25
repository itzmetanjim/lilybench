"""Testing the checks: do they accept a right answer and refuse the others?

Each task is played on a fake Slack by scripted agents: its [[solution]] must pass, a silent
agent must fail and each [[wrong …]] must fail. No model and no real Slack are involved.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import fake_slack as fake

from lilybench.runner import Bench, Config, Trial
from lilybench.script import Action, Suite, Task
from lilybench.slack import Credential

FAST = Config(settle=0.1, patience=0.25, silence=0.3, timeout=1.0, poll=0.02, pause=0, create_channels=True)


@contextmanager
def fake_bench(sender: str = "session", config: Config = FAST) -> Iterator[tuple[Bench, fake.ScriptedAgent]]:
    creds = {"bot": Credential("bot", fake.XOXB)}
    creds[sender] = Credential.session(fake.XOXC, fake.XOXD) if sender == "session" else Credential("user", fake.XOXP)
    with fake.FakeSlack() as slack:
        agent = fake.ScriptedAgent(slack)
        bench = Bench(creds, fake.AGENT, fake.CHANNEL, config, base_url=slack.api_url).connect()
        bench.on_turn = agent.on_turn
        yield bench, agent


def players(task: Task) -> dict[str, Callable[[Task, int], list[Action]]]:
    """Name -> what that agent does on a turn. Turns a wrong answer doesn't cover are played right."""
    out: dict[str, Callable[[Task, int], list[Action]]] = {
        "solution": lambda t, i: t.turns[i].solution, "silent": lambda t, i: [],
    }
    for name in dict.fromkeys(n for t in task.turns for n in t.wrong):
        out[name] = lambda t, i, name=name: t.turns[i].wrong.get(name, t.turns[i].solution)
    return out


def _validate_task(task: Task, trials: int) -> tuple[int, list[str]]:
    mine: list[str] = []
    everyone = players(task)
    if not any(t.solution for t in task.turns):
        mine.append("has no [[solution]], so nothing shows that it can be passed")
        everyone.pop("solution")
    if len(everyone) < 3:
        mine.append("has no [[wrong …]] answer")
    with fake_bench() as (bench, agent):
        right: list[str] = []
        # This judge knows the solution, so it shows that the question, link and verdict get through.
        fake.Judge(agent.slack, lambda said, text: f"[RESPONSE] {'[PASS]' if said == right else '[FAIL]'}")
        for name, choose in everyone.items():
            agent.choose = choose
            for n in range(trials):
                right[:] = [a.arg for t in task.bind("validate", n).turns for a in t.solution if a.kind == "reply"]
                r = bench.run_trial(task, "validate", n)
                want = "pass" if name == "solution" else "fail"
                if r.status != want:
                    mine.append(f"'{name}' should {want} but got {r.status}: {_why(r)}")
                    break
    return len(everyone), mine


def validate(suite: Suite, trials: int = 3, report: Callable[[str], None] = print) -> list[str]:
    problems: list[str] = []
    with ThreadPoolExecutor(8) as pool:  # each task has a fake Slack of its own
        for task, (count, mine) in zip(suite.tasks, pool.map(lambda t: _validate_task(t, trials), suite.tasks), strict=True):
            report(f"{'FAIL' if mine else 'ok  '}  {task.id}: {count} scripted agents, {trials} trials each")
            for m in mine:
                report(f"        {m}")
            problems += [f"{task.id}: {m}" for m in mine]
    return problems


def _why(r: Trial) -> str:
    if r.error:
        return r.error
    said = [e.get("text", "") for e in r.transcript if e["type"] in ("reply", "post", "dm")]
    return "; ".join([f"{'held' if c['ok'] else 'failed'}: {c['check']}" for c in r.checks]
                     + [f"unwanted: {v}" for v in r.violations] + [f"said {said!r}"])
