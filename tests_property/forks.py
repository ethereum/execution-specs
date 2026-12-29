"""
The forks the property suite runs on, taken from the testing framework.

Every framework fork is tested against its spec package, so a new fork is
covered as soon as both sides define it. A test runs on the forks that
define the spec functions it names with `targets` and that meet the
conditions it states with `requires`, which asks the framework's fork
rather than naming forks.
"""

from functools import cache
from importlib import import_module
from inspect import isclass, isfunction
from types import ModuleType
from typing import Callable, Dict, List

import pytest
from execution_testing.forks import (
    BPO_SCENARIOS,
    Constantinople,
    ConstantinopleFix,
    Fork,
    get_forks,
)

from ethereum_spec_tools.forks import Hardfork
from ethereum_spec_tools.utils import resolve_fork

# A BPO scenario fork reuses its parent's spec package with a patched blob
# schedule, so its parent covers that package.
SCENARIO_FORKS = {
    scenario for scenarios in BPO_SCENARIOS.values() for scenario in scenarios
}

# A blob-parameter-only fork that is not scheduled has a test-only schedule
# in the framework, and its spec package is a placeholder that `fill` clones
# with that schedule.
PLACEHOLDER_FORKS = [
    fork
    for fork in get_forks()
    if fork.bpo_fork()
    and not fork.is_deployed()
    and fork not in SCENARIO_FORKS
]


def _spec_packages() -> Dict[Fork, Hardfork]:
    packages: Dict[Fork, Hardfork] = {}
    for fork in get_forks():
        if fork in PLACEHOLDER_FORKS or fork in SCENARIO_FORKS:
            continue
        spec = resolve_fork(fork.transition_tool_name())
        for other, other_spec in list(packages.items()):
            if other_spec.short_name != spec.short_name:
                continue
            # The spec folds Constantinople and its fix into one package;
            # test it against the fix, the fork mainnet ran.
            if (other, fork) != (Constantinople, ConstantinopleFix):
                raise ValueError(f"{other} and {fork} share {spec.name}")
            del packages[other]
        packages[fork] = spec
    return packages


SPEC_PACKAGES = _spec_packages()
"""The spec package of each framework fork under test."""


def requires(condition: Callable[[Fork], bool]) -> pytest.MarkDecorator:
    """Run a test only on the forks where `condition` holds."""
    return pytest.mark.requires.with_args(condition)


def targets(*names: str) -> pytest.MarkDecorator:
    """
    Name spec functions a test calls, as paths inside a fork's package.

    The test runs on the forks that define every one of them. The marker
    also goes on a parameter that calls a function of its own.
    """
    return pytest.mark.targets.with_args(*names)


def spec_module(fork: Fork, path: str) -> ModuleType:
    """Return a module of the spec package of `fork`."""
    return import_module(f"{SPEC_PACKAGES[fork].name}.{path}")


@cache
def defines(fork: Fork, name: str) -> bool:
    """
    Return whether the spec package of `fork` defines `name` at that path.
    A function or class that the module only imports does not count.
    """
    path, _, attribute = name.rpartition(".")
    try:
        module = spec_module(fork, path)
    except ModuleNotFoundError:
        return False
    found = getattr(module, attribute, None)
    if isfunction(found) or isclass(found):
        return found.__module__ == module.__name__
    return found is not None


def targets_of(item: pytest.Item) -> List[str]:
    """Return the spec functions a test names."""
    return [
        name for marker in item.iter_markers("targets") for name in marker.args
    ]


def check_targets(item: pytest.Item) -> None:
    """
    Fail for a marker the suite would misread, and for a name that would
    drop forks from a test unnoticed: one no fork defines, one that is not
    a function, or one a later fork lacks, which is how a rename shows up.
    """
    for marker in item.iter_markers("targets"):
        names_only = all(isinstance(name, str) for name in marker.args)
        if marker.kwargs or not marker.args or not names_only:
            raise ValueError(
                f"`targets` takes one or more names, for {item.nodeid}"
            )
    for marker in item.iter_markers("requires"):
        one_condition = len(marker.args) == 1 and callable(marker.args[0])
        if marker.kwargs or not one_condition:
            raise ValueError(
                f"`requires` takes one condition, for {item.nodeid}"
            )
    for name in targets_of(item):
        defining = [fork for fork in SPEC_PACKAGES if defines(fork, name)]
        if not defining:
            raise ValueError(f"no fork defines {name}, for {item.nodeid}")
        path, _, attribute = name.rpartition(".")
        if not isfunction(getattr(spec_module(defining[0], path), attribute)):
            raise ValueError(f"{name} is not a function, for {item.nodeid}")
        later = list(SPEC_PACKAGES)[list(SPEC_PACKAGES).index(defining[0]) :]
        missing = [fork.name() for fork in later if fork not in defining]
        if missing:
            raise ValueError(
                f"{name} is defined from {defining[0].name()} but missing "
                f"from {', '.join(missing)}, for {item.nodeid}"
            )


def forks_of(item: pytest.Item) -> List[Fork]:
    """
    Return the forks the markers on a test let it run on. They are read
    from the test and not from what was collected, so the answer is the
    same when one test id is selected.
    """
    names = targets_of(item)
    conditions = [marker.args[0] for marker in item.iter_markers("requires")]

    def meets(condition: Callable[[Fork], bool], fork: Fork) -> bool:
        try:
            met = condition(fork)
        # A skip here would skip the whole module, and neither is an
        # `Exception`.
        except (
            Exception,
            pytest.skip.Exception,
            pytest.fail.Exception,
        ) as error:
            raise ValueError(
                f"a `requires` condition raised {type(error).__name__}: "
                f"{error}, for {item.nodeid}"
            ) from error
        # A method that was never called is truthy on every fork.
        if not isinstance(met, bool):
            raise ValueError(
                f"a `requires` condition gave {met!r} and not a bool, for "
                f"{item.nodeid}"
            )
        return met

    return [
        fork
        for fork in SPEC_PACKAGES
        if all(defines(fork, name) for name in names)
        and all(meets(condition, fork) for condition in conditions)
    ]


def check_fork_range(item: pytest.Item) -> None:
    """
    Fail unless a test, with one set of parameters, runs on every fork from
    its first to the newest. What a fork brings stays in later forks, so a
    test that stops early or skips a fork lost it by accident.
    """
    order = list(SPEC_PACKAGES)
    forks = forks_of(item)
    if not forks:
        raise ValueError(f"no fork meets the requirements of {item.nodeid}")
    expected = order[order.index(forks[0]) :]
    if forks != expected:
        missing = [fork.name() for fork in expected if fork not in forks]
        raise ValueError(
            f"{item.nodeid} runs from {forks[0].name()} but not on "
            f"{', '.join(missing)}"
        )
