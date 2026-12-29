"""
The suite's own guards fail on the mistakes they exist to catch.

Each guard is run on a marker or a value made wrong on purpose, since a
guard that never fires looks the same as one that has nothing to catch.
The ones that live in the suite's pytest hooks run on a small test file
in a pytest session of its own.
"""

from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import pytest
from execution_testing.forks import Fork

from . import forks
from .conftest import NO_SKIPS
from .forks import (
    SPEC_PACKAGES,
    check_fork_range,
    check_targets,
    defines,
    forks_of,
    requires,
    targets,
)
from .spec_api import NO_ZERO, zeroed

FORKS = list(SPEC_PACKAGES)
OLDEST, NEWEST = FORKS[0], FORKS[-1]
# A function, a class, and a name a module only imports, on every fork.
A_FUNCTION = "vm.gas.calculate_memory_gas_cost"
A_CLASS = "blocks.Header"
AN_IMPORT = "vm.runtime.Uint"


def marked(*markers: pytest.MarkDecorator) -> Any:
    """Return a stand-in for a collected test that carries `markers`."""
    marks = [marker.mark for marker in markers]
    return SimpleNamespace(
        nodeid="test_made_up",
        iter_markers=lambda name: [m for m in marks if m.name == name],
    )


def defined_only_on(fork: Fork, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every name look defined on `fork` and nowhere else."""
    monkeypatch.setattr(forks, "defines", lambda other, _: other == fork)


def test_a_function_target_passes() -> None:
    """A function every fork defines is accepted and keeps every fork."""
    item = marked(targets(A_FUNCTION))
    check_targets(item)
    assert forks_of(item) == FORKS


def test_an_imported_name_is_not_defined() -> None:
    """A name a module imports is not one it defines."""
    assert defines(NEWEST, A_FUNCTION)
    assert not defines(NEWEST, AN_IMPORT)
    with pytest.raises(ValueError, match="no fork defines"):
        check_targets(marked(targets(AN_IMPORT)))


def test_a_class_is_not_a_target() -> None:
    """A test cannot be seen to call a class, so one is rejected."""
    with pytest.raises(ValueError, match="is not a function"):
        check_targets(marked(targets(A_CLASS)))


def test_a_target_a_later_fork_lacks_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A function that stops being defined is a rename, and is rejected."""
    defined_only_on(OLDEST, monkeypatch)
    module = SimpleNamespace(up=lambda: None)
    monkeypatch.setattr(forks, "spec_module", lambda *_: module)
    with pytest.raises(ValueError, match="missing from"):
        check_targets(marked(targets("made.up")))


def test_a_target_a_middle_fork_lacks_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A function the newest fork has again is still missing in between."""
    ends = (OLDEST, NEWEST)
    monkeypatch.setattr(forks, "defines", lambda fork, _: fork in ends)
    module = SimpleNamespace(up=lambda: None)
    monkeypatch.setattr(forks, "spec_module", lambda *_: module)
    with pytest.raises(ValueError, match=f"missing from {FORKS[1].name()}"):
        check_targets(marked(targets("made.up")))


def test_a_name_in_a_module_no_fork_has_is_not_defined() -> None:
    """A path through a module that does not exist defines nothing."""
    assert not defines(NEWEST, "no_such_module.calculate")


@pytest.mark.parametrize(
    "marker, message",
    [
        (pytest.mark.targets, "takes one or more names"),
        (pytest.mark.targets(names=[A_FUNCTION]), "takes one or more names"),
        (pytest.mark.targets(A_FUNCTION, one_of=["x"]), "takes one or more"),
        (pytest.mark.requires, "takes one condition"),
        (pytest.mark.requires("Osaka"), "takes one condition"),
        (pytest.mark.requires(bool, bool), "takes one condition"),
        (pytest.mark.requires(condition=bool), "takes one condition"),
        (pytest.mark.requires(bool, also=bool), "takes one condition"),
    ],
)
def test_a_marker_the_suite_would_misread_fails(
    marker: pytest.MarkDecorator, message: str
) -> None:
    """A marker with no name, a keyword or the wrong arguments is rejected."""
    with pytest.raises(ValueError, match=message):
        check_targets(marked(marker))


@pytest.mark.parametrize(
    "answer",
    [
        lambda fork: fork.is_eip_enabled,
        lambda _: None,
        lambda fork: [fork],
        lambda fork: fork is OLDEST or 1,
    ],
    ids=["method_not_called", "none", "list", "bool_on_one_fork"],
)
def test_a_condition_must_answer_with_a_bool(answer: Any) -> None:
    """A condition that forgot to call a method is truthy, and is rejected."""
    with pytest.raises(ValueError, match="not a bool"):
        forks_of(marked(requires(answer)))


def test_every_marker_on_a_test_counts() -> None:
    """A second `requires` or `targets` marker narrows the forks further."""
    assert forks_of(marked(only_on(FORKS), only_on(FORKS[-2:]))) == FORKS[-2:]
    with pytest.raises(ValueError, match="no fork defines"):
        check_targets(marked(targets(A_FUNCTION), targets("vm.gas.nope")))


def only_on(allowed: List[Fork]) -> pytest.MarkDecorator:
    """Return a `requires` marker that holds on the `allowed` forks."""
    return requires(lambda fork: fork in allowed)


def test_a_fork_range_must_reach_the_newest_fork() -> None:
    """A test runs on every fork from its first to the newest, or fails."""
    check_fork_range(marked(only_on(FORKS)))
    check_fork_range(marked(only_on(FORKS[-1:])))
    with pytest.raises(ValueError, match="no fork meets"):
        check_fork_range(marked(only_on([])))
    with pytest.raises(ValueError, match=f"not on {NEWEST.name()}"):
        check_fork_range(marked(only_on(FORKS[:-1])))
    with pytest.raises(ValueError, match=f"not on {FORKS[1].name()}"):
        check_fork_range(marked(only_on([FORKS[0], *FORKS[2:]])))


@dataclass
class Inner:
    """A field type with no zero value."""

    value: int


@dataclass
class Outer:
    """A dataclass to fill."""

    count: int
    inner: Inner


def test_zeroed_rejects_a_field_that_does_not_exist() -> None:
    """An override that names no field fails, and one for some forks may."""
    with pytest.raises(TypeError, match="no field"):
        zeroed(Outer, cuont=1)
    assert zeroed(Outer, where_present={"cuont": 1}, count=2).count == 2


def test_zeroed_does_not_invent_a_nested_value() -> None:
    """A field with no zero value fails when it is read or tested."""
    built = zeroed(Outer, count=1)
    assert built.inner is NO_ZERO
    with pytest.raises(AttributeError):
        _ = built.inner.value
    with pytest.raises(TypeError):
        bool(built.inner)


INNER_CONFTEST = "from tests_property.conftest import *  # noqa: F403\n"
INNER_IMPORTS = """
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

from tests_property.forks import requires, targets
"""


@pytest.fixture
def suite(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> pytest.Pytester:
    """Return a pytest session that loads the suite's hooks."""
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1]))
    pytester.makeconftest(INNER_CONFTEST)
    return pytester


