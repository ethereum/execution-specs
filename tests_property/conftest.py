"""
Hypothesis profiles, the fork axis and the spec module fixtures.

The `ci` profile is the default and seeds each test from its id, so a run
draws the same inputs everywhere and each fork draws its own. `dev` explores
randomly and `long` runs a larger budget by hand; select one with
`--hypothesis-profile`.
"""

import sys
from contextlib import contextmanager
from functools import wraps
from hashlib import sha256
from inspect import isfunction
from types import ModuleType
from typing import (
    Any,
    Callable,
    Generator,
    Iterator,
    List,
    Optional,
    Set,
)

import pytest
from execution_testing.forks import Fork
from hypothesis import HealthCheck, seed, settings
from hypothesis.stateful import run_state_machine_as_test

from ethereum_spec_tools.forks import Hardfork

from .forks import (
    SPEC_PACKAGES,
    check_fork_range,
    check_targets,
    forks_of,
    spec_module,
    targets_of,
)

pytest_plugins = ["pytester"]

MARKER_ERROR = pytest.StashKey[str]()
"""Why a test's markers are wrong, which fails the test when it runs."""
FIXED_INPUTS = pytest.StashKey[bool]()

# Spec code is slow and its timing varies between runs and interpreters, so
# no profile enforces a per-example deadline. Hypothesis derandomizes by
# default on a CI runner, which would make the nightly draw the same inputs
# every night.
settings.register_profile(
    "dev",
    max_examples=200,
    deadline=None,
    print_blob=True,
    derandomize=False,
)
# A quarter of the dev budget: the suite runs on every pull request, and the
# nightly workflow runs it at the dev profile. Without a database a local
# run does not replay failures it saved earlier, so it sees what CI sees.
settings.register_profile(
    "ci",
    parent=settings.get_profile("dev"),
    max_examples=50,
    derandomize=True,
    database=None,
)
settings.register_profile(
    "long",
    parent=settings.get_profile("dev"),
    max_examples=5000,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile("ci")


def pytest_configure(config: pytest.Config) -> None:
    """Register the suite's markers and note which profile runs."""
    profile = config.getoption("--hypothesis-profile") or "ci"
    config.stash[FIXED_INPUTS] = profile == "ci"
    config.addinivalue_line(
        "markers", "requires(condition): run only on forks where it holds"
    )
    config.addinivalue_line(
        "markers", "targets(*names): spec functions the test calls"
    )


def fork_of(item: pytest.Item) -> Optional[Fork]:
    """Return the fork a test runs on, or None for one that takes none."""
    callspec = getattr(item, "callspec", None)
    return callspec.params.get("fork") if callspec else None


MARKERS = {"targets", "requires", "parametrize"}
"""The markers a property may carry."""


def check_marker_names(item: pytest.Item) -> None:
    """
    Refuse a marker that would have the test skip or pass by failing, and
    any other the suite does not use, which is how a misspelled one shows
    up. An empty list of parameters arrives here as a skip.
    """
    for marker in item.iter_markers():
        if marker.name in ("skip", "skipif", "xfail"):
            reason = marker.kwargs.get("reason", "no reason given")
            raise ValueError(
                f"{item.nodeid} is marked `{marker.name}` ({reason}); a "
                "property passes on every fork it is collected for"
            )
        if marker.name not in MARKERS:
            raise ValueError(
                f"{item.nodeid} has a marker the suite does not use, "
                f"`{marker.name}`"
            )


def marker_error(item: pytest.Item) -> Optional[str]:
    """
    Return why a test's markers would hide a fork, a parameter or the test
    itself, or None where they are sound.
    """
    try:
        check_marker_names(item)
        if fork_of(item) is None:
            for name in ("targets", "requires"):
                if item.get_closest_marker(name) is not None:
                    raise ValueError(
                        f"{item.nodeid} has a `{name}` marker and does not "
                        "use the `fork` fixture"
                    )
            return None
        # Hypothesis refuses a method that is called for more than one fork.
        if getattr(item, "cls", None) is not None:
            raise ValueError(
                f"{item.nodeid} is a method; a test that takes `fork` is a "
                "function"
            )
        check_targets(item)
        check_fork_range(item)
    except ValueError as error:
        return str(error)
    return None


def pytest_collection_modifyitems(
    config: pytest.Config, items: List[pytest.Item]
) -> None:
    """
    Deselect the forks a parameter's `requires` and `targets` markers rule
    out. A test with a wrong marker is kept, and fails when it runs: an
    error raised here is lost when the run is split over workers.
    """
    kept = []
    for item in items:
        fork = fork_of(item)
        error = marker_error(item)
        if error is not None:
            item.stash[MARKER_ERROR] = error
        elif fork is not None and fork not in forks_of(item):
            continue
        kept.append(item)
    errors = [item.stash.get(MARKER_ERROR, None) for item in kept]
    if config.getoption("collectonly") and any(errors):
        # Nothing runs, so the test cannot fail with it.
        raise pytest.UsageError(next(filter(None, errors)))
    if len(kept) < len(items):
        config.hook.pytest_deselected(
            items=[item for item in items if item not in kept]
        )
        items[:] = kept


NO_SKIPS = "nothing here skips or is expected to fail"


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(
    collector: pytest.Collector,
) -> Generator[None, pytest.CollectReport, pytest.CollectReport]:
    """Fail a module that skips itself, which would drop its tests."""
    report = yield
    if report.skipped:
        report.outcome = "failed"
        report.longrepr = f"{NO_SKIPS}: {collector.nodeid} skipped itself"
    return report


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """
    Fail a test that skipped or was expected to fail, however it came
    to: in its body, in a fixture, or by a marker added as it ran.
    """
    report = yield
    expected_to_fail = hasattr(report, "wasxfail")
    if report.skipped or expected_to_fail:
        why = report.longrepr
        if expected_to_fail:
            why = f"expected to fail ({report.wasxfail})"
            del report.wasxfail
        elif isinstance(why, tuple):
            why = why[2]
        report.outcome = "failed"
        report.longrepr = f"{NO_SKIPS}: {item.nodeid} {why}"
    return report


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Fail a test whose markers are wrong, before anything is set up."""
    error = item.stash.get(MARKER_ERROR, None)
    if error is not None:
        pytest.fail(error, pytrace=False)


def _counting(
    function: Callable[..., Any], name: str, package: str, called: Set[str]
) -> Callable[..., Any]:
    """
    Return `function`, recording `name` in `called` when code outside the
    spec package calls it. A call from the spec itself does not count: the
    test must reach the function, not something that happens to use it.
    """

    @wraps(function)
    def counted(*args: Any, **kwargs: Any) -> Any:
        caller = sys._getframe(1).f_globals.get("__name__", "")
        if not caller.startswith(package):
            called.add(name)
        return function(*args, **kwargs)

    return counted


@contextmanager
def _watching(
    fork: Fork, names: List[str], called: Set[str]
) -> Iterator[None]:
    """
    Count the calls to the named spec functions while a test runs. A spec
    module that imports a function by name holds it too, so the function
    is replaced in every module of the fork's package. A call through a
    table built at import, such as the one from opcode to instruction, is
    not seen.
    """
    package = SPEC_PACKAGES[fork].name
    counted = {}
    for name in names:
        module_name, _, function_name = name.rpartition(".")
        function = getattr(spec_module(fork, module_name), function_name)
        counted[function] = _counting(function, name, package, called)
    replaced = []
    for module_name, module in list(sys.modules.items()):
        if not f"{module_name}.".startswith(f"{package}."):
            continue
        for attribute, value in list(vars(module).items()):
            if isfunction(value) and value in counted:
                replaced.append((module, attribute, value))
                setattr(module, attribute, counted[value])
    try:
        yield
    finally:
        for module, attribute, value in replaced:
            setattr(module, attribute, value)


def seed_of(item: pytest.Item) -> Optional[int]:
    """
    Return the seed a test draws from at the `ci` profile, or None at a
    random profile.

    Hypothesis would derive one from the test function, which every fork
    shares and whose signature can hold a memory address that changes with
    each run. The test's id is the same on every run and differs per fork.
    """
    if not item.config.stash[FIXED_INPUTS]:
        return None
    # `--hypothesis-seed` gives every test another fixed seed, which is how
    # a mutant is run against more than one set of inputs.
    salt = item.config.getoption("--hypothesis-seed") or ""
    seeded_by = f"{item.nodeid}{salt}".encode()
    return int.from_bytes(sha256(seeded_by).digest()[:8], "big")


@pytest.fixture
def run_machine(request: pytest.FixtureRequest) -> Callable[..., None]:
    """Return a function that runs a state machine on the test's seed."""

    def run(machine: type, **attributes: Any) -> None:
        bound = type(machine.__name__, (machine,), attributes)
        seed_value = seed_of(request.node)
        if seed_value is not None:
            seed(seed_value)(bound)
        run_state_machine_as_test(
            bound, settings=settings(stateful_step_count=40)
        )

    return run


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, None, None]:
    """
    Seed the test, and fail it if it never calls a spec function it
    names.
    """
    seed_value = seed_of(item)
    test = getattr(item, "obj", None)
    if seed_value is not None and test and hasattr(test, "hypothesis"):
        seed(seed_value)(test)
    fork = fork_of(item)
    if fork is None:
        return (yield)
    # A random run may not reach every function a model test names, so
    # only the profile that draws the same inputs every time is held to it.
    named = targets_of(item) if seed_value is not None else []
    called: Set[str] = set()
    with _watching(fork, named, called):
        result = yield
    never_called = sorted(set(named) - called)
    assert not never_called, f"the test never called {never_called}"
    return result


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Run every test that uses `fork` once per fork it applies to."""
    if "fork" not in metafunc.fixturenames:
        return
    try:
        check_targets(metafunc.definition)
        check_fork_range(metafunc.definition)
        forks = forks_of(metafunc.definition)
    except ValueError:
        # A test with a wrong marker fails on every fork, so that
        # selecting one fork does not hide it.
        forks = list(SPEC_PACKAGES)
    metafunc.parametrize(
        "fork", forks, ids=[fork.name() for fork in forks], scope="session"
    )


@pytest.fixture(scope="session")
def spec(fork: Fork) -> Hardfork:
    """Return the spec package of the fork under test."""
    spec = SPEC_PACKAGES[fork]
    # The block validation module pulls in the whole fork, and a dependency
    # raises the recursion limit on import, which Hypothesis warns about if
    # it happens during a test.
    spec.module("fork")
    return spec


@pytest.fixture(scope="session")
def gas(spec: Hardfork) -> ModuleType:
    """Return the gas module of the fork under test."""
    return spec.module("vm.gas")


@pytest.fixture(scope="session")
def transactions(spec: Hardfork) -> ModuleType:
    """Return the transactions module of the fork under test."""
    return spec.module("transactions")


@pytest.fixture(scope="session")
def blocks(spec: Hardfork) -> ModuleType:
    """Return the blocks module of the fork under test."""
    return spec.module("blocks")


@pytest.fixture(scope="session")
def tracker(spec: Hardfork) -> ModuleType:
    """Return the state tracker module of the fork under test."""
    return spec.module("state_tracker")


@pytest.fixture(scope="session")
def bal(spec: Hardfork) -> ModuleType:
    """Return the block access list module of the fork under test."""
    return spec.module("block_access_lists")
