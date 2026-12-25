"""[[check]] code, which runs in an E2B sandbox, and the optional judge."""

from __future__ import annotations

import json
import os
import shlex
import subprocess


class CheckUnavailable(RuntimeError):
    pass


def can_run_python() -> bool:
    return bool(os.environ.get("E2B_API_KEY"))


def run_python(code: str, responses: list[str], state: dict | None = None) -> tuple[bool, str]:
    """Runs a check with ``__`` set to the list of replies, plus ``state`` in v2 scripts.

    It fails when the code raises, so a plain ``assert`` is a check.
    """
    if not can_run_python():
        raise CheckUnavailable("a [[check]] needs E2B_API_KEY")
    from e2b_code_interpreter import Sandbox

    setup = f"__ = {responses!r}\n" + (f"state = {state!r}\n" if state is not None else "")
    try:
        with Sandbox.create(api_key=os.environ["E2B_API_KEY"]) as sbx:
            execution = sbx.run_code(setup + code)
    except Exception as e:
        raise CheckUnavailable(f"the E2B sandbox didn't run ({type(e).__name__})") from None
    parts = list(execution.logs.stdout)
    if execution.error:
        parts.append(f"{execution.error.name}: {execution.error.value}")
    return not execution.error, "\n".join(parts)


def run_judge(command: str, data: dict) -> dict:
    """An opinion, kept apart from the score. The command reads JSON and prints {"score": 0-1, "reason": "…"}."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("SLACK_") and k != "E2B_API_KEY"}
    try:
        p = subprocess.run(shlex.split(command), input=json.dumps(data), capture_output=True, text=True,
                           timeout=120, env=env)
        out = json.loads(p.stdout)
        score = float(out["score"])
        if p.returncode or not 0 <= score <= 1:
            raise ValueError
        return {"score": score, "reason": str(out.get("reason", ""))[:1000]}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as e:
        return {"score": None, "reason": f"the judge gave no usable answer ({type(e).__name__})"}