def run(suite: pytest.Pytester, tests: str, *args: str) -> pytest.RunResult:
    """Run `tests` as a test file in a pytest process of its own."""
    suite.makepyfile(test_inner=INNER_IMPORTS + tests)
    return suite.runpytest_subprocess("-p", "no:cacheprovider", *args)


def test_a_test_runs_on_the_forks_its_markers_allow(
    suite: pytest.Pytester,
) -> None:
    """A test runs once per fork, and a parameter's marker deselects."""
    berlin_on = sum(1 for fork in FORKS if fork.is_eip_enabled(2929))
    assert 0 < berlin_on < len(FORKS)
    result = run(
        suite,
        """
import pytest

def test_every_fork(fork):
    pass

@pytest.mark.parametrize(
    "case",
    [
        "always",
        pytest.param(
            "warm", marks=requires(lambda fork: fork.is_eip_enabled(2929))
        ),
    ],
)
def test_by_parameter(fork, case):
    pass
""",
    )
    result.assert_outcomes(passed=2 * len(FORKS) + berlin_on)
    result.stdout.fnmatch_lines([f"*{len(FORKS) - berlin_on} deselected*"])


def test_one_test_id_runs_alone(suite: pytest.Pytester) -> None:
    """A test selected by its id runs, off the newest fork too."""
    result = run(
        suite,
        "def test_every_fork(fork):\n    pass\n",
        f"test_inner.py::test_every_fork[{OLDEST.name()}]",
    )
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    "tests, message",
    [
        pytest.param(
            """
@targets("vm.gas.no_such_function")
def test_misspelled(fork):
    pass
""",
            "*no fork defines vm.gas.no_such_function*",
            id="misspelled_target",
        ),
        pytest.param(
            f"""
@requires(lambda fork: fork.name() != "{FORKS[1].name()}")
def test_skips_a_fork(fork):
    pass
""",
            f"*runs from {OLDEST.name()} but not on {FORKS[1].name()}*",
            id="fork_skipped_by_the_test",
        ),
        pytest.param(
            f"""
import pytest

@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            "gap",
            marks=requires(lambda fork: fork.name() != "{FORKS[1].name()}"),
        )
    ],
)
def test_skips_a_fork(fork, case):
    pass
""",
            f"*runs from {OLDEST.name()} but not on {FORKS[1].name()}*",
            id="fork_skipped_by_a_parameter",
        ),
        pytest.param(
            """
import pytest

@pytest.mark.parametrize(
    "case",
    [pytest.param("typo", marks=targets("vm.gas.no_such_function"))],
)
def test_misspelled(fork, case):
    pass
""",
            "*no fork defines vm.gas.no_such_function*",
            id="misspelled_target_on_a_parameter",
        ),
        pytest.param(
            """
@requires(lambda fork: False)
def test_runs_nowhere(fork):
    pass
""",
            "*no fork meets the requirements of*test_runs_nowhere*",
            id="no_fork_qualifies",
        ),
        pytest.param(
            """
class TestGrouped:
    def test_in_a_class(self, fork):
        pass
""",
            "*is a method; a test that takes `fork` is a function*",
            id="method",
        ),
        pytest.param(
            """
@requires(lambda fork: 1)
def test_answers_with_a_number(fork):
    pass
""",
            "*a `requires` condition gave 1 and not a bool*",
            id="condition_that_is_no_bool",
        ),
        pytest.param(
            """
@requires(lambda fork: fork.no_such_method())
def test_misspells_a_method(fork):
    pass
""",
            "*a `requires` condition raised AttributeError*",
            id="condition_that_raises",
        ),
        pytest.param(
            """
import pytest

@pytest.mark.parametrize(
    "case",
    [pytest.param("no_argument", marks=requires(lambda: True))],
)
def test_takes_no_argument(fork, case):
    pass
""",
            "*a `requires` condition raised TypeError*",
            id="condition_that_raises_on_a_parameter",
        ),
        pytest.param(
            """
import pytest

@pytest.mark.parametrize(
    "case",
    [pytest.param("xfails", marks=requires(lambda _: pytest.xfail("no")))],
)
def test_expects_failure_in_a_condition(fork, case):
    pass
""",
            "*a `requires` condition raised XFailed: no*",
            id="condition_that_expects_failure",
        ),
        pytest.param(
            """
import pytest

@pytest.mark.parametrize(
    "case",
    [pytest.param("fails", marks=requires(lambda _: pytest.fail("no")))],
)
def test_fails_in_a_condition(fork, case):
    pass
""",
            "*a `requires` condition raised Failed: no*",
            id="condition_that_fails",
        ),
        pytest.param(
            """
import pytest

@requires(lambda fork: pytest.skip("not here"))
def test_skips_in_a_condition(fork):
    pass
""",
            "*a `requires` condition raised Skipped: not here*",
            id="condition_that_skips",
        ),
        pytest.param(
            """
@targets(3)
def test_names_a_number(fork):
    pass
""",
            "*`targets` takes one or more names*",
            id="target_that_is_no_name",
        ),
        pytest.param(
            """
@requires(lambda fork: True)
def test_takes_no_fork():
    pass
""",
            "*has a `requires` marker and does not use the `fork` fixture*",
            id="condition_without_the_fork",
        ),
        pytest.param(
            """
@targets("vm.gas.calculate_memory_gas_cost")
def test_takes_no_fork():
    pass
""",
            "*has a `targets` marker and does not use the `fork` fixture*",
            id="marker_without_the_fork",
        ),
        pytest.param(
            """
import pytest

@pytest.mark.target("vm.gas.calculate_memory_gas_cost")
def test_misspells_a_marker(fork):
    pass
""",
            "*has a marker the suite does not use, `target`*",
            id="misspelled_marker",
        ),
        pytest.param(
            """
import pytest

@pytest.mark.skip(reason="later")
def test_is_skipped(fork):
    pass
""",
            "*is marked `skip` (later); a property passes on every fork*",
            id="skipped",
        ),
        pytest.param(
            """
import pytest

@pytest.mark.xfail(reason="known")
def test_expects_to_fail(fork):
    assert False
""",
            "*is marked `xfail` (known); a property passes on every fork*",
            id="expected_to_fail",
        ),
        pytest.param(
            """
import pytest

@pytest.mark.parametrize("case", [])
def test_has_no_cases(fork, case):
    pass
""",
            "*is marked `skip` (got empty parameter set*",
            id="no_parameters",
        ),
        pytest.param(
            """
import pytest

@pytest.mark.skipif(False, reason="never")
def test_may_be_skipped(fork):
    pass
""",
            "*is marked `skipif` (never); a property passes on every fork*",
            id="skipped_on_a_condition",
        ),
        pytest.param(
            """
import pytest

pytestmark = pytest.mark.slow

def test_in_a_marked_module(fork):
    pass
""",
            "*has a marker the suite does not use, `slow`*",
            id="marker_on_the_module",
        ),
        pytest.param(
            """
import pytest

@pytest.mark.skip(reason="later")
def test_takes_no_fork():
    assert False
""",
            "*is marked `skip` (later); a property passes on every fork*",
            id="skipped_without_the_fork",
        ),
    ],
)
def test_a_wrong_marker_fails_its_test(
    suite: pytest.Pytester, capsys: Any, tests: str, message: str
) -> None:
    """A marker that would hide a fork or a test fails it with the reason."""
    result = run(suite, tests)
    capsys.readouterr()
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    # pytest also warns about a marker it does not know.
    assert result.parseoutcomes().keys() - {"warnings"} == {"errors"}
    assert fnmatch(" ".join(result.outlines + result.errlines), message)


