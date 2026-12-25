from lilybench.canvas import builtin_suites, fetch_script
from lilybench.script import parse_suite
from lilybench.validate import validate


def test_every_built_in_check_accepts_right_and_refuses_wrong():
    for name in builtin_suites():
        assert validate(parse_suite(fetch_script(name)), trials=2) == []


def test_validate_notices_a_bad_check():
    s = parse_suite("[[lilybench v2]]\n[[task a]]\n[[send]]\n<@agent> 1+1?\n[[expect]]\nreply count == 1\n[[solution]]\nreply: 2\n[[wrong x]]\nreply: 3")
    assert "'x' should fail but got pass" in validate(s, 1, lambda line: None)[0]
