"""[[check]] code and the optional judge: the two things that run other programs."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile

E2B_KEY = "E2B_API_KEY"


class CheckUnavailable(RuntimeError):
    pass


def _safe_env() -> dict[str, str]:
    """No Slack or other credentials for code that a script or an agent's reply can influence."""
    return {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "SYSTEMROOT", "TMPDIR") if k in os.environ}


class _RunPython:
    """Runs a check with ``__`` set to the list of replies, as in v1, plus ``state`` in v2.

    It fails when the code raises, so a plain ``assert`` is a check. The code runs in an E2B
    sandbox, or on this machine only when that was asked for.
    """

    @staticmethod
    def available() -> bool:
        return bool(os.environ.get(E2B_KEY))

    def __call__(self, code: str, responses: list[str], state: dict | None, local: bool) -> tuple[bool, str]:
        setup = f"__ = {responses!r}\n" + (f"state = {state!r}\n" if state is not None else "")
        if self.available():
            return self._e2b(setup + code)
        if local:
            return self._here(setup + code)
        raise CheckUnavailable("a [[check]] needs E2B_API_KEY, or --local-checks to run it on this machine")

    @staticmethod
    def _e2b(code: str) -> tuple[bool, str]:
        try:
            from e2b_code_interpreter import Sandbox
        except ImportError:
            raise CheckUnavailable("install lilybench[e2b] to run [[check]] blocks in a sandbox") from None
        try:
            with Sandbox.create(api_key=os.environ[E2B_KEY]) as sbx:
                execution = sbx.run_code(code)
        except Exception as e:
            raise CheckUnavailable(f"the E2B sandbox didn't run ({type(e).__name__})") from None
        parts = list(execution.logs.stdout)
        if execution.error:
            parts.append(f"{execution.error.name}: {execution.error.value}")
        return not execution.error, "\n".join(parts)

    @staticmethod
    def _here(code: str) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory() as tmp:
            try:
                p = subprocess.run([sys.executable, "-I", "-"], input=code, capture_output=True, text=True,
                                   timeout=30, cwd=tmp, env=_safe_env())
            except subprocess.TimeoutExpired:
                return False, "TimeoutError: the check ran for more than 30 seconds"
        lines = [p.stdout.rstrip("\n")] if p.stdout.strip() else []
        if p.returncode:
            lines.append((p.stderr.strip().splitlines() or ["the check failed"])[-1])
        return p.returncode == 0, "\n".join(lines)


run_python = _RunPython()


def run_judge(command: str, data: dict) -> dict:
    """An opinion, kept apart from the score. The command reads JSON and prints {"score": 0-1, "reason": "…"}."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("SLACK_") and k != E2B_KEY}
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