@pytest.mark.parametrize(
    "tests, reason",
    [
        pytest.param(
            """
def test_skips_itself(fork):
    pytest.skip("not today")
""",
            "*Skipped: not today*",
            id="in_its_body",
        ),
        pytest.param(
            """
@pytest.fixture
def unavailable():
    pytest.skip("not here")

def test_skips_in_a_fixture(fork, unavailable):
    assert False
""",
            "*Skipped: not here*",
            id="in_a_fixture",
        ),
        pytest.param(
            """
def test_takes_no_fork():
    pytest.skip("not ever")
""",
            "*Skipped: not ever*",
            id="without_the_fork",
        ),
        pytest.param(
            """
def test_expects_to_fail(fork):
    pytest.xfail("known")
""",
            "*expected to fail (known)*",
            id="by_expecting_to_fail",
        ),
        pytest.param(
            """
def test_marks_itself(fork, request):
    request.applymarker(pytest.mark.xfail(reason="marked late"))
    assert False
""",
            "*expected to fail (marked late)*",
            id="by_a_marker_it_adds",
        ),
        pytest.param(
            """
def test_passes_expecting_to_fail(fork, request):
    request.applymarker(pytest.mark.xfail(reason="marked late"))
""",
            "*expected to fail (marked late)*",
            id="by_a_marker_it_adds_and_passes",
        ),
        pytest.param(
            """
missing = pytest.importorskip("no_such_module_anywhere")

def test_is_never_collected(fork):
    pass
""",
            "*test_inner.py skipped itself*",
            id="as_a_module",
        ),
    ],
)
def test_a_test_that_skips_as_it_runs_fails(
    suite: pytest.Pytester, capsys: Any, tests: str, reason: str
) -> None:
    """A property that skips or expects to fail once running fails."""
    result = run(suite, "import pytest\n" + tests)
    capsys.readouterr()
    assert result.ret != pytest.ExitCode.OK
    assert not result.parseoutcomes().keys() & {"passed", "skipped", "xfailed"}
    result.stdout.fnmatch_lines([f"*{NO_SKIPS}:{reason}"])


