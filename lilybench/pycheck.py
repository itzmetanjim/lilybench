"""[[check]] code, which runs in an E2B sandbox."""

from __future__ import annotations

import os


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
