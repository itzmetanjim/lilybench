from validate import validate

from lilybench.canvas import builtin_suites, fetch_script
from lilybench.script import parse_suite


def test_every_built_in_check_accepts_right_and_refuses_wrong():
    for name in builtin_suites():
        assert validate(parse_suite(fetch_script(name, None)), trials=2) == []


def test_an_ai_judged_script_validates():
    s = parse_suite("[[lilybench v2]]\n[[task a]]\n[[vars]]\nn = int 1 99\n[[send]]\n<@agent> say {{n}}\n[[ai_judge]]\n@lilybench is it {{n}} in $THREAD_LINK?\n"
                    "[[solution]]\nreply: {{n}}\n[[wrong x]]\nreply: 100")
    assert validate(s, 2) == []


def test_validate_notices_a_bad_check():
    s = parse_suite("[[lilybench v2]]\n[[task a]]\n[[send]]\n<@agent> 1+1?\n[[expect]]\nreply count == 1\n[[solution]]\nreply: 2\n[[wrong x]]\nreply: 3")
    assert "'x' should fail but got pass" in validate(s, 1, lambda line: None)[0]