def test_a_skip_as_a_test_is_torn_down_fails(
    suite: pytest.Pytester, capsys: Any
) -> None:
    """A fixture that skips after its test has passed fails the run."""
    tests = """
import pytest

@pytest.fixture
def gone_afterwards():
    yield
    pytest.skip("too late")

def test_skips_as_it_is_torn_down(fork, gone_afterwards):
    pass
"""
    result = run(suite, tests)
    capsys.readouterr()
    assert result.ret != pytest.ExitCode.OK
    assert "skipped" not in result.parseoutcomes()
    result.stdout.fnmatch_lines([f"*{NO_SKIPS}:*Skipped: too late*"])


WRONG_BESIDE_RIGHT = """
def test_sound(fork):
    pass

@targets("vm.gas.no_such_function")
def test_misspelled(fork):
    pass
"""
WRONG_PARAMETER = """
import pytest

@pytest.mark.parametrize(
    "case",
    ["sound", pytest.param("typo", marks=targets("vm.gas.no_such_function"))],
)
def test_by_parameter(fork, case):
    pass
"""
STOPS_EARLY = f"""
def test_sound(fork):
    pass

@requires(lambda fork: fork.name() == "{OLDEST.name()}")
def test_stops_early(fork):
    pass
"""


@pytest.mark.parametrize(
    "tests, args, errors, passed",
    [
        pytest.param(
            WRONG_BESIDE_RIGHT, [], len(FORKS), len(FORKS), id="whole_run"
        ),
        pytest.param(
            WRONG_BESIDE_RIGHT, ["-k", NEWEST.name()], 1, 1, id="one_fork"
        ),
        pytest.param(
            WRONG_BESIDE_RIGHT,
            [f"test_inner.py::test_misspelled[{NEWEST.name()}]"],
            1,
            0,
            id="one_test_id",
        ),
        pytest.param(
            STOPS_EARLY, ["-k", NEWEST.name()], 1, 1, id="a_fork_it_left_out"
        ),
        pytest.param(
            WRONG_PARAMETER,
            [],
            len(FORKS),
            len(FORKS),
            id="beside_a_sound_parameter",
        ),
    ],
)
def test_a_wrong_marker_fails_on_every_fork_selected(
    suite: pytest.Pytester,
    capsys: Any,
    tests: str,
    args: List[str],
    errors: int,
    passed: int,
) -> None:
    """Selecting a fork or a test does not hide it, or stop a sound test."""
    result = run(suite, tests, *args)
    capsys.readouterr()
    outcomes = result.parseoutcomes()
    assert outcomes["errors"] == errors
    assert outcomes.get("passed", 0) == passed


