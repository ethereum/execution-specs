"""The fork axis covers every spec package."""

import ast
import inspect
import textwrap
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import FunctionType
from typing import Any, Dict

import pytest

from ethereum_spec_tools.forks import Hardfork
from ethereum_spec_tools.utils import resolve_fork

from .forks import PLACEHOLDER_FORKS, SPEC_PACKAGES
from .spec_api import FRAME_TYPES


def functions_in(spec: Hardfork) -> Dict[str, FunctionType]:
    """Return the public functions of a spec package by their path."""
    functions = {}
    for info in spec.walk_packages():
        module = import_module(info.name)
        path = info.name.removeprefix(f"{spec.name}.")
        for name, value in vars(module).items():
            if name.startswith("_") or not inspect.isfunction(value):
                continue
            if value.__module__ == info.name:
                functions[f"{path}.{name}"] = value
    return functions


def code_of(function: FunctionType) -> str:
    """Return a function's code without its docstring, to compare forks."""
    source = textwrap.dedent(inspect.getsource(function))
    definition = ast.parse(source).body[0]
    assert isinstance(definition, ast.FunctionDef)
    if ast.get_docstring(definition) is not None:
        definition.body = definition.body[1:]
    return ast.dump(definition)


def test_every_spec_package_is_tested() -> None:
    """
    Every spec package is tested against a framework fork, apart from the
    blob-parameter-only placeholders.
    """
    tested = {spec.short_name for spec in SPEC_PACKAGES.values()}
    placeholders = {
        resolve_fork(fork.transition_tool_name()).short_name
        for fork in PLACEHOLDER_FORKS
    }
    assert not tested & placeholders
    assert tested | placeholders == {
        spec.short_name for spec in Hardfork.discover()
    }


def test_placeholder_packages_change_nothing() -> None:
    """
    A placeholder is left untested because it is a copy of the fork before
    it. One that gained code of its own is no placeholder, and fails here.
    """
    for fork in PLACEHOLDER_FORKS:
        parent = fork.parent()
        assert parent is not None
        placeholder, copied = (
            functions_in(resolve_fork(each.transition_tool_name()))
            for each in (fork, parent)
        )
        assert placeholder.keys() == copied.keys(), fork.name()
        for name, function in placeholder.items():
            assert code_of(function) == code_of(copied[name]), (
                f"{fork.name()} changes {name}"
            )


SAMPLE = '''
import functools


def sample(value: int) -> int:
    """Return the value."""
    kept = abs(value)
    kept += 1
    return kept
'''
# One edit to the sample, and whether its code is still the same.
EDITS = {
    "reworded_docstring": ("Return the value.", "Return it.", True),
    "no_docstring": ('    """Return the value."""\n', "", True),
    "literal": ("kept += 1", "kept += 2", False),
    "called_name": ("abs(value)", "int(value)", False),
    "last_statement": ("return kept", "return -kept", False),
    "statement_order": (
        "    kept = abs(value)\n    kept += 1\n",
        "    kept += 1\n    kept = abs(value)\n",
        False,
    ),
    "argument": ("(value: int)", "(value: int = 0)", False),
    "decorator": ("\ndef sample", "\n@functools.cache\ndef sample", False),
}


def sample(directory: Path, name: str, source: str) -> Any:
    """Return the function a source file defines."""
    path = directory / f"{name}.py"
    path.write_text(source)
    spec = spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.sample


@pytest.mark.parametrize("old, new, same", EDITS.values(), ids=EDITS)
def test_code_of_sees_all_of_a_function_but_its_docstring(
    tmp_path: Path, old: str, new: str, same: bool
) -> None:
    """
    The comparison that clears a placeholder ignores a docstring and sees
    a change to a value, a name, a statement, the order of statements,
    the signature or a decorator.
    """
    assert SAMPLE.count(old) == 1
    original = sample(tmp_path, "original", SAMPLE)
    edited = sample(tmp_path, "edited", SAMPLE.replace(old, new))
    assert (code_of(original) == code_of(edited)) is same


def test_functions_in_reaches_every_module_of_a_package() -> None:
    """The comparison covers a package's modules at every depth."""
    newest = list(SPEC_PACKAGES.values())[-1]
    expected = {
        "fork.state_transition",
        "vm.incorporate_child",
        "vm.gas.calculate_memory_gas_cost",
        "vm.instructions.arithmetic.add",
    }
    assert not expected - functions_in(newest).keys()


def test_the_transaction_types_left_out_exist() -> None:
    """
    The properties of a transaction that makes one call leave the frame
    types out by name, so each name is a type some fork has.
    """
    types = {ty for fork in SPEC_PACKAGES for ty in fork.tx_types()}
    assert FRAME_TYPES <= types
