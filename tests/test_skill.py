"""The skill for writing benches has to match the real format."""

import re
from html import escape
from pathlib import Path

import pytest
from conftest import FAST
from played import play

from lilybench import bot
from lilybench.canvas import canvas_html_to_text
from lilybench.checks import Check
from lilybench.place import read_channel
from lilybench.script import ACTIONS, NEEDS, ScriptError, make_values, parse_blocks, parse_suite, version_of
from lilybench.validate import validate

FOLDER = Path(__file__).parent.parent / "skills" / "lilybench-benches"
SKILL = (FOLDER / "SKILL.md").read_text("utf-8")
SCRIPTS = re.findall(r"^```lilybench\n(.*?)^```$", SKILL, re.M | re.S)


def table(heading):
    """The code spans in the first column of the table under a heading, and all code spans in it."""
    part = re.split(r"^#+ ", SKILL.split(f"\n{heading}\n", 1)[1], maxsplit=1, flags=re.M)[0]
    rows = [r for r in part.splitlines() if r.startswith("| `")]
    spans = [re.findall(r"`([^`]+)`", r.replace("\\|", "¦")) for r in rows]
    return [[s.replace("¦", "|") for s in row] for row in spans]


def test_front_matter():
    front = re.match(r"---\nname: (\S+)\ndescription: (.+)\n---\n", SKILL)
    assert front.group(1) == FOLDER.name and len(front.group(2)) <= 1024


def test_there_are_examples():
    assert len(SCRIPTS) == 5


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda s: re.search(r"suite: (\S+)", s).group(1))
def test_examples_validate_also_from_a_canvas(script):
    suite = parse_suite(script)
    assert play(suite, 2, lambda line: None) == []
    assert validate(script).problems == []
    # A code block in a canvas, with line breaks either way Slack may write them.
    for br in ("<br>", "\n"):
        html = f"<h1>lilybench: x</h1><pre class='prettyprint'>{escape(script).replace(chr(10), br)}</pre><p>\u200b</p>"
        assert parse_suite(canvas_html_to_text(html)).digest == suite.digest


def test_every_check_in_the_table_is_one():
    rows = table("### Checks")
    checks = [s for row in rows for s in row if re.match(r"(no )?(reply|post|dm|topic|file|reaction|pin) ", s)]
    assert len(rows) == 14 and len(checks) >= 20
    for c in checks + ["no reaction eyes on prompt", "no pin on prompt"]:
        Check.parse(c)
        assert f"`{c}`" in SKILL.replace("\\|", "|")


def test_tables_are_complete():
    assert {row[0].split(":")[0] for row in table("### `[[solution]]` and `[[wrong name]]`")} == set(ACTIONS)
    assert set(NEEDS) <= {s for row in table("### `[[task name]]`") for s in row}
    kinds = [row[0] for row in table("### `[[vars]]`")]
    make_values([("a", "int 1 9"), ("b", "int 1 9"), *((f"v{i}", k) for i, k in enumerate(kinds))], __import__("random").Random(1))
    blocks = {b for row in table("### Blocks in a task") for b in re.findall(r"\[\[(\w+)", " ".join(row[:2]))}
    assert blocks == {"vars", "thread", "channel", "send", "expect", "forbid", "ai_judge", "check", "print", "echo", "solution", "wrong"}


def test_run_messages_work():
    suite = parse_suite(SCRIPTS[0].replace("category: actions", "category: safety"))
    options = [row[0] for row in table("## Running it")[3:]]
    assert len(options) == 8
    for word in options:
        bot.read_options(read_channel([word])[1], FAST, suite)


def test_the_run_message_has_no_options():
    runs = re.findall(r"@lilybench @AGENT <canvas link>[^`\n]*", SKILL)
    assert len(runs) == 2 and set(runs) == {"@lilybench @AGENT <canvas link>"}
    assert "Don't add a repeat count such as `x3`" in SKILL


def test_fragments_and_placeholder():
    judge, check = (re.search(rf"^```\n(\[\[{b}\]\]\n.*?)^```$", SKILL, re.M | re.S).group(1) for b in ("ai_judge", "check"))
    head = "[[lilybench v2]]\n[[task t]]\n[[vars]]\nname = name\n[[send]]\n<@agent> hi\n"
    turn = parse_suite(head + judge + check).tasks[0].turns[0]
    assert turn.judges and "assert" in turn.code
    with pytest.raises(ScriptError, match="has to mention"):
        parse_suite(head + judge.replace("@lilybench", "<@JUDGE_USER_ID>"))


def test_v1_example():
    v1 = re.search(r"^```lilybench-v1\n(.*?)^```$", SKILL, re.M | re.S).group(1)
    blocks = parse_blocks(v1)
    assert version_of(blocks) == 1 and [b for b, _ in blocks] == ["lilybench v1", "send", "echo", "check", "end"]


def test_the_thread_link_is_never_left_out():
    blocks = re.findall(r"^\[\[ai_judge[^\]]*\]\]\n(.*?)(?=^\[\[|^```)", SKILL, re.M | re.S)
    assert len(blocks) >= 2 and all("$THREAD_LINK" in b for b in blocks)
    assert "[[ai_judge force]]" in SKILL and "only when the person asked" in SKILL
    assert SKILL.index("@lilybench validate <canvas link>") < SKILL.index("@lilybench @AGENT <canvas link>")