def test_a_wrong_marker_stops_a_listing_of_the_tests(
    suite: pytest.Pytester, capsys: Any
) -> None:
    """
    A run that only collects cannot fail the test, so it stops, whether
    or not the wrong test is among those selected.
    """
    result = run(suite, WRONG_BESIDE_RIGHT, "--collect-only", "-k", "sound")
    capsys.readouterr()
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*no fork defines vm.gas.no_such_function*"])


def test_a_wrong_marker_is_reported_from_a_worker(
    suite: pytest.Pytester, capsys: Any
) -> None:
    """The reason survives a run that is split over workers."""
    tests = """
import pytest

@pytest.mark.parametrize(
    "case", [pytest.param("typo", marks=targets("vm.gas.no_such_function"))]
)
def test_misspelled(fork, case):
    pass
"""
    result = run(suite, tests, "-n", "2")
    capsys.readouterr()
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(["*no fork defines vm.gas.no_such_function*"])


def test_a_test_must_call_what_it_names(
    suite: pytest.Pytester, capsys: Any
) -> None:
    """
    A test fails if it never calls a function it names. A call from a
    helper counts, and one from inside the spec does not.
    """
    result = run(
        suite,
        """
from ethereum_types.numeric import Uint

def helper(gas):
    return gas.calculate_memory_gas_cost(Uint(32))

@targets("vm.gas.calculate_memory_gas_cost")
def test_calls_it(fork, gas):
    gas.calculate_memory_gas_cost(Uint(32))

@targets("vm.gas.calculate_memory_gas_cost")
def test_calls_it_through_a_helper(fork, gas):
    helper(gas)

@targets("vm.gas.calculate_memory_gas_cost")
def test_never_calls_it(fork, gas):
    pass

@targets("vm.gas.calculate_memory_gas_cost")
def test_only_the_spec_calls_it(fork, gas):
    gas.calculate_gas_extend_memory(bytearray(), [(Uint(0), Uint(32))])

@targets("transactions.validate_transaction")
def test_calls_it_where_another_module_imported_it(fork, spec):
    try:
        spec.module("fork").validate_transaction()
    except TypeError:
        pass

@targets("vm.gas.calculate_memory_gas_cost")
def test_calls_it_and_raises(fork, gas):
    gas.calculate_memory_gas_cost(Uint(32))
    raise RuntimeError

def test_the_function_is_put_back(fork, gas, spec):
    assert not hasattr(gas.calculate_memory_gas_cost, "__wrapped__")
    imported = spec.module("fork").validate_transaction
    assert not hasattr(imported, "__wrapped__")
""",
        "-k",
        NEWEST.name(),
        "-p",
        "no:randomly",
    )
    capsys.readouterr()
    result.assert_outcomes(passed=4, failed=3)
    result.stdout.fnmatch_lines(
        [
            "*AssertionError: the test never called*",
            "*AssertionError: the test never called*",
            "FAILED *test_never_calls_it*",
            "FAILED *test_only_the_spec_calls_it*",
        ]
    )


@pytest.mark.parametrize("profile", ["dev", "long"])
def test_a_random_profile_does_not_hold_a_test_to_what_it_names(
    suite: pytest.Pytester, profile: str
) -> None:
    """
    A random run may not reach every function a test names, so only the
    `ci` profile fails a test that never calls one.
    """
    result = run(
        suite,
        """
@targets("vm.gas.calculate_memory_gas_cost")
def test_never_calls_it(fork, gas):
    pass
""",
        "-k",
        NEWEST.name(),
        f"--hypothesis-profile={profile}",
    )
    result.assert_outcomes(passed=1)


DRAWS = """
def record(name, fork, value):
    with Path("draws.txt").open("a") as draws:
        draws.write(f"{name} {fork.name()} {value}\\n")

@given(value=st.integers(0, 2**64))
def test_draws(fork, value):
    record("first", fork, value)

@given(value=st.integers(0, 2**64))
def test_draws_too(fork, value):
    record("second", fork, value)
"""


def draws(suite: pytest.Pytester, *args: str) -> List[str]:
    """Run a test that records what it draws, and return the record."""
    record = suite.path / "draws.txt"
    record.unlink(missing_ok=True)
    forks = f"{OLDEST.name()} or {NEWEST.name()}"
    run(suite, DRAWS, "-k", forks, *args).assert_outcomes(passed=4)
    return record.read_text().splitlines()


def drawn(lines: List[str], test: str, fork: Fork) -> List[str]:
    """Return the values one test drew on one fork."""
    start = f"{test} {fork.name()} "
    return [line for line in lines if line.startswith(start)]


def test_the_default_profile_draws_the_same_inputs_every_run(
    suite: pytest.Pytester,
) -> None:
    """
    Two runs draw the same 50 inputs, two forks and two tests draw
    different ones, and `--hypothesis-seed` changes them all.
    """
    first = draws(suite)
    assert first == draws(suite)
    assert distinct_draws(first) == 50
    for seed in ("7", "0"):
        reseeded = draws(suite, f"--hypothesis-seed={seed}")
        assert reseeded != first
        assert reseeded == draws(suite, f"--hypothesis-seed={seed}")
        assert distinct_draws(reseeded) == 50


def distinct_draws(lines: List[str]) -> int:
    """
    Return how many inputs each test drew on each fork, once no two of
    them drew the same ones.
    """
    values = [
        tuple(line.split()[2] for line in drawn(lines, test, fork))
        for test in ("first", "second")
        for fork in (OLDEST, NEWEST)
    ]
    assert len(set(values)) == len(values)
    (count,) = {len(drawn) for drawn in values}
    return count


def test_the_dev_profile_is_random_on_a_ci_runner(
    suite: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two runs at the `dev` profile draw different inputs where CI is set."""
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert draws(suite, "--hypothesis-profile=dev") != draws(
        suite, "--hypothesis-profile=dev"
    )
